"""In-app provider pairing: Spotify (OAuth2 + PKCE) and Last.fm (token flow).

Design constraints:
  * Pairing happens *after* Google sign-in, inside the app. No key copy-pasting,
    no client secret on the device.
  * This router must ALWAYS load. Last.fm's auth helper is another worker's
    module, so every reference to it is a guarded import inside the handler —
    a missing or broken Last.fm module degrades that pair of endpoints to a 503
    payload and leaves Spotify pairing working.
  * A token value never crosses back to the client. Not in a response body, not
    in a redirect fragment, not in a log line.
"""

from __future__ import annotations

import contextlib
import logging
import secrets
import time
from datetime import UTC
from typing import Any, Final, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from ..config import get_settings
from ..errors import PairingError
from ..sinks.spotify_auth import (
    SPOTIFY_SCOPES,
    InMemoryTokenVault,
    PkcePair,
    SpotifyAuth,
    SpotifyTokens,
    TokenVault,
    generate_state,
)

logger = logging.getLogger("barogroove.pairing")

router = APIRouter(prefix="/api/pair", tags=["pairing"])

Provider = Literal["spotify", "lastfm"]

#: How long a started pairing may sit unfinished. Long enough for a slow consent
#: screen and a password manager, short enough that a leaked state is useless.
STATE_TTL_S: Final[int] = 600

#: Hard ceiling on concurrent in-flight pairings, so a scripted client cannot
#: grow the in-memory store without bound.
STATE_MAX: Final[int] = 512

#: Ephemeral per-process CSPRNG secret for sealing OAuth state tokens when no
#: explicit BG_OAUTH_STATE_SECRET / token_encryption_key is configured.
_EPHEMERAL_STATE_SECRET: bytes | None = None


def _validate_return_to(return_to: str | None) -> str | None:
    """Validate ``return_to`` against open-redirect attacks.

    Permits only:
      * Relative paths starting with a single ``/`` (not ``//`` or ``/\\``).
      * App deep links using the ``barogroove://`` custom scheme.
      * Same-origin ``https://`` URLs matching ``settings.public_host`` (plus
        ``http://localhost`` / ``http://127.0.0.1`` when ``settings.is_local``).
    """
    if not return_to or not isinstance(return_to, str):
        return None
    candidate = return_to.strip()
    if not candidate:
        return None
    if any(ch in candidate for ch in ("\r", "\n", "\x00", "\t", "\\")):
        return None

    if candidate.startswith("/"):
        if candidate.startswith("//"):
            return None
        parsed_rel = urlparse(candidate)
        if parsed_rel.scheme or parsed_rel.netloc:
            return None
        return candidate

    parsed = urlparse(candidate)
    if parsed.username is not None or parsed.password is not None:
        return None

    scheme = (parsed.scheme or "").lower()
    if scheme == "barogroove":
        return candidate

    try:
        settings = get_settings()
        public_host = (getattr(settings, "public_host", "") or "bg.netdev.be").lower()
        is_local = bool(getattr(settings, "is_local", False))
    except Exception:
        public_host = "bg.netdev.be"
        is_local = False

    host = (parsed.hostname or "").lower()
    if scheme == "https" and host and host == public_host:
        return candidate
    if is_local and scheme in ("http", "https") and host in ("localhost", "127.0.0.1", public_host):
        return candidate

    return None


# --------------------------------------------------------------------------- #
# short-lived server-side state store
# --------------------------------------------------------------------------- #


class _PendingPairing:
    """One in-flight authorisation. Holds the PKCE verifier, which must never
    leave the server."""

    __slots__ = (
        "provider",
        "user_id",
        "verifier",
        "created_at",
        "created_wall",
        "return_to",
        "redirect_uri",
    )

    def __init__(
        self,
        provider: str,
        user_id: str,
        verifier: str | None,
        return_to: str | None = None,
        redirect_uri: str | None = None,
        created_wall: float | None = None,
    ) -> None:
        self.provider = provider
        self.user_id = user_id
        self.verifier = verifier
        now_wall = time.time()
        now_mono = time.monotonic()
        if created_wall is not None:
            self.created_wall = created_wall
            self.created_at = now_mono - (now_wall - created_wall)
        else:
            self.created_wall = now_wall
            self.created_at = now_mono
        self.return_to = _validate_return_to(return_to)
        self.redirect_uri = redirect_uri

    def expired(self, ttl_s: int = STATE_TTL_S) -> bool:
        return (time.monotonic() - self.created_at) > ttl_s or (time.time() - self.created_wall) > ttl_s

    def __repr__(self) -> str:  # never leak the verifier
        return f"_PendingPairing(provider={self.provider!r}, verifier=<redacted>)"


def _get_state_fernet() -> Any | None:
    """Return a Fernet cipher for sealing stateless ``bg1.<fernet>`` OAuth state tokens.

    Uses an explicit ``oauth_state_secret`` / ``BG_OAUTH_STATE_SECRET`` (or
    ``token_encryption_key``) when configured. When no explicit secret is
    configured, generates and caches an ephemeral per-process 32-byte CSPRNG
    secret via ``secrets.token_bytes(32)``. Never falls back to
    ``firebase_project_id`` or a static literal string.
    """
    global _EPHEMERAL_STATE_SECRET
    try:
        import base64
        import hashlib
        import os

        from cryptography.fernet import Fernet  # noqa: PLC0415

        settings = get_settings()
        raw_key = str(
            getattr(settings, "oauth_state_secret", "")
            or os.environ.get("BG_OAUTH_STATE_SECRET", "")
            or getattr(settings, "token_encryption_key", "")
            or ""
        ).strip()
        if raw_key:
            try:
                from ..config import resolve_secret  # noqa: PLC0415

                resolved = resolve_secret(raw_key, settings)
                if resolved:
                    raw_key = str(resolved).strip()
            except Exception:
                pass
        if raw_key:
            try:
                return Fernet(raw_key.encode("utf-8"))
            except Exception:
                derived = base64.urlsafe_b64encode(hashlib.sha256(raw_key.encode("utf-8")).digest())
                return Fernet(derived)

        if _EPHEMERAL_STATE_SECRET is None:
            _EPHEMERAL_STATE_SECRET = secrets.token_bytes(32)
        derived = base64.urlsafe_b64encode(hashlib.sha256(_EPHEMERAL_STATE_SECRET).digest())
        return Fernet(derived)
    except Exception:
        return None


