"""CSRF enforcement. Unlike the other modules, these run with CSRF ENABLED."""
import re

import pytest

UNSAFE_ROUTES = [
    "/complete_onboarding", "/reset_onboarding", "/set_theme",
    "/edit_account/1", "/reorder_accounts", "/toggle_account/1",
    "/delete_account/1", "/add_account", "/record", "/add_obligation",
    "/delete_obligation/1", "/edit_goal/1", "/delete_transaction/1",
    "/add_budget", "/delete_budget/1", "/add_goal", "/delete_goal/1",
    "/add_planned", "/delete_planned/1", "/clear_notifications",
    "/settings/save", "/api/save_subscription",
]


@pytest.fixture()
def csrf_client(app_module, user_id):
    """Authenticated client with CSRF enforcement switched on."""
    app_module.app.config["WTF_CSRF_ENABLED"] = False
    c = app_module.app.test_client()
    c.post("/auth", data={"action": "login", "username": "eli", "password": "secret123"})
    app_module.app.config["WTF_CSRF_ENABLED"] = True
    yield c
    app_module.app.config["WTF_CSRF_ENABLED"] = False


@pytest.mark.parametrize("route", UNSAFE_ROUTES)
def test_post_without_a_token_is_rejected(csrf_client, route):
    assert csrf_client.post(route, data={}).status_code == 400, \
        f"{route} accepted a POST with no CSRF token"


def test_a_get_request_needs_no_token(csrf_client):
    assert csrf_client.get("/dashboard").status_code == 200


def test_every_form_carries_a_token(csrf_client):
    """A missed form breaks that feature at runtime, not at import."""
    for page in ["/dashboard", "/record", "/obligations", "/history",
                 "/budgets", "/settings", "/notifications", "/analytics"]:
        html = csrf_client.get(page).get_data(as_text=True)
        forms = re.findall(r"<form\b[^>]*>(.*?)</form>", html, re.S | re.I)
        for i, body in enumerate(forms):
            assert 'name="csrf_token"' in body, f"{page} form #{i + 1} has no csrf_token"


def test_layout_exposes_the_token_to_scripts(csrf_client):
    html = csrf_client.get("/dashboard").get_data(as_text=True)
    assert re.search(r'<meta name="csrf-token" content="[^"]+"', html)


def test_a_valid_token_is_accepted(csrf_client, user_id):
    html = csrf_client.get("/record").get_data(as_text=True)
    token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)
    resp = csrf_client.post("/add_budget",
                            data={"category": "Food & Dining", "amount": "500",
                                  "csrf_token": token})
    assert resp.status_code in (200, 302), "a valid token was rejected"


@pytest.mark.parametrize("route", [
    "/api/send_otp", "/api/verify_otp", "/api/reset_password_otp",
    "/api/get_recovery", "/api/reset_password", "/get_name",
])
def test_pre_login_endpoints_are_exempt(app_module, route):
    """These are reached before a session exists, so they cannot carry a
    token. Rate limiting protects them instead."""
    app_module.app.config["WTF_CSRF_ENABLED"] = True
    try:
        client = app_module.app.test_client()
        assert client.post(route, json={}).status_code != 400
    finally:
        app_module.app.config["WTF_CSRF_ENABLED"] = False


# ── production: a login screen left open past the session lifetime ──────────
#
# 2026-10-08, from the access log: POST /auth -> 400 "CSRF session token is
# missing", then get_recovery, get_recovery, send_otp. A user with a correct
# password could not sign in and went to reset it.
#
# The token lives in the session and the session lives 15 minutes. A login or
# PIN screen left open longer -- typically right after the inactivity
# auto-logout -- holds a token for a session that no longer exists. Only the
# login page is affected: on every other page the user is logged out anyway.

def _csrf_on(app_module):
    app_module.app.config["WTF_CSRF_ENABLED"] = True


def _page_token(html):
    return re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)


def _expire_session(client):
    client.delete_cookie("session")


