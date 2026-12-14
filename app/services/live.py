"""Live capture sessions: a phone (or a virtual camera / shared tab) streams short chunks while the
technician walks around the machine; finishing the session turns everything into one draft work order.

A chunk is one camera frame (JPEG) and/or a few seconds of audio (16 kHz mono WAV), plus any text the
browser's speech-to-text heard. Chunks are kept under <data>/live/<session_id>/:

    session.json        state, chunk list, result
    frames/000001.jpg   one frame per chunk
    audio/000001.wav    the chunk's audio

On finish the audio chunks are joined into one WAV and sent to the AI with up to MAX_KEY_FRAMES frames
spread over the session; the browser transcript becomes the work order's transcript.
"""
import base64
import binascii
import io
import re
import threading
import time
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.services.workorders import WorkorderService
from app.storage.ids import validate_id
from app.storage.json_store import read_json, write_json_atomic

MAX_FRAME_BYTES = 2_000_000
MAX_AUDIO_CHUNK_BYTES = 4_000_000
MAX_CHUNKS = 720  # 1 hour at 5 s per chunk
MAX_KEY_FRAMES = 16
# Audio sent to the AI. 16 kHz mono 16-bit is 32 KB/s, so this is about 7 minutes; longer sessions
# send the most recent part and say so.
MAX_AUDIO_BYTES_FOR_AI = 13_500_000

_DATA_URL_RE = re.compile(r"^data:(?P<mime>[\w.+-]+/[\w.+-]+)(?:;[^,]*)?;base64,(?P<b64>.*)$", re.DOTALL)


class LiveSessionNotFound(LookupError):
    pass


class LiveSessionClosed(Exception):
    pass


class InvalidChunk(ValueError):
    pass


@dataclass
class LiveChunk:
    seq: int
    t_sec: float = 0.0
    frame: str | None = None  # data:image/jpeg;base64,...
    audio: str | None = None  # data:audio/wav;base64,...
    speech_text: str | None = None


def _decode(data_url: str, allowed_prefix: str, max_bytes: int, what: str) -> tuple[str, bytes]:
    match = _DATA_URL_RE.match(data_url.strip())
    mime = match.group("mime").lower() if match else ""
    b64 = match.group("b64") if match else data_url.strip()
    if match and not mime.startswith(allowed_prefix):
        raise InvalidChunk(f"{what} must be {allowed_prefix}*, got {mime}")
    if len(b64) > max_bytes * 4 // 3 + 4:
        raise InvalidChunk(f"{what} is larger than {max_bytes // 1_000_000} MB")
    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidChunk(f"{what} is not valid base64") from exc
    if not raw:
        raise InvalidChunk(f"{what} is empty")
    return mime, raw


def _read_wav(raw: bytes) -> tuple[tuple[int, int, int], bytes]:
    with wave.open(io.BytesIO(raw), "rb") as wav:
        fmt = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
        if not (1 <= fmt[0] <= 2 and fmt[1] in (1, 2, 3, 4) and 8000 <= fmt[2] <= 96000):
            raise wave.Error(f"unsupported WAV format {fmt}")
        return fmt, wav.readframes(wav.getnframes())


# The frame's real type comes from its bytes, not from what the client claims.
_IMAGE_SIGNATURES = (
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
)