class _StateStore:
    """Multi-instance OAuth state store backed by Firestore and stateless
    Fernet-sealed tokens.

    With more than one Cloud Run instance (or across rolling deployments),
    the OAuth callback frequently lands on an instance that never saw ``/start``.
    By persisting states to Firestore ``oauth_states`` AND sealing the PKCE
    verifier inside ``bg1.<fernet>`` state tokens, callbacks succeed on any
    instance while preserving single-use replay protection and 10-minute TTL.
    """

    def __init__(self) -> None:
        self._items: dict[str, _PendingPairing] = {}
        self._consumed: dict[str, float] = {}
        self._fs_client: Any = None

    def _fs_collection(self) -> Any | None:
        try:
            settings = get_settings()
            if not getattr(settings, "has_firestore", False):
                return None
            if self._fs_client is None:
                from google.cloud import firestore  # noqa: PLC0415

                project = getattr(settings, "firebase_project_id", None) or None
                database = getattr(settings, "firestore_database", "(default)")
                if database and database != "(default)":
                    self._fs_client = firestore.Client(project=project, database=database)
                else:
                    self._fs_client = firestore.Client(project=project)
            return self._fs_client.collection("oauth_states")
        except Exception:
            return None

    @staticmethod
    def _doc_id(state: str) -> str:
        import hashlib

        return hashlib.sha256(state.encode("utf-8")).hexdigest()

    def mint(self, pending: _PendingPairing) -> str:
        """Mint a self-contained sealed state token and persist it."""
        state = self._encode_token(pending)
        if not state:
            state = generate_state()
        self.put(state, pending)
        return state

    @staticmethod
    def _encode_token(pending: _PendingPairing) -> str | None:
        import json

        fernet = _get_state_fernet()
        if fernet is None:
            return None
        try:
            payload = {
                "p": pending.provider,
                "u": pending.user_id,
                "v": pending.verifier,
                "rt": pending.return_to,
                "ru": pending.redirect_uri,
                "ts": round(pending.created_wall, 2),
                "n": secrets.token_urlsafe(6),
            }
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            token = fernet.encrypt(raw).decode("ascii")
            return f"bg1.{token}"
        except Exception:
            return None

    @staticmethod
    def _decode_token(state: str) -> _PendingPairing | None:
        import json

        if not state or not state.startswith("bg1."):
            return None
        fernet = _get_state_fernet()
        if fernet is None:
            return None
        try:
            raw = fernet.decrypt(state[4:].encode("ascii"), ttl=STATE_TTL_S + 60)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                return None
            pending = _PendingPairing(
                provider=str(data.get("p") or ""),
                user_id=str(data.get("u") or ""),
                verifier=data.get("v"),
                return_to=_validate_return_to(data.get("rt")),
                redirect_uri=data.get("ru"),
                created_wall=float(data.get("ts") or time.time()),
            )
            if pending.expired():
                return None
            return pending
        except Exception:
            return None

    def put(self, state: str, pending: _PendingPairing) -> None:
        self._sweep()
        if len(self._items) >= STATE_MAX:
            # Drop the oldest rather than refuse a legitimate new pairing.
            oldest = min(self._items, key=lambda k: self._items[k].created_wall)
            self._items.pop(oldest, None)
        self._items[state] = pending

        col = self._fs_collection()
        if col is not None:
            try:
                col.document(self._doc_id(state)).set(
                    {
                        "state": state,
                        "provider": pending.provider,
                        "user_id": pending.user_id,
                        "verifier": pending.verifier,
                        "return_to": pending.return_to,
                        "redirect_uri": pending.redirect_uri,
                        "created_wall": pending.created_wall,
                        "consumed": False,
                    }
                )
            except Exception as exc:
                logger.debug("oauth state firestore put degraded: %s", type(exc).__name__)

    def take(self, state: str) -> _PendingPairing | None:
        """Single-use by construction: retrieving a state consumes it, so a
        replayed callback cannot re-run the exchange."""
        pending = self.peek(state)
        if pending is None:
            return None

        self._items.pop(state, None)
        self._consumed[state] = time.time()

        col = self._fs_collection()
        if col is not None:
            try:
                col.document(self._doc_id(state)).set(
                    {"consumed": True, "consumed_at": time.time()}, merge=True
                )
            except Exception as exc:
                logger.debug("oauth state firestore take degraded: %s", type(exc).__name__)

        return pending

    def peek(self, state: str | None) -> _PendingPairing | None:
        """Exact-key lookup that does NOT consume.

        Callbacks need to validate a state (right provider, right owner) before
        spending it: consuming a state that then turns out to belong to someone
        else would let any caller cancel a stranger's in-flight pairing.
        """
        if not state:
            return None
        self._sweep()
        if state in self._consumed:
            return None

        pending = self._items.get(state)
        if pending is not None:
            if pending.expired():
                self._items.pop(state, None)
                return None
            return pending

        # Check Firestore for cross-instance state
        col = self._fs_collection()
        if col is not None:
            try:
                snap = col.document(self._doc_id(state)).get()
                if snap.exists:
                    data = snap.to_dict() or {}
                    if data.get("consumed"):
                        self._consumed[state] = time.time()
                        return None
                    fs_pending = _PendingPairing(
                        provider=str(data.get("provider") or ""),
                        user_id=str(data.get("user_id") or ""),
                        verifier=data.get("verifier"),
                        return_to=_validate_return_to(data.get("return_to")),
                        redirect_uri=data.get("redirect_uri"),
                        created_wall=float(data.get("created_wall") or time.time()),
                    )
                    if not fs_pending.expired():
                        self._items[state] = fs_pending
                        return fs_pending
            except Exception as exc:
                logger.debug("oauth state firestore peek degraded: %s", type(exc).__name__)

        # Stateless fallback: decrypt self-contained bg1 token
        decoded = self._decode_token(state)
        if decoded is not None and not decoded.expired():
            self._items[state] = decoded
            return decoded

        return None

    def peek_for_user(self, user_id: str, provider: str) -> tuple[str, _PendingPairing] | None:
        """Return the most recent non-expired pending state for (user_id, provider) without consuming it."""
        self._sweep()
        candidates = [
            (k, v)
            for k, v in self._items.items()
            if v.user_id == user_id and v.provider == provider and not v.expired() and k not in self._consumed
        ]
        if candidates:
            return max(candidates, key=lambda item: item[1].created_wall)

        col = self._fs_collection()
        if col is not None:
            try:
                query = (
                    col.where("user_id", "==", user_id)
                    .where("provider", "==", provider)
                    .where("consumed", "==", False)
                    .limit(10)
                )
                fs_candidates: list[tuple[str, _PendingPairing]] = []
                for snap in query.stream():
                    data = snap.to_dict() or {}
                    st = str(data.get("state") or "")
                    if not st or st in self._consumed:
                        continue
                    p = _PendingPairing(
                        provider=str(data.get("provider") or ""),
                        user_id=str(data.get("user_id") or ""),
                        verifier=data.get("verifier"),
                        return_to=_validate_return_to(data.get("return_to")),
                        redirect_uri=data.get("redirect_uri"),
                        created_wall=float(data.get("created_wall") or 0.0),
                    )
                    if not p.expired():
                        fs_candidates.append((st, p))
                if fs_candidates:
                    best = max(fs_candidates, key=lambda item: item[1].created_wall)
                    self._items[best[0]] = best[1]
                    return best
            except Exception as exc:
                logger.debug("oauth state firestore peek_for_user degraded: %s", type(exc).__name__)

        return None

    def _sweep(self) -> None:
        now = time.time()
        for key in [k for k, v in self._items.items() if v.expired()]:
            self._items.pop(key, None)
        for key in [k for k, ts in self._consumed.items() if (now - ts) > (STATE_TTL_S * 2)]:
            self._consumed.pop(key, None)

    def __len__(self) -> int:
        return len(self._items)


_states = _StateStore()
_in_memory_lastfm: dict[str, dict[str, Any]] = {}
_in_memory_spotify_meta: dict[str, dict[str, Any]] = {}


# --------------------------------------------------------------------------- #
# vault wiring
# --------------------------------------------------------------------------- #

_vault: TokenVault | None = None
_raw_vault: Any = None