def test_a_stale_login_page_token_is_rejected_after_the_session_expires(app_module, user_id):
    """Pins the failure itself, so the fix below is proven against it."""
    _csrf_on(app_module)
    try:
        c = app_module.app.test_client()
        stale = _page_token(c.get("/auth").get_data(as_text=True))
        _expire_session(c)
        r = c.post("/auth", data={"action": "login", "username": "eli",
                                  "password": "secret123", "csrf_token": stale})
        assert r.status_code == 400
    finally:
        app_module.app.config["WTF_CSRF_ENABLED"] = False


def test_a_fresh_token_fetched_before_submit_lets_the_login_through(app_module, user_id):
    """The path auth.html now takes: fetch a fresh token, then submit."""
    _csrf_on(app_module)
    try:
        c = app_module.app.test_client()
        c.get("/auth")
        _expire_session(c)
        r = c.get("/api/csrf-token")
        assert r.status_code == 200
        assert "no-store" in r.headers.get("Cache-Control", "")
        fresh = r.get_json()["token"]
        r = c.post("/auth", data={"action": "login", "username": "eli",
                                  "password": "secret123", "csrf_token": fresh})
        assert r.status_code == 302, "login with a freshly fetched token was rejected"
    finally:
        app_module.app.config["WTF_CSRF_ENABLED"] = False


def test_a_fresh_token_lets_a_pin_login_through(app_module, user_id):
    from werkzeug.security import generate_password_hash
    import os, sqlite3
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("UPDATE users SET pin_hash=? WHERE id=?", (generate_password_hash("246810"), user_id))
    conn.commit(); conn.close()
    _csrf_on(app_module)
    try:
        c = app_module.app.test_client()
        c.get("/auth")
        _expire_session(c)
        fresh = c.get("/api/csrf-token").get_json()["token"]
        r = c.post("/auth", data={"action": "pin_login", "username": "eli", "pin": "246810",
                                  "csrf_token": fresh},
                   headers={"X-Requested-With": "XMLHttpRequest"})
        assert r.status_code == 200 and r.get_json()["ok"] is True
    finally:
        app_module.app.config["WTF_CSRF_ENABLED"] = False


def test_an_ajax_csrf_failure_answers_in_json_not_a_html_page(app_module, user_id):
    """The PIN screen called res.json() on the HTML error page, the parse
    failed, and its catch() counted it as a wrong PIN -- 'Incorrect PIN, 2
    attempts left' for a correct PIN, then the saved username was wiped."""
    _csrf_on(app_module)
    try:
        c = app_module.app.test_client()
        r = c.post("/auth", data={"action": "pin_login", "username": "eli", "pin": "000000"},
                   headers={"X-Requested-With": "XMLHttpRequest"})
        assert r.status_code == 400
        body = r.get_json(silent=True)
        assert body is not None, "AJAX caller got HTML, so its JSON parse fails"
        assert body["ok"] is False and body.get("csrf") is True
    finally:
        app_module.app.config["WTF_CSRF_ENABLED"] = False


def _auth_html():
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "templates", "auth.html"), encoding="utf-8") as fh:
        return fh.read()


def test_auth_page_refreshes_the_token_before_every_submit():
    html = _auth_html()
    assert "/api/csrf-token" in html, "auth.html never fetches a fresh token"
    pin_block = html[html.index("if(pinStr.length === 6)"):html.index("function handlePinError")]
    assert "freshCsrf()" in pin_block, "the PIN submit does not refresh the token first"
    for form_id in ("loginForm", "regForm"):
        assert f"'{form_id}'" in html[html.index("function submitFresh"):], \
            f"{form_id} is not guarded by a token refresh"
    assert "getElementById('regForm').submit()" not in html, \
        "a programmatic submit bypasses the refresh; use submitFresh()"


def test_pin_screen_does_not_count_a_session_problem_as_a_wrong_pin():
    html = _auth_html()
    pin_block = html[html.index("if(pinStr.length === 6)"):html.index("function handlePinError")]
    assert "data.csrf" in pin_block and "res.status === 429" in pin_block.replace("res.status===429", "res.status === 429"), \
        "a CSRF or throttle response still falls through to handlePinError()"
