"""Gemini path, tested with simulated HTTP replies (no real API key is used)."""
import io
import json
import urllib.error

import pytest

from app.extraction import gemini, media
from app.extraction.pipeline import extract_workorder_enrichment

TRANSCRIPT = "Wash the excavator, the tracks are full of mud, and clean the cab."


def _payload():
    return {
        "workorder": {"workorder_id": "wo-ai", "title": ""},
        "asset": {},
        "transcript": TRANSCRIPT,
        "media": {"video_url": None, "audio_url": None, "image_url": None},
        "observations": [
            {"obs_id": "obs-001", "source_type": "audio", "text": TRANSCRIPT,
             "media_base64": "data:audio/webm;base64,GkXfow=="},
            {"obs_id": "obs-002", "source_type": "image", "text": "Photo provided for extraction",
             "photo_base64": "data:image/jpeg;base64,/9j/4AAQ"},
            {"obs_id": "obs-003", "source_type": "video", "text": "Video frame at 2s (#1)",
             "photo_base64": "data:image/jpeg;base64,/9j/4BBB"},
        ],
        "missing_info": [],
    }


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _gemini_reply(answer: dict) -> bytes:
    return json.dumps({
        "candidates": [{"content": {"parts": [
            {"text": "thinking...", "thought": True},
            {"text": json.dumps(answer)},
        ]}}],
        "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 150, "totalTokenCount": 1350},
    }).encode()


