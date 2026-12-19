import hashlib
import json
from dataclasses import replace

import pytest

from segvision.adapters.batch_export import ExportEntry, export_pairs, validate_destination
from segvision.adapters.png_sidecar import AcceptedStore
from tests.e2e.test_persistence_faults import committed


def setup(tmp_path):
    origin = tmp_path / "source"
    store = AcceptedStore(origin)
    dest = tmp_path / "out"
    dest.mkdir()
    entries = []
    for index, name in enumerate(("x/a", "y/a")):
        pair = store.save(replace(committed(), image_id=name))
        entries.append(ExportEntry.read(str(index), pair))
    return origin, dest, entries


def test_batch_pairs_roundtrip(tmp_path):
    origin, dest, items = setup(tmp_path)
    result = export_pairs(origin, dest, "abc", items, [{"item_id": "bad", "reason": "損壞"}])
    assert result["exported"] == 2 and result["excluded"] == 1
    root = dest / result["folder"]
    manifest = json.loads((root / result["manifest"]).read_bytes())
    for row in manifest["items"]:
        assert len(AcceptedStore(root / row["item_id"], read_only=True).load()) == 1
        for name in ("mask", "sidecar"):
            assert (
                hashlib.sha256((root / row[name]).read_bytes()).hexdigest() == row[name + "_sha256"]
            )
    assert str(tmp_path) not in str(manifest)
    with pytest.raises(ValueError):
        export_pairs(origin, dest, "abc", items, [])


@pytest.mark.parametrize("at", ["copy", "verify", "publish"])
def test_failed_export_leaves_no_partial_pair(tmp_path, at):
    origin, dest, items = setup(tmp_path)
    before = {p: p.read_bytes() for p in origin.rglob("*") if p.is_file()}

    def check(stage):
        if stage == at:
            raise OSError(stage)

    with pytest.raises(OSError):
        export_pairs(origin, dest, "abc", items, [], check=check)
    assert not list(dest.iterdir())
    assert before == {p: p.read_bytes() for p in origin.rglob("*") if p.is_file()}


def test_export_rejects_mutation_paths_and_links(tmp_path):
    origin, dest, items = setup(tmp_path)
    for d in (origin, tmp_path, origin / "review"):
        with pytest.raises(ValueError):
            validate_destination(origin, d)
    with pytest.raises(ValueError):
        export_pairs(origin, dest, "abc", [replace(items[0], item_id="../evil")], [])
    path = items[0].pair.mask_path
    path.unlink()
    path.symlink_to(items[1].pair.mask_path)
    with pytest.raises(ValueError):
        export_pairs(origin, dest, "abc", items, [])
    assert not list(dest.iterdir())


def test_unpublished_markers_on_grant_loss(tmp_path):
    from segvision.application.errors import ProtocolError

    origin, dest, items = setup(tmp_path)

    def check(stage):
        if stage in ("verify", "publish", "cleanup"):
            assert not list(dest.rglob("*.json"))
        if stage in ("publish", "cleanup"):
            raise ProtocolError("unauthorized", "revoked")

    with pytest.raises(ProtocolError, match="清理"):
        export_pairs(origin, dest, "abc", items, [], check=check)
    assert not list(dest.rglob("*.json"))
    assert list(dest.rglob("*.pending"))


def test_concurrent_destination_creation_is_preserved(tmp_path):
    origin, dest, items = setup(tmp_path)

    def check(stage):
        if stage == "publish":
            (dest / "segvision-abc").mkdir()

    with pytest.raises(ValueError):
        export_pairs(origin, dest, "abc", items, [], check=check)
    assert list(dest.iterdir()) == [dest / "segvision-abc"]


