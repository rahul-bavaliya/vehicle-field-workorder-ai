"""Phone call recordings: a customer calls the shop, the recording is uploaded, and the AI builds a
draft work order from the conversation (customer vs service advisor).

Kept under <data>/calls/<call_id>/: call.json (state, result) and recording.<ext>. Like live
sessions, the work order is built in the background: poll get() until "finished" or "failed".
"""
import base64
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

from app.extraction import gemini
from app.services.workorders import WorkorderService
from app.storage.ids import validate_id
from app.storage.json_store import read_json, write_json_atomic

log = logging.getLogger(__name__)

MAX_CALL_BYTES = 300_000_000
MAX_INLINE_CALL_BYTES = 14_000_000  # bigger recordings go through the Gemini Files API
STALE_PROCESSING_SECONDS = 15 * 60

# Types Gemini accepts, by what browsers / phones report (content type or file extension).
CALL_TYPES = {
    "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav",
    "audio/mpeg": "mp3", "audio/mp3": "mp3",
    "audio/m4a": "m4a", "audio/x-m4a": "m4a", "audio/mp4": "m4a",
    "audio/aac": "aac", "audio/ogg": "ogg", "audio/opus": "opus", "audio/flac": "flac",
    "audio/webm": "webm", "video/mp4": "mp4", "video/webm": "webm", "video/quicktime": "mov",
}
EXTENSION_TYPES = {
    "wav": "audio/wav", "mp3": "audio/mp3", "m4a": "audio/m4a", "aac": "audio/aac", "ogg": "audio/ogg",
    "opus": "audio/ogg", "flac": "audio/flac", "webm": "audio/webm", "mp4": "video/mp4", "mov": "video/quicktime",
}
# What Gemini is told the file is.
GEMINI_TYPES = {"wav": "audio/wav", "mp3": "audio/mp3", "m4a": "audio/m4a", "aac": "audio/aac", "ogg": "audio/ogg",
                "opus": "audio/ogg", "flac": "audio/flac", "webm": "audio/webm", "mp4": "video/mp4", "mov": "video/mp4"}


class CallNotFound(LookupError):
    pass


class CallBusy(Exception):
    pass


