import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """App client whose data directory is a temp folder (./data inside it)."""
    monkeypatch.delenv("ENABLE_LLM_EXTRACTION", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)

    from app.config import Settings
    from app.main import create_app

    return TestClient(create_app(Settings(data_dir=tmp_path / "data")))
