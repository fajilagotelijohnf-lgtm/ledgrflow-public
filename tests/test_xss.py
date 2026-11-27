import os
import re
import sqlite3

SCRIPT_BLOCK = re.compile(r"<script\b.*?</script\s*>", re.S | re.I)


def _outside_scripts(html):
    """The page with every script element removed -- i.e. what a reader sees."""
    return SCRIPT_BLOCK.sub("", html)


def _register(client, username):
    return client.post("/auth", data={
        "action": "register", "username": username, "email": f"{abs(hash(username))}@x.com",
        "password": "secret123", "first_name": "A", "last_name": "B"})


def test_registration_rejects_a_script_tag_in_the_username(app_module):
    client = app_module.app.test_client()
    _register(client, "</script><script>alert(1)</script>")
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    n = conn.execute("SELECT COUNT(*) FROM users WHERE username LIKE '%script%'").fetchone()[0]
    conn.close()
    assert n == 0, "a username containing a script tag was accepted"


def test_registration_rejects_a_quote_in_the_username(app_module):
    client = app_module.app.test_client()
    _register(client, "ev'il\"user")
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    n = conn.execute("SELECT COUNT(*) FROM users WHERE username LIKE '%il%'").fetchone()[0]
    conn.close()
    assert n == 0


def test_registration_accepts_an_ordinary_username(app_module):
    client = app_module.app.test_client()
    _register(client, "eli.john_2026-b")
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    n = conn.execute("SELECT COUNT(*) FROM users WHERE username='eli.john_2026-b'").fetchone()[0]
    conn.close()
    assert n == 1, "a legitimate username was rejected"


def test_layout_does_not_interpolate_the_username_into_script_source(auth_client):
    """The value must arrive as data, not as JS source."""
    html = auth_client.get("/dashboard").get_data(as_text=True)
    assert "localStorage.setItem('ff_saved_username', '" not in html


def test_layout_passes_user_data_through_a_data_attribute(auth_client):
    html = auth_client.get("/dashboard").get_data(as_text=True)
    assert re.search(r'data-username="[^"]*"', html), "no data-username attribute found"


def test_obligations_has_no_inline_onclick_built_from_a_name(auth_client, user_id):
    """The delegated listener still *calls* confirmDelOb, so assert on the
    inline handler specifically rather than on the function name."""
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute(
        "INSERT INTO obligations(user_id,type,name,amount,total_amount,schedule_type,"
        "start_date,amount_paid,status) VALUES(?,'BILL',?,500,500,'Exact Date','2026-01-01',0,'Pending')",
        (user_id, "Tricky\\' name"))
    conn.commit()
    conn.close()
    html = auth_client.get("/obligations").get_data(as_text=True)
    assert 'onclick="confirmDelOb(' not in html, "delete buttons still build JS from the name inline"
    assert 'class="ob-del-btn"' in html, "the data-driven delete button is missing"


def test_a_csp_header_is_present_and_report_only(auth_client):
    """Report-only: the codebase is heavily inline-scripted, so an enforcing
    policy would break it immediately. Enforcement is Phase 3/4."""
    resp = auth_client.get("/dashboard")
    assert resp.headers.get("Content-Security-Policy-Report-Only")
    assert resp.headers.get("Content-Security-Policy") is None, \
        "an enforcing CSP would break the inline scripts this app relies on"


def test_security_headers_are_present(auth_client):
    resp = auth_client.get("/dashboard")
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("Referrer-Policy") == "same-origin"


# ── regression: a closing script tag hidden in a JS comment ─────────────────
#
# Shipped, and caught in production rather than here. A comment in
# layout.html explaining the XSS fix contained a literal closing script tag.
# The HTML parser ends a script element at the FIRST one it sees -- a comment
# or a string is no exception -- so the block terminated early and the
# remaining JavaScript rendered on the page as visible text.
#
# Tag counts do NOT catch it: the stray close and the real one balance out.


def test_no_closing_script_tag_hides_in_a_js_comment():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tdir = os.path.join(root, "templates")
    needle = "</" + "script"
    for name in sorted(os.listdir(tdir)):
        if not name.endswith(".html"):
            continue
        with open(os.path.join(tdir, name), encoding="utf-8") as fh:
            for n, line in enumerate(fh, 1):
                at = line.find(needle)
                if at == -1:
                    continue
                comment = line.find("//")
                assert not (0 <= comment < at), (
                    f"{name}:{n} has a closing script tag inside a JS comment -- "
                    f"the block ends there. Escape the slash."
                )


def test_layout_script_body_is_not_leaked_as_visible_text(auth_client):
    """The functional guard: markers from deep inside layout's script block
    must never appear outside a script element."""
    outside = _outside_scripts(auth_client.get("/dashboard").get_data(as_text=True))
    for marker in ("dataset.username", "resetInactivity", "globalFormat", "handleScroll"):
        assert marker not in outside, f"{marker!r} leaked outside a script element"


def _visible_text(html):
    """What a reader actually sees: scripts, styles and all markup removed.

    Attributes go with the tags, so a legitimate inline onclick containing
    document.getElementById() is not mistaken for leaked script.
    """
    body = SCRIPT_BLOCK.sub("", html)
    body = re.sub(r"<style\b.*?</style\s*>", "", body, flags=re.S | re.I)
    return re.sub(r"<[^>]+>", " ", body)


def test_no_page_shows_javascript_as_visible_text(auth_client):
    """The shape the production bug took: the script block ended early and
    its remaining source rendered on the page for the user to read."""
    for page in ["/dashboard", "/record", "/obligations", "/history",
                 "/budgets", "/settings", "/notifications", "/analytics"]:
        text = _visible_text(auth_client.get(page).get_data(as_text=True))
        for marker in ("addEventListener(", "document.getElementById(",
                       "localStorage.setItem(", "function ("):
            assert marker not in text, f"{page}: {marker!r} is visible as page text"
