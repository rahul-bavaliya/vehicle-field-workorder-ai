import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _capture_payload(wo_id="wo-test-1"):
    return {
        "schema_version": "2.0",
        "workorder": {"workorder_id": wo_id, "status": "draft", "title": ""},
        "asset": {"asset_id": None},
        "transcript": "Bobcat T770 serial number is ABCD12345678. Left track is worn and needs replace.",
        "observations": [
            {"obs_id": "obs-001", "source_type": "audio", "text": "track worn", "state": "unverified"},
            {"obs_id": "obs-002", "source_type": "video", "text": "Video frame at 1s", "state": "unverified"},
        ],
        "missing_info": ["Confirm hour meter reading"],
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
    assert last["text"] == "FOUND CRACKED SPROCKET ON LEFT SIDE"


def test_live_update_stays_on_the_same_asset(client):
    client.post("/wms/workorders", json=_capture_payload())
    client.post("/memory/workorders/wo-test-1/observations", json={"observation": "checked"})
    asset = client.get("/memory/assets/ABCD12345678").json()
    assert asset["workorder_ids"] == ["wo-test-1"]
    assert not Path("data/assets/veh-unknown.json").exists()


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
    payload["observations"].append(
        {"obs_id": "../../evil", "source_type": "image", "text": "photo", "photo_base64": "data:image/png;base64,iVBORw0KGgo="}
    )
    res = client.post("/wms/workorders", json=payload)
    assert res.status_code == 200
    saved = res.json()["saved_images"]
    assert len(saved) == 1
    assert saved[0].startswith("media/wo-test-1/")
    assert (Path("data") / saved[0]).resolve().is_relative_to(Path("data/media").resolve())


def test_unknown_workorder_returns_404(client):
    assert client.get("/memory/workorders/nope/briefing").status_code == 404
    assert client.post("/memory/workorders/nope/observations", json={"observation": "x"}).status_code == 404


def test_empty_body_is_rejected(client):
    assert client.post("/wms/workorders", content=b"").status_code == 400
    assert client.post("/wms/workorders", content=json.dumps([1]).encode()).status_code == 400


def test_example_payload_keeps_asset_details_from_wms(client):
    payload = json.loads((ROOT / "examples" / "wms_workorder_payload.json").read_text())
    res = client.post("/wms/workorders", json=payload)
    assert res.status_code == 200
    body = res.json()
    assert body["MAKE"] == "FORD"
    assert body["MODEL"] == "F-150"
    # VIN is used as the serial when nothing else is found.
    assert body["SERIAL NUMBER"] == "1FTFW1E84NFA12345"
    assert body["missing_info"] == payload["missing_info"]  # serial (VIN) and make/model known
    asset = client.get("/memory/assets/veh-unit-104").json()
    assert asset["workorder_ids"] == ["wo-20261209-001"]
    assert asset["make"] == "FORD"


def test_old_v1_payload_is_still_accepted(client):
    payload = json.loads((ROOT / "tests" / "fixtures" / "v1_payload.json").read_text())
    payload["asset"]["make"] = "Ford"
    res = client.post("/wms/workorders", json=payload)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["MAKE"] == "FORD"
    assert body["JOB LINES"]
    assert body["missing_info"][:2] == payload["context_memory"]["missing_info"]
    texts = [o["text"] for o in body["observations"]]
    assert texts[0] == "TECHNICIAN REPORTED RHYTHMIC TICKING NOISE AND SLIGHT FLUID SEEPAGE NEAR WATER PUMP"
    stored = json.loads(Path("data/workorders/wo-20261209-001.json").read_text())
    assert "summary" not in stored and "context_memory" not in stored
    assert stored["schema_version"] == "2.0"


def test_old_stored_workorder_file_is_upgraded_on_read(client):
    old = {
        "workorder_id": "wo-old",
        "asset_id": "veh-old",
        "status": "draft",
        "title": "EQUIPMENT CLEANING & WASH",
        "asset": {"make": "JOHN DEERE"},
        "summary": {"customer_complaint": "MUD AND DEBRIS BUILDUP", "cause": None, "correct": "WASH"},
        "observations": [{"obs_id": "obs-001", "observation": "CUSTOMER COMPLAINT: MUD", "state": "unverified"}],
        "missing_info": [],
    }
    Path("data/workorders").mkdir(parents=True, exist_ok=True)
    Path("data/workorders/wo-old.json").write_text(json.dumps(old))
    briefing = client.get("/memory/workorders/wo-old/briefing").json()
    assert briefing["CUSTOMER COMPLAINT"] == "MUD AND DEBRIS BUILDUP"
    assert briefing["JOB LINES"][0]["correct"] == "WASH"
    assert briefing["active_observations"][0]["text"] == "CUSTOMER COMPLAINT: MUD"

    res = client.post("/memory/workorders/wo-old/observations", json={"observation": "washed", "line_no": 1, "correct": "pressure wash"})
    assert res.status_code == 200, res.text
    assert res.json()["workorder_memory"]["job_lines"][0]["correct"] == "PRESSURE WASH"


def test_live_update_cause_goes_to_the_named_job_line(client):
    payload = _capture_payload()
    payload["transcript"] = "Wash the machine, it is full of mud. Then inspect the tracks."
    client.post("/wms/workorders", json=payload)
    res = client.post(
        "/memory/workorders/wo-test-1/observations",
        json={"text": "Left idler cracked", "line_no": 2, "cause": "cracked idler"},
    )
    lines = res.json()["workorder_memory"]["job_lines"]
    assert lines[1]["cause"] == "CRACKED IDLER"
    assert client.get("/memory/workorders/wo-test-1/briefing").json()["CAUSE"].endswith("CRACKED IDLER")
    bad = client.post("/memory/workorders/wo-test-1/observations", json={"text": "x", "line_no": 9, "cause": "y"})
    assert bad.status_code == 422


def test_job_lines_flow_through_briefing_update_and_closeout(client):
    payload = _capture_payload()
    payload["transcript"] = "Wash the machine, it is full of mud. Then inspect the tracks. Also clean the cab mats."
    res = client.post("/wms/workorders", json=payload)
    assert [line["job_type"] for line in res.json()["JOB LINES"]] == ["machine_wash", "inspection", "cab_cleaning"]

    client.post("/memory/workorders/wo-test-1/observations", json={"observation": "washed"})
    briefing = client.get("/memory/workorders/wo-test-1/briefing").json()
    assert len(briefing["JOB LINES"]) == 3
    assert briefing["CUSTOMER COMPLAINT"].count(";") == 2
    assert len(client.get("/memory/workorders/wo-test-1/closeout").json()["JOB LINES"]) == 3


RAHUL_TRANSCRIPT = (
    "Alright, looking at this John Deere 135P excavator right here\u2014heavy mud packed all through the "
    "tracks and undercarriage, and the cab could use a thorough cleaning too. I want to get the tracks "
    "cleaned out and the cab cleaned. Log that for me and get it ready for the draft workorder."
)


def _rahul_payload():
    return {
        "schema_version": "2.0",
        "workorder": {"workorder_id": "wo-rahul", "status": "draft", "title": ""},
        "asset": {"asset_id": None},
        "transcript": RAHUL_TRANSCRIPT,
        "observations": [
            {"obs_id": "obs-001", "source_type": "audio", "text": RAHUL_TRANSCRIPT, "state": "unverified"},
            {"obs_id": "obs-002", "source_type": "image", "text": "Photo provided for extraction",
             "photo_base64": "data:image/png;base64,iVBORw0KGgo=", "state": "unverified"},
        ],
        "missing_info": [],
    }


def test_rahul_transcript_gives_track_and_cab_lines_and_matching_title(client):
    body = client.post("/wms/workorders", json=_rahul_payload()).json()
    lines = body["JOB LINES"]
    assert [line["job_type"] for line in lines] == ["machine_wash", "cab_cleaning"]
    assert lines[0]["correct"] == "WASH MACHINE & CLEAN TRACKS AND UNDERCARRIAGE"
    assert lines[0]["cause"] == "HEAVY MUD PACKED ALL THROUGH THE TRACKS"
    assert body["WORKORDER TITLE"] == "EQUIPMENT CLEANING & WASH, CAB INTERIOR CLEANING"
    assert body["CUSTOMER COMPLAINT"] == "MUD AND DEBRIS BUILDUP; CAB INTERIOR DIRTY"


def test_missing_serial_is_flagged_and_cleared_by_a_live_update(client):
    from app.extraction import MISSING_SERIAL

    body = client.post("/wms/workorders", json=_rahul_payload()).json()
    assert body["SERIAL NUMBER"] is None
    assert MISSING_SERIAL in body["missing_info"]

    res = client.post(
        "/memory/workorders/wo-rahul/observations",
        json={"text": "Plate readable after wash", "serial_number": "1ff135paasf001983"},
    )
    wo = res.json()["workorder_memory"]
    assert wo["asset"]["serial_number"] == "1FF135PAASF001983"
    assert MISSING_SERIAL not in wo["missing_info"]
    # The work order moves from the "unknown" asset to the real machine.
    assert wo["asset_id"] == "1FF135PAASF001983"
    briefing = client.get("/memory/workorders/wo-rahul/briefing").json()
    assert briefing["SERIAL NUMBER"] == "1FF135PAASF001983"


def test_response_is_slim(client):
    body = client.post("/wms/workorders", json=_rahul_payload()).json()
    for key in ("draft_memory", "original_source_data", "workorder", "saved_to"):
        assert key not in body
    assert len(body["observations"]) == 2
    assert "photo_base64" not in json.dumps(body)
    stored = json.loads(Path("data/workorders/wo-rahul.json").read_text())
    assert "draft_memory" not in stored
    briefing = client.get("/memory/workorders/wo-rahul/briefing").json()
    assert "draft_memory" not in briefing and "original_source_data" not in briefing


def test_without_ai_the_response_warns_that_the_photo_was_not_analysed(client, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    extraction = client.post("/wms/workorders", json=_rahul_payload()).json()["extraction"]
    assert extraction["source"] == "rules"
    assert extraction["fallback_reason"] == "no GEMINI_API_KEY set"
    assert extraction["media_analyzed"] is False
    assert any("NOT ANALYSED" in w for w in extraction["warnings"])


def test_root_reports_ai_status(client, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert client.get("/").json()["ai_extraction"]["enabled"] is False
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    status = client.get("/").json()["ai_extraction"]
    assert status["enabled"] is True and status["reason"] is None


def test_load_dotenv_does_not_override_real_env(tmp_path, monkeypatch):
    from app.config import load_dotenv

    env_file = tmp_path / "test.env"
    env_file.write_text("# comment\nexport VFW_TEST_A='from-file'\nVFW_TEST_B=from-file\n")
    monkeypatch.delenv("VFW_TEST_A", raising=False)
    monkeypatch.setenv("VFW_TEST_B", "from-env")
    load_dotenv(env_file)
    import os

    assert os.environ["VFW_TEST_A"] == "from-file"
    assert os.environ["VFW_TEST_B"] == "from-env"
    monkeypatch.delenv("VFW_TEST_A", raising=False)


def test_data_dir_comes_from_env_and_seed_copies_demo_data(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.seed import seed

    monkeypatch.setenv("VFW_DATA_DIR", str(tmp_path / "somewhere"))
    monkeypatch.chdir(tmp_path)
    settings = get_settings()
    assert settings.data_dir == tmp_path / "somewhere"
    assert seed(settings.data_dir) == 12
    assert seed(settings.data_dir) == 0  # existing files are kept
    assert (settings.workorders_dir / "wo-1796853269762.json").exists()


def test_seeded_demo_workorders_load(tmp_path, client):
    from app.seed import seed

    seed(Path("data"))
    for path in sorted(Path("data/workorders").glob("*.json")):
        wo_id = path.stem
        assert client.get(f"/memory/workorders/{wo_id}/briefing").status_code == 200
        assert client.get(f"/memory/workorders/{wo_id}/closeout").status_code == 200


def test_runtime_data_is_git_ignored_and_demo_data_lives_in_seed():
    ignored = (ROOT / ".gitignore").read_text().splitlines()
    assert "data/" in ignored
    assert list((ROOT / "seed" / "demo" / "workorders").glob("*.json"))


def test_legacy_memory_folder_can_be_imported(tmp_path):
    from app.seed import seed

    legacy = tmp_path / "memory" / "workorders"
    legacy.mkdir(parents=True)
    (legacy / "wo-mine.json").write_text('{"workorder_id": "wo-mine"}')
    assert seed(tmp_path / "data", source=tmp_path / "memory") == 1
    assert (tmp_path / "data" / "workorders" / "wo-mine.json").exists()


def test_old_run_command_still_works():
    import wms_mock_server

    assert wms_mock_server.app.title == "Vehicle Field Work Order AI"


def test_cors_origins_can_be_restricted(monkeypatch):
    from app.main import cors_origins

    monkeypatch.delenv("VFW_CORS_ORIGINS", raising=False)
    assert cors_origins() == ["*"]
    monkeypatch.setenv("VFW_CORS_ORIGINS", "https://a.example, https://b.example")
    assert cors_origins() == ["https://a.example", "https://b.example"]
