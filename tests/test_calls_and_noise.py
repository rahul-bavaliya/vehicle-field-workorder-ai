"""Phone call recordings -> work order, and shop-noise handling."""
import base64
import io
import json
import wave

import pytest

from app.extraction import gemini


def wav_bytes(seconds=0.5, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * int(seconds * rate))
    return buf.getvalue()


@pytest.fixture()
def fake_gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    sent = {"bodies": []}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def install(answer):
        def fake_urlopen(req, timeout=0):
            sent["bodies"].append(json.loads(req.data.decode()))
            return Resp(json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]}).encode())

        monkeypatch.setattr(gemini.urllib.request, "urlopen", fake_urlopen)
        return sent

    return install


CALL_ANSWER = {
    "make": "Bobcat", "model": "E35", "serial_number": None,
    "job_lines": [{"job_type": "repair", "title": "Hydraulic leak", "customer_complaint": "Oil dripping from boom",
                   "cause": None, "correct": "Diagnose hydraulic leak"}],
    "missing_info": ["Serial number unclear in audio"],
    "audio_quality": "good",
    "call": {"summary": "Customer reports oil leak on excavator at the Main St site, machine down.",
             "location": "Main St site", "urgency": "down", "requested_date": "tomorrow", "unit_number": "U-17"},
}


def test_call_recording_becomes_a_work_order(client, fake_gemini):
    sent = fake_gemini(CALL_ANSWER)
    audio = wav_bytes()
    res = client.post("/calls?filename=call.wav&wait=true", content=audio, headers={"Content-Type": "audio/wav"})
    assert res.status_code == 200, res.text
    call = res.json()
    assert call["status"] == "finished"
    wo = call["workorder"]

    prompt = sent["bodies"][0]["contents"][0]["parts"][0]["text"]
    assert "RECORDED PHONE CALL" in prompt and "repair shop" in prompt
    inline = [p["inline_data"] for p in sent["bodies"][0]["contents"][0]["parts"] if "inline_data" in p]
    assert [i["mime_type"] for i in inline] == ["audio/wav"]
    assert base64.b64decode(inline[0]["data"]) == audio

    assert wo["MAKE"] == "BOBCAT" and wo["JOB LINES"][0]["correct"] == "DIAGNOSE HYDRAULIC LEAK"
    assert wo["JOB LINES"][0]["cause"] is None
    assert wo["CALL"]["urgency"] == "DOWN" and wo["CALL"]["location"] == "MAIN ST SITE"
    assert wo["extraction"]["capture_type"] == "phone_call"
    rec = wo["RECORDINGS"][0]
    assert rec["kind"] == "call" and rec["url"] == f"/calls/{call['call_id']}/recording"
    played = client.get(rec["url"])
    assert played.status_code == 200 and played.content == audio and played.headers["content-type"] == "audio/wav"

    row = client.get("/memory/workorders").json()["workorders"][0]
    assert row["priority"] == "high" and row["capture_type"] == "phone_call"
    briefing = client.get(f"/memory/workorders/{wo['WORKORDER ID']}/briefing").json()
    assert briefing["CALL"]["unit_number"] == "U-17"


def test_call_upload_runs_in_background(client):
    import time

    res = client.post("/calls?filename=c.mp3&notes=customer+says+wash+the+machine", content=b"ID3fake-mp3",
                      headers={"Content-Type": "audio/mpeg"})
    call_id = res.json()["call_id"]
    for _ in range(50):
        info = client.get(f"/calls/{call_id}").json()
        if info["status"] != "processing":
            break
        time.sleep(0.05)
    assert info["status"] == "finished"
    assert info["workorder"]["JOB LINES"][0]["job_type"] == "machine_wash"  # rules on the notes (no AI key)
    assert any("NOT ANALYSED" in w for w in info["workorder"]["extraction"]["warnings"])


@pytest.mark.parametrize("ctype, name, status", [
    ("audio/amr", "call.amr", 415),
    ("application/octet-stream", "call.3gp", 415),
    ("audio/mpeg", "empty.mp3", 422),
])
def test_bad_call_uploads(client, ctype, name, status):
    body = b"" if "empty" in name else b"data"
    assert client.post(f"/calls?filename={name}", content=body, headers={"Content-Type": ctype}).status_code == status


