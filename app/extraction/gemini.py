"""Gemini multimodal call: transcript + photos + video + audio in, job lines and asset out."""
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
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
    "- The audio is usually recorded in a working repair shop. Ignore background noise "
    "(compressors, impact wrenches, engines, radios) and other people's conversations: only the "
    "technician's own instructions create jobs. If a word or number is unclear (serial, part, "
    "hours), do NOT guess: leave it null and add a missing_info entry saying what was unclear.\n"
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
    '  "evidence": [ { "source": "transcript|audio|photo|video", "finding": "what it showed" } ],\n'
    '  "audio_quality": "good|noisy|unusable (how well the speech could be understood; null if no audio)"\n'
    "}\n"
    "Use null when unknown; never guess a serial number.\n"
)

# Added when the capture is a recorded phone call instead of a technician at the machine.
PHONE_CALL_PROMPT = (
    "\nTHIS CAPTURE IS A RECORDED PHONE CALL between a customer and a service advisor (not a "
    "technician at the machine). Tell the speakers apart. Job lines come from what the CUSTOMER "
    "reports or asks for; the advisor's suggestions count only if the customer agrees. Nobody has "
    "inspected the machine yet: put the customer's words in customer_complaint, set cause to null "
    "unless the customer clearly knows it, and make correct the next step (e.g. DIAGNOSE HYDRAULIC "
    "LEAK). Also return these extra keys:\n"
    '  "call": { "summary": "2-3 sentence summary of the call", "location": "where the machine is, '
    'or null", "urgency": "down|soon|routine (down = machine not working / customer waiting)", '
    '"requested_date": "when the customer wants it done, or null", "unit_number": "fleet/unit '
    'number if said, or null" }\n'
    "Do not include phone numbers, emails or addresses of people.\n"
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
    capture_type: str | None = None,
    context: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, int | None]]:
    """capture_type "phone_call" switches to the call instructions; context is a short note
    about the capture (e.g. how noisy the shop was) added before the transcript."""
    prompt = GEMINI_PROMPT + (PHONE_CALL_PROMPT if capture_type == "phone_call" else "")
    if context:
        prompt += f"Capture notes: {context}\n"
    parts: list[dict[str, Any]] = [
        {"text": prompt + f"Transcript: {safe_transcript or 'none (use the audio and images)'}"}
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


GEMINI_FILES_UPLOAD_URL = "https://generativelanguage.googleapis.com/upload/v1beta/files"
GEMINI_FILES_URL = "https://generativelanguage.googleapis.com/v1beta/"


def upload_file(
    path: str,
    mime_type: str,
    api_key: str,
    display_name: str = "capture",
    wait_seconds: float = 300,
    poll_seconds: float = 3,
) -> str:
    """Upload a large file (e.g. a long walkaround video) with the Gemini Files API and return its
    file_uri once Gemini has finished processing it. Files are deleted by Google after 48 hours;
    the original stays in the data directory. Raises LLMError."""
    size = Path(path).stat().st_size
    headers = {
        "x-goog-api-key": api_key,
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(size),
        "X-Goog-Upload-Header-Content-Type": mime_type,
        "Content-Type": "application/json",
    }
    try:
        start = urllib.request.Request(
            GEMINI_FILES_UPLOAD_URL,
            data=json.dumps({"file": {"display_name": display_name[:100]}}).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(start, timeout=60) as resp:
            upload_url = resp.headers.get("x-goog-upload-url")
        if not upload_url:
            raise LLMError("Gemini Files API gave no upload URL")
        with open(path, "rb") as fh:
            send = urllib.request.Request(
                upload_url,
                data=fh.read(),
                headers={
                    "Content-Length": str(size),
                    "X-Goog-Upload-Offset": "0",
                    "X-Goog-Upload-Command": "upload, finalize",
                },
                method="POST",
            )
        with urllib.request.urlopen(send, timeout=600) as resp:
            info = json.loads(resp.read().decode("utf-8")).get("file") or {}
        name, uri, state = info.get("name"), info.get("uri"), info.get("state")
        if not (name and uri):
            raise LLMError("Gemini Files API returned no file uri")

        # Videos are processed before they can be used: wait for ACTIVE.
        deadline = time.monotonic() + wait_seconds
        while state not in (None, "ACTIVE"):
            if state == "FAILED":
                raise LLMError("Gemini could not process the uploaded file")
            if time.monotonic() > deadline:
                raise LLMError("Gemini is still processing the uploaded file; try again later")
            time.sleep(poll_seconds)
            check = urllib.request.Request(GEMINI_FILES_URL + name, headers={"x-goog-api-key": api_key})
            with urllib.request.urlopen(check, timeout=30) as resp:
                state = json.loads(resp.read().decode("utf-8")).get("state")
        return uri
    except urllib.error.HTTPError as exc:
        raise LLMError(f"Gemini Files API HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise LLMError(f"Gemini Files API network error: {exc.reason}") from exc
    except (OSError, ValueError) as exc:
        raise LLMError(f"Gemini Files API failed: {type(exc).__name__}") from exc
