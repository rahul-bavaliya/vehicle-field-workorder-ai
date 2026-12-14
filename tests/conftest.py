import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """App client that writes memory, images and payloads into a temp folder."""
    monkeypatch.delenv("ENABLE_LLM_EXTRACTION", raising=False)
    monkeypatch.chdir(tmp_path)

    import wms_mock_server as server
    from memory.store import ContextMemoryStore

    monkeypatch.setattr(server, "store", ContextMemoryStore(base_dir=tmp_path / "memory"))
    monkeypatch.setattr(server, "OUT_DIR", tmp_path / "received_wms_payloads")
    monkeypatch.setattr(server, "DATA_DIR", tmp_path / "data")
    (tmp_path / "received_wms_payloads").mkdir(exist_ok=True)
    (tmp_path / "data").mkdir(exist_ok=True)
    return TestClient(server.app)
