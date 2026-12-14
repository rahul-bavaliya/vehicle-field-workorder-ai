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
