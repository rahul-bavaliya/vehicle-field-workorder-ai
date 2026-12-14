import json
from pathlib import Path


def _capture_payload(wo_id="wo-test-1"):
    return {
        "workorder": {"workorder_id": wo_id, "status": "draft", "title": ""},
        "asset": {"asset_id": None},
        "summary": {
            "primary_symptom": "Bobcat T770 serial number is ABCD12345678. Left track is worn and needs replace."
        },
        "context_memory": {
            "observations": [
                {"obs_id": "obs-001", "source_type": "audio", "observation": "track worn", "state": "unverified"},
                {"obs_id": "obs-002", "source_type": "video", "observation": "Video frame at 1s", "state": "unverified"},
            ],
            "missing_info": ["Confirm hour meter reading"],
        },
    }


def test_capture_creates_draft_workorder(client):
    res = client.post("/wms/workorders", json=_capture_payload())
    assert res.status_code == 200
    body = res.json()
    assert body["MAKE"] == "BOBCAT"
    assert body["SERIAL NUMBER"] == "ABCD12345678"
    assert body["WORKORDER ID"] == "wo-test-1"
    assert len(body["observations"]) == 2

    briefing = client.get("/memory/workorders/wo-test-1/briefing")
    assert briefing.status_code == 200
    assert briefing.json()["status"] == "draft"


def test_live_update_keeps_the_technician_note(client):
    client.post("/wms/workorders", json=_capture_payload())
    res = client.post(
        "/memory/workorders/wo-test-1/observations",
        json={"observation": "Found cracked sprocket on left side", "workorder_status": "in_progress"},
    )
    assert res.status_code == 200
    last = res.json()["workorder_memory"]["observations"][-1]
    assert last["observation"].startswith("NOTE: FOUND CRACKED SPROCKET ON LEFT SIDE")


def test_live_update_stays_on_the_same_asset(client):
    client.post("/wms/workorders", json=_capture_payload())
    client.post("/memory/workorders/wo-test-1/observations", json={"observation": "checked"})
    asset = client.get("/memory/assets/ABCD12345678").json()
    assert asset["workorder_ids"] == ["wo-test-1"]
    assert not Path("memory/assets/veh-unknown.json").exists()


def test_close_is_blocked_while_findings_are_open(client):
    client.post("/wms/workorders", json=_capture_payload())
    res = client.post(
        "/memory/workorders/wo-test-1/observations",
        json={"observation": "Replaced track", "state": "resolved", "workorder_status": "closed"},
    )
    assert res.status_code == 409
    assert client.get("/memory/workorders/wo-test-1/briefing").json()["status"] == "pending_review"


def test_close_succeeds_when_it_resolves_open_findings(client):
    client.post("/wms/workorders", json=_capture_payload())
    res = client.post(
        "/memory/workorders/wo-test-1/observations",
        json={
            "observation": "Replaced left track",
            "state": "resolved",
            "workorder_status": "closed",
            "resolves_obs_ids": ["obs-001", "obs-002"],
            "resolve_missing_info": ["Confirm hour meter reading"],
        },
    )
    assert res.status_code == 200, res.text
    wo = res.json()["workorder_memory"]
    assert wo["status"] == "closed"
    assert wo["missing_info"] == []
    assert wo["draft_memory"]["missing_info"] == []
    states = {o["obs_id"]: o["state"] for o in wo["observations"]}
    assert states["obs-001"] == "resolved"
    assert states["obs-002"] == "resolved"

    report = client.get("/memory/workorders/wo-test-1/closeout").json()
    assert report["ready_to_close"] is True


def test_supersede_marks_old_observation(client):
    client.post("/wms/workorders", json=_capture_payload())
    res = client.post(
        "/memory/workorders/wo-test-1/observations",
        json={"observation": "Actually the right track", "supersedes_obs_id": "obs-001"},
    )
    states = {o["obs_id"]: o["state"] for o in res.json()["workorder_memory"]["observations"]}
    assert states["obs-001"] == "superseded"


def test_workorder_id_cannot_escape_memory_folder(client, tmp_path):
    res = client.post("/wms/workorders", json=_capture_payload(wo_id="../../pwned"))
    assert res.status_code == 400
    assert not list(tmp_path.parent.glob("pwned*"))
    assert not list(tmp_path.glob("pwned*"))


def test_inline_photo_is_saved_inside_data_folder(client):
    payload = _capture_payload()
    payload["context_memory"]["observations"].append(
        {"obs_id": "../../evil", "source_type": "image", "observation": "photo", "photo_base64": "data:image/png;base64,iVBORw0KGgo="}
    )
    res = client.post("/wms/workorders", json=payload)
    assert res.status_code == 200
    saved = res.json()["saved_images"]
    assert len(saved) == 1
    assert Path(saved[0]).resolve().is_relative_to(Path("data").resolve())


def test_unknown_workorder_returns_404(client):
    assert client.get("/memory/workorders/nope/briefing").status_code == 404
    assert client.post("/memory/workorders/nope/observations", json={"observation": "x"}).status_code == 404


def test_empty_body_is_rejected(client):
    assert client.post("/wms/workorders", content=b"").status_code == 400
    assert client.post("/wms/workorders", content=json.dumps([1]).encode()).status_code == 400


def test_example_payload_keeps_asset_details_from_wms(client):
    payload = json.loads((Path(__file__).resolve().parent.parent / "examples" / "wms_workorder_payload.json").read_text())
    payload["asset"]["make"] = "Ford"
    res = client.post("/wms/workorders", json=payload)
    assert res.status_code == 200
    body = res.json()
    assert body["MAKE"] == "FORD"
    # VIN is used as the serial when nothing else is found.
    assert body["SERIAL NUMBER"] == "1FTFW1E84NFA12345"
    wo = client.get("/memory/workorders/wo-20261209-001/briefing").json()
    assert wo["WORKORDER ID"] == "wo-20261209-001"
    asset = client.get("/memory/assets/veh-unit-104").json()
    assert asset["workorder_ids"] == ["wo-20261209-001"]
    assert asset["make"] == "FORD"


def test_job_lines_flow_through_briefing_update_and_closeout(client):
    payload = _capture_payload()
    payload["summary"]["primary_symptom"] = "Wash the machine, it is full of mud. Then inspect the tracks. Also clean the cab mats."
    res = client.post("/wms/workorders", json=payload)
    assert [line["job_type"] for line in res.json()["JOB LINES"]] == ["machine_wash", "inspection", "cab_cleaning"]

    client.post("/memory/workorders/wo-test-1/observations", json={"observation": "washed"})
    briefing = client.get("/memory/workorders/wo-test-1/briefing").json()
    assert len(briefing["JOB LINES"]) == 3
    assert len(briefing["draft_memory"]["job_lines"]) == 3
    assert len(client.get("/memory/workorders/wo-test-1/closeout").json()["JOB LINES"]) == 3
