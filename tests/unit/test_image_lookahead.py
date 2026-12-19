from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image

from segvision.application.errors import ProtocolError
from segvision.application.service import DesktopApplication


def images(root):
    for i in range(3):
        Image.new("RGB", (20, 16), (20 + i, 40, 60)).save(root / f"{i}.png")
    app = DesktopApplication()
    key = app.open_dataset(grant_id="g", resolved_path=str(root))["dataset_id"]
    ds = app._datasets[key]
    app.create_session(dataset_id=key, item_id=ds.items[0].item_id, request_id="one")
    app._lookahead._worker.join(5)
    assert app._lookahead._ready is not None
    assert len(app._sessions) == 1
    assert not list(root.rglob("*.json"))
    return app, ds


def test_only_next_image_decoded_without_session_or_inference(tmp_path):
    app, ds = images(tmp_path)
    with patch("segvision.application.service.read_item_image", side_effect=AssertionError):
        result = app.create_session(dataset_id=ds.dataset_id, item_id=ds.items[1].item_id, request_id="two")
    np.testing.assert_array_equal(app.get_session(result["protocol_session_id"]).image[0, 0], [21, 40, 60])
    app._lookahead._worker.join(5)
    assert not app.backend.ledger


@pytest.mark.parametrize("reason", ["different", "modified", "grant", "reopened"])
def test_never_reuse_for_unrelated_or_changed_source(tmp_path, reason):
    app, ds = images(tmp_path)
    check = app.dataset_explorer(ds).check
    item = ds.items[1]
    if reason == "different":
        item = ds.items[2]
    elif reason == "modified":
        Image.new("RGB", (21, 16)).save(item.path)
    elif reason == "grant":
        app._dataset_grants[ds.dataset_id] = "changed"
        with pytest.raises(ProtocolError):
            app._lookahead.take(ds, item, check)
        return
    else:
        app.open_dataset(grant_id="new", resolved_path=str(tmp_path))
    assert app._lookahead.take(ds, item, check) is None
