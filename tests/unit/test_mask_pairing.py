import hashlib
import json

import numpy as np
import pytest
from PIL import Image

from segvision.adapters.mask_comparison import read_pair
from segvision.application.errors import ProtocolError


def make_pair(root, reference=True):
    source = np.zeros((10, 12, 3), "uint8")
    Image.fromarray(source).save(root / "a.png")
    image_hash = hashlib.sha256(source.tobytes()).hexdigest()
    meta = {
        "image_id": "a",
        "class_id": "Defect",
        "width": 12,
        "height": 10,
        "source_sha256": image_hash,
    }
    for kind in ["prediction", "reference"] if reference else ["prediction"]:
        path = root / f"{kind}.png"
        pixels = np.zeros((10, 12), "uint8")
        x = 3 if kind == "prediction" else 4
        pixels[3, x : x + 3] = 255
        Image.fromarray(pixels).save(path)
        meta[kind] = {
            "file": path.name,
            "version": "v1",
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    (root / "mask-pairs.json").write_text(json.dumps({"schema_version": 1, "items": [meta]}))
    return meta


def load(root):
    return read_pair(root, image_id="a", class_id="Defect", source=np.zeros((10, 12, 3), "uint8"))


@pytest.mark.parametrize("reference", [False, True])
def test_optional_reference_and_exact_bitmap(tmp_path, reference):
    meta = make_pair(tmp_path, reference)
    pair = load(tmp_path)
    assert (pair.reference is not None) == reference
    assert pair.prediction.mask.dtype == bool
    assert pair.prediction.mask.sum() == 3
    assert pair.prediction.sha256 == meta["prediction"]["sha256"]


@pytest.mark.parametrize(
    "broken",
    [
        "source_sha256",
        "image_id",
        "class_id",
        "width",
        "height",
        "hash",
        "link",
        "hardlink",
        "absolute",
        "escape",
        "backslash",
        "gray",
        "rgb",
        "shape",
        "duplicate",
        "empty_version",
        "manifest_link",
        "missing_file",
        "not_png",
        "bad_revision",
        "invalid_reference",
    ],
)
def test_bad_pair_is_rejected_without_writes(tmp_path, broken):
    meta = make_pair(tmp_path)
    info = meta["prediction"]
    file = tmp_path / info["file"]
    if broken in meta:
        meta[broken] = 42 if broken in {"width", "height"} else "a" * 64
    elif broken == "hash":
        info["sha256"] = "1" * 64
    elif broken in {"link", "hardlink"}:
        original = tmp_path / "original"
        file.rename(original)
        (file.symlink_to if broken == "link" else file.hardlink_to)(original)
    elif broken in {"absolute", "escape", "backslash"}:
        info["file"] = {
            "absolute": str(file),
            "escape": "../prediction.png",
            "backslash": "..\\prediction.png",
        }[broken]
    elif broken in {"gray", "rgb", "shape", "not_png"}:
        Image.new(
            "RGB" if broken == "rgb" else "L",
            (12, 9 if broken == "shape" else 10),
            127 if broken == "gray" else 0,
        ).save(file, format="BMP" if broken == "not_png" else "PNG")
        info["sha256"] = hashlib.sha256(file.read_bytes()).hexdigest()
    elif broken == "empty_version":
        info["version"] = ""
    elif broken == "missing_file":
        file.unlink()
    elif broken == "invalid_reference":
        meta["reference"] = None
    manifest = tmp_path / "mask-pairs.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": True if broken == "bad_revision" else 1,
                "items": [meta, meta] if broken == "duplicate" else [meta],
            }
        )
    )
    if broken == "manifest_link":
        manifest.rename(tmp_path / "other")
        manifest.symlink_to(tmp_path / "other")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(ProtocolError):
        load(tmp_path)
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}
