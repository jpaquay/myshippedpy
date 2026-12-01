"""Shared Gemini 4 Hydrogen & Gemini 4 Neon Vertex AI client, routing, and guardrails.

Centralizes BAROGROOVE's Gemini 4 integration so every surface (Live Forge Advisor,
DataViz QnA, Almanac analytics, and AI Observability) follows identical contracts:

1. **Tiered Dual-Model Routing**:
   - ``gemini-4-hydrogen`` (fast lane, default ``thinkingLevel="low"``): interactive
     voice/tap Forge requests, quick vibe shifts, and world street-art teleports.
   - ``gemini-4-neon`` (frontier analytical lane, default ``thinkingLevel="medium"``
     with ``"high"`` escalation): Sonic Almanac & BigQuery DataViz QnA, multi-factor
     atmospheric correlations, and complex multi-constraint curation, with automatic
     failover to ``gemini-4-hydrogen`` before deterministic semantic fallback.
2. **Gemini 4 API Contract Compliance**:
   - Strips deprecated sampling fields (``temperature``, ``top_p``, ``top_k``,
     ``candidate_count``).
   - Sends ``thinkingConfig: {"thinkingLevel": ...}`` and explicit ``responseSchema``
     with ``maxOutputTokens: 8192`` so thinking + JSON decode share headroom safely.
   - Filters out ``{"thought": True}`` parts before ``json.loads()`` while preserving
     ``thoughtsTokenCount`` and ``cachedContentTokenCount`` for AI Observability.
3. **Pooled Keep-Alive HTTP & Security Guardrails**:
   - Reuses a module-pooled ``httpx.Client`` across turns instead of paying a fresh
     TCP + TLS handshake on every mobile request.
   - Enforces strict base64 audio byte caps, MIME allowlists, prompt length bounds,
     and untrusted scrobble/catalog prompt-injection sanitization.
"""

from __future__ import annotations

import atexit
from dataclasses import dataclass
import json
import logging
import re
import threading
from typing import Any, Literal

from fastapi import HTTPException
import httpx

from .config import Settings, get_settings
from .errors import BarogrooveError

logger = logging.getLogger("barogroove.gemini")

GEMINI_FAST_MODEL_DEFAULT = "gemini-4-hydrogen"
GEMINI_DEEP_MODEL_DEFAULT = "gemini-4-neon"

ThinkingLevel = Literal["low", "medium", "high", "xhigh"]
VALID_THINKING_LEVELS: frozenset[str] = frozenset({"low", "medium", "high", "xhigh"})

# ~4.2 MB raw audio encoded in base64 (4/3 expansion). Prevents mobile OOM/DoS.
MAX_AUDIO_BASE64_CHARS: int = 5_600_000
MAX_ADVISOR_PROMPT_CHARS: int = 4_000
MAX_DATAVIZ_QUESTION_CHARS: int = 1_000
MAX_CONVERSATION_CONTEXT_TURNS: int = 12

ALLOWED_AUDIO_MIMES: frozenset[str] = frozenset(
    {
        "audio/webm",
        "audio/wav",
        "audio/x-wav",
        "audio/wave",
        "audio/ogg",
        "audio/mp4",
        "audio/m4a",
        "audio/x-m4a",
        "audio/mp4a-latm",
        "audio/mpeg",
        "audio/mp3",
        "audio/aac",
        "audio/flac",
    }
)

_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=\s_-]+$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_INJECTION_PATTERNS_RE = re.compile(
    r"(?i)(\bignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?\b"
    r"|\bsystem\s*prompt\s*:"
    r"|\bdeveloper\s*instruction\s*:"
    r"|\byou\s+are\s+now\b"
    r"|<\s*/?\s*(?:system|instruction|prompt|tool_call)\s*>)"
)
_ANALYTICAL_ADVISOR_RE = re.compile(
    r"(?i)\b(compare|contrast|correlat\w*|analy[sz]e|versus|\bvs\.?\b|counter-program\w*|"
    r"across\s+(?:decades|cities|seasons|timezones|fronts)|barometric\s+delta|"
    r"evolution|historical|multi-step|explain\s+why)\b"
)
_DEEP_CORRELATION_QNA_RE = re.compile(
    r"(?i)\b(compare|contrast|correlat\w*|regression|across\s+all|versus|\bvs\.?\b|"
    r"multi|decade.*pressure|solar.*bpm|shift.*between)\b"
)