def test_extension_is_used_when_the_phone_sends_a_generic_type(client):
    res = client.post("/calls?filename=Call%20with%20Joe.m4a&wait=true", content=b"\x00\x00\x00\x20ftypM4A ",
                      headers={"Content-Type": "application/octet-stream"})
    assert res.status_code == 200 and res.json()["file"] == "recording.m4a"


def test_long_call_goes_through_files_api(client, fake_gemini, monkeypatch):
    from app.services import calls

    sent = fake_gemini(CALL_ANSWER)
    monkeypatch.setattr(calls, "MAX_INLINE_CALL_BYTES", 10)
    uploads = []
    monkeypatch.setattr(calls.gemini, "upload_file",
                        lambda path, mime, key, name="x", **k: uploads.append(mime) or "https://g/files/call")
    res = client.post("/calls?filename=long.mp3&wait=true", content=b"ID3" + b"x" * 100,
                      headers={"Content-Type": "audio/mpeg"}).json()
    assert uploads == ["audio/mp3"]
    parts = sent["bodies"][0]["contents"][0]["parts"]
    assert {"file_data": {"mime_type": "audio/mp3", "file_uri": "https://g/files/call"}} in parts
    assert res["ai_input"] == "Call sent to the AI (Files API)."


def test_failed_call_can_be_retried(client, monkeypatch):
    from app.services import calls

    real = calls.CallService._build_workorder
    state = {"n": 0}

    def flaky(self, call_id):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("boom")
        return real(self, call_id)

    monkeypatch.setattr(calls.CallService, "_build_workorder", flaky)
    call = client.post("/calls?filename=c.wav&wait=true&notes=inspect+it", content=wav_bytes(),
                       headers={"Content-Type": "audio/wav"}).json()
    assert call["status"] == "failed" and "boom" in call["error"]
    assert client.post(f"/calls/{call['call_id']}/retry?wait=true").json()["status"] == "finished"
    assert client.post(f"/calls/{call['call_id']}/retry").status_code == 409
    assert client.get("/calls/call-404").status_code == 404


# ---- noise -------------------------------------------------------------------------------

def _live_with_levels(client, levels):
    sid = client.post("/live/sessions", json={}).json()["session_id"]
    for i, level in enumerate(levels, start=1):
        res = client.post(f"/live/sessions/{sid}/chunks", json={
            "seq": i, "speech_text": "inspect the machine" if i == 1 else "ok",
            "audio_level": {"noise_db": -25 if level != "ok" else -55, "speech_db": -18, "level": level}})
        assert res.status_code == 200, res.text
    return client.post(f"/live/sessions/{sid}/finish?wait=true").json()


def test_noisy_shop_is_told_to_the_ai_and_the_technician(client, fake_gemini):
    sent = fake_gemini({"job_lines": [{"job_type": "inspection", "title": "Inspect"}], "audio_quality": "noisy"})
    info = _live_with_levels(client, ["too_noisy", "too_noisy", "noisy", "ok"])
    prompt = sent["bodies"][0]["contents"][0]["parts"][0]["text"]
    assert "Capture notes: The shop was noisy for 75% of the recording" in prompt
    warnings = info["workorder"]["extraction"]["warnings"]
    assert "THE SHOP WAS TOO NOISY FOR 50% OF THE RECORDING: CHECK EVERY JOB LINE AND NUMBER." in warnings
    assert "THE AUDIO WAS NOISY: CHECK EVERY JOB LINE AND NUMBER BEFORE CONFIRMING." in warnings
    assert info["workorder"]["extraction"]["audio_quality"] == "noisy"
    assert info["noise"] == {"chunks_measured": 4, "noisy_pct": 75, "too_noisy_pct": 50, "median_noise_db": -25}


def test_quiet_recording_adds_no_noise_notes(client, fake_gemini):
    sent = fake_gemini({"job_lines": [{"job_type": "inspection", "title": "Inspect"}], "audio_quality": "good"})
    info = _live_with_levels(client, ["ok", "ok", "ok"])
    assert "Capture notes" not in sent["bodies"][0]["contents"][0]["parts"][0]["text"]
    assert info["workorder"]["extraction"]["warnings"] == []


def test_bad_audio_level_is_rejected(client):
    sid = client.post("/live/sessions", json={}).json()["session_id"]
    res = client.post(f"/live/sessions/{sid}/chunks", json={
        "seq": 1, "speech_text": "x", "audio_level": {"noise_db": -20, "speech_db": -10, "level": "loud"}})
    assert res.status_code == 422
