"""Short-lived opaque binary asset tokens."""

from __future__ import annotations

import io
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from PIL import Image

from .errors import ProtocolError

_FORBIDDEN = ("..", "file:", "\\\\", ":\\", "/")


@dataclass(frozen=True, slots=True)
class Asset:
    token: str
    kind: str
    media_type: str
    body: bytes
    session_id: str
    revision: int
    expires_at: float
    check: Callable[[], None] | None = None


class AssetStore:
    def __init__(self, ttl_s: float = 900.0) -> None:
        self._ttl = ttl_s
        self._items: dict[str, Asset] = {}
        self._next_sweep = 0.0
        self._lock = threading.Lock()

    def put(
        self,
        *,
        kind: str,
        body: bytes,
        media_type: str,
        session_id: str,
        revision: int,
        ttl_s: float | None = None,
        check: Callable[[], None] | None = None,
    ) -> str:
        if kind not in {
            "source_image",
            "thumbnail",
            "mask",
            "polygon_preview",
            "difference_preview",
            "diagnostic_bundle",
        }:
            raise ProtocolError("validation_failed", "unknown asset kind")
        token = secrets.token_urlsafe(32)
        now = time.time()
        ttl = self._ttl if ttl_s is None else min(self._ttl, ttl_s)
        with self._lock:
            if now >= self._next_sweep:
                expired = [key for key, item in self._items.items() if item.expires_at <= now]
                for key in expired:
                    del self._items[key]
                self._next_sweep = now + min(30.0, ttl)
            self._items[token] = Asset(
                token, kind, media_type, body, session_id, revision, now + ttl, check
            )
        return token

    def get(self, token: str) -> Asset:
        if any(part in token for part in _FORBIDDEN) or "\\" in token:
            raise ProtocolError("unauthorized", "asset token rejected")
        with self._lock:
            asset = self._items.get(token)
        if asset is None or asset.expires_at <= time.time():
            raise ProtocolError("not_found", "asset token expired or unknown")
        if asset.check is not None:
            try:
                asset.check()
            except ProtocolError:
                self.discard(token)
                raise
        return asset

    def discard(self, token: str) -> None:
        with self._lock:
            self._items.pop(token, None)

    def put_mask(
        self,
        mask: np.ndarray,
        *,
        session_id: str,
        revision: int,
        kind: str = "mask",
        ttl_s: float | None = None,
        check: Callable[[], None] | None = None,
    ) -> str:
        arr = np.asarray(mask)
        if arr.dtype == np.bool_:
            pixels = np.where(arr, 255, 0).astype(np.uint8)
        else:
            pixels = arr.astype(np.uint8)
            pixels = np.where(pixels > 0, 255, 0).astype(np.uint8)
        buf = io.BytesIO()
        Image.fromarray(pixels, mode="L").save(buf, format="PNG")
        return self.put(
            kind=kind,
            ttl_s=ttl_s,
            check=check,
            body=buf.getvalue(),
            media_type="image/png",
            session_id=session_id,
            revision=revision,
        )

    def put_rgb(self, rgb: np.ndarray, *, session_id: str, revision: int, kind: str) -> str:
        image = Image.fromarray(np.asarray(rgb, dtype=np.uint8), mode="RGB")
        if kind == "thumbnail":
            image.thumbnail((256, 256))
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return self.put(
            kind=kind,
            body=buf.getvalue(),
            media_type="image/png",
            session_id=session_id,
            revision=revision,
        )