ADVISOR_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "transcript": {"type": "STRING"},
        "geocache_id": {"type": "STRING"},
        "theme_id": {"type": "STRING"},
        "genre_id": {"type": "STRING"},
        "scrobble_ids": {"type": "ARRAY", "items": {"type": "STRING"}},
        "should_forge": {"type": "BOOLEAN"},
        "spoken_summary": {"type": "STRING"},
        "reply_text": {"type": "STRING"},
    },
    "required": [
        "geocache_id",
        "theme_id",
        "genre_id",
        "should_forge",
        "spoken_summary",
        "reply_text",
    ],
}

DATAVIZ_QNA_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "answer_text": {"type": "STRING"},
        "spoken_summary": {"type": "STRING"},
        "highlight_section": {
            "type": "STRING",
            "enum": ["pressure_vs_bpm", "weather_affinity", "hourly_solar", "decade_dna"],
        },
        "key_metric_badge": {"type": "STRING"},
        "suggested_followups": {"type": "ARRAY", "items": {"type": "STRING"}},
        "matching_scrobble_ids": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": [
        "answer_text",
        "spoken_summary",
        "highlight_section",
        "key_metric_badge",
        "suggested_followups",
    ],
}


@dataclass(frozen=True, slots=True)
class ModelRoute:
    """Resolved Gemini 4 routing decision for a single turn."""

    primary_model: str
    primary_thinking: ThinkingLevel
    fallback_model: str | None
    fallback_thinking: ThinkingLevel
    tier: Literal["hydrogen", "neon"]


_CLIENT_LOCK = threading.Lock()
_SYNC_CLIENT: httpx.Client | None = None


def get_vertex_sync_client(timeout_s: float = 25.0) -> httpx.Client:
    """Return a shared, connection-pooled httpx.Client for Vertex AI REST calls."""
    global _SYNC_CLIENT
    with _CLIENT_LOCK:
        if _SYNC_CLIENT is None or _SYNC_CLIENT.is_closed:
            _SYNC_CLIENT = httpx.Client(
                timeout=httpx.Timeout(timeout_s, connect=4.0),
                limits=httpx.Limits(
                    max_keepalive_connections=20,
                    max_connections=50,
                    keepalive_expiry=30.0,
                ),
            )
        return _SYNC_CLIENT


def close_vertex_sync_client() -> None:
    """Close the pooled synchronous Vertex AI HTTP client cleanly."""
    global _SYNC_CLIENT
    with _CLIENT_LOCK:
        client, _SYNC_CLIENT = _SYNC_CLIENT, None
    if client is not None and not client.is_closed:
        try:
            client.close()
        except Exception:  # pragma: no cover
            pass


atexit.register(close_vertex_sync_client)


def normalize_thinking_level(level: str | None, default: ThinkingLevel = "low") -> ThinkingLevel:
    """Normalize a thinking level to one of Gemini 4's four valid levels."""
    cleaned = str(level or default).strip().lower()
    if cleaned in VALID_THINKING_LEVELS:
        return cleaned  # type: ignore[return-value]
    return default


def sanitize_untrusted_text(value: str | None, *, max_len: int = 160) -> str:
    """Sanitize untrusted scrobble, artist, album, tag, or turn text for prompt inclusion."""
    if not value:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(value))
    cleaned = cleaned.replace("```", "'").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = _INJECTION_PATTERNS_RE.sub("[filtered]", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def validate_advisor_inputs(
    prompt: str | None,
    audio_base64: str | None,
    audio_mime_type: str | None,
) -> tuple[str | None, str | None, str]:
    """Validate and normalize Advisor text and audio inputs before model execution."""
    clean_prompt: str | None = None
    if prompt is not None:
        stripped = _CONTROL_CHARS_RE.sub("", prompt).strip()
        if len(stripped) > MAX_ADVISOR_PROMPT_CHARS:
            raise BarogrooveError(
                f"Advisor prompt exceeds maximum length of {MAX_ADVISOR_PROMPT_CHARS} characters."
            )
        clean_prompt = stripped or None

    raw_mime = str(audio_mime_type or "audio/webm").strip().lower()
    base_mime = raw_mime.split(";", 1)[0].strip() or "audio/webm"

    clean_audio: str | None = None
    if audio_base64 is not None and str(audio_base64).strip():
        audio_str = str(audio_base64).strip()
        if audio_str.startswith("data:") and "," in audio_str:
            header, audio_str = audio_str.split(",", 1)
            header_mime = header[5:].split(";", 1)[0].strip().lower()
            if header_mime:
                base_mime = header_mime
        if len(audio_str) > MAX_AUDIO_BASE64_CHARS:
            raise HTTPException(
                status_code=413,
                detail=f"Audio payload exceeds maximum size ({MAX_AUDIO_BASE64_CHARS} base64 chars).",
            )
        if base_mime not in ALLOWED_AUDIO_MIMES:
            raise BarogrooveError(f"Unsupported audio MIME type: {base_mime!r}.")
        if not _BASE64_RE.match(audio_str):
            raise BarogrooveError("Audio payload contains invalid base64 characters.")
        clean_audio = re.sub(r"\s+", "", audio_str)

    return clean_prompt, clean_audio, base_mime


def validate_dataviz_question(question: str | None) -> str:
    """Validate and clean a DataViz / Almanac natural-language question."""
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(question or "")).strip()
    if not cleaned:
        raise BarogrooveError("Question must not be empty.")
    if len(cleaned) > MAX_DATAVIZ_QUESTION_CHARS:
        raise BarogrooveError(
            f"Question exceeds maximum length of {MAX_DATAVIZ_QUESTION_CHARS} characters."
        )
    return cleaned