def _image_type(raw: bytes) -> tuple[str, str]:
    for magic, mime, ext in _IMAGE_SIGNATURES:
        if raw.startswith(magic):
            return mime, ext
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "webp"
    raise InvalidChunk("frame must be a JPEG, PNG or WebP image")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class LiveSessionService:
    def __init__(self, data_dir: Path, workorders: WorkorderService) -> None:
        self.base_dir = data_dir / "live"
        self.workorders = workorders
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # --- helpers -------------------------------------------------------------------------
    def _lock(self, session_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(session_id, threading.Lock())

    def _dir(self, session_id: str) -> Path:
        return self.base_dir / validate_id(session_id, "session_id")

    def _load(self, session_id: str) -> dict[str, Any]:
        session = read_json(self._dir(session_id) / "session.json")
        if not isinstance(session, dict):
            raise LiveSessionNotFound(session_id)
        return session

    def _save(self, session: dict[str, Any]) -> None:
        write_json_atomic(self._dir(session["session_id"]) / "session.json", session)

    @staticmethod
    def summary(session: dict[str, Any]) -> dict[str, Any]:
        chunks = session.get("chunks") or []
        return {
            "session_id": session["session_id"],
            "workorder_id": session["workorder_id"],
            "status": session["status"],
            "source": session.get("source"),
            "started_at": session.get("started_at"),
            "chunks": len(chunks),
            "frames": sum(1 for c in chunks if c.get("frame")),
            "audio_seconds": round(sum(c.get("audio_seconds") or 0 for c in chunks), 1),
            "transcript": " ".join(c["speech_text"] for c in chunks if c.get("speech_text")),
        }

    # --- use cases -----------------------------------------------------------------------
    def start(self, source: str | None = None, workorder_id: str | None = None) -> dict[str, Any]:
        stamp = int(time.time() * 1000)
        session_id = f"live-{stamp}"
        wo_id = validate_id(workorder_id, "workorder_id") if workorder_id else f"wo-{stamp}"
        session = {
            "session_id": session_id,
            "workorder_id": wo_id,
            "status": "live",
            "source": (source or "camera")[:40],
            "started_at": _now(),
            "chunks": [],
        }
        self._dir(session_id).mkdir(parents=True, exist_ok=True)
        self._save(session)
        return self.summary(session)

    def add_chunk(self, session_id: str, chunk: LiveChunk) -> dict[str, Any]:
        with self._lock(session_id):
            session = self._load(session_id)
            if session["status"] != "live":
                raise LiveSessionClosed(session_id)
            if len(session["chunks"]) >= MAX_CHUNKS:
                raise InvalidChunk(f"Session already has {MAX_CHUNKS} chunks; finish it and start a new one")
            if not (chunk.frame or chunk.audio or (chunk.speech_text or "").strip()):
                raise InvalidChunk("Chunk has no frame, audio or speech_text")
            if any(c["seq"] == chunk.seq for c in session["chunks"]):
                return self.summary(session)  # resent after a timeout: already stored

            folder = self._dir(session_id)
            entry: dict[str, Any] = {"seq": chunk.seq, "t_sec": round(float(chunk.t_sec or 0), 1), "received_at": _now()}
            if chunk.frame:
                _, raw = _decode(chunk.frame, "image/", MAX_FRAME_BYTES, "frame")
                mime, ext = _image_type(raw)
                (folder / "frames").mkdir(exist_ok=True)
                name = f"frames/{chunk.seq:06d}.{ext}"
                (folder / name).write_bytes(raw)
                entry["frame"] = name
                entry["frame_mime"] = mime
            if chunk.audio:
                _, raw = _decode(chunk.audio, "audio/", MAX_AUDIO_CHUNK_BYTES, "audio")
                try:
                    (channels, width, rate), pcm = _read_wav(raw)
                except (wave.Error, EOFError) as exc:
                    raise InvalidChunk(f"audio must be a PCM WAV file ({exc})") from exc
                (folder / "audio").mkdir(exist_ok=True)
                name = f"audio/{chunk.seq:06d}.wav"
                (folder / name).write_bytes(raw)
                entry["audio"] = name
                entry["audio_format"] = [channels, width, rate]
                entry["audio_seconds"] = round(len(pcm) / max(1, channels * width * rate), 2)
            text = re.sub(r"\s+", " ", chunk.speech_text or "").strip()[:2000]
            if text:
                entry["speech_text"] = text

            session["chunks"].append(entry)
            session["chunks"].sort(key=lambda c: c["seq"])
            self._save(session)
            return self.summary(session)

    def get(self, session_id: str) -> dict[str, Any]:
        session = self._load(session_id)
        out = self.summary(session)
        if session.get("result"):
            out["result"] = session["result"]
        return out

    def finish(self, session_id: str, notes: str | None = None) -> dict[str, Any]:
        with self._lock(session_id):
            session = self._load(session_id)
            if session["status"] != "live":
                raise LiveSessionClosed(session_id)
            chunks = session["chunks"]
            info = self.summary(session)
            transcript = " ".join(t for t in (info["transcript"], (notes or "").strip()) if t)
            if not chunks and not transcript:
                raise InvalidChunk("Nothing was captured in this session")

            folder = self._dir(session_id)
            live_media, audio_note = self._media_for_ai(folder, chunks)
            duration = max((c.get("t_sec") or 0 for c in chunks), default=0)
            now = _now()
            payload = {
                "schema_version": "2.0",
                "workorder": {"workorder_id": session["workorder_id"], "status": "draft", "title": "", "created_at": now},
                "asset": {},
                "transcript": transcript,
                "media": {},
                "observations": [{
                    "obs_id": "obs-001",
                    "observed_at": session["started_at"],
                    "source_type": "video",
                    "media_uri": f"live/{session_id}",
                    "text": (
                        f"Live {session.get('source') or 'camera'} session, {int(duration)} s: "
                        f"{info['frames']} frames, {info['audio_seconds']} s of audio. {audio_note}"
                    ).strip(),
                    "state": "unverified",
                }],
                "missing_info": [],
            }
            result = self.workorders.create_from_capture(payload, live_media=live_media)

            session["status"] = "finished"
            session["finished_at"] = now
            session["result"] = {"workorder_id": result.get("WORKORDER ID"), "title": result.get("WORKORDER TITLE")}
            self._save(session)
            return {"session": self.summary(session), "workorder": result}

    def _media_for_ai(self, folder: Path, chunks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
        media: list[dict[str, Any]] = []
        note = ""

        # One WAV for the whole session (chunks that share the first chunk's format).
        audio_chunks = [c for c in chunks if c.get("audio")]
        if audio_chunks:
            fmt = tuple(audio_chunks[0]["audio_format"])
            pcm_parts = []
            for c in audio_chunks:
                if tuple(c.get("audio_format") or ()) != fmt:
                    continue
                _, pcm = _read_wav((folder / c["audio"]).read_bytes())
                pcm_parts.append(pcm)
            pcm_all = b"".join(pcm_parts)
            if len(pcm_all) > MAX_AUDIO_BYTES_FOR_AI:
                frame_bytes = fmt[0] * fmt[1]
                keep = MAX_AUDIO_BYTES_FOR_AI - MAX_AUDIO_BYTES_FOR_AI % frame_bytes
                pcm_all = pcm_all[-keep:]
                note = f"Only the last {keep // (frame_bytes * fmt[2]) // 60} min of audio was analysed."
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wav:
                wav.setnchannels(fmt[0])
                wav.setsampwidth(fmt[1])
                wav.setframerate(fmt[2])
                wav.writeframes(pcm_all)
            media.append({
                "name": "session_audio.wav",
                "label": "Live session audio (everything the technician and the video said, in order):",
                "mime_type": "audio/wav",
                "data": base64.b64encode(buf.getvalue()).decode("ascii"),
            })

        # Key frames spread evenly over the session.
        frame_chunks = [c for c in chunks if c.get("frame")]
        if len(frame_chunks) > MAX_KEY_FRAMES:
            step = (len(frame_chunks) - 1) / (MAX_KEY_FRAMES - 1)
            frame_chunks = [frame_chunks[round(i * step)] for i in range(MAX_KEY_FRAMES)]
        for c in frame_chunks:
            media.append({
                "name": c["frame"],
                "label": f"Live camera frame at {c.get('t_sec', 0)} s:",
                "mime_type": c.get("frame_mime") or "image/jpeg",
                "data": base64.b64encode((folder / c["frame"]).read_bytes()).decode("ascii"),
            })
        return media, note
