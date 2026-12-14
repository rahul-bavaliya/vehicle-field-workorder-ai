"""Technician review: corrections from the phone replace the AI draft and are measured against it."""


def _draft(client):
    sid = client.post("/live/sessions", json={"source": "camera"}).json()["session_id"]
    client.post(f"/live/sessions/{sid}/chunks",
                json={"seq": 1, "speech_text": "Wash the excavator, tracks full of mud, and clean the cab"})
    return client.post(f"/live/sessions/{sid}/finish?wait=true").json()["workorder"]


def test_review_corrects_asset_and_job_lines(client):
    wo = _draft(client)
    wo_id = wo["WORKORDER ID"]
    assert [line["job_type"] for line in wo["JOB LINES"]] == ["machine_wash", "cab_cleaning"]
    wash = wo["JOB LINES"][0]

    res = client.put(f"/memory/workorders/{wo_id}/review", json={
        "make": "John Deere", "model": "135P", "serial_number": "1ff135paasf001983",
        "job_lines": [
            {**{k: wash[k] for k in ("job_type", "title", "customer_complaint", "cause")},
             "correct": "pressure wash tracks and undercarriage"},
            {"job_type": "repair", "title": "Replace leaking boom hose", "cause": "Hose seeping at fitting"},
        ],
        "notes": "cab was already clean",
        "reviewer": "Sam",
    })
    assert res.status_code == 200, res.text
    out = res.json()
    assert (out["MAKE"], out["MODEL"], out["SERIAL NUMBER"]) == ("JOHN DEERE", "135P", "1FF135PAASF001983")
    assert [(line["line_no"], line["title"]) for line in out["JOB LINES"]] == [
        (1, wash["title"]), (2, "REPLACE LEAKING BOOM HOSE")]
    assert out["JOB LINES"][0]["correct"] == "PRESSURE WASH TRACKS AND UNDERCARRIAGE"
    assert out["JOB LINES"][1]["customer_complaint"] == "REPLACE LEAKING BOOM HOSE"
    assert out["WORKORDER TITLE"] == f"{wash['title']}, REPLACE LEAKING BOOM HOSE"
    assert out["status"] == "pending_review"
    assert out["missing_info"] == []
    assert out["review"] == {
        "reviewed_at": out["review"]["reviewed_at"], "reviewer": "Sam",
        "asset_fields_changed": ["make", "model", "serial_number"],
        "job_lines_kept": 1, "job_lines_added": 1, "job_lines_removed": 1, "job_lines_edited": 1,
    }

    # The live-session finding is resolved by the review, so the work order can be closed.
    closeout = client.get(f"/memory/workorders/{wo_id}/closeout").json()
    assert closeout["ready_to_close"] is True

    # A second review keeps the AI's original draft as the baseline.
    client.put(f"/memory/workorders/{wo_id}/review", json={"job_lines": [{"title": "Wash machine"}]})
    from app.storage.json_store import JsonWorkorderStore
    stored = JsonWorkorderStore(client.app.state.settings.data_dir).get_workorder_memory(wo_id)
    assert [line["job_type"] for line in stored["ai_draft"]["job_lines"]] == ["machine_wash", "cab_cleaning"]
    assert stored["ai_draft"]["asset"]["make"] is None


def test_review_validation(client):
    wo_id = _draft(client)["WORKORDER ID"]
    assert client.put(f"/memory/workorders/{wo_id}/review", json={"job_lines": []}).status_code == 422
    assert client.put(f"/memory/workorders/{wo_id}/review", json={"job_lines": [{"title": "   "}]}).status_code == 422
    assert client.put("/memory/workorders/wo-missing/review", json={"job_lines": [{"title": "x"}]}).status_code == 404
    bad_status = {"job_lines": [{"title": "x"}], "status": "closed"}
    assert client.put(f"/memory/workorders/{wo_id}/review", json=bad_status).status_code == 422