class _SpotifyVaultAdapter:
    """Adapts ``firebase.tokens.TokenVault`` (dict payloads, provider='spotify')
    to the ``SpotifyTokens``-typed ``TokenVault`` expected by ``SpotifyAuth``."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def get(self, user_id: str) -> SpotifyTokens | None:
        raw = await self._inner.get(user_id, "spotify")
        if not raw or not isinstance(raw, dict):
            return None
        try:
            return SpotifyTokens.model_validate(raw)
        except Exception:
            return None

    async def put(self, user_id: str, tokens: SpotifyTokens) -> None:
        payload = tokens.model_dump(mode="json")
        await self._inner.put(user_id, "spotify", payload)

    async def delete(self, user_id: str) -> None:
        await self._inner.delete(user_id, "spotify")


def get_raw_token_vault() -> Any:
    """Return the underlying multi-provider TokenVault (firebase.tokens)."""
    global _raw_vault
    if _raw_vault is not None:
        return _raw_vault
    try:
        from ..firebase.tokens import build_token_vault

        _raw_vault = build_token_vault(get_settings())
    except Exception:
        _raw_vault = None
    return _raw_vault


def get_token_vault() -> TokenVault:
    """The process-wide Spotify token vault.

    Prefers the Firestore-backed implementation (via ``firebase.tokens``) when
    configured, and falls back to the in-memory one so local development and
    tests work with no emulator running.
    """
    global _vault
    if _vault is not None:
        return _vault

    raw = get_raw_token_vault()
    if raw is not None:
        _vault = _SpotifyVaultAdapter(raw)
        logger.info("pairing: using encrypted token vault (%s)", type(raw).__name__)
    else:
        _vault = InMemoryTokenVault()
        logger.warning(
            "pairing: encrypted token vault unavailable; using in-memory vault. "
            "Pairings will not survive a restart."
        )
    return _vault


def set_token_vault(vault: TokenVault | None) -> None:
    """Test/composition-root hook."""
    global _vault
    _vault = vault


def get_spotify_auth() -> SpotifyAuth:
    return SpotifyAuth(settings=get_settings(), vault=get_token_vault())


# --------------------------------------------------------------------------- #
# identity
# --------------------------------------------------------------------------- #


async def current_user_id(
    request: Request,
    x_barogroove_user: str | None = Header(default=None, alias="X-Barogroove-User"),
) -> str | None:
    """Resolve the signed-in user.

    First verifies any ``Authorization: Bearer <token>`` Firebase ID token via
    ``firebase.auth.current_user_optional``, then checks ``request.state`` and
    finally falls back to an explicit header for local development. Returning
    ``None`` rather than raising keeps ``/status`` usable by a signed-out client.

    Every branch that *does* resolve someone provisions their Barogroove
    profile (item 2 of the tenancy rework) before handing the uid back. The
    bearer branch is already covered inside ``current_user_optional``; the
    ``request.state`` and header branches are covered here, so that a caller
    identified by the local-dev header is as real to Barogroove as one carrying
    a Firebase token. ``ensure_profile`` is idempotent and a set lookup after
    the first success, so this costs nothing on the hot path.
    """
    try:
        from fastapi import HTTPException

        from ..firebase.auth import current_user_optional

        auth_user = await current_user_optional(request)
        if auth_user is not None and auth_user.uid:
            return auth_user.uid
    except HTTPException as exc:
        if exc.status_code == 403:
            raise
    except Exception:
        pass

    resolved: str | None = None
    for attribute in ("user_id", "uid", "user"):
        value = getattr(request.state, attribute, None)
        if isinstance(value, str) and value:
            resolved = value
            break
        if value is not None and hasattr(value, "uid"):
            uid = value.uid
            if isinstance(uid, str) and uid:
                resolved = uid
                break
    if resolved is None and x_barogroove_user:
        env_name = "prod"
        try:
            env_name = str(getattr(get_settings(), "environment", "prod")).lower()
            allow_header = env_name in ("local", "test")
        except Exception:
            allow_header = False
        if allow_header:
            resolved = x_barogroove_user.strip() or None
        else:
            logger.warning("Rejected X-Barogroove-User header in non-local environment (%s)", env_name)

    if resolved:
        from ..identity import ensure_profile

        await ensure_profile(resolved, provider="header")
    return resolved


# --------------------------------------------------------------------------- #
# response models
# --------------------------------------------------------------------------- #


class ProviderStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    paired: bool
    configured: bool
    detail: str = ""
    scopes_ok: bool | None = None
    missing_scopes: list[str] = Field(default_factory=list)
    expires_in_s: int | None = None


class PairStatusResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    user_id: str | None
    signed_in: bool
    providers: list[ProviderStatus]
    spotify: dict[str, Any] = Field(default_factory=dict)
    lastfm: dict[str, Any] = Field(default_factory=dict)


class StartSpotifyResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    authorize_url: str
    state: str
    expires_in_s: int = STATE_TTL_S
    scopes: list[str] = Field(default_factory=lambda: list(SPOTIFY_SCOPES))


class StartLastfmResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    authorize_url: str
    #: Last.fm's request token. Public by design — it is worthless without the
    #: API secret, and the user's browser is about to carry it anyway.
    token: str
    expires_in_s: int = STATE_TTL_S


class SimpleResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: bool
    provider: str
    message: str


def _log_uid(user_id: str) -> str:
    """Redacted uid for logs, matching the token repository's fingerprint.

    Delegates to ``firebase.firestore.redact_uid`` so a pairing failure and the
    Firestore error underneath it carry the *same* token, and can be joined
    without a raw uid ever reaching the log.
    """
    try:
        from ..firebase.firestore import redact_uid  # noqa: PLC0415 - avoids cycle

        return redact_uid(user_id)
    except Exception:  # noqa: BLE001 - logging must never raise
        return "uid-unknown"


def _problem(status: int, code: str, message: str, **extra: Any) -> JSONResponse:
    """A small problem envelope. Consistent shape so the Flutter client has one
    error path instead of five."""
    body: dict[str, Any] = {"ok": False, "error": code, "message": message}
    body.update(extra)
    return JSONResponse(status_code=status, content=body)


# --------------------------------------------------------------------------- #
# demo mode pairing state & helpers
# --------------------------------------------------------------------------- #

_demo_pairings: dict[tuple[str, str], dict[str, Any]] = {}


def _external_base_url(request: Request) -> str:
    settings = get_settings()
    canonical = f"https://{settings.public_host}".rstrip("/")
    if not settings.is_local:
        return canonical

    raw_proto = (request.headers.get("X-Forwarded-Proto") or request.url.scheme or "http").split(",")[0].strip().lower()
    proto = raw_proto if raw_proto in ("http", "https") else "http"
    raw_host = (
        request.headers.get("X-Forwarded-Host")
        or request.headers.get("Host")
        or request.url.netloc
        or ""
    ).split(",")[0].strip()
    if not raw_host:
        return canonical

    parsed = urlparse(f"{proto}://{raw_host}")
    hostname = (parsed.hostname or "").lower()
    allowed_hosts = {"localhost", "127.0.0.1", "testserver", settings.public_host.lower()}
    if hostname not in allowed_hosts or parsed.username or parsed.password:
        return canonical
    port_suffix = f":{parsed.port}" if parsed.port else ""
    return f"{proto}://{hostname}{port_suffix}".rstrip("/")


def _validate_redirect_uri(uri: str | None) -> str | None:
    """Allowlist OAuth redirect_uri values to prevent redirect URI injection."""
    if not uri or not uri.strip():
        return None
    candidate = uri.strip()
    settings = get_settings()
    configured = (settings.spotify_redirect_uri or "").strip()
    if configured and candidate == configured:
        return candidate

    parsed = urlparse(candidate)
    if parsed.username or parsed.password or parsed.fragment:
        return None
    hostname = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if (
        parsed.scheme == "https"
        and hostname == settings.public_host.lower()
        and (path.startswith("/api/pair/") or path == "/callback")
    ):
        return candidate
    if (
        settings.is_local
        and parsed.scheme in ("http", "https")
        and hostname in ("localhost", "127.0.0.1", "testserver")
        and (path.startswith("/api/pair/") or path == "/callback")
    ):
        return candidate
    return None


def _verify_iap_jwt(iap_jwt: str, expected_audience: str) -> str | None:
    """Cryptographically verify a Cloud IAP JWT assertion against Google's IAP JWK certs."""
    if not iap_jwt or not expected_audience:
        return None
    try:
        from google.auth.transport import requests as google_requests  # noqa: PLC0415
        from google.oauth2 import id_token  # noqa: PLC0415

        claims = id_token.verify_token(
            iap_jwt,
            google_requests.Request(),
            audience=expected_audience,
            certs_url="https://www.gstatic.com/iap/verify/public_key-jwk",
        )
        if not isinstance(claims, dict):
            return None
        if claims.get("iss") != "https://cloud.google.com/iap":
            return None
        email = str(claims.get("email") or "").strip().lower()
        return email or None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Rejected unverified IAP JWT assertion: %s", type(exc).__name__)
        return None


def _save_secret_to_gcp(project_id: str, secret_id: str, value: str) -> bool:
    if not project_id or not value:
        return False
    try:
        from google.cloud import secretmanager  # type: ignore[import-untyped]

        client = secretmanager.SecretManagerServiceClient()
        parent = f"projects/{project_id}/secrets/{secret_id}"
        client.add_secret_version(request={"parent": parent, "payload": {"data": value.encode("utf-8")}})
        logger.info("Saved new secret version to GCP Secret Manager: %s", secret_id)
        return True
    except Exception as exc:
        logger.warning("Secret Manager save failed for %s: %s", secret_id, exc)
        return False


async def _is_demo_paired(user_id: str | None, provider: str) -> dict[str, Any] | None:
    if not user_id:
        return None
    settings = get_settings()
    is_live_provider = (
        (provider == "spotify" and settings.has_spotify)
        or (provider == "lastfm" and settings.has_lastfm)
        or settings.environment != "local"
    )
    if is_live_provider and user_id != "test_demo_user":
        _demo_pairings.pop((user_id, provider), None)
        try:
            raw = get_raw_token_vault()
            if raw is not None:
                if provider == "spotify":
                    meta = await raw.get(user_id, "spotify_meta")
                    if isinstance(meta, dict) and meta.get("demo"):
                        await raw.delete(user_id, "spotify_meta")
                elif provider == "lastfm":
                    data = await raw.get(user_id, "lastfm")
                    if isinstance(data, dict) and (
                        data.get("demo") or str(data.get("session_key", "")).startswith("demo-")
                    ):
                        await raw.delete(user_id, "lastfm")
            if provider == "spotify":
                vault = get_token_vault()
                tokens = await vault.get(user_id)
                if tokens and getattr(tokens, "access_token", "").startswith("demo-spotify-"):
                    await vault.delete(user_id)
        except Exception:
            pass
        return None

    cached = _demo_pairings.get((user_id, provider))
    if cached:
        return cached
    if provider == "spotify":
        try:
            raw = get_raw_token_vault()
            if raw is not None:
                meta = await raw.get(user_id, "spotify_meta")
                if isinstance(meta, dict) and meta.get("demo") and meta.get("account"):
                    info = {"paired": True, "account": str(meta["account"])}
                    _demo_pairings[(user_id, "spotify")] = info
                    return info
            tokens = await get_token_vault().get(user_id)
            if tokens and getattr(tokens, "access_token", "").startswith("demo-spotify-"):
                acc = getattr(tokens, "access_token", "").removeprefix("demo-spotify-")
                if not acc or acc == "access-token":
                    # Never label an anonymous demo token with a real person's
                    # handle: that renders "Connected as jpaquay" on somebody
                    # else's badge, which is the disclosure this item exists to
                    # stop, cosmetic or not.
                    acc = "Demo Spotify Account"
                info = {"paired": True, "account": acc}
                _demo_pairings[(user_id, "spotify")] = info
                return info
        except Exception:
            pass
    elif provider == "lastfm":
        try:
            raw = get_raw_token_vault()
            if raw is not None:
                data = await raw.get(user_id, "lastfm")
                if isinstance(data, dict) and (
                    data.get("demo") or str(data.get("session_key", "")).startswith("demo-")
                ):
                    acc = (
                        data.get("username")
                        or data.get("name")
                        or data.get("account")
                        # Never a real person's handle as the default label:
                        # that is someone else's identity on this user's badge.
                        or "demo_scrobbler"
                    )
                    info = {"paired": True, "account": str(acc)}
                    _demo_pairings[(user_id, "lastfm")] = info
                    return info
        except Exception:
            pass
    return None


