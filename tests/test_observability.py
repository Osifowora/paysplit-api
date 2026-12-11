import json
import logging

from app.observability import JsonFormatter, redact


def test_redact_masks_emails_and_id_numbers():
    out = redact("mail ada.obi@example.com bvn 22222222222 acct 0123456789 amount 60000000")
    assert "ada.obi@" not in out and "a***@example.com" in out
    assert "22222222222" not in out and "*******2222" in out and "******6789" in out
    assert "60000000" in out  # 8-digit amounts are not personal data


def test_logs_are_json_and_redacted():
    rec = logging.LogRecord("paysplit.x", logging.INFO, __file__, 1, "sent to %s", ("ada@example.com",), None)
    rec.status = 200
    line = json.loads(JsonFormatter().format(rec))
    assert line["level"] == "info" and line["status"] == 200 and "ada@" not in line["msg"]


def test_responses_carry_a_request_id_and_readiness_checks_the_database(client):
    r = client.get("/health/ready", headers={"X-Request-ID": "req-12345678"})
    assert r.status_code == 200 and r.json()["database"] == "ok"
    assert r.headers["X-Request-ID"] == "req-12345678"
    assert len(client.get("/health").headers["X-Request-ID"]) == 32


def test_sentry_setup_never_crashes_the_app(monkeypatch):
    from app.config import get_settings
    from app.observability import setup_sentry
    monkeypatch.setattr(get_settings(), "sentry_dsn", "not-a-valid-dsn")
    assert setup_sentry() is False
