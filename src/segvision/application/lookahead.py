"""One optional RGB decode ahead. Never create a speculative editing session."""

from __future__ import annotations

import threading
from collections.abc import Callable

import numpy as np
from PIL import Image

from .datasets import Dataset, DatasetItem, open_dataset_file
from .errors import ProtocolError
from .explorer import identity

MAX_RGB_BYTES = 24 * 1024 * 1024


class ImageLookahead:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation = 0
        self._worker: threading.Thread | None = None
        self._ready: tuple[Dataset, str, tuple[int, ...], np.ndarray] | None = None

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._ready = None

    def take(self, ds: Dataset, item: DatasetItem, check: Callable[[], None]) -> np.ndarray | None:
        with self._lock:
            self._generation += 1
            ready, self._ready = self._ready, None
        if ready is None or ready[0] is not ds or ready[1] != item.item_id:
            return None
        check()
        if item.path.resolve() != item.path or identity(item.path) != ready[2]:
            return None
        return ready[3]

    def prepare(self, ds: Dataset, item: DatasetItem, check: Callable[[], None]) -> None:
        def decode() -> None:
            try:
                check()
                stamp = identity(item.path)
                if not stamp:
                    return
                with open_dataset_file(ds.root, item.path) as stream, Image.open(stream) as image:
                    if image.width * image.height * 3 > MAX_RGB_BYTES:
                        return
                    rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
                check()
                if identity(item.path) != stamp:
                    return
                with self._lock:
                    if self._generation == generation:
                        self._ready = ds, item.item_id, stamp, rgb
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, ProtocolError):
                # Optional speculation. Normal open will report any persistent read error.
                return

        with self._lock:
            self._generation += 1
            generation = self._generation
            self._ready = None
            if self._worker and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=decode, name="segvision-next-rgb", daemon=True)
            try:
                self._worker.start()
            except RuntimeError:
                self._worker = None
