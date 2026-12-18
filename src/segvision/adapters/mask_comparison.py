"""Load explicitly paired binary PNGs from a granted dataset root, without writing."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from segvision.application.datasets import open_dataset_file
from segvision.application.errors import ProtocolError


@dataclass(frozen=True)
class MaskSource:
    mask: np.ndarray
    sha256: str
    version: str


@dataclass(frozen=True)
class MaskPair:
    prediction: MaskSource
    reference: MaskSource | None
    identity: str


def _fail(message: str) -> ProtocolError:
    return ProtocolError("validation_failed", message)


def _read(root: Path, name: str, limit: int) -> bytes:
    with open_dataset_file(root, root / name) as stream:
        info = os.fstat(stream.fileno())
        if info.st_nlink != 1 or info.st_size > limit:
            raise _fail("配對檔案不可連結或超出大小限制。")
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise _fail("配對檔案在讀取時變更。")
        return data


def _mask(root: Path, spec: Any, shape: tuple[int, int]) -> MaskSource:
    if not isinstance(spec, dict) or set(spec) != {"file", "sha256", "version"}:
        raise _fail("遮罩需要檔名、版本和 SHA-256。")
    name, version = spec["file"], spec["version"]
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[^/\\:\x00-\x1f]+\.png", name, re.IGNORECASE)
        or not isinstance(version, str)
        or not version.strip()
        or len(version) > 128
    ):
        raise _fail("遮罩檔名或版本無效，須使用同一資料夾中的 PNG。")
    h, w = shape
    data = _read(root, name, 2 * h * w + 1024 * 1024)
    digest = hashlib.sha256(data).hexdigest()
    if digest != spec["sha256"]:
        raise _fail("遮罩 SHA-256 不符。")
    with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
        if (
            image.size != (w, h)
            or image.mode != "L"
            or getattr(image, "n_frames", 1) != 1
            or "transparency" in image.info
        ):
            raise _fail("遮罩必須是與原圖同尺寸的單通道 8 位元 PNG。")
        arr = np.asarray(image)
        if np.any((arr != 0) & (arr != 255)):
            raise _fail("遮罩像素只允許 0 和 255。")
        return MaskSource(arr == 255, digest, version)


def _unique_keys(items: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(dict(items)) != len(items):
        raise _fail("配對欄位重複。")
    return dict(items)


def read_pair(
    root: Path,
    *,
    image_id: str,
    class_id: str,
    source: np.ndarray,
    check: Callable[[], None] = lambda: None,
) -> MaskPair:
    check()
    try:
        raw = _read(root, "mask-pairs.json", 16 * 1024 * 1024)
        doc = json.loads(raw, object_pairs_hook=_unique_keys)
        if (
            not isinstance(doc, dict)
            or set(doc) != {"schema_version", "items"}
            or type(doc["schema_version"]) is not int
            or doc["schema_version"] != 1
            or not isinstance(doc["items"], list)
        ):
            raise _fail("mask-pairs.json 版本或結構無效。")
        selected = None
        seen: set[tuple[str, str]] = set()
        required = {"image_id", "class_id", "source_sha256", "height", "width", "prediction"}
        for item in doc["items"]:
            if (
                not isinstance(item, dict)
                or set(item) not in (required, required | {"reference"})
                or any(
                    not isinstance(item[k], str) or not item[k].strip()
                    for k in ("image_id", "class_id", "source_sha256")
                )
                or any(type(item[k]) is not int or item[k] < 1 for k in ("height", "width"))
            ):
                raise _fail("配對項目的欄位無效。")
            key = (item["image_id"], item["class_id"])
            if key in seen:
                raise _fail("同一影像與類別有重複配對。")
            seen.add(key)
            if key == (image_id, class_id):
                selected = item
        if selected is None:
            raise _fail("找不到符合影像 ID 和類別的配對。")
        shape = (selected["height"], selected["width"])
        if (
            source.shape[:2] != shape
            or selected["source_sha256"] != hashlib.sha256(source.tobytes()).hexdigest()
        ):
            raise _fail("配對的原圖尺寸或來源 SHA-256 不符。")
        check()
        pred = _mask(root, selected["prediction"], shape)
        ref = _mask(root, selected["reference"], shape) if "reference" in selected else None
        check()
        identity = hashlib.sha256(json.dumps(selected, sort_keys=True).encode()).hexdigest()
        return MaskPair(pred, ref, identity)
    except FileNotFoundError as exc:
        raise _fail("找不到 mask-pairs.json 或配對遮罩。") from exc
    except (ValueError, OSError, RecursionError, Image.DecompressionBombError) as exc:
        raise _fail("無法讀取配對資料，請檢查檔案格式和資料夾授權。") from exc