@pytest.fixture()
def ai_on(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("ENABLE_LLM_EXTRACTION", raising=False)
    sent = {}

    def install(reply=None, error=None):
        def fake_urlopen(req, timeout=0):
            sent["url"] = req.full_url
            sent["headers"] = dict(req.header_items())
            sent["body"] = json.loads(req.data.decode())
            if error:
                raise error
            return _FakeResponse(reply)

        monkeypatch.setattr(gemini.urllib.request, "urlopen", fake_urlopen)
        return sent

    return install


def test_photo_video_audio_and_transcript_are_sent_and_used(ai_on):
    sent = ai_on(_gemini_reply({
        "make": "John Deere",
        "model": "135P",
        "serial_number": "1ff135paasf001983",
        "job_lines": [
            {"job_type": "machine_wash", "title": "Wash machine", "customer_complaint": "Mud on tracks",
             "cause": "Site mud", "correct": "Pressure wash tracks and undercarriage"},
            {"job_type": "cab_cleaning", "title": "Clean cab", "customer_complaint": "Dirty cab",
             "cause": None, "correct": "Clean mats and glass"},
        ],
        "missing_info": ["Hour meter reading"],
        "evidence": [{"source": "photo", "finding": "Serial plate visible on frame"}],
    }))

    payload = extract_workorder_enrichment(_payload())

    parts = sent["body"]["contents"][0]["parts"]
    assert TRANSCRIPT in parts[0]["text"]
    mimes = [p["inline_data"]["mime_type"] for p in parts if "inline_data" in p]
    assert mimes == ["audio/webm", "image/jpeg", "image/jpeg"]
    assert any(p.get("text", "").startswith("Media obs-003 (video)") for p in parts)
    assert sent["headers"]["X-goog-api-key"] == "test-key"
    assert "test-key" not in sent["url"]

    assert payload["asset"]["serial_number"] == "1FF135PAASF001983"
    assert payload["asset"]["make"] == "JOHN DEERE"
    assert [line["title"] for line in payload["job_lines"]] == ["WASH MACHINE", "CLEAN CAB"]
    assert payload["workorder"]["title"] == "WASH MACHINE, CLEAN CAB"
    assert payload["missing_info"] == ["Hour meter reading"]
    meta = payload["extraction_meta"]
    assert meta["source"] == "gemini" and meta["media_analyzed"] is True
    assert meta["evidence"] == [{"source": "photo", "finding": "SERIAL PLATE VISIBLE ON FRAME"}]
    assert meta["warnings"] == []
    assert meta["token"]["total_tokens"] == 1350
    assert "photo_base64" in payload["observations"][1]  # kept for saving to data/ by the server
    assert "media_base64" not in payload["observations"][0]


def test_gemini_error_falls_back_to_rules_and_says_why(ai_on):
    error = urllib.error.HTTPError(
        "https://x", 404, "Not Found", {}, io.BytesIO(b'{"error": {"message": "models/x is not found"}}')
    )
    ai_on(error=error)
    payload = extract_workorder_enrichment(_payload())
    meta = payload["extraction_meta"]
    assert meta["source"] == "rules"
    assert meta["fallback_reason"] == "Gemini HTTP 404: models/x is not found"
    assert any("NOT ANALYSED" in w for w in meta["warnings"])
    assert [line["job_type"] for line in payload["job_lines"]] == ["machine_wash", "cab_cleaning"]


def test_ai_can_be_switched_off_even_with_a_key(ai_on, monkeypatch):
    sent = ai_on(_gemini_reply({}))
    monkeypatch.setenv("ENABLE_LLM_EXTRACTION", "0")
    meta = extract_workorder_enrichment(_payload())["extraction_meta"]
    assert meta["source"] == "rules"
    assert meta["fallback_reason"].startswith("disabled")
    assert "body" not in sent


def test_oversized_media_is_skipped_not_sent(ai_on, monkeypatch):
    sent = ai_on(_gemini_reply({"job_lines": [{"title": "wash"}]}))
    monkeypatch.setattr(media, "MAX_TOTAL_INLINE_BYTES", 5)
    meta = extract_workorder_enrichment(_payload())["extraction_meta"]
    assert all("inline_data" not in p for p in sent["body"]["contents"][0]["parts"])
    assert all(s.endswith("skipped_request_size_limit") for s in meta["media_sent"])
    assert meta["media_analyzed"] is False


def test_network_error_falls_back_to_rules_with_reason(ai_on):
    ai_on(error=urllib.error.URLError("Name or service not known"))
    meta = extract_workorder_enrichment(_payload())["extraction_meta"]
    assert meta["source"] == "rules"
    assert meta["fallback_reason"] == "Gemini network error: Name or service not known"


def test_invalid_json_answer_falls_back_to_rules_with_reason(ai_on):
    reply = json.dumps({"candidates": [{"content": {"parts": [{"text": "{not json"}]}}]}).encode()
    ai_on(reply)
    meta = extract_workorder_enrichment(_payload())["extraction_meta"]
    assert meta["source"] == "rules"
    assert meta["fallback_reason"].startswith("Gemini returned invalid JSON")


def _video_link_payload(url):
    payload = _payload()
    payload["observations"] = payload["observations"][:1]
    payload["media"]["video_url"] = url
    return payload


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=0po20m2XHec",
    "https://youtu.be/0po20m2XHec?si=abc",
    "https://www.youtube.com/shorts/0po20m2XHec",
])
def test_youtube_link_is_sent_to_gemini_as_file_data(ai_on, url):
    sent = ai_on(_gemini_reply({"make": "Bobcat", "model": "E35", "job_lines": [
        {"job_type": "inspection", "title": "Visual inspection", "customer_complaint": "Inspect machine"}]}))
    payload = extract_workorder_enrichment(_video_link_payload(url))
    parts = sent["body"]["contents"][0]["parts"]
    assert {"file_data": {"file_uri": "https://www.youtube.com/watch?v=0po20m2XHec"}} in parts
    meta = payload["extraction_meta"]
    assert meta["media_analyzed"] is True
    assert meta["warnings"] == []
    assert meta["media_sent"][0].endswith("youtube_link_sent_to_gemini")


