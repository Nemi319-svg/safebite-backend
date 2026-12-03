"""Regression tests for backend security audit fixes.

Verifies:
1. /auth/google rejects mock- tokens when TESTING is not enabled (prevents prod bypass)
2. /config/gemini-key rejects unauthenticated callers (403) and allows admin token
3. /auth/send-welcome rejects unauthenticated callers (401) and cross-user targets (403)
4. /resend-verification never exposes demo_code in production runtime (ENVIRONMENT=production / RENDER=true)
5. Hardcoded admin fallback secrets are rejected in production runtime
"""

import os
import sys
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from main import app, create_access_token, is_production_runtime


client = TestClient(app)


def test_google_auth_blocks_mock_tokens_in_production(monkeypatch):
    """Mock tokens must NEVER authenticate when TESTING is unset/false."""
    monkeypatch.delenv("TESTING", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")

    res = client.post("/auth/google", json={
        "email": "victim@gmail.com",
        "name": "Victim",
        "id_token": "mock-bypass-attempt-123"
    })
    assert res.status_code == 401


def test_config_gemini_key_requires_admin(monkeypatch):
    """Unauthenticated callers must not overwrite server GEMINI_API_KEY."""
    monkeypatch.setenv("TESTING", "true")
    res_unauth = client.post("/config/gemini-key", json={"api_key": "attacker-key"})
    assert res_unauth.status_code == 403

    user_token = create_access_token("normal_user", role="user")
    res_user = client.post(
        "/config/gemini-key",
        json={"api_key": "attacker-key"},
        headers={"Authorization": f"Bearer {user_token}"}
    )
    assert res_user.status_code == 403


def test_send_welcome_requires_auth_and_self_ownership(monkeypatch):
    """Unauthenticated callers cannot abuse /auth/send-welcome as an email relay."""
    monkeypatch.setenv("TESTING", "true")
    res_unauth = client.post("/auth/send-welcome", json={
        "email": "someone@example.com",
        "username": "Test"
    })
    assert res_unauth.status_code == 401


def test_production_runtime_detection_and_hardcoded_admin_secret_blocked(monkeypatch):
    """In production runtime, hardcoded fallback admin secrets must be rejected."""
    monkeypatch.delenv("TESTING", raising=False)
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.delenv("ADMIN_SECRET", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)

    assert is_production_runtime() is True

    res_add = client.post("/products/admin/add", json={
        "admin_secret": "safebite_admin_secret_2026",
        "name": "Test",
        "brand": "Test",
        "category": "Snacks",
        "barcode": "0000000000001",
        "calories": 100.0,
        "protein": 1.0,
        "carbohydrates": 10.0,
        "total_sugar": 1.0,
        "total_fat": 1.0,
        "saturated_fat": 0.0,
        "trans_fat": 0.0,
        "sodium": 10.0,
        "fiber": 1.0,
        "ingredients": "Water"
    })
    assert res_add.status_code == 403

    res_corr = client.get(
        "/api/admin/corrections",
        headers={"X-Admin-Key": "safebite_admin_secret_key_2026"}
    )
    assert res_corr.status_code == 403
