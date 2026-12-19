"""Use the actual desktop sidecar grant and workspace protocol for all operations."""

import json

from fastapi.testclient import TestClient
from PIL import Image

from segvision.adapters import AcceptedStore
from segvision.transport.desktop_api.app import create_app
from tests.e2e.helpers import make_session
from tests.integration.test_desktop_workflow_v11 import SECRET, _headers, _rid


def test_workspace_export_tickets_and_preflight_pages(tmp_path):
    src, dest, output = tmp_path / "src", tmp_path / "destination", tmp_path / "results"
    src.mkdir()
    dest.mkdir()
    session, _ = make_session(count=1)
    session.select(session.propose().candidates[0].candidate_id)
    image = Image.fromarray(session._image)
    names = ["e2e-image.png"] + [f"part-{i}.png" for i in range(65)]
    for name in names:
        image.save(src / name)
    (src / "manifest.json").write_text(json.dumps({"class_id": "part", "items": names}))
    AcceptedStore(output).save(session.accept())
    app = create_app(secret=SECRET, actor="scripted_test")
    client = TestClient(app)
    opened = client.post(
        "/v1/datasets/open",
        headers=_headers(**{"X-SegVision-Resolved-Path": str(src)}),
        json={"grant_id": "images", "base_revision": 0, "request_id": _rid()},
    )
    dataset_id = opened.json()["dataset_id"]

    def call(op, *, root=output, code=200, **payload):
        reply = client.post(
            f"/v1/datasets/{dataset_id}/workspace",
            headers=_headers(**{"X-SegVision-Output-Path": str(root)}),
            json={
                "op": op,
                "request_id": _rid(),
                "grant_id": "images",
                "output_grant_id": "saved",
                "base_revision": 0,
                **payload,
            },
        )
        assert reply.status_code == code, reply.text
        assert str(tmp_path) not in reply.text
        return reply.json()

    def ticket():
        return call("destination", root=dest, output_grant_id="new")["ticket"]

    query = call("query")
    assert query["total"] == 66
    assert (
        call("query", offset=64, query_id=query["query_id"])["items"][1]["display_name"]
        == "part-9.png"
    )
    params = {"operation": "export", "query_id": query["query_id"], "destination_grant_id": "new"}
    t = ticket()
    plan = call("plan", ticket=t, **params)
    assert plan["counts"]["pending"] == 1 and plan["counts"]["skipped"] == 65
    page = call("plan", plan_id=plan["plan_id"], offset=64)
    assert page["plan_id"] == plan["plan_id"] and len(page["items"]) == 2
    call("start", ticket=t, plan_id=plan["plan_id"], destination_grant_id="new", code=401)
    call("start", ticket=ticket(), plan_id=plan["plan_id"], destination_grant_id="wrong", code=401)
    assert not list(dest.iterdir())
    k = _rid()
    job = call(
        "start", request_id=k, ticket=ticket(), plan_id=plan["plan_id"], destination_grant_id="new"
    )
    assert app.state.application._batch_workspaces[dataset_id].job.finished.wait(4)
    assert (
        call(
            "start",
            request_id=k,
            ticket=ticket(),
            plan_id=plan["plan_id"],
            destination_grant_id="new",
        )
        == job
    )
    result = call("progress", job_id=job["job_id"])
    assert result["receipt"]["exported"] == 1 and result["receipt"]["excluded"] == 65
    assert len(list(dest.iterdir())) == 1
    call("close")
    app.state.application.jobs.shutdown()


def test_workspace_rejects_foreign_scope_and_stale_adoption(tmp_path):
    app = create_app(secret=SECRET, actor="scripted_test")
    client = TestClient(app)
    for name in ("a", "b"):
        Image.new("RGB", (50, 40)).save(tmp_path / f"{name}.png")
    root = client.post(
        "/v1/datasets/open",
        headers=_headers(**{"X-SegVision-Resolved-Path": str(tmp_path)}),
        json={"grant_id": "images", "base_revision": 0, "request_id": _rid()},
    )
    ds = root.json()["dataset_id"]

    def post(op, **body):
        return client.post(
            f"/v1/datasets/{ds}/workspace",
            headers=_headers(),
            json={"op": op, "grant_id": "images", "base_revision": 0, "request_id": _rid(), **body},
        )

    query = post("query").json()
    first, second = [i["item_id"] for i in query["items"]]
    assert post("thumbnail", item_id=first, grant_id="different").status_code == 401
    assert not post("query", path=str(tmp_path)).is_success
    plan = post(
        "plan",
        query_id=query["query_id"],
        operation="propose",
        roi=[1, 2, 23, 25],
        source_item_id=first,
    ).json()
    started = post("start", plan_id=plan["plan_id"]).json()
    assert app.state.application._batch_workspaces[ds].job.finished.wait(3)
    assert post("progress", job_id=started["job_id"]).json()["counts"]["succeeded"] == 2
    session = client.post(
        "/v1/sessions",
        headers=_headers(),
        json={"request_id": _rid(), "base_revision": 0, "dataset_id": ds, "item_id": first},
    ).json()
    option = post("suggestions", item_id=first).json()["results"][0]
    other = post("suggestions", item_id=second).json()["results"][0]
    sid = session["protocol_session_id"]
    assert not post("adopt", item_id=first, session_id=sid, result_id=other["result_id"]).is_success
    assert not post(
        "adopt", item_id=first, session_id=sid, result_id=option["result_id"], base_revision=2
    ).is_success
    assert not list(tmp_path.rglob("*.json"))
    request = {
        "item_id": first,
        "session_id": sid,
        "result_id": option["result_id"],
        "request_id": _rid(),
    }
    draft = post("adopt", **request)
    assert draft.json()["draft"]["state"] == "saved", draft.text
    assert draft.json() == post("adopt", **request).json()
    assert post("query").json()["counts"]["draft"] == 1
    assert post("close").is_success
    assert not client.get("/v1/assets/" + other["token"], headers=_headers()).is_success
    app.state.application.jobs.shutdown()
