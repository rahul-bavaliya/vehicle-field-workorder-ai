"""Kept so the old run command still works: uvicorn wms_mock_server:app
The application lives in the app/ package (see app/main.py)."""
from app.main import app

__all__ = ["app"]
