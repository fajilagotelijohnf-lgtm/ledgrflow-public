import re
import importlib
import os
import sys

import pytest


def test_session_cookie_is_httponly(app_module):
    assert app_module.app.config["SESSION_COOKIE_HTTPONLY"] is True


def test_session_cookie_is_samesite_lax(app_module):
    assert app_module.app.config["SESSION_COOKIE_SAMESITE"] == "Lax"


def test_remember_cookie_is_httponly(app_module):
    assert app_module.app.config["REMEMBER_COOKIE_HTTPONLY"] is True


def test_remember_cookie_is_samesite_lax(app_module):
    assert app_module.app.config["REMEMBER_COOKIE_SAMESITE"] == "Lax"


def test_secure_cookies_are_off_in_dev(app_module):
    """conftest sets LEDGRFLOW_DEV, so local HTTP testing still works."""
    assert app_module.app.config["SESSION_COOKIE_SECURE"] is False


def test_no_secret_is_hardcoded_in_the_source():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "app.py"), encoding="utf-8") as fh:
        src = fh.read()
    # Patterns rather than the old values themselves, so no retired secret is
    # ever written into a public file.
    assert "xkeysib-" not in src, "a Brevo API key is hardcoded in app.py"
    assert not re.search(r"SECRET_KEY\s*=\s*['\"]", src), "SECRET_KEY is hardcoded in app.py"
    assert not re.search(r"VAPID_PRIVATE_KEY\s*=\s*['\"][A-Za-z0-9_-]{20,}", src), "a VAPID private key is hardcoded in app.py"


def test_app_refuses_to_start_without_a_secret_key(monkeypatch, tmp_path):
    """A default SECRET_KEY published in git history lets anyone forge a
    session cookie for any user. Crashing is better than that, because a
    default fails silently."""
    monkeypatch.setenv("LEDGRFLOW_DB", str(tmp_path / "t.db"))
    monkeypatch.delenv("SECRET_KEY", raising=False)
    for name in ("app", "db", "schedule", "security"):
        sys.modules.pop(name, None)
    try:
        with pytest.raises(RuntimeError, match="SECRET_KEY"):
            importlib.import_module("app")
    finally:
        for name in ("app", "db", "schedule", "security"):
            sys.modules.pop(name, None)


def test_missing_optional_secrets_disable_their_feature_without_crashing(app_module):
    """Push and OTP email are optional; a missing key must not stop the app."""
    assert app_module.app is not None
    assert app_module.VAPID_PRIVATE_KEY is None
    assert app_module.BREVO_API_KEY is None


def test_vapid_public_key_is_exposed_to_templates(app_module):
    """Plan 1c injects this into notifications.html, replacing the
    REPLACE_WITH_YOUR_PUBLIC_KEY placeholder."""
    assert "VAPID_PUBLIC_KEY" in app_module.app.config


def test_notifications_page_carries_the_configured_vapid_key(app_module, monkeypatch):
    """The browser needs the public key to create a subscription at all."""
    app_module.app.config["VAPID_PUBLIC_KEY"] = "BTestPublicKey123"
    from werkzeug.security import generate_password_hash
    import sqlite3 as s3
    conn = s3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("INSERT INTO users(username,email,password_hash,display_name,onboarded) "
                 "VALUES('vp','vp@x.com',?,'VP',1)", (generate_password_hash("secret123"),))
    conn.commit()
    conn.close()
    c = app_module.app.test_client()
    c.post("/auth", data={"action": "login", "username": "vp", "password": "secret123"})
    html = c.get("/notifications").get_data(as_text=True)
    assert "BTestPublicKey123" in html, "the VAPID public key is not injected into the page"


def test_notifications_page_says_when_push_is_not_configured(app_module):
    """Silent failure is what let the placeholder key sit there unnoticed."""
    app_module.app.config["VAPID_PUBLIC_KEY"] = ""
    from werkzeug.security import generate_password_hash
    import sqlite3 as s3
    conn = s3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("INSERT INTO users(username,email,password_hash,display_name,onboarded) "
                 "VALUES('np','np@x.com',?,'NP',1)", (generate_password_hash("secret123"),))
    conn.commit()
    conn.close()
    c = app_module.app.test_client()
    c.post("/auth", data={"action": "login", "username": "np", "password": "secret123"})
    html = c.get("/notifications").get_data(as_text=True)
    assert "not configured" in html.lower() or "not set up" in html.lower(), \
        "the page gives no sign that push is unconfigured"


def _seed_push_user(app_module, sub='{"endpoint":"https://push.example/x"}'):
    from werkzeug.security import generate_password_hash
    import sqlite3 as s3
    conn = s3.connect(os.environ["LEDGRFLOW_DB"])
    cur = conn.execute(
        "INSERT INTO users(username,email,password_hash,display_name,onboarded,push_subscription) "
        "VALUES('pu','pu@x.com',?,'PU',1,?)", (generate_password_hash("secret123"), sub))
    uid = cur.lastrowid
    conn.commit()
    conn.close()
    return uid


def _stored_subscription(uid):
    import sqlite3 as s3
    conn = s3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute("SELECT push_subscription FROM users WHERE id=?", (uid,)).fetchone()
    conn.close()
    return row[0]


def test_a_gone_subscription_is_cleared_rather_than_retried_forever(app_module, monkeypatch):
    """410 Gone means the browser dropped it. Keeping it means every future
    notification retries a dead endpoint."""
    uid = _seed_push_user(app_module)
    monkeypatch.setattr(app_module, "VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setattr(app_module, "VAPID_PUBLIC_KEY", "pub")

    class Gone(Exception):
        def __init__(self):
            self.response = type("R", (), {"status_code": 410})()

    def boom(**kwargs):
        raise Gone()

    monkeypatch.setattr(app_module, "webpush", boom)
    with app_module.app.app_context():
        app_module.notify(uid, "t", "b")
    assert _stored_subscription(uid) is None, "a dead subscription was left in place"


def test_a_transient_push_failure_keeps_the_subscription(app_module, monkeypatch):
    """A 500 from the push service is not the user's problem; do not discard
    their subscription over it."""
    uid = _seed_push_user(app_module)
    monkeypatch.setattr(app_module, "VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setattr(app_module, "VAPID_PUBLIC_KEY", "pub")

    class ServerError(Exception):
        def __init__(self):
            self.response = type("R", (), {"status_code": 503})()

    def boom(**kwargs):
        raise ServerError()

    monkeypatch.setattr(app_module, "webpush", boom)
    with app_module.app.app_context():
        app_module.notify(uid, "t", "b")
    assert _stored_subscription(uid) is not None, "a transient failure discarded the subscription"


def test_a_push_failure_never_stops_the_in_app_notification(app_module, monkeypatch):
    """The database row is the notification the user actually sees."""
    uid = _seed_push_user(app_module)
    monkeypatch.setattr(app_module, "VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setattr(app_module, "VAPID_PUBLIC_KEY", "pub")
    monkeypatch.setattr(app_module, "webpush", lambda **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with app_module.app.app_context():
        app_module.notify(uid, "Due Today", "body")
    import sqlite3 as s3
    conn = s3.connect(os.environ["LEDGRFLOW_DB"])
    n = conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id=?", (uid,)).fetchone()[0]
    conn.close()
    assert n == 1, "the in-app notification was lost because push failed"
