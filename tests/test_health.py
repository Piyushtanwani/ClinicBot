"""Tests for Phase 1 application startup, health endpoint, and configuration."""

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import app


def test_health_check() -> None:
    """Health endpoint returns 200 with expected metadata."""
    client = TestClient(app)
    response = client.get("/health")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["timezone"] == "Asia/Kolkata"
    assert "app" in data
    assert "version" in data


def test_gemini_model_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gemini model name is read from environment variables."""
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-pro")
    settings = Settings(_env_file=None)
    assert settings.GEMINI_MODEL == "gemini-2.5-pro"


def test_invalid_timezone_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invalid IANA timezone raises a validation error."""
    monkeypatch.setenv("TIMEZONE", "Invalid/Zone")
    with pytest.raises(Exception):
        Settings(_env_file=None)
