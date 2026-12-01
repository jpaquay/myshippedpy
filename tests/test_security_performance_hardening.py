"""Regression tests for Security, Performance, and UX/Tenancy hardening."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from starlette.requests import Request

from backend.app.almanac import data_qna, scrobbles
from backend.app.config import Settings
from backend.app.routes import pairing

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestOAuthStateCryptographicHardening:
    """Verify OAuth state tokens cannot be forged with public/default strings."""

    def test_forged_token_with_public_project_id_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BG_OAUTH_STATE_SECRET", raising=False)
        monkeypatch.setattr(
            pairing,
            "get_settings",
            lambda: Settings(
                environment="prod",
                firebase_project_id="netdev-firebase",
                token_encryption_key="",
                spotify_client_secret="",
                lastfm_api_secret="",
            ),
        )
        # Attacker attempts to forge a bg1.<fernet> state token using the public
        # Firebase project ID ("netdev-firebase") or the legacy default literal.
        for predictable_seed in (
            "netdev-firebase",
            "barogroove-oauth-state-default-key",
            "**********",
        ):
            digest = hashlib.sha256(predictable_seed.encode("utf-8")).digest()
            attacker_fernet = Fernet(base64.urlsafe_b64encode(digest))
            payload = {
                "p": "spotify",
                "u": "victim-uid",
                "v": "pkce-verifier",
                "r": "/settings",
                "t": time.time(),
            }
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            forged_state = "bg1." + attacker_fernet.encrypt(raw).decode("ascii")
            assert pairing._StateStore._decode_token(forged_state) is None

    def test_ephemeral_csprng_state_roundtrip_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BG_OAUTH_STATE_SECRET", raising=False)
        monkeypatch.setattr(
            pairing,
            "get_settings",
            lambda: Settings(
                environment="local",
                token_encryption_key="",
                spotify_client_secret="",
                lastfm_api_secret="",
            ),
        )
        pending = pairing._PendingPairing(
            provider="spotify",
            user_id="alice",
            verifier="v123",
            return_to="/settings",
        )
        encoded = pairing._StateStore._encode_token(pending)
        assert encoded is not None and encoded.startswith("bg1.")
        decoded = pairing._StateStore._decode_token(encoded)
        assert decoded is not None
        assert decoded.user_id == "alice"
        assert decoded.provider == "spotify"
        assert decoded.return_to == "/settings"


class TestHeaderAndRedirectHardening:
    """Verify X-Barogroove-User prod gating and return_to open-redirect blocking."""

    @pytest.mark.asyncio
    async def test_x_barogroove_user_ignored_in_prod(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            pairing,
            "get_settings",
            lambda: Settings(environment="prod"),
        )
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/pair/status",
            "headers": [(b"x-barogroove-user", b"spoofed-victim")],
        }
        req = Request(scope)
        uid = await pairing.current_user_id(
            request=req,
            x_barogroove_user="spoofed-victim",
        )
        assert uid is None

    @pytest.mark.asyncio
    async def test_x_barogroove_user_allowed_in_local(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            pairing,
            "get_settings",
            lambda: Settings(environment="local"),
        )
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/pair/status",
            "headers": [(b"x-barogroove-user", b"local-dev-user")],
        }
        req = Request(scope)
        uid = await pairing.current_user_id(
            request=req,
            x_barogroove_user="local-dev-user",
        )
        assert uid == "local-dev-user"

    @pytest.mark.parametrize(
        "malicious_url",
        [
            "https://evil.example/callback",
            "http://evil.example/phish",
            "//evil.example/protocol-relative",
            "/\\evil.example/backslash",
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
        ],
    )
    def test_validate_return_to_rejects_open_redirects(
        self, monkeypatch: pytest.MonkeyPatch, malicious_url: str
    ) -> None:
        monkeypatch.setattr(
            pairing,
            "get_settings",
            lambda: Settings(environment="prod", public_host="bg.netdev.be"),
        )
        assert pairing._validate_return_to(malicious_url) is None

    @pytest.mark.parametrize(
        "safe_url",
        [
            "/settings",
            "/almanac?tab=history",
            "barogroove://pair-complete",
            "https://bg.netdev.be/settings",
        ],
    )
    def test_validate_return_to_accepts_safe_targets(
        self, monkeypatch: pytest.MonkeyPatch, safe_url: str
    ) -> None:
        monkeypatch.setattr(
            pairing,
            "get_settings",
            lambda: Settings(environment="prod", public_host="bg.netdev.be"),
        )
        assert pairing._validate_return_to(safe_url) == safe_url


class TestBoundedLRUTTLCachesAndSQLSanitization:
    """Verify bounded LRU+TTL caches and BigQuery SQL sanitization."""

    def test_bounded_lru_ttl_cache_evicts_oldest_and_expires_ttl(self) -> None:
        cache = data_qna._BoundedLRUTTLCache(maxsize=3, ttl_seconds=0.05)
        cache["a"] = {"v": 1}
        cache["b"] = {"v": 2}
        cache["c"] = {"v": 3}
        # Touch 'a' so 'b' becomes LRU
        assert cache.get("a") == {"v": 1}
        cache["d"] = {"v": 4}
        assert "b" not in cache
        assert "a" in cache and "c" in cache and "d" in cache

        # Wait for TTL expiration
        time.sleep(0.06)
        assert cache.get("a") is None
        assert len(cache) == 0

    def test_bigquery_sql_injection_sanitization(self) -> None:
        captured_sql: list[str] = []

        def fake_bq(sql: str):  # noqa: ANN001
            captured_sql.append(sql)
            return ([], "MISS", 0, 0.0)

        with patch.object(
            scrobbles, "_run_bigquery_rest_query_cached", side_effect=fake_bq
        ):
            scrobbles.query_complex_analytics(
                weather_theme="petrichor'; DROP TABLE scrobbles; --",
                artist_query=r"boards\' OR 1=1 --",
            )

        assert len(captured_sql) == 1
        sql = captured_sql[0]
        # Malicious punctuation is stripped by strict regex allowlist
        assert "'; DROP TABLE" not in sql
        # Backslash and quote in artist_query are safely escaped
        assert r"boards\\\' or 1=1 --" in sql


class TestFrontendTenancyAuditFinding12Resolved:
    """Verify Finding 12 ('demo' fallback in models.dart) is permanently closed."""

    def test_models_dart_has_no_demo_user_id_fallback(self) -> None:
        models_dart = (REPO_ROOT / "frontend/lib/api/models.dart").read_text(
            encoding="utf-8"
        )
        assert "asStringOrNull(json['user_id']) ?? 'demo'" not in models_dart
        assert "asStringOrNull(json['user_id']) ?? ''" in models_dart



class TestProdAlmanacAndCorpusPerimeter:
    """Verify /api/almanac/* fails closed in prod and blocks X-Barogroove-User spoofing."""

    @pytest.fixture
    def prod_client(self, monkeypatch: pytest.MonkeyPatch):
        from fastapi.testclient import TestClient

        from backend.app.config import reload_settings
        from backend.app.main import create_app

        monkeypatch.setenv("BG_ENVIRONMENT", "prod")
        monkeypatch.setenv("BG_PUBLIC_HOST", "bg.netdev.be")
        monkeypatch.setenv("BG_GCP_PROJECT", "netdev-firebase")
        monkeypatch.setenv("BG_FIREBASE_PROJECT_ID", "netdev-firebase")
        monkeypatch.setenv("BG_AUTH_ALLOW_INSECURE_DEV_TOKENS", "false")
        prod_settings = reload_settings()
        app = create_app(prod_settings)
        with TestClient(app) as client:
            yield client

    @pytest.mark.parametrize(
        ("method", "path", "json_body"),
        [
            ("GET", "/api/almanac/scrobbles?limit=2", None),
            ("GET", "/api/almanac/scrobbles/analytics?year_start=2020", None),
            ("GET", "/api/almanac/scrobbles/cache/stats", None),
            ("POST", "/api/almanac/scrobbles/cache/clear", None),
            ("GET", "/api/almanac/qna/status", None),
            ("POST", "/api/almanac/qna/ask", {"question": "top artists"}),
            ("POST", "/api/almanac/playlist-cohort-check", {"raw_input": "Massive Attack - Teardrop"}),
            ("POST", "/api/almanac/scrobbles/sync?lastfm_user=someone", None),
            ("GET", "/api/almanac/history", None),
            ("GET", "/api/almanac/retrospective", None),
        ],
    )
    def test_almanac_endpoints_reject_unauthenticated_and_spoofed_headers_in_prod(
        self,
        prod_client,
        method: str,
        path: str,
        json_body: dict | None,
    ) -> None:
        # Unauthenticated request must 401 (never fall back to "demo")
        res_anon = prod_client.request(method, path, json=json_body)
        assert res_anon.status_code == 401, f"{method} {path} leaked {res_anon.status_code}"

        # Spoofed X-Barogroove-User header must also 401 in prod
        res_spoof = prod_client.request(
            method,
            path,
            json=json_body,
            headers={"X-Barogroove-User": "jpaquay"},
        )
        assert res_spoof.status_code == 401, f"{method} {path} accepted X-Barogroove-User in prod"

    def test_authenticated_caller_succeeds_and_does_not_cross_into_demo_in_prod(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi.testclient import TestClient

        from backend.app.config import reload_settings
        from backend.app.firebase.auth import AuthUser, current_user_optional
        from backend.app.main import create_app

        monkeypatch.setenv("BG_ENVIRONMENT", "prod")
        monkeypatch.setenv("BG_PUBLIC_HOST", "bg.netdev.be")
        monkeypatch.setenv("BG_GCP_PROJECT", "netdev-firebase")
        monkeypatch.setenv("BG_FIREBASE_PROJECT_ID", "netdev-firebase")
        monkeypatch.setenv("BG_AUTH_ALLOW_INSECURE_DEV_TOKENS", "false")
        prod_settings = reload_settings()
        app = create_app(prod_settings)
        app.dependency_overrides[current_user_optional] = lambda: AuthUser(
            uid="alice-prod",
            email="maintainer@example.com",
            name="Alice",
            is_dev=False,
        )
        with TestClient(app) as client:
            res = client.get("/api/almanac/scrobbles?limit=2")
            assert res.status_code == 200


class TestProdTelemetryAdvisorAndDatavizPerimeter:
    """Verify telemetry, dataviz, and advisor live endpoints enforce auth and tenant isolation in prod."""

    def test_telemetry_dataviz_and_advisor_reject_anonymous_in_prod(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi.testclient import TestClient

        from backend.app.config import reload_settings
        from backend.app.main import create_app

        monkeypatch.setenv("BG_ENVIRONMENT", "prod")
        monkeypatch.setenv("BG_PUBLIC_HOST", "bg.netdev.be")
        monkeypatch.setenv("BG_GCP_PROJECT", "netdev-firebase")
        monkeypatch.setenv("BG_FIREBASE_PROJECT_ID", "netdev-firebase")
        monkeypatch.setenv("BG_AUTH_ALLOW_INSECURE_DEV_TOKENS", "false")
        prod_settings = reload_settings()
        app = create_app(prod_settings)

        with TestClient(app) as client:
            for method, path, body in (
                ("GET", "/api/telemetry/trajectories", None),
                ("GET", "/api/telemetry/conversations", None),
                ("GET", "/api/telemetry/memories", None),
                ("POST", "/api/telemetry/memories", {"user_id": "victim", "content": "poison"}),
                ("DELETE", "/api/telemetry/memories/mem_123", None),
                ("GET", "/api/observability/summary", None),
                ("GET", "/api/dataviz/dashboard", None),
                ("POST", "/api/dataviz/qna", {"question": "top artists"}),
                ("POST", "/api/advisor/live", {"prompt": "forge rain set"}),
                ("POST", "/api/advisor/act", {"function": "select_theme", "arguments": {"theme_id": "blue_hour"}}),
            ):
                res = client.request(
                    method,
                    path,
                    json=body,
                    headers={"X-Barogroove-User": "victim"},
                )
                assert res.status_code == 401, f"{method} {path} returned {res.status_code}"

    def test_telemetry_enforces_cross_tenant_isolation_in_prod(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi.testclient import TestClient

        from backend.app.config import reload_settings
        from backend.app.firebase.auth import AuthUser, current_user_optional
        from backend.app.main import create_app
        from backend.app.telemetry.models import MemoryRecord
        from backend.app.telemetry.store import get_telemetry_store

        monkeypatch.setenv("BG_ENVIRONMENT", "prod")
        monkeypatch.setenv("BG_PUBLIC_HOST", "bg.netdev.be")
        monkeypatch.setenv("BG_GCP_PROJECT", "netdev-firebase")
        monkeypatch.setenv("BG_FIREBASE_PROJECT_ID", "netdev-firebase")
        monkeypatch.setenv("BG_AUTH_ALLOW_INSECURE_DEV_TOKENS", "false")
        prod_settings = reload_settings()

        store = get_telemetry_store()
        store.upsert_memory_sync(
            MemoryRecord(
                memory_id="mem_bob_secret",
                user_id="bob-uid",
                source_type="manual",
                category="musical_preference",
                subject="Bob secret",
                content="Bob private note",
            )
        )

        app = create_app(prod_settings)
        app.dependency_overrides[current_user_optional] = lambda: AuthUser(
            uid="alice-uid",
            email="maintainer@example.com",
            name="Alice",
            is_dev=False,
        )

        with TestClient(app) as client:
            # Default list scopes strictly to alice-uid (Bob's memory invisible)
            own_list = client.get("/api/telemetry/memories")
            assert own_list.status_code == 200
            assert all(m["user_id"] == "alice-uid" for m in own_list.json()["memories"])

            # Asking explicitly for Bob's user_id returns 403
            cross_list = client.get("/api/telemetry/memories?user_id=bob-uid")
            assert cross_list.status_code == 403

            # Writing under Bob's user_id returns 403
            cross_write = client.post(
                "/api/telemetry/memories",
                json={"user_id": "bob-uid", "content": "spoofed"},
            )
            assert cross_write.status_code == 403

            # Deleting Bob's memory returns 404 and leaves Bob's memory intact
            cross_del = client.delete("/api/telemetry/memories/mem_bob_secret")
            assert cross_del.status_code == 404
            assert store.get_memory("mem_bob_secret") is not None


class TestProdAppSurfaceAndCloudBuildManifestRendering:
    """Verify prod OpenAPI/CORS/health hardening and CloudRun manifest sed substitution."""

    def test_prod_disables_openapi_localhost_cors_and_health_telemetry(self) -> None:
        from fastapi.testclient import TestClient

        from backend.app.main import create_app

        prod_app = create_app(
            Settings(
                environment="prod",
                public_host="bg.netdev.be",
                gcp_project="netdev-firebase",
                firebase_project_id="netdev-firebase",
                auth_allow_insecure_dev_tokens=False,
            )
        )
        with TestClient(prod_app) as client:
            assert client.get("/api/docs").status_code == 404
            assert client.get("/api/openapi.json").status_code == 404

            health = client.get("/api/health")
            assert health.status_code == 200
            assert health.json()["telemetry"] == {}

            cors_localhost = client.options(
                "/api/health",
                headers={
                    "Origin": "http://localhost:8080",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert cors_localhost.headers.get("access-control-allow-origin") is None

    def test_cloudrun_manifest_rendering_preserves_bg_firebase_project_id(self) -> None:
        manifest_raw = (REPO_ROOT / "deploy/cloudrun.yaml").read_text(encoding="utf-8")
        cloudbuild_raw = (REPO_ROOT / "deploy/cloudbuild.yaml").read_text(encoding="utf-8")

        assert "s|__PROJECT_ID__|" in cloudbuild_raw
        assert "s|PROJECT_ID|" not in cloudbuild_raw

        rendered = (
            manifest_raw.replace(
                "__IMAGE_URL__",
                "europe-west1-docker.pkg.dev/netdev-firebase/barogroove/barogroove-api:sha123",
            )
            .replace("__PROJECT_NUMBER__", "565491848800")
            .replace("__PROJECT_ID__", "netdev-firebase")
        )
        assert "name: BG_FIREBASE_PROJECT_ID" in rendered
        assert "BG_FIREBASE_netdev-firebase" not in rendered
        assert 'value: "netdev-firebase"' in rendered
        assert "projects/565491848800/secrets/barogroove-token-encryption-key" in rendered
        assert "__PROJECT_ID__" not in rendered
        assert "__PROJECT_NUMBER__" not in rendered
        assert "__IMAGE_URL__" not in rendered