def select_advisor_route(
    prompt: str | None,
    *,
    has_audio: bool = False,
    history_turns: int = 0,
    settings: Settings | None = None,
) -> ModelRoute:
    """Choose Gemini 4 Hydrogen (fast) vs Gemini 4 Neon (deep synthesis) for Advisor turns."""
    s = settings or get_settings()
    fast_model = str(getattr(s, "gemini_fast_model", GEMINI_FAST_MODEL_DEFAULT) or GEMINI_FAST_MODEL_DEFAULT)
    deep_model = str(getattr(s, "gemini_deep_model", GEMINI_DEEP_MODEL_DEFAULT) or GEMINI_DEEP_MODEL_DEFAULT)
    fast_thinking = normalize_thinking_level(getattr(s, "gemini_fast_thinking_level", "low"), "low")
    deep_thinking = normalize_thinking_level(getattr(s, "gemini_deep_thinking_level", "medium"), "medium")

    text = (prompt or "").strip()
    needs_deep_neon = (
        not has_audio
        and bool(text)
        and (
            bool(_ANALYTICAL_ADVISOR_RE.search(text))
            or (len(text) >= 200 and ("," in text or " and " in text.lower()))
            or (history_turns >= 4 and len(text) >= 120)
        )
    )
    if needs_deep_neon:
        fallback = fast_model if fast_model != deep_model else None
        return ModelRoute(
            primary_model=deep_model,
            primary_thinking=deep_thinking,
            fallback_model=fallback,
            fallback_thinking=fast_thinking,
            tier="neon",
        )
    return ModelRoute(
        primary_model=fast_model,
        primary_thinking=fast_thinking,
        fallback_model=None,
        fallback_thinking=fast_thinking,
        tier="hydrogen",
    )


def select_dataviz_route(
    question: str,
    *,
    settings: Settings | None = None,
) -> ModelRoute:
    """Route DataViz telemetry QnA to Gemini 4 Neon with automatic Hydrogen fallback."""
    s = settings or get_settings()
    fast_model = str(getattr(s, "gemini_fast_model", GEMINI_FAST_MODEL_DEFAULT) or GEMINI_FAST_MODEL_DEFAULT)
    deep_model = str(getattr(s, "gemini_deep_model", GEMINI_DEEP_MODEL_DEFAULT) or GEMINI_DEEP_MODEL_DEFAULT)
    fast_thinking = normalize_thinking_level(getattr(s, "gemini_fast_thinking_level", "low"), "low")
    base_deep = normalize_thinking_level(getattr(s, "gemini_deep_thinking_level", "medium"), "medium")

    primary_thinking: ThinkingLevel = base_deep
    if base_deep == "medium" and _DEEP_CORRELATION_QNA_RE.search(question or ""):
        primary_thinking = "high"

    fallback = fast_model if fast_model != deep_model else None
    return ModelRoute(
        primary_model=deep_model,
        primary_thinking=primary_thinking,
        fallback_model=fallback,
        fallback_thinking=fast_thinking,
        tier="neon",
    )


def build_vertex_generate_content_url(
    project_id: str,
    model: str,
    location: str = "global",
) -> str:
    """Construct the Vertex AI REST generateContent endpoint for global or regional locations."""
    loc = str(location or "global").strip().lower()
    if loc == "global":
        return (
            f"https://aiplatform.googleapis.com/v1/projects/{project_id}"
            f"/locations/global/publishers/google/models/{model}:generateContent"
        )
    return (
        f"https://{loc}-aiplatform.googleapis.com/v1/projects/{project_id}"
        f"/locations/{loc}/publishers/google/models/{model}:generateContent"
    )


