"""FastAPI app factory. Run with:  uvicorn app.main:app --reload"""
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router
from app.config import Settings, get_settings
from app.services.workorders import WorkorderService


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    for folder in (settings.workorders_dir, settings.assets_dir, settings.media_dir, settings.payloads_dir):
        folder.mkdir(parents=True, exist_ok=True)

    app = FastAPI(title="Vehicle Field Work Order AI")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.settings = settings
    app.state.workorders = WorkorderService(settings)
    app.include_router(router)
    return app


app = create_app()
