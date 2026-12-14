"""Live capture sessions: start, stream chunks, finish into a draft work order."""
import base64
import io
import json
import wave
from pathlib import Path

import pytest

from app.extraction import gemini

JPEG = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0fake-jpeg").decode()


def wav_data_url(seconds: float = 1.0, rate: int = 16000) -> str:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x01\x00" * int(seconds * rate))
    return "data:audio/wav;base64," + base64.b64encode(buf.getvalue()).decode()


def start(client, **body):
    res = client.post("/live/sessions", json=body or {"source": "camera"})
    assert res.status_code == 200, res.text
    return res.json()


def send(client, sid, seq, **chunk):
    return client.post(f"/live/sessions/{sid}/chunks", json={"seq": seq, **chunk})


def test_live_session_becomes_a_work_order_from_captions(client, tmp_path):
    s = start(client)
    sid, wo_id = s["session_id"], s["workorder_id"]
    assert s["status"] == "live"

    assert send(client, sid, 1, t_sec=5, frame=JPEG, audio=wav_data_url(),
                speech_text="Wash the excavator, the tracks are packed with mud").status_code == 200
    r = send(client, sid, 2, t_sec=10, frame=JPEG, audio=wav_data_url(), speech_text="and clean the cab")
    assert r.json()["chunks"] == 2 and r.json()["frames"] == 2 and r.json()["audio_seconds"] == 2.0
    # A chunk resent after a timeout is not stored twice.
    assert send(client, sid, 2, frame=JPEG).json()["chunks"] == 2

    res = client.post(f"/live/sessions/{sid}/finish", json={"notes": "Customer wants it by Friday"})
    assert res.status_code == 200, res.text
    wo = res.json()["workorder"]
    assert wo["WORKORDER ID"] == wo_id
    assert [line["job_type"] for line in wo["JOB LINES"]] == ["machine_wash", "cab_cleaning"]
    assert wo["extraction"]["source"] == "rules"
    assert any("NOT ANALYSED" in w for w in wo["extraction"]["warnings"])
    assert wo["observations"][0]["media_uri"] == f"live/{sid}"

    # Session files stay in the data dir; the big media is not copied onto the work order.
    session_dir = tmp_path / "data" / "live" / sid
    assert sorted(p.name for p in (session_dir / "frames").iterdir()) == ["000001.jpg", "000002.jpg"]
    stored = (tmp_path / "data" / "workorders" / f"{wo_id}.json").read_text()
    assert "base64" not in stored and "live_media" not in stored
    payload_copy = next((tmp_path / "data" / "payloads").glob(f"{wo_id}_*.json")).read_text()
    assert "live_media" not in payload_copy

    info = client.get(f"/live/sessions/{sid}").json()
    assert info["status"] == "finished" and info["result"]["workorder_id"] == wo_id
    assert "Wash the excavator" in info["transcript"]


def test_finished_session_rejects_more_chunks_and_second_finish(client):
    sid = start(client)["session_id"]
    send(client, sid, 1, speech_text="inspect the machine")
    assert client.post(f"/live/sessions/{sid}/finish").status_code == 200
    assert send(client, sid, 2, speech_text="more").status_code == 409
    assert client.post(f"/live/sessions/{sid}/finish").status_code == 409


@pytest.mark.parametrize("chunk, message", [
    ({}, "no frame, audio or speech_text"),
    ({"frame": "data:text/html;base64,PGh0bWw+"}, "frame must be image/"),
    ({"frame": "data:image/jpeg;base64,@@@"}, "not valid base64"),
    ({"audio": "data:audio/wav;base64," + base64.b64encode(b"not a wav").decode()}, "WAV"),
    # No data: prefix: the bytes themselves must still be an image / a usable WAV.
    ({"frame": base64.b64encode(b"MZ\x90\x00 not an image").decode()}, "JPEG, PNG or WebP"),
    ({"audio": wav_data_url(0.1, rate=4000)}, "unsupported WAV format"),
])
def test_bad_chunks_are_rejected(client, chunk, message):
    sid = start(client)["session_id"]
    res = send(client, sid, 1, **chunk)
    assert res.status_code == 422 and message in res.text


def test_unknown_or_unsafe_session_is_404(client):
    assert client.get("/live/sessions/live-404").status_code == 404
    assert send(client, "..%2F..%2Fetc", 1, speech_text="x").status_code == 404
    assert client.post("/live/sessions/live-404/finish").status_code == 404


def test_empty_session_cannot_finish(client):
    sid = start(client)["session_id"]
    assert client.post(f"/live/sessions/{sid}/finish").status_code == 422


def test_ai_gets_one_merged_audio_and_spread_key_frames(client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    sent = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=0):
        sent["body"] = json.loads(req.data.decode())
        answer = {"make": "Bobcat", "model": "E35", "job_lines": [
            {"job_type": "inspection", "title": "Visual inspection", "customer_complaint": "Inspect machine"}]}
        return Resp(json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]}).encode())

    monkeypatch.setattr(gemini.urllib.request, "urlopen", fake_urlopen)

    sid = start(client, source="tab")["session_id"]
    for seq in range(1, 21):
        assert send(client, sid, seq, t_sec=seq * 5, frame=JPEG, audio=wav_data_url(0.5)).status_code == 200
    wo = client.post(f"/live/sessions/{sid}/finish").json()["workorder"]

    parts = sent["body"]["contents"][0]["parts"]
    mimes = [p["inline_data"]["mime_type"] for p in parts if "inline_data" in p]
    assert mimes.count("audio/wav") == 1
    assert mimes.count("image/jpeg") == 16
    audio = next(p for p in parts if p.get("inline_data", {}).get("mime_type") == "audio/wav")
    with wave.open(io.BytesIO(base64.b64decode(audio["inline_data"]["data"]))) as merged:
        assert merged.getframerate() == 16000 and merged.getnframes() == 20 * 8000
    labels = [p["text"] for p in parts if p.get("text", "").startswith("Live camera frame")]
    assert labels[0] == "Live camera frame at 5.0 s:" and labels[-1] == "Live camera frame at 100.0 s:"

    assert wo["MAKE"] == "BOBCAT" and wo["extraction"]["source"] == "gemini"
    assert wo["extraction"]["media_analyzed"] is True
    assert wo["extraction"]["warnings"] == []


def test_capture_pages_are_served(client):
    live = client.get("/live")
    assert live.status_code == 200 and "Live Capture" in live.text
    assert client.get("/capture").status_code == 200
    assert client.get("/").json()["pages"] == {"capture": "/capture", "live": "/live"}


def test_live_page_script_parses():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    html = (Path(__file__).resolve().parent.parent / "capture-ui" / "live.html").read_text()
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    subprocess.run([node, "--check", "-"], input=script, text=True, check=True, capture_output=True)


def test_png_frame_is_stored_and_sent_as_png(client, tmp_path):
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode()  # bare base64, no prefix
    sid = start(client)["session_id"]
    assert send(client, sid, 1, frame=png, speech_text="inspect the machine").status_code == 200
    assert (tmp_path / "data" / "live" / sid / "frames" / "000001.png").is_file()
    from app.services.live import LiveSessionService
    service = client.app.state.live
    assert isinstance(service, LiveSessionService)
    session = service._load(sid)
    media, _ = service._media_for_ai(service._dir(sid), session["chunks"])
    assert [m["mime_type"] for m in media] == ["image/png"]
