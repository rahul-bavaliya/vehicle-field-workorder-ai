"""FastAPI app factory. Run with:  uvicorn app.main:app --reload"""
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.access import require_access_code
from app.api.call_routes import router as call_router
from app.api.live_routes import router as live_router
from app.api.routes import router
from app.config import Settings, get_settings
from app.services.calls import CallService
from app.services.live import LiveSessionService
from app.services.workorders import WorkorderService


def cors_origins() -> list[str]:
    """VFW_CORS_ORIGINS: comma-separated origins allowed to call the API from a browser.
    Defaults to "*" for the demo; set it to your real front-end origin(s) in any shared deployment."""
    raw = os.getenv("VFW_CORS_ORIGINS", "*")
    return [o.strip() for o in raw.split(",") if o.strip()] or ["*"]


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    for folder in (settings.workorders_dir, settings.assets_dir, settings.media_dir, settings.payloads_dir,
                   settings.live_dir, settings.calls_dir):
        folder.mkdir(parents=True, exist_ok=True)

    app = FastAPI(title="Vehicle Field Work Order AI")
    # Added first so it runs inside CORS: a 401 still carries the CORS headers.
    app.middleware("http")(require_access_code)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins(),
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.settings = settings
    app.state.workorders = WorkorderService(settings)
    app.state.live = LiveSessionService(settings.data_dir, app.state.workorders)
    app.state.calls = CallService(settings.data_dir, app.state.workorders)
    app.include_router(router)
    app.include_router(live_router)
    app.include_router(call_router)
    return app


app = create_app()