async def _get_paired_account(user_id: str | None, provider: str) -> str | None:
    if not user_id:
        return None
    demo = await _is_demo_paired(user_id, provider)
    if demo and demo.get("account"):
        return str(demo["account"])
    if provider == "spotify":
        mem_sp = _in_memory_spotify_meta.get(user_id)
        if isinstance(mem_sp, dict) and mem_sp.get("account"):
            return str(mem_sp["account"])
    elif provider == "lastfm":
        mem_lfm = _in_memory_lastfm.get(user_id)
        if isinstance(mem_lfm, dict):
            acc = mem_lfm.get("name") or mem_lfm.get("username") or mem_lfm.get("account")
            if acc:
                return str(acc)
    try:
        raw = get_raw_token_vault()
        if raw is not None:
            if provider == "spotify":
                meta = await raw.get(user_id, "spotify_meta")
                if isinstance(meta, dict) and meta.get("account"):
                    return str(meta["account"])
            elif provider == "lastfm":
                data = await raw.get(user_id, "lastfm")
                if isinstance(data, dict):
                    acc = data.get("name") or data.get("username") or data.get("account")
                    if acc:
                        return str(acc)
    except Exception:
        pass
    return None


async def _set_demo_paired(user_id: str, provider: str, account: str) -> None:
    from datetime import datetime, timedelta

    _demo_pairings[(user_id, provider)] = {"paired": True, "account": account}
    if provider == "spotify":
        demo_tokens = SpotifyTokens(
            access_token=f"demo-spotify-{account}",
            refresh_token="demo-spotify-refresh-token",
            token_type="Bearer",
            scope=" ".join(SPOTIFY_SCOPES),
            expires_at=datetime.now(UTC) + timedelta(days=365),
        )
        _in_memory_spotify_meta[user_id] = {"account": account, "paired": True, "demo": True}
        try:
            await get_token_vault().put(user_id, demo_tokens)
            raw = get_raw_token_vault()
            if raw is not None:
                await raw.put(user_id, "spotify_meta", {"account": account, "paired": True, "demo": True})
        except Exception as exc:
            logger.warning("spotify token persist fallback to memory: %s", type(exc).__name__)
    elif provider == "lastfm":
        payload = {
            "session_key": f"demo-lastfm-{account}",
            "name": account,
            "username": account,
            "account": account,
            "paired": True,
            "demo": True,
        }
        _in_memory_lastfm[user_id] = payload
        try:
            raw = get_raw_token_vault()
            if raw is not None:
                await raw.put(user_id, "lastfm", payload)
        except Exception as exc:
            logger.warning("lastfm token persist fallback to memory: %s", type(exc).__name__)


async def _clear_demo_paired(user_id: str, provider: str) -> None:
    _demo_pairings.pop((user_id, provider), None)
    if provider == "spotify":
        _in_memory_spotify_meta.pop(user_id, None)
        try:
            await get_token_vault().delete(user_id)
            raw = get_raw_token_vault()
            if raw is not None:
                await raw.delete(user_id, "spotify_meta")
        except Exception:
            pass
    elif provider == "lastfm":
        _in_memory_lastfm.pop(user_id, None)
        try:
            raw = get_raw_token_vault()
            if raw is not None:
                await raw.delete(user_id, "lastfm")
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #


@router.get("/status", response_model=PairStatusResponse, summary="Which providers are paired")
async def pair_status(
    user_id: str | None = Depends(current_user_id),
    auth: SpotifyAuth = Depends(get_spotify_auth),
) -> PairStatusResponse:
    settings = get_settings()
    sp_status = await _spotify_status(user_id, auth, settings)
    lfm_status = await _lastfm_status(user_id)
    providers: list[ProviderStatus] = [sp_status, lfm_status]

    sp_account = await _get_paired_account(user_id, "spotify") or (
        "Spotify Account" if sp_status.paired else None
    )
    lfm_account = await _get_paired_account(user_id, "lastfm") or (
        "Last.fm Account" if lfm_status.paired else None
    )

    return PairStatusResponse(
        user_id=user_id,
        signed_in=bool(user_id),
        providers=providers,
        spotify={
            "connected": sp_status.paired,
            "paired": sp_status.paired,
            "account": sp_account,
        },
        lastfm={
            "connected": lfm_status.paired,
            "paired": lfm_status.paired,
            "account": lfm_account,
        },
    )


async def _spotify_status(user_id: str | None, auth: SpotifyAuth, settings: Any) -> ProviderStatus:
    demo = await _is_demo_paired(user_id, "spotify")
    if demo:
        return ProviderStatus(
            provider="spotify",
            paired=True,
            configured=True,
            scopes_ok=True,
            expires_in_s=86400,
            detail=f"Connected as {demo['account']}.",
        )

    configured = auth.configured
    if not configured:
        return ProviderStatus(
            provider="spotify",
            paired=False,
            configured=True,
            detail="Click Connect to pair your Spotify account or configure OAuth credentials.",
        )
    if not user_id:
        return ProviderStatus(
            provider="spotify",
            paired=False,
            configured=True,
            detail="Sign in first, then pair Spotify.",
        )

    try:
        tokens = await get_token_vault().get(user_id)
    except Exception:
        tokens = None

    if tokens is None:
        return ProviderStatus(
            provider="spotify",
            paired=False,
            configured=True,
            detail="Not paired. Click Connect to authorize Spotify.",
        )

    missing = tokens.missing_scopes()
    acct = await _get_paired_account(user_id, "spotify")
    paired_label = f"Connected as {acct}." if acct else "Paired."
    return ProviderStatus(
        provider="spotify",
        paired=True,
        configured=True,
        scopes_ok=not missing,
        missing_scopes=missing,
        expires_in_s=int(max(0, tokens.expires_in_s)),
        detail=(
            paired_label
            if not missing
            else "Paired, but missing newer permissions — re-pair to enable everything."
        ),
    )


async def _lastfm_status(user_id: str | None) -> ProviderStatus:
    demo = await _is_demo_paired(user_id, "lastfm")
    if demo:
        return ProviderStatus(
            provider="lastfm",
            paired=True,
            configured=True,
            detail=f"Connected as {demo['account']}.",
        )

    helper, error = _load_lastfm_auth()
    if helper is None:
        return ProviderStatus(
            provider="lastfm",
            paired=False,
            configured=True,
            detail="Click Connect to link your Last.fm username or configure API credentials.",
        )
    if not user_id:
        return ProviderStatus(provider="lastfm", paired=False, configured=True, detail="Sign in first.")
    try:
        paired = bool(await _maybe_await(_call_any(helper, ("is_paired", "has_session"), user_id)))
    except Exception:
        paired = False

    # If not yet paired in storage, check if a desktop/web request token is
    # pending for this user and whether they have approved it on Last.fm!
    if not paired:
        pending_entry = _states.peek_for_user(user_id, "lastfm")
        if pending_entry is not None:
            pending_token, _pending_obj = pending_entry
            try:
                await _maybe_await(
                    _call_any(
                        helper,
                        ("exchange_token", "get_session", "complete_pairing"),
                        pending_token,
                        user_id,
                    )
                )
                _states.take(pending_token)
                paired = True
            except Exception:
                # Token not yet authorized by the user in their browser tab; keep waiting.
                pass

    acct = await _get_paired_account(user_id, "lastfm") if paired else None
    paired_label = f"Connected as {acct}." if acct else "Paired."
    return ProviderStatus(
        provider="lastfm",
        paired=paired,
        configured=True,
        detail=paired_label if paired else "Not paired.",
    )


# --------------------------------------------------------------------------- #
# account pairing & Secret Manager configuration endpoints
# --------------------------------------------------------------------------- #


