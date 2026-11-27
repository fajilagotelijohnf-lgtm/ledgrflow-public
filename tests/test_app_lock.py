"""Reported by the owner from the home-screen app on an iPhone (2026-11-11)."""

import os
import re
import sqlite3

from werkzeug.security import generate_password_hash

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_no_stray_please_log_in_message(app_module, client, user_id):
    """Flask-Login flashes "Please log in to access this page." for EVERY
    unauthenticated request to a protected URL, not only pages a person
    opened: the service worker's precache of /dashboard, /record and the rest
    while signed out, and the inactivity timer's own jump to /logout after the
    session had already expired. Nothing rendered those, so the messages sat
    in the session and appeared on Home after the next sign-in."""
    for path in ("/dashboard", "/record", "/obligations", "/logout"):
        resp = client.get(path)
        assert resp.status_code == 302 and "/auth" in resp.headers["Location"], path
    client.post("/auth", data={"action": "login", "username": "eli", "password": "secret123"})
    home = client.get("/dashboard").get_data(as_text=True)
    assert "Please log in" not in home


def _set_pin(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("UPDATE users SET pin_hash=? WHERE id=?", (generate_password_hash("123456"), user_id))
    conn.commit()
    conn.close()


def test_pages_say_whether_the_user_has_a_pin(auth_client, user_id):
    """The app lock only makes sense when there is a PIN to unlock with."""
    assert 'data-has-pin="1"' not in auth_client.get("/dashboard").get_data(as_text=True)
    _set_pin(user_id)
    assert 'data-has-pin="1"' in auth_client.get("/dashboard").get_data(as_text=True)


def test_the_installed_app_locks_when_reopened(auth_client, user_id):
    """The session lasts 15 minutes, so closing the home-screen app and opening
    it again within that time went straight in. An installed app with a PIN now
    asks for it on a fresh launch and after a minute in the background."""
    _set_pin(user_id)
    html = auth_client.get("/dashboard").get_data(as_text=True)
    lock = html[html.index("// ── APP LOCK"):][:2600]
    assert "display-mode: standalone" in lock and "navigator.standalone" in lock, "home-screen app only"
    assert "dataset.hasPin" in lock
    assert "sessionStorage" in lock and "visibilitychange" in lock
    assert "'/logout'" in lock


def test_signing_in_marks_the_app_unlocked(client):
    """Otherwise the lock would fire on the page right after signing in."""
    html = client.get("/auth").get_data(as_text=True)
    assert html.count("sessionStorage.setItem('ff_unlocked'") >= 1


def test_the_home_screen_app_fills_the_screen_on_first_paint():
    """iOS, home-screen app, translucent status bar: on the first page after
    launch the viewport is short by the status-bar inset, so the bottom bar
    floats above an empty strip until the next navigation."""
    with open(os.path.join(ROOT, "static", "css", "custom.css"), encoding="utf-8") as fh:
        css = fh.read()
    assert re.search(r"@media \(display-mode: ?standalone\)\{\s*html\{min-height:calc\(100% \+ env\(safe-area-inset-top", css)
