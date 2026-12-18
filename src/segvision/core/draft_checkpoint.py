"""Versioned, non-executable snapshots of resumable annotation sessions.

Backend handles are never serialized. They are rebuilt only after the source,
policy, recipe and full model identity have been checked.
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import logging
import math
import subprocess
import sys
import time
import uuid
import zlib
from enum import Enum
from typing import Any, Never

import numpy as np

from segvision.application.config import HISTORY_MAX_DEPTH
from segvision.core.api import AnnotationSession, SegVisionEngine, _mask_fingerprint
from segvision.core.errors import PersistenceError
from segvision.core.geometry import extract_crop, reconstruct_full_mask, restore_work_crop
from segvision.core.recipe import CVRecipe
from segvision.core.types import (
    Candidate,
    CandidateSource,
    FrozenRegion,
    GeneratorKind,
    ModelIdentity,
    PromptBundle,
    PromptPoint,
    ProposalDiagnostics,
    ProposalSet,
    Provenance,
    Uncertainty,
    WarningRecord,
)
from segvision.providers.base import EncodedState

_FORMAT = 4
_STATE_FIELDS = frozenset({
    "session_id", "lineage_id", "image_id", "class_id", "source_sha256", "roi", "crop", "recipe", "policy",
    "candidate_policy", "model", "backend_capabilities", "workflow", "acknowledged", "brush_mode", "boot_anchor",
    "first_roi_locked_at", "clock_origin_id", "timing_measurement_status", "timing_clock_epoch", "clock_transition_pending",
    "events", "current", "history", "proposal", "undo", "redo",
    "candidate_counter", "point_counter", "region_counter",
})
_CLASSES = {c.__name__: c for c in (
    Candidate, FrozenRegion, ModelIdentity, PromptPoint, ProposalDiagnostics,
    ProposalSet, Provenance, Uncertainty, WarningRecord,
)}
_ENUMS = {c.__name__: c for c in (CandidateSource, GeneratorKind)}


def _clock_origin_id() -> str:
    """Identify the OS boot when available; otherwise conservatively bind to this process."""
    identity: str | None = None
    try:
        if sys.platform == "darwin":
            result = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
                                    capture_output=True, text=True, timeout=2, check=True)
            identity = str(uuid.UUID(result.stdout.strip()))
        elif sys.platform.startswith("linux"):
            from pathlib import Path
            identity = str(uuid.UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))
        elif sys.platform == "win32":
            import ctypes

            class BootInfo(ctypes.Structure):
                _fields_ = [("boot_id", ctypes.c_ubyte * 16), ("firmware", ctypes.c_ulong),
                            ("boot_flags", ctypes.c_ulonglong)]

            info = BootInfo()
            status = ctypes.windll.ntdll.NtQuerySystemInformation(90, ctypes.byref(info), ctypes.sizeof(info), None)
            if status == 0:
                identity = str(uuid.UUID(bytes_le=bytes(info.boot_id)))
        if identity and uuid.UUID(identity).int == 0:
            identity = None
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        identity = None
    # A process-local fallback never falsely compares different worker runs.
    return hashlib.sha256((f"{sys.platform}:{identity}" if identity else f"process:{uuid.uuid4().hex}").encode("ascii")).hexdigest()


_CLOCK_ORIGIN_ID = _clock_origin_id()


def _pack(value: Any, old_session_id: str, budget: list[int]) -> Any:
    if isinstance(value, Enum):
        if type(value).__name__ not in _ENUMS:
            raise PersistenceError("unsupported checkpoint enum")
        return {"type": "enum", "class": type(value).__name__, "value": value.value}
    if value is None or type(value) in (str, bool, int):
        return value
    if isinstance(value, np.generic):
        return _pack(value.item(), old_session_id, budget)
    if type(value) is float:
        if not math.isfinite(value):
            raise PersistenceError("non-finite checkpoint number")
        return value
    if isinstance(value, EncodedState):
        if value.session_id != old_session_id:
            raise PersistenceError("foreign encoded checkpoint")
        return {"type": "encoded", "revision": value.revision, "crop_fingerprint": value.crop_fingerprint}
    if isinstance(value, np.ndarray):
        arr = np.ascontiguousarray(value)
        if arr.ndim > 4 or arr.dtype.kind not in "buif" or arr.dtype.itemsize not in (1, 2, 4, 8) or arr.size > budget[1]:
            raise PersistenceError("unsupported checkpoint array")
        raw = arr.tobytes()
        budget[0] += len(raw)
        return {"type": "array", "dtype": arr.dtype.str, "shape": list(arr.shape),
                "sha256": hashlib.sha256(raw).hexdigest(), "encoding": "zlib-base64",
                "data": base64.b64encode(zlib.compress(raw, level=3)).decode("ascii")}
    if type(value) in (tuple, list):
        return {"type": "tuple" if type(value) is tuple else "list", "items": [_pack(x, old_session_id, budget) for x in value]}
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise PersistenceError("checkpoint keys must be strings")
        return {"type": "dict", "items": {k: _pack(v, old_session_id, budget) for k, v in value.items()}}
    cls = type(value)
    if cls.__name__ in _CLASSES and _CLASSES[cls.__name__] is cls:
        return {"type": "object", "class": cls.__name__, "fields": {
            field.name: _pack(getattr(value, field.name), old_session_id, budget) for field in dataclasses.fields(value)
        }}
    raise PersistenceError(f"unsupported checkpoint value: {cls.__name__}")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def dump_checkpoint(core: AnnotationSession, *, workflow: str, acknowledged: list[str], brush_mode: bool) -> dict[str, Any]:
    identity = core.engine.backend.capabilities.model
    if identity is None:
        raise PersistenceError("backend model identity is unavailable")
    state = {
        "session_id": core.session_id,
        "lineage_id": getattr(core, "_draft_lineage_id", core.session_id),
        "image_id": core.image_id,
        "class_id": core.class_id,
        "source_sha256": core._source_sha256,
        "roi": list(core.context.user_roi_full),
        "crop": list(core.context.crop_rect_full),
        "recipe": dataclasses.asdict(core.recipe),
        "policy": core.policy.to_dict(),
        "candidate_policy": dataclasses.asdict(core.engine.candidate_policy),
        "model": identity.to_dict(),
        "backend_capabilities": dataclasses.asdict(core.engine.backend.capabilities),
        "workflow": workflow,
        "acknowledged": acknowledged,
        "brush_mode": brush_mode,
        "boot_anchor": time.time() - time.monotonic(),
        "first_roi_locked_at": core._first_roi_locked_at,
        "clock_origin_id": _CLOCK_ORIGIN_ID,
        "timing_measurement_status": core._timing_measurement_status,
        "timing_clock_epoch": core._timing_clock_epoch,
        "clock_transition_pending": core._clock_transition_pending,
        "events": core.events,
        "current": core._capture_checkpoint(),
        "history": core._history,
        "proposal": core._proposal,
        "undo": core._undo,
        "redo": core._redo,
        "candidate_counter": core._candidate_counter,
        "point_counter": core._point_counter,
        "region_counter": core._region_counter,
    }
    packed = _pack(state, core.session_id, [0, max(core.image_height * core.image_width, 256 * 256)])
    return {"version": _FORMAT, "sha256": hashlib.sha256(_canonical(packed)).hexdigest(), "state": packed}


def restore_checkpoint(engine: SegVisionEngine, image: np.ndarray, image_id: str, class_id: str,
                       data: Any, expected_mask: np.ndarray) -> tuple[AnnotationSession, dict[str, Any]]:
    if not isinstance(data, dict) or set(data) != {"version", "sha256", "state"} or type(data.get("version")) is not int or data["version"] != _FORMAT or not isinstance(data.get("state"), dict):
        raise PersistenceError("draft checkpoint is missing or unsupported; original retained")
    packed = data["state"]
    if data.get("sha256") != hashlib.sha256(_canonical(packed)).hexdigest():
        raise PersistenceError("draft checkpoint hash mismatch")
    if packed.get("type") != "dict" or not isinstance(packed.get("items"), dict):
        raise PersistenceError("draft checkpoint structure is invalid")
    raw = packed["items"]
    if set(packed) != {"type", "items"} or set(raw) != _STATE_FIELDS:
        raise PersistenceError("draft checkpoint fields are incomplete or unsupported")
    def simple(key: str) -> Any:
        value = raw.get(key)
        if type(value) not in (str, float, int):
            raise PersistenceError(f"draft checkpoint {key} is invalid")
        return value
    old_session_id = simple("session_id")
    lineage_id = simple("lineage_id")
    if not lineage_id or not old_session_id:
        raise PersistenceError("draft lineage identity is invalid")
    if simple("image_id") != image_id or simple("class_id") != class_id:
        raise PersistenceError("draft checkpoint image or class mismatch")
    if simple("source_sha256") != hashlib.sha256(np.ascontiguousarray(image).tobytes()).hexdigest():
        raise PersistenceError("draft source image fingerprint changed")
    now_mono = time.monotonic()
    if simple("first_roi_locked_at") < 0:
        raise PersistenceError("draft timing origin is invalid")
    clock_changed = simple("clock_origin_id") != _CLOCK_ORIGIN_ID or now_mono < simple("first_roi_locked_at")

    # First decode only non-object metadata; no provider calls before all identity checks.
    def basic(value: Any) -> Any:
        if value is None or type(value) in (str, bool, int, float): return value
        if not isinstance(value, dict): raise PersistenceError("invalid checkpoint metadata")
        if value.get("type") in ("tuple", "list"):
            vals = [basic(x) for x in value["items"]]
            return tuple(vals) if value["type"] == "tuple" else vals
        if value.get("type") == "dict": return {k: basic(v) for k, v in value["items"].items()}
        raise PersistenceError("invalid checkpoint metadata type")
    identity = engine.backend.capabilities.model
    if identity is None or basic(raw["model"]) != identity.to_dict():
        raise PersistenceError("draft model identity does not match the current backend")
    if basic(raw["backend_capabilities"]) != dataclasses.asdict(engine.backend.capabilities):
        raise PersistenceError("draft backend capabilities do not match")
    if basic(raw["policy"]) != engine.policy.to_dict() or basic(raw["candidate_policy"]) != dataclasses.asdict(engine.candidate_policy):
        raise PersistenceError("draft policy does not match the current backend")
    recipe_data = basic(raw["recipe"])
    if not isinstance(recipe_data, dict): raise PersistenceError("draft recipe is invalid")
    try:
        recipe = CVRecipe(**recipe_data)
        core = engine.start(image, image_id, class_id, basic(raw["roi"]), recipe)
        # Model handles always refer to the ordinary padded SAM crop. The
        # active manual crop may grow outwards while retaining that handle for Undo.
        model_context = core.context
        full_shape = (core.image_height, core.image_width)
        core.context = restore_work_crop(full_shape, basic(raw["roi"]), basic(raw["crop"]))
    except Exception as exc:
        raise PersistenceError("draft geometry or recipe is invalid") from exc
    cache: dict[tuple[int, str], EncodedState] = {}
    max_array_elements = max(core.image_height * core.image_width, 256 * 256)
    def unpack(value: Any) -> Any:
        if value is None or type(value) in (str, bool, int, float): return value
        if not isinstance(value, dict): raise PersistenceError("invalid checkpoint value")
        kind = value.get("type")
        if kind == "enum":
            enum_name = value.get("class")
            enum_type = _ENUMS.get(enum_name) if isinstance(enum_name, str) else None
            if enum_type is None:
                raise PersistenceError("unknown checkpoint enum")
            return enum_type(value["value"])
        if kind == "encoded":
            rev, fingerprint = value.get("revision"), value.get("crop_fingerprint")
            if type(rev) is not int or rev < 1 or not isinstance(fingerprint, str):
                raise PersistenceError("draft encoded crop identity mismatch")
            key = (rev, fingerprint)
            if key not in cache:
                crop = extract_crop(image, model_context)
                if fingerprint != _mask_fingerprint(crop):
                    raise PersistenceError("draft encoded crop identity mismatch")
                cache[key] = engine.backend.encode(crop, session_id=core.session_id, revision=rev, crop_fingerprint=fingerprint)
            return cache[key]
        if kind == "array":
            try:
                dtype = np.dtype(value["dtype"]); shape = value["shape"]
                if dtype.kind not in "buif" or dtype.itemsize not in (1, 2, 4, 8) or not isinstance(shape, list) or len(shape) > 4 or any(type(x) is not int or x < 0 for x in shape): raise ValueError()
                elements = math.prod(shape)
                if elements > max_array_elements or value.get("encoding") != "zlib-base64": raise ValueError()
                size = elements * dtype.itemsize
                encoded = value["data"]
                # zlib's compressBound limits input decoding before inflation;
                # the uncompressed allocation is bounded by the source image
                # dimensions or the MobileSAM 256x256 mask-state dimensions.
                bound = size + (size >> 12) + (size >> 14) + (size >> 25) + 13
                if not isinstance(encoded, str) or len(encoded) > 4 * ((bound + 2) // 3): raise ValueError()
                compressed = base64.b64decode(encoded, validate=True)
                decompressor = zlib.decompressobj()
                data_bytes = decompressor.decompress(compressed, size + 1)
                if not decompressor.eof or decompressor.unused_data or decompressor.unconsumed_tail: raise ValueError()
                if len(data_bytes) != size or hashlib.sha256(data_bytes).hexdigest() != value["sha256"]: raise ValueError()
                return np.frombuffer(data_bytes, dtype=dtype).reshape(shape).copy()
            except Exception as exc: raise PersistenceError("invalid checkpoint array") from exc
        if kind in ("list", "tuple"):
            values = [unpack(x) for x in value["items"]]
            return tuple(values) if kind == "tuple" else values
        if kind == "dict":
            return {k: unpack(v) for k, v in value["items"].items()}
        if kind == "object":
            class_name = value.get("class")
            cls = _CLASSES.get(class_name) if isinstance(class_name, str) else None
            if cls is None:
                raise PersistenceError("unknown checkpoint object")
            fields = value.get("fields")
            if not isinstance(fields, dict) or set(fields) != {f.name for f in dataclasses.fields(cls)}:
                raise PersistenceError("checkpoint object fields mismatch")
            args = {k: unpack(v) for k, v in fields.items()}
            if cls in (Candidate, ProposalSet):
                if args["session_id"] != old_session_id: raise PersistenceError("foreign checkpoint candidate")
                args["session_id"] = core.session_id
            try: return cls(**args)
            except Exception as exc: raise PersistenceError("invalid checkpoint object") from exc
        raise PersistenceError("unknown checkpoint value type")
    try:
        state = unpack(packed)
        current = state["current"]
        if type(state["candidate_counter"]) is not int or state["candidate_counter"] < 0 or type(state["point_counter"]) is not int or state["point_counter"] < 0 or type(state["region_counter"]) is not int or state["region_counter"] < 0:
            raise PersistenceError("draft counters are invalid")
        if not isinstance(state["history"], dict) or any(not isinstance(c, Candidate) or c.candidate_id != key for key, c in state["history"].items()):
            raise PersistenceError("draft candidate history is invalid")
        for candidate in state["history"].values():
            model = candidate.provenance.model
            if candidate.provenance.generator_kind == GeneratorKind.MODEL and model is None:
                raise PersistenceError("draft model provenance is missing")
            if model is not None and model.to_dict() != identity.to_dict():
                raise PersistenceError("draft candidate model identity does not match")
            parent = candidate.provenance.parent_candidate_id
            if parent is not None and parent not in state["history"]:
                raise PersistenceError("draft candidate ancestry is incomplete")
        if not isinstance(state["undo"], list) or not isinstance(state["redo"], list) or len(state["undo"]) > HISTORY_MAX_DEPTH or len(state["redo"]) > HISTORY_MAX_DEPTH:
            raise PersistenceError("draft history depth is invalid")
        if state["workflow"] not in {"PROPOSAL_READY", "REFINED_READY", "LOCAL_EDITING", "MANUAL_EMPTY"} or not isinstance(state["acknowledged"], list) or any(not isinstance(x, str) for x in state["acknowledged"]) or type(state["brush_mode"]) is not bool:
            raise PersistenceError("draft controller state is invalid")
        if state["timing_measurement_status"] not in {"comparable", "not_comparable_clock_discontinuity"} or type(state["timing_clock_epoch"]) is not int or state["timing_clock_epoch"] < 0 or type(state["clock_transition_pending"]) is not bool:
            raise PersistenceError("draft timing qualification is invalid")
        if (state["timing_measurement_status"] == "comparable" and (state["timing_clock_epoch"] != 0 or state["clock_transition_pending"])) or (state["timing_measurement_status"] != "comparable" and state["timing_clock_epoch"] == 0):
            raise PersistenceError("draft timing qualification contradicts its clock epoch")
        if not isinstance(current, dict) or not isinstance(current.get("candidates"), dict) or (current.get("current_id") is not None and current["current_id"] not in current["candidates"]):
            raise PersistenceError("draft selection is invalid")
        checkpoint_keys = set(core._capture_checkpoint())
        legacy_checkpoint_keys = checkpoint_keys - {"manual_override_mask", "manual_override_values"}
        for checkpoint in [current, *state["undo"], *state["redo"]]:
            if not isinstance(checkpoint, dict) or set(checkpoint) not in (
                checkpoint_keys,
                checkpoint_keys - {"geometry"},
                legacy_checkpoint_keys,
                legacy_checkpoint_keys - {"geometry"},
            ) or not isinstance(checkpoint.get("candidates"), dict):
                raise PersistenceError("draft history checkpoint is invalid")
            # Older drafts did not store per-checkpoint geometry. They can
            # only contain snapshots of the same ordinary crop.
            if "geometry" not in checkpoint:
                if core.context != model_context:
                    raise PersistenceError("draft history lacks its extended geometry")
                checkpoint["geometry"] = (core.context.user_roi_full, core.context.crop_rect_full)
            roi, crop = checkpoint["geometry"]
            context = restore_work_crop(full_shape, roi, crop)
            checkpoint.setdefault("manual_override_mask", np.zeros(context.shape, dtype=np.bool_))
            checkpoint.setdefault("manual_override_values", np.zeros(context.shape, dtype=np.bool_))
            if context.user_roi_full != model_context.user_roi_full or (checkpoint is current and context != core.context):
                raise PersistenceError("draft checkpoint geometry does not match its search box")
            if type(checkpoint["revision"]) is not int or checkpoint["revision"] < 1 or type(checkpoint["manual_mode"]) is not bool or type(checkpoint["pass_index"]) is not int or checkpoint["pass_index"] < 1:
                raise PersistenceError("draft checkpoint revision or mode is invalid")
            if checkpoint["current_id"] is not None and checkpoint["current_id"] not in checkpoint["candidates"]:
                raise PersistenceError("draft checkpoint selection is invalid")
            if not isinstance(checkpoint["human_points"], list) or any(not isinstance(p, PromptPoint) for p in checkpoint["human_points"]) or not isinstance(checkpoint["operations"], list) or any(not isinstance(op, dict) for op in checkpoint["operations"]):
                raise PersistenceError("draft prompt or operation history is invalid")
            encoded = checkpoint["encoded"]
            if (encoded is None and checkpoint["encoded_fingerprint"] is not None) or (encoded is not None and (not isinstance(encoded, EncodedState) or encoded.crop_fingerprint != checkpoint["encoded_fingerprint"])):
                raise PersistenceError("draft encoded state is inconsistent")
            if encoded is None and any(c.can_refine for c in checkpoint["candidates"].values() if isinstance(c, Candidate)):
                raise PersistenceError("draft refinable candidates have no encoded state")
            for name in ("working_mask", "model_mask"):
                mask = checkpoint[name]
                if mask is not None and (not isinstance(mask, np.ndarray) or mask.dtype != np.bool_ or mask.shape != context.shape):
                    raise PersistenceError("draft checkpoint crop mask is invalid")
            for name in ("manual_override_mask", "manual_override_values"):
                mask = checkpoint[name]
                if not isinstance(mask, np.ndarray) or mask.dtype != np.bool_ or mask.shape != context.shape:
                    raise PersistenceError("draft checkpoint manual override is invalid")
            regions, region_masks = checkpoint["frozen_regions"], checkpoint["frozen_region_full_masks"]
            if not isinstance(regions, dict) or not isinstance(region_masks, dict) or set(regions) != set(region_masks):
                raise PersistenceError("draft locked region identities differ")
            lock_values = {0: np.zeros(full_shape, dtype=bool), 1: np.zeros(full_shape, dtype=bool)}
            for key, region in regions.items():
                mask = region_masks[key]
                if not isinstance(region, FrozenRegion) or region.region_id != key or not isinstance(mask, np.ndarray) or mask.dtype != np.bool_ or mask.shape != full_shape or int(mask.sum()) != int(region.mask.sum()):
                    raise PersistenceError("draft locked region payload is invalid")
                lock_values[region.label] |= mask
            if np.logical_and(lock_values[0], lock_values[1]).any() or not np.array_equal(lock_values[1], checkpoint["locked_foreground"]) or not np.array_equal(lock_values[0], checkpoint["locked_background"]):
                raise PersistenceError("draft locked-region state is inconsistent")
            for key, candidate in checkpoint["candidates"].items():
                if not isinstance(candidate, Candidate) or candidate.candidate_id != key or key not in state["history"] or candidate.revision != checkpoint["revision"] or candidate.mask.shape != context.shape or (candidate.can_refine and context != model_context):
                    raise PersistenceError("draft checkpoint candidate identity is invalid")
                historical = state["history"][key]
                if candidate.to_dict() != historical.to_dict() or not np.array_equal(candidate.mask, historical.mask) or _pack(candidate._mask_state, core.session_id, [0, max_array_elements]) != _pack(historical._mask_state, core.session_id, [0, max_array_elements]):
                    raise PersistenceError("draft candidate history differs from its checkpoint")
        core._history = state["history"]
        core._draft_lineage_id = lineage_id
        core._restore_checkpoint(current)
        core._proposal = state["proposal"]
        if core._proposal is not None and (not isinstance(core._proposal, ProposalSet) or core._proposal.revision != core.revision or any(c.candidate_id not in core._candidates for c in core._proposal.candidates)):
            raise PersistenceError("draft proposal does not match its active candidates")
        core._undo, core._redo = state["undo"], state["redo"]
        core._candidate_counter, core._point_counter, core._region_counter = state["candidate_counter"], state["point_counter"], state["region_counter"]
        core._first_roi_locked_at = state["first_roi_locked_at"]
        core.events = [{**event, "session_id": core.session_id} for event in state["events"]]
        core._timing_measurement_status = "not_comparable_clock_discontinuity" if clock_changed else state["timing_measurement_status"]
        core._timing_clock_epoch = state["timing_clock_epoch"] + (1 if clock_changed else 0)
        core._clock_transition_pending = bool(clock_changed or state["clock_transition_pending"])
        composited = core.composited_mask
        if composited is None:
            raise PersistenceError("draft checkpoint has no working mask")
        full = reconstruct_full_mask(composited, core.context)
        full[core.locked_foreground_full] = True
        full[core.locked_background_full] = False
        if not np.array_equal(full, expected_mask): raise PersistenceError("checkpoint and draft mask differ")
        foreground, background = core._locked_foreground.copy(), core._locked_background.copy()
        core._rebuild_locks()
        if not np.array_equal(foreground, core._locked_foreground) or not np.array_equal(background, core._locked_background):
            raise PersistenceError("draft locked-region state is inconsistent")
        core._draft_encoded_states = tuple(cache.values())
        return core, {"workflow": state["workflow"], "acknowledged": state["acknowledged"], "brush_mode": state["brush_mode"]}
    except Exception as exc:
        for encoded in cache.values():
            try:
                engine.backend.release(encoded)
            except Exception:
                logging.getLogger(__name__).exception("Failed to release rejected checkpoint state")
        if isinstance(exc, PersistenceError): raise
        raise PersistenceError("draft checkpoint cannot be restored") from exc


def validate_checkpoint_for_save(core: AnnotationSession, checkpoint: dict[str, Any], mask: np.ndarray) -> None:
    """Validate a newly written snapshot without running model inference.

    The transient backend produces inert handles. A real restore still
    re-encodes using the verified actual backend before exposing a session.
    """
    class ValidationBackend:
        capabilities = core.engine.backend.capabilities

        def encode(self, crop_rgb: np.ndarray, *, session_id: str, revision: int, crop_fingerprint: str) -> EncodedState:
            return EncodedState(f"validation-{revision}-{crop_fingerprint}", session_id, revision, crop_fingerprint, None)

        def decode(
            self, encoded: EncodedState, prompt: PromptBundle, *, multimask_count: int,
        ) -> Never:
            raise PersistenceError("draft validation cannot run inference")

        def mask_prompt_from_binary(self, encoded: EncodedState, mask: np.ndarray) -> Never:
            raise PersistenceError("draft validation cannot generate model prompts")

        def release(self, encoded: EncodedState) -> None:
            pass

    engine = SegVisionEngine(ValidationBackend(), candidate_policy=core.engine.candidate_policy, policy=core.engine.policy)
    validated, _ = restore_checkpoint(engine, core._image, core.image_id, core.class_id, checkpoint, mask)
    validated.close()
