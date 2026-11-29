"""Security hardening regression tests for public BAROGROOVE release."""

from __future__ import annotations

from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.routes import pairing

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_x_barogroove_user_rejected_in_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pairing, "get_settings", lambda: Settings(environment="prod"))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/pair/status",
        "headers": [(b"x-barogroove-user", b"spoofed-victim")],
    }
    uid = await pairing.current_user_id(Request(scope), x_barogroove_user="spoofed-victim")
    assert uid is None


@pytest.mark.asyncio
async def test_x_barogroove_user_accepted_in_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pairing, "get_settings", lambda: Settings(environment="local"))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/pair/status",
        "headers": [(b"x-barogroove-user", b"local-dev")],
    }
    uid = await pairing.current_user_id(Request(scope), x_barogroove_user="local-dev")
    assert uid == "local-dev"


@pytest.mark.parametrize(
    "malicious_url",
    [
        "https://evil.example/callback",
        "http://evil.example/phish",
        "//evil.example/proto",
        "/\\evil.example/backslash",
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
    ],
)
def test_validate_return_to_blocks_open_redirects(
    monkeypatch: pytest.MonkeyPatch, malicious_url: str
) -> None:
    monkeypatch.setattr(
        pairing, "get_settings", lambda: Settings(environment="prod", public_host="bg.netdev.be")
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
def test_validate_return_to_allows_safe_targets(
    monkeypatch: pytest.MonkeyPatch, safe_url: str
) -> None:
    monkeypatch.setattr(
        pairing, "get_settings", lambda: Settings(environment="prod", public_host="bg.netdev.be")
    )
    assert pairing._validate_return_to(safe_url) == safe_url


def test_prod_disables_openapi_and_localhost_cors() -> None:
    prod_app = create_app(Settings(environment="prod", public_host="bg.netdev.be"))
    with TestClient(prod_app) as client:
        assert client.get("/api/docs").status_code == 404
        assert client.get("/api/openapi.json").status_code == 404
        cors = client.options(
            "/api/health",
            headers={"Origin": "http://localhost:8080", "Access-Control-Request-Method": "GET"},
        )
        assert cors.headers.get("access-control-allow-origin") is None


def test_cloudrun_manifest_rendering_preserves_bg_firebase_project_id() -> None:
    manifest_raw = (REPO_ROOT / "deploy/cloudrun.yaml").read_text(encoding="utf-8")
    cloudbuild_raw = (REPO_ROOT / "deploy/cloudbuild.yaml").read_text(encoding="utf-8")
    assert "s|__PROJECT_ID__|" in cloudbuild_raw
    assert "s|PROJECT_ID|" not in cloudbuild_raw
    rendered = (
        manifest_raw.replace("__IMAGE_URL__", "europe-west1-docker.pkg.dev/demo-proj/barogroove/api:sha")
        .replace("__PROJECT_NUMBER__", "123456789012")
        .replace("__PROJECT_ID__", "demo-proj")
    )
    assert "name: BG_FIREBASE_PROJECT_ID" in rendered
    assert "BG_FIREBASE_demo-proj" not in rendered