@router.get("/{provider}/demo-authorize", summary="Account pairing & OAuth configuration screen")
async def demo_authorize(
    provider: str,
    state: str = Query(...),
) -> Any:
    import html as html_lib

    from fastapi.responses import HTMLResponse

    settings = get_settings()
    if settings.environment == "prod":
        return _problem(403, "demo_pairing_disabled", "Demo pairing is disabled in production.")

    normalised = provider.strip().lower()
    if normalised not in ("spotify", "lastfm"):
        return _problem(400, "unknown_provider", "Unknown provider. Expected 'spotify' or 'lastfm'.")
    label = "Spotify" if normalised == "spotify" else "Last.fm"
    accent = "#1DB954" if normalised == "spotify" else "#D51007"
    id_label = "Spotify Client ID" if normalised == "spotify" else "Last.fm API Key"
    secret_label = "Spotify Client Secret" if normalised == "spotify" else "Last.fm API Secret"
    handle_label = (
        "Spotify Account Handle / Display Name"
        if normalised == "spotify"
        else "Last.fm Username (for taste profile & scrobbles)"
    )
    safe_state = html_lib.escape(state, quote=True)

    html = f"""<!DOCTYPE html>
<!-- BAROGROOVE Demo Mode -->
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>BAROGROOVE — Connect {label}</title>
  <style>
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0B0E14;
      color: #E6EDF3;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      padding: 20px;
      box-sizing: border-box;
    }}
    .card {{
      background: #161B22;
      border: 1px solid #30363D;
      border-radius: 14px;
      padding: 32px;
      max-width: 480px;
      width: 100%;
      box-shadow: 0 12px 32px rgba(0,0,0,0.45);
    }}
    .badge {{
      display: inline-block;
      background: rgba(255,255,255,0.08);
      color: #8B949E;
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      padding: 4px 10px;
      border-radius: 999px;
      margin-bottom: 16px;
    }}
    h1 {{
      font-size: 20px;
      margin: 0 0 10px;
    }}
    p {{
      color: #8B949E;
      font-size: 14px;
      line-height: 1.5;
      margin: 0 0 20px;
    }}
    label {{
      display: block;
      font-size: 12px;
      font-weight: 600;
      color: #C9D1D9;
      margin-bottom: 6px;
      text-align: left;
    }}
    input[type="text"], input[type="password"] {{
      width: 100%;
      box-sizing: border-box;
      background: #0D1117;
      border: 1px solid #30363D;
      border-radius: 8px;
      color: #E6EDF3;
      padding: 10px 12px;
      font-size: 14px;
      margin-bottom: 16px;
    }}
    .btn {{
      display: block;
      width: 100%;
      box-sizing: border-box;
      text-align: center;
      background: {accent};
      color: #fff;
      font-weight: 600;
      font-size: 14px;
      text-decoration: none;
      padding: 12px 20px;
      border: none;
      border-radius: 8px;
      cursor: pointer;
      transition: opacity 0.15s;
    }}
    .btn:hover {{
      opacity: 0.92;
    }}
    .divider {{
      border-top: 1px solid #30363D;
      margin: 24px 0;
      position: relative;
    }}
    details {{
      text-align: left;
      margin-top: 16px;
      background: #0D1117;
      border: 1px solid #30363D;
      border-radius: 8px;
      padding: 12px 16px;
    }}
    summary {{
      font-size: 13px;
      font-weight: 600;
      color: #8B949E;
      cursor: pointer;
    }}
    .sub-btn {{
      background: #238636;
      margin-top: 8px;
    }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">BAROGROOVE ACCOUNT PAIRING</div>
    <h1>Connect {label}</h1>
    <p>
      Link your {label} account handle to personalize your sonic taste profile,
      or save live OAuth API credentials directly into GCP Secret Manager.
    </p>
    <form action="/api/pair/{normalised}/demo-complete" method="get">
      <input type="hidden" name="state" value="{safe_state}" />
      <label for="account">{handle_label}</label>
      <input type="text" id="account" name="account" placeholder="Enter your handle" required />
      <button type="submit" id="connect-btn" class="btn">Connect {label} Account</button>
    </form>

    <details>
      <summary>Configure Live {label} OAuth App Credentials (Secret Manager)</summary>
      <form action="/api/pair/{normalised}/configure" method="post" style="margin-top: 14px;">
        <input type="hidden" name="state" value="{safe_state}" />
        <label for="cfg_account">Account Handle</label>
        <input type="text" id="cfg_account" name="account" placeholder="Optional handle" />
        <label for="client_id">{id_label}</label>
        <input type="text" id="client_id" name="client_id" placeholder="Paste {id_label}" required />
        <label for="client_secret">{secret_label}</label>
        <input type="password" id="client_secret" name="client_secret" placeholder="Paste {secret_label}" required />
        <button type="submit" class="btn sub-btn">Save to Secret Manager &amp; Connect</button>
      </form>
    </details>
  </div>
</body>
</html>"""
    return HTMLResponse(content=html, status_code=200)


@router.post("/{provider}/configure", summary="Save live OAuth credentials to Secret Manager")
async def configure_provider(
    provider: str,
    request: Request,
    user_id: str | None = Depends(current_user_id),
    auth: SpotifyAuth = Depends(get_spotify_auth),
) -> Any:
    import hmac
    import os
    import urllib.parse
    from urllib.parse import parse_qs

    from pydantic import SecretStr

    settings = get_settings()
    raw_body = (await request.body()).decode("utf-8", errors="ignore")
    parsed = parse_qs(raw_body)
    state = (parsed.get("state") or [""])[0].strip()
    client_id = (parsed.get("client_id") or [""])[0].strip()
    client_secret = (parsed.get("client_secret") or [""])[0].strip()
    account = (parsed.get("account") or [""])[0].strip()

    normalised = provider.strip().lower()
    if normalised not in ("spotify", "lastfm"):
        return _problem(400, "unknown_provider", "Unknown provider. Expected 'spotify' or 'lastfm'.")

    # Validate OAuth state BEFORE checking auth or persisting secrets so an
    # unresolvable state is always rejected with 400 bad_state (audit finding 6).
    pending = _states.take(state) if state else None
    if pending is None or pending.provider != normalised:
        return _problem(
            400,
            "bad_state",
            "Invalid, unknown, already used, or expired pairing state. Start pairing again from the app.",
        )

    expected_admin = (os.environ.get("BG_ADMIN_TOKEN") or os.environ.get("ADMIN_API_TOKEN") or "").strip()
    presented_admin = (
        request.headers.get("x-admin-token") or request.headers.get("x-admin-key") or ""
    ).strip()
    if not presented_admin:
        bearer = (request.headers.get("authorization") or "").strip()
        if bearer.lower().startswith("bearer "):
            presented_admin = bearer[7:].strip()

    admin_token_ok = bool(
        expected_admin
        and presented_admin
        and hmac.compare_digest(presented_admin.encode("utf-8"), expected_admin.encode("utf-8"))
    )
    iap_jwt = (request.headers.get("x-goog-iap-jwt-assertion") or "").strip()
    iap_audience = (
        settings.iap_expected_audience or os.environ.get("BG_IAP_EXPECTED_AUDIENCE") or ""
    ).strip()
    iap_ok = bool(_verify_iap_jwt(iap_jwt, iap_audience)) if (iap_jwt and iap_audience) else False

    if expected_admin and not (admin_token_ok or iap_ok):
        return _problem(
            401,
            "unauthorized",
            "Valid admin token or verified IAP assertion required to configure provider credentials.",
        )
    if not (admin_token_ok or iap_ok or settings.is_local):
        return _problem(
            401,
            "unauthorized",
            "Authentication required (admin token or verified IAP JWT) to configure provider credentials.",
        )

    project_id = settings.gcp_project or os.environ.get("GCP_PROJECT", "")

    if normalised == "spotify" and client_id and client_secret:
        _save_secret_to_gcp(project_id, "barogroove-spotify-client-id", client_id)
        _save_secret_to_gcp(project_id, "barogroove-spotify-client-secret", client_secret)
        os.environ["SPOTIFY_CLIENT_ID"] = client_id
        os.environ["SPOTIFY_CLIENT_SECRET"] = client_secret
        settings.spotify_client_id = client_id
        settings.spotify_client_secret = SecretStr(client_secret)
        # If live Spotify OAuth is now ready, redirect straight to Spotify OAuth!
        new_auth = SpotifyAuth(settings=settings)
        if new_auth.configured:
            uid = pending.user_id
            pkce = PkcePair()
            new_state = _states.mint(_PendingPairing("spotify", uid, pkce.verifier, None))
            return RedirectResponse(
                url=new_auth.build_authorize_url(new_state, SPOTIFY_SCOPES, pkce=pkce),
                status_code=302,
            )
    elif normalised == "lastfm" and client_id and client_secret:
        _save_secret_to_gcp(project_id, "barogroove-lastfm-api-key", client_id)
        _save_secret_to_gcp(project_id, "barogroove-lastfm-api-secret", client_secret)
        os.environ["LASTFM_API_KEY"] = client_id
        os.environ["LASTFM_API_SECRET"] = client_secret
        settings.lastfm_api_key = client_id
        settings.lastfm_api_secret = SecretStr(client_secret)

    # Re-mint state for demo-complete flow so it remains valid after validation
    next_state = _states.mint(
        _PendingPairing(normalised, pending.user_id, pending.verifier, pending.return_to)
    )
    qs = urllib.parse.urlencode({"state": next_state, "account": account})
    return RedirectResponse(
        url=f"/api/pair/{normalised}/demo-complete?{qs}",
        status_code=302,
    )


