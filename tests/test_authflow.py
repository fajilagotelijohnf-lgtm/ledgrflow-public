"""Login throttling, OTP hardening, and account enumeration."""
import os
import sqlite3

import pytest

from security import clear_all_rate_limits


@pytest.fixture(autouse=True)
def _clean_limits():
    clear_all_rate_limits()
    yield
    clear_all_rate_limits()


def _login(client, username="eli", password="wrong"):
    return client.post("/auth", data={
        "action": "login", "username": username, "password": password})


def test_repeated_wrong_passwords_are_eventually_blocked(app_module, user_id):
    """Asserts on status 429 specifically. An earlier version checked for the
    string "Too many" in the body -- which auth.html already contains for its
    client-side PIN counter, so the test passed before the fix existed."""
    client = app_module.app.test_client()
    for _ in range(8):
        assert _login(client).status_code != 429, "throttled too early"
    assert _login(client).status_code == 429


def test_a_correct_password_still_works_below_the_limit(app_module, user_id):
    client = app_module.app.test_client()
    for _ in range(3):
        _login(client)
    resp = _login(client, password="secret123")
    assert resp.status_code == 302, "a valid login was blocked below the limit"


def test_a_successful_login_clears_the_counter(app_module, user_id):
    client = app_module.app.test_client()
    for _ in range(5):
        _login(client)
    _login(client, password="secret123")
    client.get("/logout")
    resp = _login(client, password="secret123")
    assert resp.status_code == 302, "counter was not cleared after a successful login"


def test_wrong_password_message_does_not_reveal_whether_the_user_exists(app_module, user_id):
    client = app_module.app.test_client()
    known = _login(client, username="eli", password="wrong").data
    clear_all_rate_limits()
    unknown = _login(client, username="nobody-at-all", password="wrong").data
    assert (b"Invalid username or password" in known) == (b"Invalid username or password" in unknown)


def test_repeated_wrong_pins_are_eventually_blocked(app_module, user_id):
    from werkzeug.security import generate_password_hash
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("UPDATE users SET pin_hash=? WHERE id=?",
                 (generate_password_hash("123456"), user_id))
    conn.commit()
    conn.close()

    client = app_module.app.test_client()
    for _ in range(5):
        r = client.post("/auth", data={"action": "pin_login", "username": "eli", "pin": "000000"})
        assert r.status_code != 429, "throttled too early"
    resp = client.post("/auth", data={"action": "pin_login", "username": "eli", "pin": "123456"},
                       headers={"X-Requested-With": "XMLHttpRequest"})
    assert resp.status_code == 429, "PIN login was not throttled"
    assert resp.get_json()["ok"] is False, "AJAX callers still need the JSON shape"


# ── spec 4.4: OTP ───────────────────────────────────────────────────────────
import time
from werkzeug.security import generate_password_hash


def _seed_otp(client, code="123456", expires_in=600, attempts=0):
    with client.session_transaction() as sess:
        sess["reset_otp_hash"] = generate_password_hash(code)
        sess["reset_otp_expires"] = time.time() + expires_in
        sess["reset_otp_attempts"] = attempts
        sess["reset_user_id"] = 1


def test_the_plaintext_code_is_never_stored_in_the_session(app_module, user_id):
    client = app_module.app.test_client()
    _seed_otp(client)
    with client.session_transaction() as sess:
        assert "reset_otp" not in sess, "the plaintext OTP is still in the session"
        assert "reset_otp_hash" in sess


def test_a_correct_code_verifies(app_module, user_id):
    client = app_module.app.test_client()
    _seed_otp(client, "123456")
    assert client.post("/api/verify_otp", json={"code": "123456"}).get_json()["ok"] is True


def test_a_wrong_code_is_rejected(app_module, user_id):
    client = app_module.app.test_client()
    _seed_otp(client, "123456")
    assert client.post("/api/verify_otp", json={"code": "999999"}).get_json()["ok"] is False


def test_an_expired_code_is_rejected(app_module, user_id):
    client = app_module.app.test_client()
    _seed_otp(client, "123456", expires_in=-1)
    assert client.post("/api/verify_otp", json={"code": "123456"}).get_json()["ok"] is False


def test_the_code_is_invalidated_after_five_failures(app_module, user_id):
    client = app_module.app.test_client()
    _seed_otp(client, "123456")
    for _ in range(5):
        client.post("/api/verify_otp", json={"code": "000000"})
    assert client.post("/api/verify_otp", json={"code": "123456"}).get_json()["ok"] is False, \
        "the correct code still worked after five failures"


def test_password_reset_requires_a_verified_otp(app_module, user_id):
    client = app_module.app.test_client()
    _seed_otp(client, "123456")
    resp = client.post("/api/reset_password_otp", json={"new_password": "brand-new-pw"})
    assert resp.get_json()["ok"] is False


