"""Isolated configuration for offline SMTP tests."""
import pytest

@pytest.fixture
def offline_smtp_environment(tmp_path, monkeypatch):
    db = tmp_path / "outbox.sqlite3"
    monkeypatch.setenv("OCPP_REPORTS_OUTBOX", str(db))
    monkeypatch.setenv("OCPP_REPORTS_OPERATOR_EMAIL", "operator@example.org")
    monkeypatch.setenv("OCPP_REPORTS_SMTP_HOST", "offline.invalid")
    monkeypatch.setenv("OCPP_REPORTS_SMTP_FROM", "reports@example.org")
    monkeypatch.setenv("OCPP_REPORTS_SMTP_TLS", "starttls")
    return db