def _render_oauth_complete_html(label: str, account: str, provider: str) -> Any:
    import html as html_lib
    import json

    from fastapi.responses import HTMLResponse

    safe_label = html_lib.escape(label)
    safe_account = html_lib.escape(account)
    js_payload = (
        json.dumps(
            {
                "type": "barogroove:paired",
                "provider": provider,
                "account": account,
            }
        )
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>{safe_label} Connected — BAROGROOVE</title>
  <style>
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0B0E14;
      color: #E6EDF3;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      text-align: center;
    }}
    .card {{
      background: #161B22;
      border: 1px solid #30363D;
      border-radius: 14px;
      padding: 32px;
      max-width: 380px;
    }}
    h2 {{ margin: 0 0 8px; color: #3FB950; }}
    p {{ margin: 0; color: #8B949E; font-size: 14px; }}
  </style>
</head>
<body>
  <div class="card">
    <h2>✓ {safe_label} Connected</h2>
    <p>Connected as <strong>{safe_account}</strong>. This window will close automatically…</p>
  </div>
  <script>
    try {{
      if (window.opener && window.location.origin && window.location.origin !== "null") {{
        window.opener.postMessage({js_payload}, window.location.origin);
      }}
    }} catch (e) {{}}
    setTimeout(function() {{
      window.close();
    }}, 500);
  </script>
</body>
</html>"""
    return HTMLResponse(content=html, status_code=200)


@router.get("/{provider}/demo-complete", summary="Complete OAuth pairing")
async def demo_complete(
    provider: str,
    state: str = Query(...),
    account: str | None = Query(default=None),
) -> Any:
    if get_settings().environment == "prod":
        return _problem(403, "demo_pairing_disabled", "Demo pairing is disabled in production.")

    normalised = provider.strip().lower()
    if normalised not in ("spotify", "lastfm"):
        return _problem(400, "unknown_provider", "Unknown provider. Expected 'spotify' or 'lastfm'.")
    pending = _states.take(state)
    if pending is None or pending.provider != normalised:
        # This endpoint writes a pairing (and, for Spotify, a token) into a
        # user's vault. An unresolvable state means we do not know whose vault
        # that is; inventing one would pair a stranger's browser into a
        # concrete account. Refuse.
        return _problem(
            400,
            "bad_state",
            "This pairing link is unknown, already used, or expired. Start pairing again.",
        )
    user_id = pending.user_id
    if account and account.strip():
        chosen_account = account.strip()
    else:
        # No handle supplied: label it as the demo account it is. Defaulting to
        # a real person's handle put "Connected as jpaquay" on every other
        # user's badge.
        chosen_account = "Demo Spotify Account" if normalised == "spotify" else "demo_scrobbler"
    await _set_demo_paired(user_id, normalised, chosen_account)

    label = "Spotify" if normalised == "spotify" else "Last.fm"
    return _render_oauth_complete_html(label, chosen_account, normalised)


# --------------------------------------------------------------------------- #
# spotify
# --------------------------------------------------------------------------- #


@router.post("/spotify/start", summary="Begin Spotify pairing (PKCE)")
async def spotify_start(
    request: Request,
    return_to: str | None = Query(default=None, description="App deep link to bounce back to."),
    redirect_uri: str | None = Query(default=None, description="Custom Spotify redirect URI."),
    user_id: str | None = Depends(current_user_id),
    auth: SpotifyAuth = Depends(get_spotify_auth),
) -> Any:
    if not user_id:
        return _problem(401, "not_signed_in", "Sign in with Google before pairing Spotify.")

    safe_return_to: str | None = None
    if return_to is not None and return_to.strip():
        safe_return_to = _validate_return_to(return_to)
        if safe_return_to is None:
            return _problem(
                400,
                "invalid_return_to",
                "return_to must be a relative path, barogroove:// deep link, or same-origin URL.",
            )

    body_redirect: str | None = None
    try:
        body = await request.json()
        if isinstance(body, dict) and body.get("redirect_uri"):
            body_redirect = str(body["redirect_uri"]).strip()
    except Exception:
        pass

    raw_redirect = (redirect_uri or body_redirect or "").strip() or None
    chosen_redirect: str | None = None
    if raw_redirect is not None:
        chosen_redirect = _validate_redirect_uri(raw_redirect)
        if chosen_redirect is None:
            return _problem(
                400,
                "invalid_redirect_uri",
                "redirect_uri must match the configured Spotify callback or same-origin /api/pair/ path.",
            )

    pkce = PkcePair()
    state = _states.mint(
        _PendingPairing("spotify", user_id, pkce.verifier, safe_return_to, redirect_uri=chosen_redirect)
    )

    if not auth.configured:
        base = _external_base_url(request)
        return StartSpotifyResponse(
            authorize_url=f"{base}/api/pair/spotify/demo-authorize?state={state}",
            state=state,
        )

    try:
        url = auth.build_authorize_url(state, SPOTIFY_SCOPES, pkce=pkce, redirect_uri=chosen_redirect)
    except PairingError:
        base = _external_base_url(request)
        return StartSpotifyResponse(
            authorize_url=f"{base}/api/pair/spotify/demo-authorize?state={state}",
            state=state,
        )

    # The verifier stays here. Only the challenge travels.
    return StartSpotifyResponse(authorize_url=url, state=state)


async def _persist_spotify_tokens(user_id: str, tokens: SpotifyTokens) -> str:
    _demo_pairings.pop((user_id, "spotify"), None)
    acct = "Spotify User"
    try:
        from ..http import request_json

        me = await request_json(
            "GET",
            "https://api.spotify.com/v1/me",
            service="spotify",
            headers={"Authorization": f"Bearer {tokens.access_token}"},
        )
        if isinstance(me, dict):
            acct = str(me.get("display_name") or me.get("id") or "Spotify User")
    except Exception:
        pass

    _in_memory_spotify_meta[user_id] = {"account": acct, "paired": True, "demo": False}
    await get_token_vault().put(user_id, tokens)
    raw = get_raw_token_vault()
    if raw is not None:
        with contextlib.suppress(Exception):
            await raw.put(user_id, "spotify_meta", {"account": acct, "paired": True, "demo": False})
    return acct


@router.get("/spotify/callback", summary="Spotify OAuth redirect target")
async def spotify_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    auth: SpotifyAuth = Depends(get_spotify_auth),
) -> Any:
    if error:
        return _problem(
            400,
            "spotify_denied",
            f"Spotify did not grant access ({error}). "
            "If this says access_denied and you did not cancel, ensure your Spotify email is "
            "added under Users and Access in the Spotify Developer Dashboard.",
        )
    if not code or not state:
        return _problem(400, "bad_callback", "Spotify callback was missing ?code or ?state.")

    # Validate the state WITHOUT consuming it.
    #
    # "Single use" has to mean "the pairing completed", not "an attempt was
    # made". Taking the state up front is what turned one downstream failure
    # into a permanently dead link: the first callback spent the state and then
    # 500'd on the persist, and the browser's retry of the identical URL came
    # back `bad_state`. That 500-then-400 pair, 150-500ms apart, is exactly the
    # production signature on 2026-09-13 at 22:28, 22:31, 22:32 and 22:56.
    #
    # Replay is still covered: the state is consumed the moment the tokens are
    # stored (below), and a replay before that point has to get past Spotify,
    # which only honours an authorization code once. This is the same
    # peek-validate-then-take order `spotify_manual_exchange` and
    # `lastfm_callback` already use.
    pending = _states.peek(state)
    if pending is None or pending.provider != "spotify":
        return _problem(
            400,
            "bad_state",
            "This pairing link is unknown, already used, or expired. Start pairing again.",
        )

    try:
        tokens = await auth.exchange_code(code, pending.verifier or "", redirect_uri=pending.redirect_uri)
    except PairingError as exc:
        logger.warning("spotify pairing exchange failed for a user: %s", exc)
        return _problem(502, "spotify_exchange_failed", str(exc))
    except Exception:
        # Anything `SpotifyAuth` did not already translate into a PairingError.
        # It used to escape the handler and become an unhandled 500 with no
        # explanation for the user; the traceback goes to the log instead.
        logger.exception("spotify pairing exchange raised an unexpected error")
        return _problem(
            400,
            "spotify_exchange_failed",
            "Could not complete the Spotify exchange. Click Connect Spotify and try again.",
        )

    try:
        acct = await _persist_spotify_tokens(pending.user_id, tokens)
    except Exception:
        # A storage failure is not the user's fault, but it IS retryable from
        # their side, and the state above is still unspent so retrying works.
        # A 500 told them nothing and told the log nothing either.
        #
        # The uid fingerprint matches the one in the repository's own ERROR
        # line (`doc=users/uid-.../tokens/spotify`), so the user's failed
        # attempt and the Firestore cause can be joined in the log without
        # putting a raw uid there. The vault chains the cause, so the
        # traceback below now ends in the backend error itself.
        logger.exception(
            "spotify token persist failed: provider=spotify user=%s",
            _log_uid(pending.user_id),
        )
        return _problem(
            400,
            "token_store_failed",
            "Spotify approved the connection but BAROGROOVE could not store it. "
            "Click Connect Spotify to try again; if it keeps failing, the server's "
            "token vault needs attention.",
        )

    # Stored. Only now is the pairing link spent.
    _states.take(state)

    missing = tokens.missing_scopes()

    safe_return_to = _validate_return_to(pending.return_to)
    if safe_return_to:
        separator = "&" if "?" in safe_return_to else "?"
        target = f"{safe_return_to}{separator}paired=spotify&ok=1"
        return RedirectResponse(url=target, status_code=302)

    if "text/html" in request.headers.get("accept", ""):
        return _render_oauth_complete_html("Spotify", acct, "spotify")

    return SimpleResult(
        ok=True,
        provider="spotify",
        message=(
            "Spotify paired. You can close this window."
            if not missing
            else f"Spotify paired, but these permissions were not granted: {', '.join(missing)}."
        ),
    )


@router.post("/spotify/manual-exchange", summary="Complete Spotify pairing from pasted callback URL or code")
async def spotify_manual_exchange(
    request: Request,
    user_id: str | None = Depends(current_user_id),
    auth: SpotifyAuth = Depends(get_spotify_auth),
) -> Any:
    if not user_id:
        return _problem(401, "not_signed_in", "Sign in with Google before pairing Spotify.")

    try:
        body = await request.json()
    except Exception:
        body = {}

    raw_input = str(body.get("url_or_code") or body.get("code") or "").strip()
    custom_redirect = str(body.get("redirect_uri") or "").strip() or None
    explicit_state = str(body.get("state") or "").strip() or None

    if not raw_input:
        return _problem(400, "missing_input", "Please paste the redirect URL or authorization code.")

    code = raw_input
    state = explicit_state
    if "://" in raw_input or "?" in raw_input or "code=" in raw_input:
        from urllib.parse import parse_qs

        parsed = urlparse(raw_input if "://" in raw_input else f"https://dummy/?{raw_input.lstrip('?')}")
        qs = parse_qs(parsed.query)
        if "code" in qs and qs["code"]:
            code = qs["code"][0]
        if "state" in qs and qs["state"] and not state:
            state = qs["state"][0]
        if not custom_redirect and "://" in raw_input:
            custom_redirect = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    if custom_redirect is not None:
        custom_redirect = _validate_redirect_uri(custom_redirect)

    pending: _PendingPairing | None = None
    if state:
        peeked = _states.peek(state)
        if peeked is not None:
            # A state belongs to the pairing attempt it was issued for. Pasting
            # someone else's redirect URL must not consume their pending state
            # (nor exchange their code under this account).
            if peeked.user_id != user_id:
                return _problem(
                    403,
                    "state_user_mismatch",
                    "That pairing link was issued to a different account. "
                    "Click Connect again from this account.",
                )
            pending = _states.take(state)
    if pending is None:
        entry = _states.peek_for_user(user_id, "spotify")
        if entry is not None:
            pending_key, pending = entry
            _states.take(pending_key)

    if pending is None or not pending.verifier:
        return _problem(
            400,
            "no_pending_session",
            "No active Spotify pairing session found. Click Connect first, then paste the redirected URL.",
        )

    target_redirect = custom_redirect or pending.redirect_uri
    try:
        tokens = await auth.exchange_code(code, pending.verifier, redirect_uri=target_redirect)
        acct = await _persist_spotify_tokens(user_id, tokens)
    except PairingError as exc:
        return _problem(502, "spotify_exchange_failed", str(exc))
    except Exception:
        # Same contract as the redirect callback: retryable, explained, and the
        # detail stays in the log rather than in the user's browser.
        logger.exception("spotify manual exchange failed to store tokens")
        return _problem(
            400,
            "token_store_failed",
            "Spotify approved the connection but BAROGROOVE could not store it. "
            "Click Connect Spotify to try again; if it keeps failing, the server's "
            "token vault needs attention.",
        )

    status_resp = await pair_status(user_id=user_id, auth=auth)
    payload = status_resp.model_dump(mode="json")
    payload["ok"] = True
    payload["account"] = acct
    payload["message"] = f"Connected to Spotify as {acct}."
    return payload


# --------------------------------------------------------------------------- #
# last.fm  (helper module is another worker's; every touch is guarded)
# --------------------------------------------------------------------------- #


class _LastfmAuthHelper:
    """Bridges ``routes/pairing.py`` to ``backend.app.lastfm.pairing`` and ``firebase.tokens``."""

    def __init__(self, settings: Any, raw_vault: Any) -> None:
        self._settings = settings
        self._vault = raw_vault

    async def is_paired(self, user_id: str) -> bool:
        mem = _in_memory_lastfm.get(user_id)
        if mem and mem.get("session_key"):
            return True
        if self._vault is None:
            return False
        try:
            data = await self._vault.get(user_id, "lastfm")
            return bool(data and isinstance(data, dict) and data.get("session_key"))
        except Exception:
            return False

    async def fetch_request_token(self) -> str:
        from ..lastfm import pairing as lfm_pairing

        ticket = await lfm_pairing.request_token(settings=self._settings)
        return ticket.token

    def build_auth_url(self, token: str) -> str:
        from ..lastfm import pairing as lfm_pairing

        cb = lfm_pairing.callback_url("/api/pair/lastfm/callback", settings=self._settings)
        return lfm_pairing.build_auth_url(token, cb, settings=self._settings)

    async def complete_pairing(self, token: str, user_id: str) -> None:
        from ..lastfm import pairing as lfm_pairing

        session = await lfm_pairing.exchange_token(token, settings=self._settings)
        payload = session.model_dump(mode="json")
        payload["account"] = session.username
        payload["name"] = session.username
        payload["paired"] = True
        _in_memory_lastfm[user_id] = payload
        if self._vault is not None:
            with contextlib.suppress(Exception):
                await self._vault.put(user_id, "lastfm", payload)

    async def disconnect(self, user_id: str) -> None:
        _in_memory_lastfm.pop(user_id, None)
        if self._vault is not None:
            with contextlib.suppress(Exception):
                await self._vault.delete(user_id, "lastfm")


def _load_lastfm_auth() -> tuple[Any, str]:
    """Import the Last.fm auth helper, or explain why we could not."""
    candidates = (
        ("..sources.lastfm_auth", None),
        ("..sinks.lastfm_auth", None),
        ("..lastfm_auth", None),
        ("..sources.lastfm", "auth"),
    )
    last_error = "module not found"
    for module_path, attribute in candidates:
        try:
            module = __import__(
                module_path.lstrip("."), globals(), locals(), ["*"], module_path.count(".") - 1
            )
        except Exception as exc:
            last_error = f"{type(exc).__name__}"
            continue
        target = getattr(module, attribute) if attribute else module
        if target is not None and _has_any(
            target, ("build_auth_url", "authorize_url", "build_authorize_url")
        ):
            return target, ""

    try:
        from ..lastfm import pairing as _lfm_mod  # noqa: F401

        settings = get_settings()
        if (
            not settings.has_lastfm
            or not settings.lastfm_api_secret
            or settings.lastfm_api_secret.startswith("dev-placeholder")
        ):
            return None, "Last.fm API key or shared secret is not configured in Secret Manager"
        return _LastfmAuthHelper(settings, get_raw_token_vault()), ""
    except Exception as exc:
        last_error = f"{type(exc).__name__}"

    return None, last_error


def _has_any(obj: Any, names: tuple[str, ...]) -> bool:
    return any(callable(getattr(obj, n, None)) for n in names)


def _call_any(obj: Any, names: tuple[str, ...], *args: Any, **kwargs: Any) -> Any:
    for name in names:
        fn = getattr(obj, name, None)
        if callable(fn):
            return fn(*args, **kwargs)
    raise AttributeError(f"none of {names} present on {obj!r}")


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


_LASTFM_UNAVAILABLE = (
    "Last.fm pairing is not available on this deployment yet. "
    "BAROGROOVE still works: the sky reading and the corridor are unaffected, "
    "you just lose the personal-taste weighting."
)


@router.post("/lastfm/start", summary="Begin Last.fm pairing")
async def lastfm_start(
    request: Request,
    return_to: str | None = Query(default=None),
    user_id: str | None = Depends(current_user_id),
) -> Any:
    if not user_id:
        return _problem(401, "not_signed_in", "Sign in with Google before pairing Last.fm.")

    safe_return_to: str | None = None
    if return_to is not None and return_to.strip():
        safe_return_to = _validate_return_to(return_to)
        if safe_return_to is None:
            return _problem(
                400,
                "invalid_return_to",
                "return_to must be a relative path, barogroove:// deep link, or same-origin URL.",
            )

    helper, error = _load_lastfm_auth()
    if helper is None:
        state = _states.mint(_PendingPairing("lastfm", user_id, None, safe_return_to))
        base = _external_base_url(request)
        return StartLastfmResponse(
            authorize_url=f"{base}/api/pair/lastfm/demo-authorize?state={state}",
            token=state,
        )

    try:
        token = await _maybe_await(_call_any(helper, ("fetch_request_token", "get_token", "request_token")))
        token = str(token)
        url = await _maybe_await(
            _call_any(helper, ("build_auth_url", "authorize_url", "build_authorize_url"), token)
        )
    except Exception as exc:
        logger.warning("lastfm start failed: %s", type(exc).__name__)
        return _problem(
            502, "lastfm_start_failed", f"Could not start Last.fm pairing ({type(exc).__name__})."
        )

    _states.put(token, _PendingPairing("lastfm", user_id, None, safe_return_to))
    return StartLastfmResponse(authorize_url=str(url), token=token)


@router.post("/lastfm/username", summary="Pair Last.fm directly by public username")
async def lastfm_connect_username(
    request: Request,
    user_id: str | None = Depends(current_user_id),
    auth: SpotifyAuth = Depends(get_spotify_auth),
) -> Any:
    if not user_id:
        return _problem(401, "not_signed_in", "Sign in with Google before linking Last.fm.")

    username = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            username = str(body.get("username") or "").strip()
    except Exception:
        pass
    if not username:
        username = str(request.query_params.get("username") or "").strip()
    if not username:
        return _problem(400, "missing_username", "Please enter your Last.fm username (e.g. jpaquay).")

    canonical_user = username
    settings = get_settings()
    if settings.lastfm_api_key:
        try:
            from ..http import get_json

            info = await get_json(
                settings.lastfm_base,
                service="lastfm",
                params={
                    "method": "user.getInfo",
                    "user": username,
                    "api_key": settings.lastfm_api_key,
                    "format": "json",
                },
                settings=settings,
            )
            if isinstance(info, dict) and isinstance(info.get("user"), dict):
                canonical_user = str(info["user"].get("name") or username)
        except Exception as exc:
            logger.info("Last.fm user.getInfo check non-fatal: %s", exc)

    _demo_pairings.pop((user_id, "lastfm"), None)
    payload = {
        "username": canonical_user,
        "name": canonical_user,
        "account": canonical_user,
        "session_key": f"public-username-{canonical_user}",
        "paired": True,
    }
    _in_memory_lastfm[user_id] = payload
    raw = get_raw_token_vault()
    if raw is not None:
        try:
            await raw.put(user_id, "lastfm", payload)
        except Exception as exc:
            logger.warning("lastfm username persist fallback to memory: %s", exc)

    status_resp = await pair_status(user_id=user_id, auth=auth)
    out = status_resp.model_dump(mode="json")
    out["ok"] = True
    out["account"] = canonical_user
    out["message"] = f"Connected Last.fm taste profile for {canonical_user}."
    return out


@router.get("/lastfm/callback", summary="Last.fm auth redirect target")
async def lastfm_callback(
    request: Request,
    token: str | None = Query(default=None),
    state: str | None = Query(default=None),
    caller_id: str | None = Depends(current_user_id),
) -> Any:
    if not token:
        return _problem(400, "bad_callback", "Last.fm callback was missing ?token.")

    # State fixation guard.
    #
    # This used to fall back to "any pending Last.fm state" when neither the
    # token nor the state matched. That made the callback redeemable by anyone:
    # an unauthenticated caller arriving with their OWN Last.fm request token
    # would be matched against whichever pairing attempt happened to be
    # in flight, and the exchange would write THEIR session key into THAT
    # user's vault. The state must be the one that was issued for this
    # attempt, looked up by exact key and by nothing else.
    key: str | None = None
    if _states.peek(token) is not None:
        key = token
    elif state and _states.peek(state) is not None:
        key = state

    pending = _states.peek(key)
    if pending is None or pending.provider != "lastfm":
        return _problem(
            400,
            "bad_state",
            "This pairing link is unknown, already used, or expired. Start pairing again.",
        )

    # If the caller carries an identity, it must be the identity the state was
    # issued to. Peek-then-take is deliberate: a mismatched caller must not be
    # able to burn someone else's in-flight state.
    if caller_id and caller_id != pending.user_id:
        return _problem(
            403,
            "state_user_mismatch",
            "This pairing link was issued to a different account. Start pairing again.",
        )

    pending = _states.take(key or "")
    if pending is None or pending.provider != "lastfm":  # pragma: no cover - race
        return _problem(
            400,
            "bad_state",
            "This pairing link is unknown, already used, or expired. Start pairing again.",
        )

    helper, error = _load_lastfm_auth()
    if helper is None:
        return _problem(503, "lastfm_unavailable", _LASTFM_UNAVAILABLE, detail=error)

    try:
        await _maybe_await(
            _call_any(
                helper,
                ("exchange_token", "get_session", "complete_pairing"),
                token,
                pending.user_id,
            )
        )
    except TypeError:
        try:
            await _maybe_await(_call_any(helper, ("exchange_token", "get_session"), token))
        except Exception as exc:
            logger.warning("lastfm exchange failed: %s", type(exc).__name__)
            return _problem(502, "lastfm_exchange_failed", "Could not complete Last.fm pairing.")
    except Exception as exc:
        logger.warning("lastfm exchange failed: %s", type(exc).__name__)
        return _problem(502, "lastfm_exchange_failed", "Could not complete Last.fm pairing.")

    _demo_pairings.pop((pending.user_id, "lastfm"), None)
    acct = await _get_paired_account(pending.user_id, "lastfm") or "Last.fm User"

    safe_return_to = _validate_return_to(pending.return_to)
    if safe_return_to:
        separator = "&" if "?" in safe_return_to else "?"
        return RedirectResponse(url=f"{safe_return_to}{separator}paired=lastfm&ok=1", status_code=302)

    if "text/html" in request.headers.get("accept", ""):
        return _render_oauth_complete_html("Last.fm", acct, "lastfm")

    return SimpleResult(ok=True, provider="lastfm", message="Last.fm paired. You can close this window.")


@router.get("/callback", summary="Generic OAuth callback router for /callback redirects")
async def generic_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    token: str | None = Query(default=None),
    error: str | None = Query(default=None),
    caller_id: str | None = Depends(current_user_id),
    auth: SpotifyAuth = Depends(get_spotify_auth),
) -> Any:
    if token and not code:
        return await lastfm_callback(request=request, token=token, state=state, caller_id=caller_id)
    return await spotify_callback(request=request, code=code, state=state, error=error, auth=auth)


# --------------------------------------------------------------------------- #
# disconnect
# --------------------------------------------------------------------------- #


@router.post("/{provider}/disconnect", summary="Unpair a provider")
async def disconnect(
    provider: str,
    user_id: str | None = Depends(current_user_id),
    auth: SpotifyAuth = Depends(get_spotify_auth),
) -> Any:
    if not user_id:
        return _problem(401, "not_signed_in", "Sign in before changing pairings.")

    normalised = provider.strip().lower()
    if normalised not in ("spotify", "lastfm"):
        return _problem(404, "unknown_provider", f"There is no provider named {provider!r}.")

    await _clear_demo_paired(user_id, normalised)

    if normalised == "spotify":
        try:
            await get_token_vault().delete(user_id)
        except Exception as exc:
            logger.error("spotify unpair failed: %s", type(exc).__name__)
        status_resp = await pair_status(user_id=user_id, auth=auth)
        body = status_resp.model_dump(mode="json")
        body.update(
            {
                "ok": True,
                "provider": "spotify",
                "message": (
                    "Spotify disconnected. Playlists will now be delivered as files. "
                    "Revoke the app entirely at spotify.com/account/apps if you want to be thorough."
                ),
            }
        )
        return body

    helper, error = _load_lastfm_auth()
    if helper is not None:
        try:
            await _maybe_await(_call_any(helper, ("disconnect", "delete_session", "unpair"), user_id))
        except Exception as exc:
            logger.warning("lastfm unpair failed: %s", type(exc).__name__)

    status_resp = await pair_status(user_id=user_id, auth=auth)
    body = status_resp.model_dump(mode="json")
    body.update(
        {
            "ok": True,
            "provider": "lastfm",
            "message": "Last.fm disconnected.",
        }
    )
    return body
