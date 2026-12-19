import json
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image

from segvision.adapters.png_sidecar import AcceptedStore
from segvision.application.batch import dispatch
from segvision.application.errors import ProtocolError
from segvision.application.service import DesktopApplication
from tests.e2e.helpers import make_session


def workspace(root: Path, output=None):
    root.mkdir()
    for i in range(3):
        Image.new("RGB", (50, 40) if i < 2 else (30, 35), i).save(root / f"{i}.png")
    app = DesktopApplication(actor="scripted_test")
    ds = app.open_dataset(grant_id="gr", resolved_path=str(root))["dataset_id"]

    def send(op, **kwargs):
        destination = kwargs.pop("destination", None)
        return dispatch(
            app,
            ds,
            dict(
                op=op,
                grant_id="gr",
                base_revision=0,
                request_id=kwargs.pop("request_id", uuid4().hex),
                **kwargs,
            ),
            output_root=str(output) if output else None,
            destination_root=str(destination) if destination else None,
        )

    return app, ds, send


def test_propose_no_write_manual_adopt_recheck_and_scan(tmp_path):
    app, ds, send = workspace(tmp_path / "data")
    query = send("query")
    first, second, _ = [row["item_id"] for row in query["items"]]
    plan = send(
        "plan",
        operation="propose",
        query_id=query["query_id"],
        roi=[10, 8, 38, 36],
        source_item_id=first,
    )
    assert plan["counts"]["skipped"] == 1 and not app.backend.ledger
    before = sorted((tmp_path / "data").rglob("*"))
    started = send("start", plan_id=plan["plan_id"], request_id="repeat")
    assert send("start", plan_id=plan["plan_id"], request_id="repeat") == started
    ws = app._batch_workspaces[ds]
    assert ws.job.finished.wait(5)
    progress = send("progress", job_id=started["job_id"])
    assert progress["counts"]["succeeded"] == 2, progress
    assert sorted((tmp_path / "data").rglob("*")) == before and not app._sessions
    assert len([x for x in app.backend.ledger if x["op"] == "encode"]) == 2
    result = send("suggestions", item_id=first)["results"][0]
    saved = app.create_session(dataset_id=ds, item_id=first, request_id="image")
    snap = send(
        "adopt",
        item_id=first,
        result_id=result["result_id"],
        session_id=saved["protocol_session_id"],
    )
    assert snap["draft"]["state"] == "saved" and snap["workflow_state"] == "LOCAL_EDITING"
    assert not snap["controls"]["refine"]
    assert send("query")["counts"]["accepted"] == 0
    query = send("query", source="draft")
    before = app.backend.ledger.copy()
    plan = send("plan", query_id=query["query_id"], operation="scan")
    send("start", plan_id=plan["plan_id"])
    assert ws.job.finished.wait(5)
    rows = send("query", source="draft")["items"]
    assert rows[0]["area"] > 0 and "missing" in rows[1]["problems"]
    assert before == app.backend.ledger
    Image.new("RGB", (50, 40), "red").save(tmp_path / "data/1.png")
    with pytest.raises(ProtocolError):
        send("suggestions", item_id=second)
    app._dataset_grants[ds] = "new"
    with pytest.raises(ProtocolError):
        send("query")
    app.jobs.shutdown()


def test_late_draft_and_wrong_recipe(tmp_path):
    app, ds, send = workspace(tmp_path / "data")
    row = send("query")
    item = row["items"][0]["item_id"]
    params = {
        "query_id": row["query_id"],
        "operation": "propose",
        "roi": [2, 2, 26, 26],
        "source_item_id": item,
        "item_ids": [item],
    }
    with pytest.raises(ProtocolError):
        send("plan", **params, recipe={"class_id": "x"})
    plan = send("plan", **params)
    existing = app.create_session(dataset_id=ds, item_id=item, request_id="image")
    app.lock_roi(
        existing["protocol_session_id"],
        request_id="roi",
        base_revision=0,
        class_id=row["items"][0]["class_id"],
        roi=[1, 1, 28, 29],
        recipe_id=None,
        output_root=None,
    )
    send("start", plan_id=plan["plan_id"])
    job = app._batch_workspaces[ds].job
    assert job.finished.wait(3)
    assert job.view()["counts"]["conflict"] == 1
    assert not app._batch_workspaces[ds].proposals
    app.jobs.shutdown()