def candidate_vertex_locations(settings: Settings | None = None) -> list[str]:
    """Ordered Vertex AI locations to try (primary configured location, then regional/global peer)."""
    s = settings or get_settings()
    primary = str(getattr(s, "vertex_ai_location", "global") or "global").strip().lower()
    regional = str(getattr(s, "gcp_region", "europe-west1") or "europe-west1").strip().lower()
    locations = [primary]
    for alt in (regional, "global"):
        if alt and alt not in locations:
            locations.append(alt)
    return locations


def build_gemini4_generation_config(
    *,
    thinking_level: ThinkingLevel,
    response_schema: dict[str, Any] | None = None,
    max_output_tokens: int = 8192,
) -> dict[str, Any]:
    """Build a Gemini 4 compliant generationConfig (no deprecated sampling fields)."""
    cfg: dict[str, Any] = {
        "responseMimeType": "application/json",
        "maxOutputTokens": max_output_tokens,
        "thinkingConfig": {
            "thinkingLevel": normalize_thinking_level(thinking_level),
        },
    }
    if response_schema is not None:
        cfg["responseSchema"] = response_schema
    return cfg


def extract_gemini4_json_response(
    data: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    """Extract structured JSON from a Gemini 4 response, skipping thought parts."""
    usage_meta = data.get("usageMetadata") or {}
    candidates = data.get("candidates") or []
    if not candidates:
        return None, usage_meta, ""

    raw_parts = candidates[0].get("content", {}).get("parts", [])
    if not raw_parts:
        return None, usage_meta, ""

    # Gemini 4 thinking models emit {"thought": True, "text": "..."} parts before
    # the structured JSON answer part. Filter thought parts strictly.
    answer_texts: list[str] = []
    for part in raw_parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought") is True:
            continue
        txt = part.get("text")
        if isinstance(txt, str) and txt.strip():
            answer_texts.append(txt.strip())

    if not answer_texts:
        return None, usage_meta, ""

    raw_text = "\n".join(answer_texts).strip()
    cleaned = raw_text
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        return None, usage_meta, raw_text
    return parsed, usage_meta, raw_text


def call_vertex_gemini4_json(
    *,
    system_instruction: str,
    user_parts: list[dict[str, Any]],
    token: str,
    project_id: str,
    route: ModelRoute,
    response_schema: dict[str, Any] | None = None,
    timeout_s: float = 25.0,
    settings: Settings | None = None,
) -> dict[str, Any] | None:
    """Execute a Gemini 4 structured JSON call with location + model-tier failover."""
    s = settings or get_settings()
    locations = candidate_vertex_locations(s)
    attempts: list[tuple[str, ThinkingLevel]] = [(route.primary_model, route.primary_thinking)]
    if route.fallback_model:
        attempts.append((route.fallback_model, route.fallback_thinking))

    client = get_vertex_sync_client(timeout_s=timeout_s)

    for model_name, thinking_level in attempts:
        payload = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": user_parts}],
            "generationConfig": build_gemini4_generation_config(
                thinking_level=thinking_level,
                response_schema=response_schema,
            ),
        }
        for loc in locations:
            url = build_vertex_generate_content_url(project_id, model_name, loc)
            try:
                resp = client.post(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    json=payload,
                    timeout=timeout_s,
                )
                if resp.status_code != 200:
                    logger.warning(
                        "Vertex AI %s (%s) returned status %s: %s",
                        model_name,
                        loc,
                        resp.status_code,
                        resp.text[:240],
                    )
                    # Try alternate location on 404; move to fallback model on 429/5xx
                    if resp.status_code == 404:
                        continue
                    break

                data = resp.json()
                parsed, usage_meta, raw_text = extract_gemini4_json_response(data)
                if parsed is None:
                    logger.warning("Vertex AI %s (%s) returned empty non-thought JSON.", model_name, loc)
                    break

                parsed["model_used"] = f"{model_name} (vertex-ai)"
                parsed["_resolved_model"] = model_name
                parsed["_thinking_level"] = thinking_level
                parsed["_vertex_location"] = loc
                parsed["_usage_metadata"] = usage_meta
                parsed["_raw_text"] = raw_text
                parsed["_http_status"] = resp.status_code
                return parsed
            except Exception as exc:
                logger.warning(
                    "Vertex AI %s (%s) call failed (%s); trying next fallback.",
                    model_name,
                    loc,
                    exc,
                )
                break

    return None