def test_mixed_workspace_export_only_verified_pairs_and_retry(tmp_path, monkeypatch):
    from PIL import Image

    from segvision.adapters import batch_export
    from segvision.adapters.png_sidecar import ReviewStore
    from tests.e2e.helpers import make_session
    from tests.integration.test_batch_review import workspace

    root = tmp_path / "images"
    output = tmp_path / "results"
    dest = tmp_path / "export"
    dest.mkdir()
    app, ds, send = workspace(root, output)
    names = ["x/part", "y/part", "draft", "review", "proposal", "corrupt", "orphan", "link"]
    core, _ = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    for name in names:
        p = root / (name + ".png")
        p.parent.mkdir(exist_ok=True)
        Image.fromarray(core._image).save(p)
    (root / "manifest.json").write_text(
        json.dumps({"class_id": "part", "items": [n + ".png" for n in names]})
    )
    app.open_dataset(grant_id="gr", resolved_path=str(root))
    root_store = AcceptedStore(output)
    review = core.needs_review("review", include_draft=True)
    ReviewStore(output).save_review(replace(review, image_id="review"))
    second, _ = make_session(count=1)
    second.select(second.propose().candidates[0].candidate_id)
    valid = second.accept()
    pairs = {
        n: root_store.save(replace(valid, image_id=n))
        for n in ["x/part", "y/part", "corrupt", "link"]
    }
    pairs["corrupt"].mask_path.write_bytes(b"not a mask")
    pairs["link"].mask_path.unlink()
    pairs["link"].mask_path.symlink_to(pairs["x/part"].mask_path)
    (output / "orphan.png").write_bytes(pairs["x/part"].mask_path.read_bytes())
    q = send("query")
    ids = {r["image_id"]: r["item_id"] for r in q["items"]}
    plan = send(
        "plan",
        operation="propose",
        query_id=q["query_id"],
        item_ids=[ids["draft"], ids["proposal"]],
        source_item_id=ids["draft"],
        roi=[10, 8, 38, 36],
    )
    send("start", plan_id=plan["plan_id"])
    ws = app._batch_workspaces[ds]
    assert ws.job.finished.wait(3)
    assert ws.job.view()["counts"]["succeeded"] == 2
    draft = ids["draft"]
    selection = send("suggestions", item_id=draft)["results"][0]
    session = app.create_session(dataset_id=ds, item_id=draft, request_id="open")
    send(
        "adopt",
        item_id=draft,
        session_id=session["protocol_session_id"],
        result_id=selection["result_id"],
    )

    def hashes():
        return {
            p: hashlib.sha256(p.read_bytes()).hexdigest()
            for folder in (root, output)
            for p in folder.rglob("*")
            if p.is_file()
        }

    before = hashes()
    args = {"destination": dest, "destination_grant_id": "export"}
    plan = send("plan", operation="export", query_id=q["query_id"], **args)
    assert plan["counts"]["pending"] == 2
    publish = batch_export._publish

    def fail(stage, final):
        raise OSError("disk full")

    monkeypatch.setattr(batch_export, "_publish", fail)
    send("start", plan_id=plan["plan_id"], **args)
    assert ws.job.finished.wait(3) and ws.job.view()["counts"]["failed"] == 2
    assert not list(dest.iterdir())
    monkeypatch.setattr(batch_export, "_publish", publish)
    send("retry", job_id=ws.job.id, **args)
    assert ws.job.finished.wait(3)
    receipt = ws.job.receipt
    assert receipt["exported"] == 2 and receipt["excluded"] == 6
    published = dest / receipt["folder"]
    doc = json.loads((published / "manifest.json").read_text())
    assert {e["item_id"] for e in doc["items"]} == {ids["x/part"], ids["y/part"]}
    for e in doc["items"]:
        assert len(AcceptedStore(published / e["item_id"], read_only=True).load()) == 1
        for field in ("mask", "sidecar"):
            assert (
                hashlib.sha256((published / e[field]).read_bytes()).hexdigest()
                == e[field + "_sha256"]
            )
    assert hashes() == before
    app.jobs.shutdown()
