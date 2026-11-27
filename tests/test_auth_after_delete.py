"""Reported by the owner after deleting his own account: the login page kept
greeting the deleted user on the PIN screen, and a stale "Invalid username or
password." followed him onto the Create Account tab."""

import os
import re
import sqlite3


def _pin_screen_shown(html):
    m = re.search(r'id="pinScreen" style="display:(\w+)', html)
    return m.group(1) != "none"


def test_a_failed_password_login_does_not_open_the_pin_screen(client, user_id):
    """The page was rendered with the typed name as "last user", which opens
    the PIN keypad saying "Hi, <name>!" -- for a wrong password, and for an
    account that does not exist at all."""
    for name in ("eli", "nobody-here"):
        resp = client.post("/auth", data={"action": "login", "username": name, "password": "wrong-password"})
        html = resp.get_data(as_text=True)
        assert "Invalid username or password." in html
        assert not _pin_screen_shown(html), name
        assert 'var lastUserTried = "";' in html


def test_a_failed_pin_still_returns_to_the_pin_screen(client, user_id):
    html = client.post("/auth", data={"action": "pin_login", "username": "eli", "pin": "000000"}).get_data(as_text=True)
    assert _pin_screen_shown(html)


def test_the_page_forgets_a_user_before_it_decides_what_to_show(client):
    """Both "forget this user" steps ran AFTER initAuth() had already put the
    PIN screen up from the saved name, so they changed nothing on screen."""
    html = client.get("/auth?deleted=1").get_data(as_text=True)
    start = html.index("initAuth(); // Instant execution")
    assert html.index("document.body.dataset.accountDeleted") < start
    assert 'data-account-deleted="1"' in html
    failed = client.post("/auth", data={"action": "login", "username": "x", "password": "y"}).get_data(as_text=True)
    assert failed.index("localStorage.removeItem('ff_saved_username');") < failed.index("initAuth(); // Instant execution")


def test_switching_tabs_clears_the_old_message(client):
    html = client.get("/auth").get_data(as_text=True)
    body = html[html.index("function switchTab(tab){"):][:900]
    assert ".ff-alert" in body and "remove()" in body


def test_a_deleted_account_frees_its_username_and_email(app_module, auth_client, user_id):
    resp = auth_client.post("/account/delete", data={"confirm_text": "DELETE", "password": "secret123"})
    assert resp.status_code == 302 and "deleted=1" in resp.headers["Location"]
    c = app_module.app.test_client()
    resp = c.post("/auth", data={"action": "register", "username": "eli", "email": "ELI@example.com",
                                 "password": "newsecret1", "first_name": "Eli", "last_name": "J"},
                  follow_redirects=True)
    page = resp.get_data(as_text=True)
    assert "already in use" not in page and "already taken" not in page
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    n = conn.execute("SELECT COUNT(*) FROM users WHERE username='eli'").fetchone()[0]
    conn.close()
    assert n == 1


def test_a_rejected_registration_keeps_what_was_typed(client, user_id):
    """"Email address is already in use." came back with every field blank:
    three steps of typing lost for one wrong value."""
    resp = client.post("/auth", data={"action": "register", "username": "newbie", "email": "eli@example.com",
                                      "password": "newsecret1", "first_name": "Ana", "last_name": "Cruz"},
                       follow_redirects=True)
    page = resp.get_data(as_text=True)
    assert "Email address is already in use." in page
    assert 'value="Ana"' in page and 'value="Cruz"' in page and 'value="newbie"' in page
    assert "newsecret1" not in page, "never send a password back"
