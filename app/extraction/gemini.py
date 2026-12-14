"""Gemini multimodal call: transcript + photos + video + audio in, job lines and asset out."""
import json
import os
import re
import urllib.error
import urllib.request
from typing import Any


DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

class LLMError(Exception):
    """Gemini call failed; the message is safe to show (never contains the API key)."""

GEMINI_PROMPT = (
    "You are a heavy-equipment and vehicle field work order intake assistant. A technician is "
    "standing at a machine wearing smart glasses or holding a phone. You get what they said "
    "(transcript and/or audio) and what they see (photos, video frames, video clips).\n"
    "Analyse ALL of it together:\n"
    "- Listen to the audio and read the transcript for the jobs the technician asks for.\n"
    "- Look at every photo, frame and clip: read decals, badges and the serial/PIN plate for make, "
    "model and serial number; note visible condition (mud, damage, leaks, wear) as evidence.\n"
    "- Watch every video in full, including what is said in it (a linked YouTube video too). When "
    "the transcript is short, the video decides the jobs, causes and corrections.\n"
    "- Create ONE job line PER SEPARATE JOB requested (e.g. wash the machine, inspect it, clean "
    "the cab). Never merge different jobs. Add a job only for work that was asked for or is "
    "clearly needed from what is visible, and say so in its cause.\n"
    "Return ONLY valid JSON with exactly these keys, all text in ALL CAPS:\n"
    "{\n"
    '  "make": "manufacturer or null",\n'
    '  "model": "model number or null",\n'
    '  "serial_number": "serial/PIN or null (only if actually read or said)",\n'
    '  "job_lines": [ { "job_type": "machine_wash|inspection|cab_cleaning|track_service|repair|general", '
    '"title": "short job title, no make/model", "customer_complaint": "short problem statement", '
    '"cause": "short cause or null", "correct": "short action to perform or null" } ],\n'
    '  "missing_info": [ "what the technician still needs to confirm or capture for the jobs; '
    'not make, model or serial" ],\n'
    '  "evidence": [ { "source": "transcript|audio|photo|video", "finding": "what it showed" } ]\n'
    "}\n"
    "Use null when unknown; never guess a serial number.\n"
)

def _response_text(raw: dict[str, Any]) -> str | None:
    candidates = raw.get("candidates") or []
    if not candidates:
        return None
    parts = (candidates[0].get("content") or {}).get("parts") or []
    texts = [p["text"] for p in parts if isinstance(p, dict) and "text" in p and not p.get("thought")]
    return "".join(texts).strip() or None

def call_gemini(
    safe_transcript: str,
    media_parts: list[dict[str, Any]],
    api_key: str,
    model: str,
) -> tuple[dict[str, Any] | None, dict[str, int | None]]:
    parts: list[dict[str, Any]] = [
        {"text": GEMINI_PROMPT + f"Transcript: {safe_transcript or 'none (use the audio and images)'}"}
    ]
    parts.extend(media_parts)

    request_body = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.15,
            "responseMimeType": "application/json",
        },
    }

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    req = urllib.request.Request(
        url,
        data=json.dumps(request_body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read().decode("utf-8")).get("error", {}).get("message", "")
        except Exception:  # noqa: BLE001
            message = ""
        raise LLMError(f"Gemini HTTP {exc.code}: {message[:300]}".strip()) from exc
    except urllib.error.URLError as exc:
        raise LLMError(f"Gemini network error: {exc.reason}") from exc
    except (TimeoutError, json.JSONDecodeError) as exc:
        raise LLMError(f"Gemini call failed: {type(exc).__name__}") from exc

    usage = raw.get("usageMetadata") if isinstance(raw.get("usageMetadata"), dict) else {}
    token_info: dict[str, int | None] = {
        "prompt_tokens": usage.get("promptTokenCount"),
        "candidates_tokens": usage.get("candidatesTokenCount"),
        "thoughts_tokens": usage.get("thoughtsTokenCount"),
        "total_tokens": usage.get("totalTokenCount"),
    }

    text = _response_text(raw)
    if not text:
        block = (raw.get("promptFeedback") or {}).get("blockReason")
        raise LLMError(f"Gemini returned no answer{f' (blocked: {block})' if block else ''}")
    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMError(f"Gemini returned invalid JSON: {exc.msg}") from exc
    return (parsed if isinstance(parsed, dict) else None), token_info

def llm_settings() -> tuple[str, str, str | None]:
    """(api_key, model, reason_disabled). The AI path is on whenever GEMINI_API_KEY is set,
    unless ENABLE_LLM_EXTRACTION=0."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    if os.getenv("ENABLE_LLM_EXTRACTION", "").strip() == "0":
        return api_key, model, "disabled (ENABLE_LLM_EXTRACTION=0)"
    if not api_key:
        return api_key, model, "no GEMINI_API_KEY set"
    return api_key, model, None
