"""FastAPI routes for the BaroGroove Data Viz Dashboard & Gemini Live 2.5 QnA Agent."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from backend.app.config import get_settings
from backend.app.dataviz.engine import (
    DataVizDashboardResponse,
    DataVizQnARequest,
    DataVizQnAResponse,
    get_dataviz_engine,
)
from backend.app.firebase.auth import current_user_optional
from backend.app.identity import ANONYMOUS_USER_ID

router = APIRouter(prefix="/api/dataviz", tags=["dataviz"])

_engine = get_dataviz_engine()


def _is_local_or_test(request: Request | None = None) -> bool:
    try:
        if request is not None:
            app_settings = getattr(getattr(getattr(request, "app", None), "state", None), "settings", None)
            if app_settings is not None:
                env = str(getattr(app_settings, "environment", "prod") or "prod").strip().lower()
                return env in ("local", "test")
        env = str(getattr(get_settings(), "environment", "prod") or "prod").strip().lower()
    except Exception:
        return False
    return env in ("local", "test")


async def _resolve_uid(request: Request) -> str:
    """Return the authenticated caller's uid, or fail closed outside local/test.

    TENANCY & PERIMETER. In local/test mode, signed-out callers map to the
    reserved ``ANONYMOUS_USER_ID`` scope so offline harnesses work without
    credentials. In non-local environments (``prod``, ``dev``), unauthenticated
    callers are refused with 401 so they neither read corpus analytics nor
    burn Vertex AI / Gemini quota.
    """
    user = await current_user_optional(request)
    if user and user.uid:
        return user.uid
    if _is_local_or_test(request):
        return ANONYMOUS_USER_ID
    raise HTTPException(
        status_code=401,
        detail="Authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )


@router.get(
    "/dashboard",
    response_model=DataVizDashboardResponse,
    summary="Get aggregated BaroGroove Sonic Almanac telemetry and atmospheric correlation charts",
)
async def dataviz_dashboard(request: Request) -> DataVizDashboardResponse:
    uid = await _resolve_uid(request)
    return await run_in_threadpool(_engine.get_dashboard, user_id=uid)


@router.post(
    "/qna",
    response_model=DataVizQnAResponse,
    summary="Ask the Gemini 4 Neon Data Viz QnA Agent a question about your sonic telemetry",
)
async def dataviz_qna(
    request: Request,
    payload: DataVizQnARequest,
) -> DataVizQnAResponse:
    uid = await _resolve_uid(request)
    return await _engine.answer_question(req=payload, user_id=uid)