def test_granted_export_and_scan(tmp_path):
    output = tmp_path / "out"
    dest = tmp_path / "dest"
    dest.mkdir()
    app, ds, send = workspace(tmp_path / "images", output)
    core, _ = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    entry = core.accept()
    Image.fromarray(core._image).save(tmp_path / "images/e2e-image.png")
    (tmp_path / "images/manifest.json").write_text(
        json.dumps({"class_id": "part", "items": ["e2e-image.png", "0.png"]})
    )
    app.open_dataset(grant_id="gr", resolved_path=str(tmp_path / "images"))
    AcceptedStore(output).save(entry)
    query = send("query")
    for op in ["scan", "export"]:
        extra = {"destination": dest, "destination_grant_id": "exp"} if op == "export" else {}
        plan = send("plan", operation=op, query_id=query["query_id"], **extra)
        job = send("start", plan_id=plan["plan_id"], **extra)
        assert app._batch_workspaces[ds].job.finished.wait(4)
        progress = send("progress", job_id=job["job_id"])
        assert progress["counts"]["failed"] == 0, progress
    assert send("query")["items"][1]["area"] > 0
    assert progress["receipt"]["exported"] == 1 and progress["receipt"]["excluded"] == 1
    assert not app.backend.ledger
    app.jobs.shutdown()


def test_release_capacity_resume_and_no_leak_across_grant(tmp_path):
    app, ds, send = workspace(tmp_path / "data")
    q = send("query")
    first, second = [r["item_id"] for r in q["items"][:2]]
    ws = app._batch_workspaces[ds]

    def propose(item_id):
        plan = send(
            "plan",
            operation="propose",
            query_id=q["query_id"],
            item_ids=[item_id],
            roi=[5, 5, 34, 30],
            source_item_id=first,
        )
        send("start", plan_id=plan["plan_id"])
        return ws.job

    assert propose(first).finished.wait(4)
    ws.max_bytes = ws.proposals[first].size
    next_job = propose(second)
    with next_job.condition:
        assert next_job.condition.wait_for(lambda: next_job.state == "paused", timeout=4)
    assert next_job.view()["counts"]["pending"] == 1
    send("discard", item_id=first)
    send("resume", job_id=next_job.id)
    assert next_job.finished.wait(4) and next_job.view()["counts"]["succeeded"] == 1
    token = send("suggestions", item_id=second)["results"][0]["token"]
    thumb = send("thumbnail", item_id=first)["token"]
    app._dataset_grants[ds] = "revoked"
    for k in [thumb, token]:
        with pytest.raises(ProtocolError):
            app.assets.get(k)
    app.jobs.shutdown()


def test_batch_cv_direct_no_encode_and_fallback(tmp_path):
    from segvision.core.recipe import CVRecipe

    app, ds, send = workspace(tmp_path / "data")
    core, _ = make_session()
    Image.fromarray(core._image).save(tmp_path / "data/0.png")
    q = send("query")
    item = q["items"][0]["item_id"]
    class_id = q["items"][0]["class_id"]
    for i, bounds in enumerate([(90, 101), (43, 44)]):
        recipe = CVRecipe("bright", class_id, enabled=True, lab_l=bounds).to_dict()
        plan = send(
            "plan",
            operation="propose",
            query_id=q["query_id"],
            item_ids=[item],
            roi=[10, 8, 38, 36],
            source_item_id=item,
            recipe=recipe,
        )
        assert plan["recipe_hash"]
        send("start", plan_id=plan["plan_id"])
        job = app._batch_workspaces[ds].job
        assert job.finished.wait(5) and job.view()["counts"]["succeeded"] == 1, job.view()
        assert len([x for x in app.backend.ledger if x["op"] == "encode"]) == i
        send("discard", item_id=item)
    app.setup["approved"] = False
    plan = send(
        "plan",
        operation="propose",
        query_id=q["query_id"],
        item_ids=[item],
        roi=[10, 8, 38, 36],
        source_item_id=item,
    )
    send("start", plan_id=plan["plan_id"])
    job = app._batch_workspaces[ds].job
    assert job.finished.wait(5) and job.view()["counts"]["failed"] == 1
    app.jobs.shutdown()


def test_bad_image_initial_page_does_not_block_scan_or_create_draft_dirs(tmp_path):
    root = tmp_path / "data"
    app, ds, send = workspace(root)
    (root / "0.png").write_bytes(b"unreadable")
    page = app.list_items(ds)
    assert page["items"][0]["thumbnail_token"] is None
    good = page["items"][1]
    send("close")
    with pytest.raises(ProtocolError):
        app.assets.get(good["thumbnail_token"])
    good = app.list_items(ds)["items"][1]
    query = send("query")
    assert send("thumbnail", item_id=good["item_id"])["token"] == good["thumbnail_token"]
    plan = send("plan", operation="scan", query_id=query["query_id"])
    send("start", plan_id=plan["plan_id"])
    job = app._batch_workspaces[ds].job
    assert job.finished.wait(3)
    assert job.view()["counts"]["failed"] == 1 and job.view()["counts"]["succeeded"] == 2
    assert send("query", problems=["error"])["items"][0]["display_name"] == "0.png"
    assert not (root / "drafts").exists()
    app.open_dataset(grant_id="new", resolved_path=str(root))
    with pytest.raises(ProtocolError):
        app.assets.get(good["thumbnail_token"])
    app.jobs.shutdown()


