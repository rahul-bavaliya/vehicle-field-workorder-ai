"""Settings from environment variables (and an optional, git-ignored .env file).

VFW_DATA_DIR      where runtime data lives (default: ./data, git-ignored)
GEMINI_API_KEY    turns on AI extraction of photo / video / audio / transcript
GEMINI_MODEL      Gemini model id (default in app/extraction/gemini.py)
ENABLE_LLM_EXTRACTION=0   force the built-in rules even with a key
VFW_CORS_ORIGINS  comma-separated browser origins allowed to call the API (default "*")
VFW_ACCESS_CODE   if set, every API call must send it (X-Access-Code header or ?code=)
"""
import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv(path: Path = Path(".env")) -> None:
    """Read KEY=VALUE lines from .env into the environment (real env vars win)."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        os.environ.setdefault(key, value.strip().strip("'\""))


@dataclass(frozen=True)
class Settings:
    data_dir: Path

    @property
    def workorders_dir(self) -> Path:
        return self.data_dir / "workorders"

    @property
    def assets_dir(self) -> Path:
        return self.data_dir / "assets"

    @property
    def media_dir(self) -> Path:
        """Photos saved from captures: media/<workorder_id>/<obs_id>.<ext>."""
        return self.data_dir / "media"

    @property
    def live_dir(self) -> Path:
        """Live capture sessions: live/<session_id>/{session.json,frames/,audio/}."""
        return self.data_dir / "live"

    @property
    def calls_dir(self) -> Path:
        """Phone call recordings: calls/<call_id>/{call.json,recording.*}."""
        return self.data_dir / "calls"

    @property
    def payloads_dir(self) -> Path:
        """A copy of every processed capture payload, for audit/debugging."""
        return self.data_dir / "payloads"


def get_settings() -> Settings:
    load_dotenv()
    return Settings(data_dir=Path(os.getenv("VFW_DATA_DIR", "data")).expanduser())