class InvalidCall(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def call_extension(content_type: str | None, filename: str | None) -> str:
    """File extension for an upload, or InvalidCall for formats the AI can't read (e.g. .amr, .3gp)."""
    mime = (content_type or "").split(";")[0].strip().lower()
    if mime in CALL_TYPES:
        return CALL_TYPES[mime]
    ext = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    if ext in EXTENSION_TYPES:
        return ext
    raise InvalidCall(
        f"Unsupported call recording type ({mime or ext or 'unknown'}). Use MP3, M4A, WAV, AAC, OGG or FLAC; "
        "phone recorders that save .amr or .3gp need converting to MP3 first."
    )


class CallService:
    def __init__(self, data_dir: Path, workorders: WorkorderService) -> None:
        self.base_dir = data_dir / "calls"
        self.workorders = workorders
        self._lock = threading.Lock()

    def _dir(self, call_id: str) -> Path:
        return self.base_dir / validate_id(call_id, "call_id")

    def _load(self, call_id: str) -> dict[str, Any]:
        call = read_json(self._dir(call_id) / "call.json")
        if not isinstance(call, dict):
            raise CallNotFound(call_id)
        return call

    def _save(self, call: dict[str, Any]) -> None:
        write_json_atomic(self._dir(call["call_id"]) / "call.json", call)

    def get(self, call_id: str) -> dict[str, Any]:
        call = self._load(call_id)
        return {k: v for k, v in call.items() if k != "processing_since"}

    def recording(self, call_id: str) -> tuple[Path, str]:
        call = self._load(call_id)
        path = self._dir(call_id) / call["file"]
        if not path.is_file():
            raise CallNotFound(call_id)
        return path, EXTENSION_TYPES.get(call["file"].rsplit(".", 1)[-1], "application/octet-stream")

    def upload(
        self,
        stream: BinaryIO,
        content_type: str | None,
        filename: str | None = None,
        notes: str | None = None,
        workorder_id: str | None = None,
        wait: bool = False,
    ) -> dict[str, Any]:
        """Save the recording (read from a file-like stream) and start building the work order."""
        ext = call_extension(content_type, filename)
        stamp = int(time.time() * 1000)
        call_id = f"call-{stamp}"
        wo_id = validate_id(workorder_id, "workorder_id") if workorder_id else f"wo-{stamp}"
        folder = self._dir(call_id)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"recording.{ext}"
        size = 0
        with target.open("wb") as fh:
            while block := stream.read(1 << 20):
                size += len(block)
                if size > MAX_CALL_BYTES:
                    fh.close()
                    target.unlink(missing_ok=True)
                    folder.rmdir()
                    raise InvalidCall(f"Call recording is larger than {MAX_CALL_BYTES // 1_000_000} MB")
                fh.write(block)
        if not size:
            target.unlink(missing_ok=True)
            folder.rmdir()
            raise InvalidCall("The call recording is empty")

        call = {
            "call_id": call_id,
            "workorder_id": wo_id,
            "status": "processing",
            "processing_since": time.time(),
            "uploaded_at": _now(),
            "file": target.name,
            "original_name": (filename or "")[:200] or None,
            "bytes": size,
            "notes": (notes or "").strip()[:5000],
        }
        self._save(call)
        self._start(call_id, wait)
        return self.get(call_id)

    def retry(self, call_id: str, wait: bool = False) -> dict[str, Any]:
        with self._lock:
            call = self._load(call_id)
            stale = call["status"] == "processing" and time.time() - call.get("processing_since", 0) > STALE_PROCESSING_SECONDS
            if call["status"] != "failed" and not stale:
                raise CallBusy(call_id)
            call.update(status="processing", processing_since=time.time())
            call.pop("error", None)
            self._save(call)
        self._start(call_id, wait)
        return self.get(call_id)

    def _start(self, call_id: str, wait: bool) -> None:
        if wait:
            self._process(call_id)
        else:
            threading.Thread(target=self._process, args=(call_id,), name=f"call-{call_id}", daemon=True).start()

    def _process(self, call_id: str) -> None:
        try:
            self._build_workorder(call_id)
        except Exception as exc:  # noqa: BLE001 - shown to the user, who can retry
            log.exception("Call %s failed to build its work order", call_id)
            with self._lock:
                call = self._load(call_id)
                call.update(status="failed", error=f"{type(exc).__name__}: {exc}"[:500])
                self._save(call)

    def _build_workorder(self, call_id: str) -> None:
        call = self._load(call_id)
        path = self._dir(call_id) / call["file"]
        ext = call["file"].rsplit(".", 1)[-1]
        mime = GEMINI_TYPES[ext]
        api_key, _, disabled = gemini.llm_settings()
        label = "Phone call recording (customer and service advisor):"

        media: list[dict[str, Any]] = []
        warnings: list[str] = []
        ai_input = None
        if call["bytes"] <= MAX_INLINE_CALL_BYTES:
            media.append({"name": call["file"], "label": label, "mime_type": mime,
                          "data": base64.b64encode(path.read_bytes()).decode("ascii")})
        elif disabled is None:
            try:
                uri = gemini.upload_file(str(path), mime, api_key, f"{call_id}-{call['file']}")
                media.append({"name": call["file"], "label": label, "mime_type": mime, "file_uri": uri})
                ai_input = "Call sent to the AI (Files API)."
            except gemini.LLMError as exc:
                warnings.append(f"The call recording could not be sent to the AI ({exc}).")
        else:
            warnings.append("The call recording is too long to analyse without the AI.")

        payload = {
            "schema_version": "2.0",
            "workorder": {"workorder_id": call["workorder_id"], "status": "draft", "title": "",
                          "created_at": _now(), "capture_type": "phone_call"},
            "asset": {},
            "transcript": call.get("notes") or "",
            "media": {},
            "observations": [{
                "obs_id": "obs-001",
                "observed_at": call["uploaded_at"],
                "source_type": "audio",
                "media_uri": f"calls/{call_id}/{call['file']}",
                "text": f"Phone call recording ({call['bytes'] / 1_000_000:.1f} MB) uploaded for intake.",
                "state": "unverified",
            }],
            "missing_info": [],
        }
        recordings = [{
            "kind": "call", "call_id": call_id, "uri": f"calls/{call_id}/{call['file']}",
            "url": f"/calls/{call_id}/recording", "mime_type": EXTENSION_TYPES.get(ext, mime), "bytes": call["bytes"],
        }]
        result = self.workorders.create_from_capture(
            payload, live_media=media, recordings=recordings, capture_warnings=warnings,
        )
        with self._lock:
            call = self._load(call_id)
            call.update(status="finished", finished_at=_now(), ai_input=ai_input, workorder=result)
            self._save(call)