def test_the_otp_is_consumed_after_a_successful_reset(app_module, user_id):
    client = app_module.app.test_client()
    _seed_otp(client, "123456")
    with client.session_transaction() as sess:
        sess["reset_user_id"] = user_id
    client.post("/api/verify_otp", json={"code": "123456"})
    assert client.post("/api/reset_password_otp",
                       json={"new_password": "brand-new-pw"}).get_json()["ok"] is True
    second = client.post("/api/reset_password_otp", json={"new_password": "another-pw"})
    assert second.get_json()["ok"] is False, "the OTP was reusable after a successful reset"


def test_otp_sending_is_throttled(app_module, user_id):
    client = app_module.app.test_client()
    results = [client.post("/api/send_otp", json={"identifier": "eli"}).get_json()
               for _ in range(4)]
    assert results[-1]["ok"] is False
    assert "many" in results[-1]["error"].lower()


# ── spec 4.5: account enumeration ───────────────────────────────────────────
def test_get_name_does_not_confirm_whether_an_account_exists(app_module, user_id):
    client = app_module.app.test_client()
    known = client.post("/get_name", json={"username": "eli"}).get_json()
    unknown = client.post("/get_name", json={"username": "definitely-not-a-user"}).get_json()
    assert set(known) == set(unknown)
    assert unknown["display_name"] == "definitely-not-a-user", \
        "a miss must echo the input, so a hit and a miss look the same"


def test_get_recovery_is_throttled(app_module, user_id):
    client = app_module.app.test_client()
    results = [client.post("/api/get_recovery", json={"username": "eli"}).get_json()
               for _ in range(6)]
    assert results[-1]["ok"] is False
    assert "many" in results[-1]["error"].lower()


def test_get_recovery_gives_the_same_shape_for_unknown_users(app_module, user_id):
    client = app_module.app.test_client()
    unknown = client.post("/api/get_recovery",
                          json={"username": "definitely-not-a-user"}).get_json()
    assert unknown["ok"] is False
    assert "not found" not in unknown["error"].lower(), \
        "the error text confirms the account does not exist"


def test_reset_password_by_recovery_answer_is_throttled(app_module, user_id):
    client = app_module.app.test_client()
    results = [client.post("/api/reset_password",
                           json={"username": "eli", "answer": "x", "new_password": "abcdefg"}).get_json()
               for _ in range(6)]
    assert results[-1]["ok"] is False
    assert "many" in results[-1]["error"].lower()


def test_the_dead_check_username_endpoint_is_not_called(app_module):
    """It POSTed to /api/check_username, which does not exist; .catch()
    swallowed the 404 so the hint never worked. Building it would create the
    enumeration oracle this task closes."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "templates", "auth.html"), encoding="utf-8") as fh:
        html = fh.read()
    # Asserts on the call, not the string: a comment explaining why the
    # endpoint was removed is documentation worth keeping.
    assert "fetch('/api/check_username'" not in html
    assert 'fetch("/api/check_username"' not in html
    assert "checkUsername()" not in html, "the dead function is still wired up"


# ── forgot password: Brevo refused every send ───────────────────────────────
#
# Production, 2026-10-08: send_otp answered "Failed to send email. Ensure the
# API key is active." The key was fine. Brevo's Authorised-IPs protection was
# rejecting PythonAnywhere's new outbound address with a 401, and nothing in
# our log said so -- the response body with the real reason was thrown away.

class _FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self.text = body

    def json(self):
        import json as _j
        return _j.loads(self.text)


def _send(app_module, monkeypatch, status, body):
    monkeypatch.setattr(app_module, "BREVO_API_KEY", "xkeysib-test-only")
    monkeypatch.setattr(app_module.requests, "post", lambda *a, **k: _FakeResp(status, body))
    return app_module.app.test_client().post("/api/send_otp", json={"identifier": "eli"}).get_json()


def test_a_brevo_rejection_is_logged_with_its_reason(app_module, user_id, monkeypatch, caplog):
    import logging
    caplog.set_level(logging.WARNING)
    body = '{"message":"We have detected you are using an unrecognised IP address 1.2.3.4.","code":"unauthorized"}'
    res = _send(app_module, monkeypatch, 401, body)
    assert res["ok"] is False
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "401" in logged and "unrecognised IP" in logged, \
        "Brevo's actual reason never reached the log"


def test_a_brevo_rejection_does_not_blame_the_api_key(app_module, user_id, monkeypatch):
    res = _send(app_module, monkeypatch, 401, '{"message":"unrecognised IP","code":"unauthorized"}')
    assert "API key" not in res["error"], "the user-facing message names a cause it cannot know"


def test_a_successful_send_masks_the_email_address(app_module, user_id, monkeypatch):
    """Anyone typing a username used to be shown that account's full email."""
    res = _send(app_module, monkeypatch, 201, '{"messageId":"x"}')
    assert res["ok"] is True
    assert res["email"] != "eli@example.com"
    assert res["email"].endswith("@example.com") and "*" in res["email"]


def test_the_otp_screen_does_not_inject_the_email_as_html():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "templates", "auth.html"), encoding="utf-8") as fh:
        html = fh.read()
    assert "${data.email}</span>`" not in html, "data.email is interpolated into innerHTML"
