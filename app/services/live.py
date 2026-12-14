"""Live capture sessions: a phone (or a virtual camera / shared tab) streams short chunks while the
technician walks around the machine; finishing the session turns everything into one draft work order.

A chunk is one camera frame (JPEG) and/or a few seconds of audio (16 kHz mono WAV), the next segment
of the browser's video recording (WebM/MP4, with sound), plus any text the browser's speech-to-text
heard. Everything is kept under <data>/live/<session_id>/:

    session.json        state, chunk list, result
    recording.webm      the full video recording (segments appended in order)
    session_audio.wav   the full audio, written on finish
    frames/000001.jpg   one still frame per chunk
    audio/000001.wav    the chunk's audio

On finish the work order gets RECORDINGS pointing at these files (served by /live/sessions/{id}/...).
The AI gets the audio, plus the video itself when it is small enough, otherwise key frames.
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
MAX_VIDEO_SEGMENT_BYTES = 8_000_000
MAX_RECORDING_BYTES = 500_000_000
# The whole AI request stays under ~18 MB of inline media (see app/extraction/media.py).
MAX_INLINE_FOR_AI = 17_000_000
FRAMES_WITH_VIDEO = 4
_VIDEO_TYPES = {"video/webm": "webm", "video/mp4": "mp4", "video/x-matroska": "webm"}

# Parameters may contain commas (data:video/webm;codecs=vp8,opus;base64,...).
_DATA_URL_RE = re.compile(r"^data:(?P<mime>[\w.+-]+/[\w.+-]+)(?:;[^;]*?)*?;base64,(?P<b64>.*)$", re.DOTALL)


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
    video: str | None = None  # data:video/webm;base64,... next segment of the recording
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
            "recording_mb": round((session.get("recording") or {}).get("bytes", 0) / 1_000_000, 1),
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
            if not (chunk.frame or chunk.audio or chunk.video or (chunk.speech_text or "").strip()):
                raise InvalidChunk("Chunk has no frame, audio, video or speech_text")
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
            if chunk.video:
                self._append_video(session, folder, chunk, entry)
            text = re.sub(r"\s+", " ", chunk.speech_text or "").strip()[:2000]
            if text:
                entry["speech_text"] = text

            session["chunks"].append(entry)
            session["chunks"].sort(key=lambda c: c["seq"])
            self._save(session)
            return self.summary(session)

    @staticmethod
    def _append_video(session: dict[str, Any], folder: Path, chunk: LiveChunk, entry: dict[str, Any]) -> None:
        """Segments from MediaRecorder only play when joined in order, so a late or repeated
        segment is dropped instead of corrupting the file."""
        mime, raw = _decode(chunk.video, "video/", MAX_VIDEO_SEGMENT_BYTES, "video")
        rec = session.setdefault("recording", {"bytes": 0, "segments": 0, "last_seq": -1})
        if chunk.seq <= rec["last_seq"]:
            entry["video_skipped"] = "out of order"
            return
        if rec["bytes"] + len(raw) > MAX_RECORDING_BYTES:
            rec["truncated"] = True
            entry["video_skipped"] = "recording size limit"
            return
        if "file" not in rec:
            ext = _VIDEO_TYPES.get(mime or "video/webm")
            if not ext:
                raise InvalidChunk(f"video must be WebM or MP4, got {mime}")
            rec["file"] = f"recording.{ext}"
            rec["mime_type"] = "video/mp4" if ext == "mp4" else "video/webm"
        with (folder / rec["file"]).open("ab") as fh:
            fh.write(raw)
        rec["bytes"] += len(raw)
        rec["segments"] += 1
        rec["last_seq"] = chunk.seq
        entry["video_bytes"] = len(raw)

    def file_path(self, session_id: str, kind: str, name: str | None = None) -> tuple[Path, str]:
        """(path, mime type) of a saved session file: kind is recording, audio or frame."""
        session = self._load(session_id)
        folder = self._dir(session_id)
        if kind == "recording" and (session.get("recording") or {}).get("file"):
            return folder / session["recording"]["file"], session["recording"]["mime_type"]
        if kind == "audio" and (folder / "session_audio.wav").is_file():
            return folder / "session_audio.wav", "audio/wav"
        if kind == "frame" and name and re.fullmatch(r"\d{6}\.(jpg|png|webp)", name):
            path = folder / "frames" / name
            if path.is_file():
                ext = name.rsplit(".", 1)[1]
                return path, {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[ext]
        raise LiveSessionNotFound(f"{session_id}/{kind}")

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
            full_audio = self._write_session_audio(folder, chunks)
            recording = session.get("recording") or {}
            live_media, audio_note = self._media_for_ai(folder, chunks, full_audio, recording)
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
                        f"{info['frames']} frames, {info['audio_seconds']} s of audio"
                        f"{', video recorded' if recording.get('file') else ''}. {audio_note}"
                    ).strip(),
                    "state": "unverified",
                }],
                "missing_info": [],
            }
            result = self.workorders.create_from_capture(
                payload,
                live_media=live_media,
                recordings=self._recordings(session, full_audio, duration),
            )

            session["status"] = "finished"
            session["finished_at"] = now
            session["result"] = {"workorder_id": result.get("WORKORDER ID"), "title": result.get("WORKORDER TITLE")}
            self._save(session)
            return {"session": self.summary(session), "workorder": result}

    def _write_session_audio(self, folder: Path, chunks: list[dict[str, Any]]) -> Path | None:
        """Join the audio chunks (those in the first chunk's format) into session_audio.wav."""
        audio_chunks = [c for c in chunks if c.get("audio")]
        if not audio_chunks:
            return None
        fmt = tuple(audio_chunks[0]["audio_format"])
        target = folder / "session_audio.wav"
        with wave.open(str(target), "wb") as out:
            out.setnchannels(fmt[0])
            out.setsampwidth(fmt[1])
            out.setframerate(fmt[2])
            for c in audio_chunks:
                if tuple(c.get("audio_format") or ()) == fmt:
                    out.writeframes(_read_wav((folder / c["audio"]).read_bytes())[1])
        return target

    def _recordings(self, session: dict[str, Any], full_audio: Path | None, duration: float) -> list[dict[str, Any]]:
        """References the work order keeps: data-dir path (uri) and the API address to play it (url)."""
        sid = session["session_id"]
        base = f"/live/sessions/{sid}"
        out = []
        rec = session.get("recording") or {}
        if rec.get("file"):
            out.append({
                "kind": "video", "session_id": sid, "uri": f"live/{sid}/{rec['file']}", "url": f"{base}/recording",
                "mime_type": rec["mime_type"], "duration_sec": duration, "bytes": rec["bytes"],
                **({"truncated": True} if rec.get("truncated") else {}),
            })
        if full_audio:
            with wave.open(str(full_audio), "rb") as wav:
                seconds = round(wav.getnframes() / wav.getframerate(), 1)
            out.append({
                "kind": "audio", "session_id": sid, "uri": f"live/{sid}/session_audio.wav", "url": f"{base}/audio",
                "mime_type": "audio/wav", "duration_sec": seconds, "bytes": full_audio.stat().st_size,
            })
        frames = sum(1 for c in session.get("chunks") or [] if c.get("frame"))
        if frames:
            out.append({
                "kind": "frames", "session_id": sid, "uri": f"live/{sid}/frames/", "url": f"{base}/frames/{{name}}",
                "count": frames,
            })
        return out

    def _media_for_ai(
        self,
        folder: Path,
        chunks: list[dict[str, Any]],
        full_audio: Path | None,
        recording: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], str]:
        media: list[dict[str, Any]] = []
        note = ""
        used = 0

        if full_audio:
            (channels, width, rate), pcm = _read_wav(full_audio.read_bytes())
            if len(pcm) > MAX_AUDIO_BYTES_FOR_AI:
                frame_bytes = channels * width
                keep = MAX_AUDIO_BYTES_FOR_AI - MAX_AUDIO_BYTES_FOR_AI % frame_bytes
                pcm = pcm[-keep:]
                note = f"Only the last {keep // (frame_bytes * rate) // 60} min of audio was analysed."
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wav:
                wav.setnchannels(channels)
                wav.setsampwidth(width)
                wav.setframerate(rate)
                wav.writeframes(pcm)
            used += buf.tell()
            media.append({
                "name": "session_audio.wav",
                "label": "Live session audio (everything the technician and the video said, in order):",
                "mime_type": "audio/wav",
                "data": base64.b64encode(buf.getvalue()).decode("ascii"),
            })

        # The real video (motion, close-ups, its own sound) when it fits; otherwise more stills.
        max_frames = MAX_KEY_FRAMES
        if recording.get("file") and used + recording["bytes"] <= MAX_INLINE_FOR_AI - 2_000_000:
            used += recording["bytes"]
            media.append({
                "name": recording["file"],
                "label": "Live session video recording (watch all of it):",
                "mime_type": recording["mime_type"],
                "data": base64.b64encode((folder / recording["file"]).read_bytes()).decode("ascii"),
            })
            max_frames = FRAMES_WITH_VIDEO

        # Key frames spread evenly over the session.
        frame_chunks = [c for c in chunks if c.get("frame")]
        if len(frame_chunks) > max_frames:
            step = (len(frame_chunks) - 1) / (max_frames - 1)
            frame_chunks = [frame_chunks[round(i * step)] for i in range(max_frames)]
        for c in frame_chunks:
            media.append({
                "name": c["frame"],
                "label": f"Live camera frame at {c.get('t_sec', 0)} s:",
                "mime_type": c.get("frame_mime") or "image/jpeg",
                "data": base64.b64encode((folder / c["frame"]).read_bytes()).decode("ascii"),
            })
        return media, note
