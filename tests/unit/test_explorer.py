from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from segvision.application.assets import AssetStore
from segvision.application.datasets import Dataset, DatasetItem
from segvision.application.errors import ProtocolError
from segvision.application.explorer import Explorer, quality_row


def catalog(root: Path, n: int = 5000):
    return Dataset(
        "d",
        "images",
        root,
        "part",
        [
            DatasetItem(str(k), f"{k:04}/part", "part", root / f"{k:04}/part.png", None)
            for k in range(n)
        ],
    )


def test_global_search_frozen_selection_and_paging(tmp_path):
    ex = Explorer(catalog(tmp_path), AssetStore())
    first = ex.query({})
    assert first["total"] == first["matched"] == 5000 and first["scanned"] == 0
    assert len(first["items"]) == 64
    last = ex.query({"query_id": first["query_id"], "offset": 4992})
    assert len(last["items"]) == 8
    result = ex.query({"search": "4999/part"})
    assert result["matched"] == 1 and result["items"][0]["display_name"] == "4999/part.png"
    assert len(ex.selected({"query_id": first["query_id"], "exclude_ids": ["4", "5"]})) == 4998
    with pytest.raises(ProtocolError):
        ex.selected({"query_id": result["query_id"], "item_ids": ["0"]})
    assert not list(tmp_path.iterdir())


def test_same_rgb_different_masks_cross_class_unknown_last(tmp_path):
    d = catalog(tmp_path, 5)
    ex = Explorer(d, AssetStore())
    d.items[2].class_id = "other"
    m = np.zeros((12, 12), dtype=bool)
    m[1:3, 1:3] = True
    for i in range(3):
        data = quality_row("shared", np.roll(m, i, axis=1))
        data["iou"] = [0.7, 0.3, None][i]
        ex.update(d.items[i], "accepted", data)
    ex.update(d.items[4], "accepted", {"error": "bad"})
    result = ex.query({"sort": "iou"})
    assert [v["item_id"] for v in result["items"]] == ["1", "0", "2", "3", "4"]
    assert ex.query({"problems": ["duplicate"]})["matched"] == 3
    assert ex.query({"problems": ["inconsistent"]})["matched"] == 2
    assert ex.query({"min_area": 0.01, "max_area": 0.05})["matched"] == 3
    assert "empty" in quality_row("a", np.zeros_like(m))["problems"]
    assert "missing" in quality_row("a", None)["problems"]


def test_thumbnails_bounded_and_released(tmp_path):
    d = catalog(tmp_path, 300)
    assets = AssetStore()
    ex = Explorer(d, assets)
    for item in d.items:
        item.path.parent.mkdir()
        Image.new("RGB", (200, 20)).save(item.path)
    tokens = [ex.thumbnail(item) for item in d.items]
    assert len(assets._items) <= 256
    with pytest.raises(ProtocolError):
        assets.get(tokens[0])
    assert Image.open(BytesIO(assets.get(tokens[-1]).body)).size == (192, 19)
    ex.clear()
    assert not assets._items
    d.items[0].path.unlink()
    d.items[0].path.symlink_to(d.items[1].path)
    with pytest.raises(ProtocolError):
        ex.thumbnail(d.items[0])


def test_external_mask_write_invalidates_quality_and_version(tmp_path):
    from segvision.adapters.png_sidecar import AcceptedStore
    from tests.e2e.test_persistence_faults import committed

    ds = catalog(tmp_path, 1)
    pair = AcceptedStore(ds.root / "accepted").save(committed())
    ds.items[0].image_id = pair.sidecar["image"]["image_id"]
    ex = Explorer(ds, AssetStore())
    ex.update(ds.items[0], "accepted", quality_row("image", np.zeros((2, 2), dtype=bool)))
    before = ex.query({})["items"][0]
    assert before["accepted"] and before["scanned"]
    pair.mask_path.write_bytes(b"corrupt")
    after = ex.query({})["items"][0]
    assert not after["scanned"] and not after["accepted"]
    assert (
        after["status"] == "conflict-or-corrupt"
        and after["source_version"] != before["source_version"]
    )


def test_concurrent_thumbnail_decodes_capped_and_late_results_rejected(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    d = catalog(tmp_path, 8)
    ex = Explorer(d, AssetStore())
    gate, entered = Event(), Event()
    guard = Lock()
    active = peak = 0
    for item in d.items:
        item.path.parent.mkdir()
        Image.new("RGB", (12, 10), "red").save(item.path)
    original = Image.open

    def gated(*args, **kwargs):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(active, peak)
            if active == 2:
                entered.set()
        assert gate.wait(3)
        try:
            return original(*args, **kwargs)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(Image, "open", gated)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(ex.thumbnail, i) for i in d.items]
        assert entered.wait(3)
        ex.clear()
        gate.set()
        stale = 0
        for f in futures:
            try:
                f.result(3)
            except ProtocolError:
                stale += 1
    assert peak == 2 and stale >= 2
