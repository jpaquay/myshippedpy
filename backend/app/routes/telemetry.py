"""REST API surface for BaroGroove AI Observability & Telemetry (`/api/telemetry` & `/api/observability`).

Exposes inspection, filtering, and CRUD endpoints for:
- AI Trajectories (`GET /trajectories`, `GET /trajectories/{trajectory_id}`)
- User Sessions (`GET /sessions`, `GET /sessions/{session_id}`)
- Multi-Turn Conversations (`GET /conversations`, `GET /conversations/{conversation_id}`)
- Semantic User Memories (`GET /memories`, `POST /memories`, `DELETE /memories/{memory_id}`)
- Live Telemetry Summary Metrics (`GET /summary`)

Security & Tenancy:
- In ``local`` / ``test`` environments, unauthenticated offline test harnesses
  retain read/write observability access for deterministic fixture sweeps.
- Outside ``local`` / ``test`` (``prod``, ``dev``), every endpoint requires a
  verified principal via ``current_user_optional`` / ``request.state``, rejects
  ``X-Barogroove-User`` spoofing, and scopes all reads, writes, and deletes
  strictly to the authenticated caller's ``uid``.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request

from ..firebase.auth import AuthUser, current_user_optional
from ..telemetry.models import MemoryCreateRequest, MemoryRecord
from ..telemetry.store import get_telemetry_store

logger = logging.getLogger("barogroove.routes.telemetry")

router = APIRouter(tags=["telemetry"])


def _env_name(request: Request | None = None) -> str:
    try:
        if request is not None:
            app_settings = getattr(getattr(getattr(request, "app", None), "state", None), "settings", None)
            if app_settings is not None:
                return str(getattr(app_settings, "environment", "prod") or "prod").strip().lower()
        from ..config import get_settings  # noqa: PLC0415

        return str(getattr(get_settings(), "environment", "prod") or "prod").strip().lower()
    except Exception:
        return "prod"


def _is_local_or_test(request: Request | None = None) -> bool:
    return _env_name(request) in ("local", "test")


def _resolve_telemetry_caller(
    request: Request,
    user: AuthUser | None = Depends(current_user_optional),
    x_barogroove_user: str | None = Header(default=None, alias="X-Barogroove-User"),
) -> str | None:
    """Return verified caller uid in prod/dev (401 if absent), or optional uid in local/test."""
    if user is not None and user.uid:
        return user.uid

    state = getattr(request, "state", None)
    if state is not None:
        for attr in ("user_id", "uid", "user"):
            val = getattr(state, attr, None)
            if isinstance(val, AuthUser) and val.uid:
                return val.uid
            if isinstance(val, str) and val.strip():
                return val.strip()

    env_name = _env_name(request)
    is_local = env_name in ("local", "test")
    if x_barogroove_user:
        candidate = x_barogroove_user.strip()
        if is_local and candidate:
            return candidate
        logger.warning(
            "Rejected X-Barogroove-User header on telemetry route in non-local environment (%s)",
            env_name,
        )

    if is_local:
        return None

    raise HTTPException(
        status_code=401,
        detail="Authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _scoped_user_filter(
    requested_user_id: str | None, caller_uid: str | None, request: Request | None = None
) -> str | None:
    """Enforce strict self-only tenant filtering outside local/test."""
    if _is_local_or_test(request):
        return requested_user_id if requested_user_id is not None else caller_uid
    assert caller_uid is not None
    if requested_user_id is not None and requested_user_id != caller_uid:
        raise HTTPException(status_code=403, detail="Cross-tenant telemetry access denied")
    return caller_uid


@router.get("/trajectories", summary="List and filter AI trajectories")
async def list_trajectories(
    request: Request,
    user_id: str | None = Query(default=None, description="Filter by user ID"),
    surface: str | None = Query(
        default=None, description="Filter by surface (advisor, dataviz, forge, a2ui, mcp)"
    ),
    session_id: str | None = Query(default=None, description="Filter by session ID"),
    conversation_id: str | None = Query(default=None, description="Filter by conversation ID"),
    model_path: str | None = Query(default=None, description="Filter by execution path alias"),
    execution_path: str | None = Query(
        default=None,
        description="Filter by execution path (vertex-ai, semantic-fallback, deterministic-fallback)",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    caller_uid: str | None = Depends(_resolve_telemetry_caller),
) -> dict[str, Any]:
    effective_uid = _scoped_user_filter(user_id, caller_uid, request=request)
    store = get_telemetry_store()
    items, total = store.list_trajectories(
        user_id=effective_uid,
        surface=surface,
        session_id=session_id,
        conversation_id=conversation_id,
        model_path=model_path,
        execution_path=execution_path,
        limit=limit,
        offset=offset,
    )
    serialized = [t.model_dump(mode="json") for t in items]
    return {
        "count": total,
        "trajectories": serialized,
        "items": serialized,
    }


@router.get("/trajectories/{trajectory_id}", summary="Get a single AI trajectory by ID")
async def get_trajectory_detail(
    trajectory_id: str,
    request: Request,
    caller_uid: str | None = Depends(_resolve_telemetry_caller),
) -> dict[str, Any]:
    store = get_telemetry_store()
    traj = store.get_trajectory(trajectory_id)
    if traj is None or (not _is_local_or_test(request) and traj.user_id != caller_uid):
        raise HTTPException(status_code=404, detail=f"Trajectory '{trajectory_id}' not found")
    return traj.model_dump(mode="json")


@router.get("/sessions", summary="List active and historical AI user sessions")
async def list_sessions(
    request: Request,
    user_id: str | None = Query(default=None, description="Filter by user ID"),
    surface: str | None = Query(default=None, description="Filter by client surface"),
    active_only: bool = Query(default=False, description="Only sessions with turn_count > 0"),
    limit: int = Query(default=50, ge=1, le=200),
    caller_uid: str | None = Depends(_resolve_telemetry_caller),
) -> dict[str, Any]:
    effective_uid = _scoped_user_filter(user_id, caller_uid, request=request)
    store = get_telemetry_store()
    items, total = store.list_sessions(
        user_id=effective_uid,
        surface=surface,
        active_only=active_only,
        limit=limit,
    )
    serialized = [s.model_dump(mode="json") for s in items]
    return {
        "count": total,
        "sessions": serialized,
        "items": serialized,
    }


@router.get("/sessions/{session_id}", summary="Get a single AI user session by ID")
async def get_session_detail(
    session_id: str,
    request: Request,
    caller_uid: str | None = Depends(_resolve_telemetry_caller),
) -> dict[str, Any]:
    store = get_telemetry_store()
    sess = store.get_session(session_id)
    if sess is None or (not _is_local_or_test(request) and sess.user_id != caller_uid):
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
    return sess.model_dump(mode="json")


@router.get("/conversations", summary="List multi-turn AI conversation threads")
async def list_conversations(
    request: Request,
    user_id: str | None = Query(default=None, description="Filter by user ID"),
    session_id: str | None = Query(default=None, description="Filter by session ID"),
    limit: int = Query(default=50, ge=1, le=200),
    caller_uid: str | None = Depends(_resolve_telemetry_caller),
) -> dict[str, Any]:
    effective_uid = _scoped_user_filter(user_id, caller_uid, request=request)
    store = get_telemetry_store()
    items, total = store.list_conversations(
        user_id=effective_uid,
        session_id=session_id,
        limit=limit,
    )
    serialized = [c.model_dump(mode="json") for c in items]
    return {
        "count": total,
        "conversations": serialized,
        "items": serialized,
    }


@router.get("/conversations/{conversation_id}", summary="Get a single conversation thread with all turns")
async def get_conversation_detail(
    conversation_id: str,
    request: Request,
    caller_uid: str | None = Depends(_resolve_telemetry_caller),
) -> dict[str, Any]:
    store = get_telemetry_store()
    conv = store.get_conversation(conversation_id)
    if conv is None or (not _is_local_or_test(request) and conv.user_id != caller_uid):
        raise HTTPException(status_code=404, detail=f"Conversation '{conversation_id}' not found")
    return conv.model_dump(mode="json")


@router.get("/memories", summary="List and search extracted user semantic memories")
async def list_memories(
    request: Request,
    user_id: str | None = Query(default=None, description="Filter by user ID"),
    tag: str | None = Query(default=None, description="Filter by memory tag"),
    category: str | None = Query(default=None, description="Filter by memory category"),
    q: str | None = Query(default=None, description="Search query in content, subject, or tags"),
    search: str | None = Query(default=None, description="Alias for search query q"),
    min_confidence: float | None = Query(default=None, ge=0.0, le=1.0),
    limit: int = Query(default=50, ge=1, le=200),
    caller_uid: str | None = Depends(_resolve_telemetry_caller),
) -> dict[str, Any]:
    effective_uid = _scoped_user_filter(user_id, caller_uid, request=request)
    store = get_telemetry_store()
    items, total = store.list_memories(
        user_id=effective_uid,
        tag=tag,
        category=category,
        q=q,
        search=search,
        min_confidence=min_confidence,
        limit=limit,
    )
    serialized = [m.model_dump(mode="json") for m in items]
    return {
        "count": total,
        "memories": serialized,
        "items": serialized,
    }


@router.post("/memories", summary="Create or reinforce a semantic user memory")
async def create_memory(
    body: MemoryCreateRequest,
    request: Request,
    caller_uid: str | None = Depends(_resolve_telemetry_caller),
) -> dict[str, Any]:
    if not _is_local_or_test(request) and body.user_id != caller_uid:
        raise HTTPException(status_code=403, detail="Cross-tenant memory write denied")
    store = get_telemetry_store()
    mem = MemoryRecord(
        memory_id=f"mem_{uuid.uuid4().hex[:12]}",
        # TENANCY (audit finding 8). Was ``body.user_id or "demo"``. The field
        # is required on the wire now, so a client that does not say whose
        # memory this is gets a 422 instead of silently writing into the demo
        # tenant. In prod/dev, it must additionally match the verified caller.
        user_id=body.user_id,
        conversation_id=body.conversation_id,
        trajectory_id=body.trajectory_id,
        source_type="manual",
        category=body.category or "musical_preference",
        subject=body.subject or "",
        content=body.content,
        sentiment=body.sentiment or "positive",
        confidence=body.confidence,
        tags=body.tags or [],
    )
    stored = store.upsert_memory_sync(mem)
    return stored.model_dump(mode="json")


@router.delete("/memories/{memory_id}", summary="Delete a semantic user memory by ID")
async def delete_memory(
    memory_id: str,
    request: Request,
    caller_uid: str | None = Depends(_resolve_telemetry_caller),
) -> dict[str, Any]:
    store = get_telemetry_store()
    existing = store.get_memory(memory_id)
    if existing is None or (not _is_local_or_test(request) and existing.user_id != caller_uid):
        raise HTTPException(status_code=404, detail=f"Memory '{memory_id}' not found")
    deleted = store.delete_memory(memory_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Memory '{memory_id}' not found")
    return {"deleted": True, "memory_id": memory_id}


@router.get("/summary", summary="Aggregate telemetry counters, token usage, and surface distribution")
async def get_telemetry_summary(
    request: Request,
    user_id: str | None = Query(default=None, description="Optional user ID filter"),
    caller_uid: str | None = Depends(_resolve_telemetry_caller),
) -> dict[str, Any]:
    effective_uid = _scoped_user_filter(user_id, caller_uid, request=request)
    store = get_telemetry_store()
    summary = store.get_summary(user_id=effective_uid)
    return summary.model_dump(mode="json")
