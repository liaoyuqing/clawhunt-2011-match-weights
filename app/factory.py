"""Application factory.

The engine is built once at start up from MATCH_DATABASE_URL; tests inject their
own engine so every case runs against a dedicated PostgreSQL schema.
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import scoring
from .api import router
from .config import Settings, settings_from_env, validate_identity_settings
from .db import make_engine, make_session_factory, url_from_env
from .errors import ServiceError

APP_TITLE = "Member space match weighting"
APP_VERSION = "1.0.0"


def create_app(settings: Settings | None = None, engine=None) -> FastAPI:
    resolved = validate_identity_settings(settings or settings_from_env())
    app = FastAPI(title=APP_TITLE, version=APP_VERSION)
    if engine is None:
        engine = make_engine(url_from_env())
    app.state.settings = resolved
    app.state.engine = engine
    app.state.session_factory = make_session_factory(engine)
    app.include_router(router)

    @app.exception_handler(ServiceError)
    async def _service_error(request: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.payload())

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "app": "match-weights", "algo_version": scoring.ALGO_VERSION}

    return app