@pytest.mark.parametrize("reference", [True, False])
def test_scan_comparison_optional_reference_and_bad_pair(tmp_path, reference):
    from tests.unit.test_mask_pairing import make_pair

    make_pair(tmp_path, reference=reference)
    (tmp_path / "manifest.json").write_text(json.dumps({"class_id": "Defect", "items": ["a.png"]}))
    app = DesktopApplication(actor="scripted_test")
    ds = app.open_dataset(grant_id="g", resolved_path=str(tmp_path))["dataset_id"]

    def send(op, **kwargs):
        return dispatch(app, ds, dict(op=op, grant_id="g", request_id=uuid4().hex, **kwargs))

    def scan():
        query = send("query")
        plan = send("plan", operation="scan", query_id=query["query_id"])
        send("start", plan_id=plan["plan_id"])
        assert app._batch_workspaces[ds].job.finished.wait(3)
        return send("query")["items"][0]

    row = scan()
    assert row["iou"] == (0.5 if reference else None) and row["area"] is None
    assert "missing" in row["problems"]
    (tmp_path / "prediction.png").write_bytes(b"changed")
    assert not send("query")["items"][0]["scanned"]
    bad = scan()
    assert bad["comparison_error"] and bad["iou"] is None and "error" in bad["problems"]
    assert not app.backend.ledger
    app.jobs.shutdown()


def test_zero_valid_export_has_no_receipt_or_directory(tmp_path):
    dest = tmp_path / "out"
    dest.mkdir()
    app, ds, send = workspace(tmp_path / "data")
    query = send("query")
    args = {"destination": dest, "destination_grant_id": "exp"}
    plan = send("plan", operation="export", query_id=query["query_id"], **args)
    assert plan["counts"]["skipped"] == 3
    send("start", plan_id=plan["plan_id"], **args)
    job = app._batch_workspaces[ds].job
    assert job.finished.wait(3)
    assert not job.receipt and not list(dest.iterdir())
    app.jobs.shutdown()


def test_review_scan_reconstructs_mask_without_reading_other_sources(tmp_path):
    from segvision.adapters.png_sidecar import ReviewStore
    from segvision.core.geometry import reconstruct_full_mask

    output = tmp_path / "output"
    root = tmp_path / "data"
    app, ds, send = workspace(root, output)
    core, _ = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    Image.fromarray(core._image).save(root / "e2e-image.png")
    (root / "manifest.json").write_text(
        json.dumps({"class_id": "part", "items": ["e2e-image.png"]})
    )
    app.open_dataset(grant_id="gr", resolved_path=str(root))
    record = core.needs_review("review", include_draft=True)
    ReviewStore(output).save_review(record)
    expected = reconstruct_full_mask(record.draft_mask, core.context)
    for source in ("accepted", "review"):
        q = send("query", source=source)
        assert q["counts"]["needs-review"] == 1 and not q["training_eligible"]
        plan = send("plan", operation="scan", query_id=q["query_id"])
        send("start", plan_id=plan["plan_id"])
        job = app._batch_workspaces[ds].job
        assert job.finished.wait(3)
        assert job.view()["counts"]["succeeded"] == 1, job.view()
        row = send("query", source=source)["items"][0]
        assert row["area"] == (expected.mean() if source == "review" else None)
    app.jobs.shutdown()


def test_excluded_reference_image_changed_before_start_blocks_inference(tmp_path):
    root = tmp_path / "data"
    app, ds, send = workspace(root)
    q = send("query")
    a, b = [i["item_id"] for i in q["items"][:2]]
    plan = send(
        "plan",
        operation="propose",
        query_id=q["query_id"],
        item_ids=[b],
        source_item_id=a,
        roi=[10, 8, 38, 36],
    )
    Image.new("RGB", (50, 40), "red").save(root / "0.png")
    send("start", plan_id=plan["plan_id"])
    job = app._batch_workspaces[ds].job
    assert job.finished.wait(3)
    assert job.view()["counts"]["conflict"] == 1 and not app.backend.ledger
    app.jobs.shutdown()