def test_unreadable_youtube_link_retries_without_it(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    calls = []

    def fake_urlopen(req, timeout=0):
        body = json.loads(req.data.decode())
        calls.append(body)
        if any("file_data" in p for p in body["contents"][0]["parts"]):
            raise urllib.error.HTTPError("https://x", 400, "Bad", {},
                                         io.BytesIO(b'{"error": {"message": "Video is private"}}'))
        return _FakeResponse(_gemini_reply({"job_lines": [
            {"job_type": "general", "title": "Wash machine", "customer_complaint": "Mud"}]}))

    monkeypatch.setattr(gemini.urllib.request, "urlopen", fake_urlopen)
    payload = extract_workorder_enrichment(_payload() | {"media": {"video_url": "https://youtu.be/0po20m2XHec"}})
    assert len(calls) == 2
    assert all("file_data" not in p and p.get("text") != "Media from video link:"
               for p in calls[1]["contents"][0]["parts"])
    meta = payload["extraction_meta"]
    assert meta["source"] == "gemini"
    assert meta["media_analyzed"] is True  # the audio/photos still went through
    assert any("VIDEO IS PRIVATE" in w for w in meta["warnings"])


def test_web_page_link_gives_a_clear_warning(ai_on, monkeypatch):
    ai_on(_gemini_reply({"job_lines": [{"job_type": "inspection", "title": "Inspect"}]}))
    monkeypatch.setattr(media, "_fetch_remote_media_part",
                        lambda url, *a, **k: (None, f"{url}:non_media_content_type(text/html)"))
    payload = extract_workorder_enrichment(_video_link_payload("https://vimeo.com/123"))
    warnings = payload["extraction_meta"]["warnings"]
    assert len(warnings) == 1
    assert warnings[0].startswith("VIDEO LINK NOT ANALYSED: THE LINK OPENS A WEB PAGE")


def test_missing_info_has_one_entry_per_missing_thing(ai_on):
    ai_on(_gemini_reply({"make": None, "model": None, "job_lines": [
        {"job_type": "inspection", "title": "Visual inspection"}],
        "missing_info": ["MAKE", "MODEL", "SERIAL NUMBER", "Specific areas to inspect", "Machine serial/PIN"]}))
    from app.extraction import MISSING_MAKE_MODEL, MISSING_SERIAL
    payload = extract_workorder_enrichment(_payload())
    assert payload["missing_info"] == ["Specific areas to inspect", MISSING_MAKE_MODEL, MISSING_SERIAL]


def test_missing_info_drops_asset_entries_once_known(ai_on):
    ai_on(_gemini_reply({"make": "John Deere", "model": "135P", "serial_number": "1FF135P",
                         "job_lines": [{"job_type": "inspection", "title": "Inspect"}],
                         "missing_info": ["Serial number", "Make/Model", "Hour meter reading"]}))
    assert extract_workorder_enrichment(_payload())["missing_info"] == ["Hour meter reading"]


def test_upload_file_uses_resumable_upload_and_waits_for_active(tmp_path, monkeypatch):
    video = tmp_path / "recording.webm"
    video.write_bytes(b"\x1a\x45\xdf\xa3" + b"x" * 100)
    calls = []
    states = iter(["PROCESSING", "ACTIVE"])

    class Resp(_FakeResponse):
        def __init__(self, body=b"{}", headers=None):
            super().__init__(body)
            self.headers = headers or {}

    def fake_urlopen(req, timeout=0):
        calls.append((req.get_method(), req.full_url, dict(req.header_items())))
        if req.full_url == gemini.GEMINI_FILES_UPLOAD_URL:
            return Resp(headers={"x-goog-upload-url": "https://upload.example/session-1"})
        if req.full_url == "https://upload.example/session-1":
            assert req.data == video.read_bytes()
            return Resp(json.dumps({"file": {"name": "files/abc", "uri": "https://g/files/abc",
                                             "state": "PROCESSING"}}).encode())
        return Resp(json.dumps({"state": next(states)}).encode())

    monkeypatch.setattr(gemini.urllib.request, "urlopen", fake_urlopen)
    uri = gemini.upload_file(str(video), "video/webm", "k", "wo-1", poll_seconds=0)
    assert uri == "https://g/files/abc"
    start, upload, *polls = calls
    assert start[2]["X-goog-upload-command"] == "start"
    assert start[2]["X-goog-upload-header-content-length"] == "104"
    assert start[2]["X-goog-upload-header-content-type"] == "video/webm"
    assert upload[2]["X-goog-upload-command"] == "upload, finalize"
    assert [p[1] for p in polls] == [gemini.GEMINI_FILES_URL + "files/abc"] * 2


def test_upload_file_failed_processing_raises(tmp_path, monkeypatch):
    video = tmp_path / "v.webm"
    video.write_bytes(b"x")

    class Resp(_FakeResponse):
        headers = {"x-goog-upload-url": "https://upload.example/s"}

    def fake_urlopen(req, timeout=0):
        if req.full_url == "https://upload.example/s":
            return Resp(json.dumps({"file": {"name": "files/x", "uri": "u", "state": "FAILED"}}).encode())
        return Resp(b"{}")

    monkeypatch.setattr(gemini.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(gemini.LLMError, match="could not process"):
        gemini.upload_file(str(video), "video/webm", "k", poll_seconds=0)
