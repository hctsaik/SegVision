import tempfile

import numpy as np
import pytest

from segvision.adapters import AcceptedStore, PersistenceFault

from .helpers import make_session


def committed():
    s, _ = make_session(count=1)
    p = s.propose()
    s.select(p.candidates[0].candidate_id)
    return s.accept()


def test_save_ok():
    result = committed()
    store = AcceptedStore(tempfile.mkdtemp())
    pair = store.save(result)
    assert len(store.load()) == 1 and store.load_mask(pair).shape == result.full_image_mask.shape


def test_save_orphan():
    root = tempfile.mkdtemp()
    from PIL import Image

    Image.fromarray(np.zeros((2, 2), np.uint8)).save(
        __import__("pathlib").Path(root) / "orphan.png"
    )
    assert not AcceptedStore(root).load()


def test_save_overwrite():
    result = committed()
    store = AcceptedStore(tempfile.mkdtemp())
    p1 = store.save(result)
    p2 = store.save(result)
    assert p1.mask_path != p2.mask_path


@pytest.mark.parametrize("content", [b"null", b"[]", b"{}", b"{broken"])
def test_save_preserves_existing_corrupt_sidecar(tmp_path, content):
    from segvision.core.errors import PersistenceError

    result = committed()
    store = AcceptedStore(tmp_path)
    sidecar = tmp_path / f"{result.image_id}.json"
    sidecar.write_bytes(content)
    with pytest.raises(PersistenceError, match="修復"):
        store.save(result)
    assert sidecar.read_bytes() == content
    assert not list(tmp_path.glob("*.png"))


@pytest.mark.parametrize("content", [b"null", b"[]", b"{}", b"{broken"])
def test_review_save_preserves_existing_corrupt_sidecar(tmp_path, content):
    from segvision.adapters import ReviewStore
    from segvision.core.errors import PersistenceError
    from segvision.core.types import ReviewResult

    store = ReviewStore(tmp_path)
    sidecar = tmp_path / "review" / "e2e-image.json"
    sidecar.write_bytes(content)
    result = ReviewResult(session_id="test", revision=1, image_id="e2e-image", class_id="part", policy_id="policy", reason="review")
    with pytest.raises(PersistenceError, match="修復"):
        store.save_review(result)
    assert sidecar.read_bytes() == content


def test_save_preserves_existing_sidecar_symlink(tmp_path):
    from segvision.core.errors import PersistenceError

    store = AcceptedStore(tmp_path / "output")
    source = tmp_path / "user.json"
    source.write_bytes(b"original user data")
    sidecar = store.root / "e2e-image.json"
    try:
        sidecar.symlink_to(source)
    except OSError:
        pytest.skip("host does not permit symlink creation")
    with pytest.raises(PersistenceError, match="修復"):
        store.save(committed())
    assert sidecar.is_symlink()
    assert source.read_bytes() == b"original user data"


def test_save_does_not_replace_sidecar_with_corrupt_existing_mask(tmp_path):
    from segvision.core.errors import PersistenceError

    store = AcceptedStore(tmp_path)
    pair = store.save(committed())
    original_sidecar = pair.sidecar_path.read_bytes()
    pair.mask_path.write_bytes(b"corrupt mask")
    with pytest.raises(PersistenceError, match="修復"):
        store.save(committed())
    assert pair.sidecar_path.read_bytes() == original_sidecar
    assert pair.mask_path.read_bytes() == b"corrupt mask"


def test_save_does_not_replace_valid_sidecar_for_another_image(tmp_path):
    from dataclasses import replace
    from segvision.core.errors import PersistenceError

    store = AcceptedStore(tmp_path)
    result = committed()
    pair = store.save(result, key="shared-key")
    original = pair.sidecar_path.read_bytes()
    with pytest.raises(PersistenceError, match="修復"):
        store.save(replace(result, image_id="different-image"), key="shared-key")
    assert pair.sidecar_path.read_bytes() == original
    assert store.load_mask(store.load()[0]).any()


def test_review_save_does_not_replace_valid_sidecar_for_another_image(tmp_path):
    from dataclasses import replace
    from segvision.adapters import ReviewStore
    from segvision.core.errors import PersistenceError
    from segvision.core.types import ReviewResult

    store = ReviewStore(tmp_path)
    result = ReviewResult(session_id="test", revision=1, image_id="first", class_id="part", policy_id="policy", reason="review")
    path = store.save_review(result, key="shared-key")
    original = path.read_bytes()
    with pytest.raises(PersistenceError, match="修復"):
        store.save_review(replace(result, image_id="second"), key="shared-key")
    assert path.read_bytes() == original


def test_save_path():
    result = committed()
    store = AcceptedStore(tempfile.mkdtemp())
    assert store.save(result).sidecar_path.exists()


def _assert_save_fail(stage):
    result = committed()

    def fault(current):
        if current == stage:
            raise PersistenceFault(stage)

    store = AcceptedStore(tempfile.mkdtemp(), fault=fault)
    with pytest.raises(PersistenceFault):
        store.save(result)
    assert not store.load()


def test_save_fail_temp_png():
    _assert_save_fail("png_write")


def test_save_fail_temp_json():
    _assert_save_fail("sidecar_write")


def test_save_fail_png_publish():
    _assert_save_fail("png_publish")


def test_save_fail_json_publish():
    _assert_save_fail("sidecar_publish")


def test_save_fail_verify():
    _assert_save_fail("sidecar_flush")


def test_save_corrupt():
    result = committed()
    store = AcceptedStore(tempfile.mkdtemp())
    pair = store.save(result)
    pair.mask_path.write_bytes(b"corrupt")
    assert not store.load()
