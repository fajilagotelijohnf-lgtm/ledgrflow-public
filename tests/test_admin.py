"""Owner dashboard: who may see it, what gets logged, and what it must
never show.

The page reports on every user of a finance app, so the two things that
matter most here are the gate (only the owner, and nobody when no owner is
configured) and privacy (usernames and counts, never anyone's money).
"""

import os
import re
import sqlite3
from datetime import datetime, timedelta

import pytest
from werkzeug.security import generate_password_hash

STAMP = "%Y-%m-%d %H:%M:%S"


def _conn():
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.row_factory = sqlite3.Row
    return conn


def _rows(sql, args=()):
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def _run(sql, args=()):
    conn = _conn()
    try:
        conn.execute(sql, args)
        conn.commit()
    finally:
        conn.close()


def _add_user(username, password="secret123", email=None, display=None):
    conn = _conn()
    cur = conn.execute(
        "INSERT INTO users(username,email,password_hash,display_name,onboarded) VALUES(?,?,?,?,1)",
        (username, email or username + "@example.com", generate_password_hash(password),
         display or username))
    conn.commit()
    conn.close()
    return cur.lastrowid


def _login(app_module, username, password="secret123"):
    c = app_module.app.test_client()
    c.post("/auth", data={"action": "login", "username": username, "password": password})
    return c


@pytest.fixture()
def owner_env(monkeypatch):
    """Must run BEFORE app_module imports app.py: the setting is read once."""
    monkeypatch.setenv("LEDGRFLOW_OWNER", "eli")


@pytest.fixture()
def owner_client(owner_env, app_module, user_id):
    return _login(app_module, "eli")


# ── who is the owner ────────────────────────────────────────────────────────

def test_owner_can_open_the_admin_page(owner_client):
    r = owner_client.get("/admin")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "<h1>Admin</h1>" in html
    assert 'class="page-admin"' in html


def test_owner_reaches_admin_through_the_links_on_the_page(owner_client):
    """Follow what is rendered, not a URL the test already knows."""
    for page in ("/dashboard", "/settings"):
        html = owner_client.get(page).get_data(as_text=True)
        links = re.findall(r'<a[^>]+href="([^"]+)"[^>]*class="[^"]*admin-link[^"]*"', html)
        assert links, f"no Admin link on {page}"
        for href in links:
            assert owner_client.get(href).status_code == 200
    dash = owner_client.get("/dashboard").get_data(as_text=True)
    assert re.search(r'class="side-link admin-link[^"]*"[^>]*>.*?Admin</a>', dash, re.S)
    menu = owner_client.get("/settings").get_data(as_text=True)
    assert re.search(r'settings-menu-label">Admin<', menu)


def test_a_non_owner_gets_404_and_sees_no_link(owner_env, app_module, user_id, other_user):
    c = _login(app_module, "mallory")
    assert c.get("/dashboard").status_code == 200          # really logged in
    assert c.get("/admin").status_code == 404
    for page in ("/dashboard", "/settings"):
        html = c.get(page).get_data(as_text=True)
        assert "admin-link" not in html
        assert "/admin" not in html


def test_logged_out_is_sent_to_login(owner_env, app_module, client):
    r = client.get("/admin")
    assert r.status_code == 302
    assert "/auth" in r.headers["Location"]


def test_with_no_owner_configured_nobody_can_open_it(monkeypatch, app_module, user_id):
    monkeypatch.delenv("LEDGRFLOW_OWNER", raising=False)
    assert app_module.OWNER_USERNAMES == frozenset()
    c = _login(app_module, "eli")
    assert c.get("/admin").status_code == 404
    assert "admin-link" not in c.get("/dashboard").get_data(as_text=True)


def test_an_empty_owner_setting_means_nobody(monkeypatch, app_module):
    assert app_module.parse_owners("") == frozenset()
    assert app_module.parse_owners(None) == frozenset()
    assert app_module.parse_owners(" , ,") == frozenset()


def test_owner_list_ignores_spaces_around_commas_and_keeps_case(monkeypatch, app_module):
    assert app_module.parse_owners(" Eli , BOSS,, ") == frozenset({"Eli", "BOSS"})


def test_owner_match_is_exact(monkeypatch, request):
    """It was case-insensitive, with a "lowest id wins" rule to keep a
    look-alike out. That rule failed open: once the owner's account was
    deleted, or if a case variant had registered first, the look-alike
    silently became the owner. Usernames are unique exactly as typed, so an
    exact match names one account at most."""
    monkeypatch.setenv("LEDGRFLOW_OWNER", "someone ,  ELI ")
    app_module = request.getfixturevalue("app_module")
    request.getfixturevalue("user_id")
    assert _login(app_module, "eli").get("/admin").status_code == 404


def test_a_lookalike_does_not_inherit_owner_when_the_owner_account_is_gone(owner_env, app_module, user_id):
    _add_user("Eli")
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("DELETE FROM users WHERE username='eli'")
    conn.commit()
    conn.close()
    assert _login(app_module, "Eli").get("/admin").status_code == 404


def test_a_lookalike_username_does_not_become_owner(owner_env, app_module, user_id):
    """Usernames are unique case-SENSITIVELY, so anyone can register "ELI"
    next to the owner's "eli". A case-insensitive match alone would hand that
    account every user's statistics."""
    _add_user("ELI")
    assert _login(app_module, "ELI").get("/dashboard").status_code == 200
    assert _login(app_module, "ELI").get("/admin").status_code == 404
    assert _login(app_module, "eli").get("/admin").status_code == 200


# ── what is collected ───────────────────────────────────────────────────────

def test_a_page_view_writes_one_row_with_the_endpoint_name(auth_client, user_id):
    _run("DELETE FROM request_log")
    assert auth_client.get("/history").status_code == 200
    rows = _rows("SELECT * FROM request_log")
    assert len(rows) == 1
    row = rows[0]
    assert row["endpoint"] == "history"
    assert row["method"] == "GET"
    assert row["status"] == 200
    assert row["user_id"] == user_id
    assert 0 < row["ms"] < 10000
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", row["ts"])


def test_the_path_is_never_stored(auth_client, user_id):
    """Paths carry ids and query strings carry what the user searched for."""
    _run("DELETE FROM request_log")
    auth_client.get("/history?q=PRIVATE-SEARCH-TERM")
    auth_client.get("/settings/profile")
    dump = repr(_rows("SELECT * FROM request_log"))
    assert "PRIVATE-SEARCH-TERM" not in dump
    assert "profile" not in dump and "/" not in dump


def test_static_files_and_housekeeping_are_not_logged(auth_client):
    _run("DELETE FROM request_log")
    assert auth_client.get("/static/css/custom.css").status_code == 200
    assert auth_client.get("/sw.js").status_code == 200
    assert auth_client.get("/api/csrf-token").status_code == 200
    assert auth_client.get("/no-such-page").status_code == 404
    assert _rows("SELECT * FROM request_log") == []


def test_a_request_that_raises_leaves_a_request_row_and_an_error_row(app_module, user_id):
    app = app_module.app

    def boom():
        app_module.get_db().execute("UPDATE accounts SET balance=1 WHERE user_id=?", (user_id,))
        raise ValueError("SECRET-NOTE-98765 for amount 4242.42")

    app.add_url_rule("/boom", "boom", boom)
    # Under TESTING Flask re-raises instead of answering 500; production does not.
    app.config["PROPAGATE_EXCEPTIONS"] = False
    c = _login(app_module, "eli")
    _run("DELETE FROM request_log")

    r = c.get("/boom?note=SECRET-QUERY")
    assert r.status_code == 500

    # The request's own writes are rolled back ...
    assert {a["balance"] for a in _rows("SELECT balance FROM accounts")} == {10000.0, 5000.0}
    # ... and the two log rows are not.
    reqs = _rows("SELECT * FROM request_log")
    assert [(q["endpoint"], q["status"]) for q in reqs] == [("boom", 500)]
    errs = _rows("SELECT * FROM error_log")
    assert len(errs) == 1
    err = errs[0]
    assert err["kind"] == "ValueError"
    assert err["endpoint"] == "boom"
    assert err["user_id"] == user_id
    assert re.fullmatch(r"tests/test_admin\.py:\d+", err["location"].replace(os.sep, "/"))
    dump = repr(errs) + repr(reqs)
    for leak in ("SECRET", "98765", "4242", "amount"):
        assert leak not in dump


def test_an_error_is_logged_even_when_flask_reraises_it(app_module, user_id):
    """The same thing with exceptions propagating, as the rest of this suite runs."""
    app = app_module.app

    def boom():
        raise KeyError("PRIVATE")

    app.add_url_rule("/boom", "boom", boom)
    c = _login(app_module, "eli")
    with pytest.raises(KeyError):
        c.get("/boom")
    errs = _rows("SELECT * FROM error_log")
    assert [(e["kind"], e["endpoint"]) for e in errs] == [("KeyError", "boom")]
    assert "PRIVATE" not in repr(errs)
    assert _rows("SELECT status FROM request_log WHERE endpoint='boom'") == [{"status": 500}]


def test_a_failing_log_write_does_not_break_the_response(app_module, auth_client, monkeypatch):
    import db as dbmod

    def broken(entry):
        raise sqlite3.OperationalError("database is locked")

    _run("DELETE FROM request_log")
    monkeypatch.setattr(dbmod, "_insert_logs", broken)
    r = auth_client.get("/history")
    assert r.status_code == 200
    assert "History" in r.get_data(as_text=True)
    assert _rows("SELECT * FROM request_log") == []


def test_the_log_write_does_not_wait_long_for_a_lock(app_module):
    import db as dbmod
    assert dbmod.LOG_LOCK_WAIT <= 0.5


def test_a_locked_database_costs_the_request_a_moment_not_seconds(app_module, auth_client):
    """Another writer holds the lock: the page still answers, quickly, and
    the log row is simply dropped."""
    import time
    _run("DELETE FROM request_log")
    blocker = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    blocker.execute("BEGIN IMMEDIATE")
    try:
        started = time.perf_counter()
        r = auth_client.get("/settings/about")       # a page that only reads
        took = time.perf_counter() - started
    finally:
        blocker.rollback()
        blocker.close()
    assert r.status_code == 200
    assert took < 2.0
    assert _rows("SELECT * FROM request_log") == []


def test_retention_deletes_only_old_rows_and_only_once_a_day(app_module, client):
    import db as dbmod
    now = datetime.utcnow()
    old = (now - timedelta(days=31)).strftime(STAMP)
    recent = (now - timedelta(days=29)).strftime(STAMP)

    def seed(ts):
        _run("INSERT INTO request_log(ts,endpoint,method,status,ms) VALUES(?,?,?,?,?)",
             (ts, "seeded", "GET", 200, 1.0))
        _run("INSERT INTO error_log(ts,endpoint,kind,location) VALUES(?,?,?,?)",
             (ts, "seeded", "Seeded", "x.py:1"))

    def seeded(table):
        return [r["ts"] for r in _rows(f"SELECT ts FROM {table} WHERE endpoint='seeded' ORDER BY ts")]

    seed(old)
    seed(recent)
    client.get("/auth")
    assert seeded("request_log") == [recent]
    assert seeded("error_log") == [recent]

    seed(old)                       # same day: the sweep has already run
    client.get("/auth")
    assert seeded("request_log") == [old, recent]

    dbmod._last_prune = None        # a new day, or a restarted process
    client.get("/auth")
    assert seeded("request_log") == [recent]
    assert seeded("error_log") == [recent]


def test_registration_records_when_the_account_was_created(app_module, client):
    client.post("/auth", data={
        "action": "register", "username": "newbie", "email": "newbie@example.com",
        "password": "secret123", "first_name": "New", "last_name": "Bie"})
    row = _rows("SELECT created_at FROM users WHERE username='newbie'")
    assert row, "registration failed"
    made = datetime.strptime(row[0]["created_at"], STAMP)
    assert abs((datetime.utcnow() - made).total_seconds()) < 120


def test_existing_users_keep_working_without_a_join_date(owner_client, user_id):
    assert _rows("SELECT created_at FROM users WHERE id=?", (user_id,)) == [{"created_at": None}]
    assert "before tracking" in owner_client.get("/admin").get_data(as_text=True)


# ── arithmetic ──────────────────────────────────────────────────────────────

def test_percentile_on_a_known_set(app_module):
    p = app_module.percentile
    hundred = list(range(1, 101))
    assert p(hundred, 95) == 95
    assert p(hundred, 50) == 50
    assert p(hundred, 100) == 100
    assert p(list(reversed(hundred)), 95) == 95        # order does not matter
    assert p([10, 20, 30, 40], 95) == 40
    assert p([10, 20, 30, 40], 50) == 20
    assert p([7], 95) == 7
    assert p([], 95) is None


def test_performance_table_is_computed_from_the_log(owner_client, app_module):
    _run("DELETE FROM request_log")
    now = datetime.utcnow().strftime(STAMP)
    for ms in range(1, 101):
        _run("INSERT INTO request_log(ts,user_id,endpoint,method,status,ms) VALUES(?,?,?,?,?,?)",
             (now, 1, "history", "GET", 200, float(ms)))
    _run("INSERT INTO request_log(ts,user_id,endpoint,method,status,ms) VALUES(?,?,?,?,?,?)",
         (now, 1, "budgets", "GET", 200, 900.0))
    with app_module.app.test_request_context("/"):
        stats = app_module.admin_stats(app_module.get_db())
    perf = {p["endpoint"]: p for p in stats["perf"]}
    assert perf["history"]["count"] == 100
    assert perf["history"]["avg"] == pytest.approx(50.5)
    assert perf["history"]["p95"] == 95
    assert perf["history"]["max"] == 100
    assert [p["endpoint"] for p in stats["perf"]][:2] == ["budgets", "history"]   # slowest average first
    assert stats["slowest"][0]["ms"] == 900.0
    assert len(stats["slowest"]) == 10


def test_active_users_follow_the_philippine_day(owner_client, app_module, user_id, monkeypatch):
    """23:30 UTC yesterday is already 7:30 this morning in Manila."""
    _run("DELETE FROM request_log")
    other = _add_user("second")
    ph_now = datetime(2026, 11, 10, 9, 0, 0)                  # 01:00 UTC
    monkeypatch.setattr(app_module, "ph_now", lambda: ph_now)
    _run("INSERT INTO request_log(ts,user_id,endpoint,method,status,ms) VALUES(?,?,?,?,?,?)",
         ("2026-11-09 23:30:00", user_id, "dashboard", "GET", 200, 5.0))      # Nov 10, 07:30 PH
    _run("INSERT INTO request_log(ts,user_id,endpoint,method,status,ms) VALUES(?,?,?,?,?,?)",
         ("2026-11-09 15:30:00", other, "dashboard", "GET", 200, 5.0))        # Nov 9, 23:30 PH
    with app_module.app.test_request_context("/"):
        stats = app_module.admin_stats(app_module.get_db())
    assert stats["active_today"] == 1
    assert stats["active_7"] == 2
    assert stats["active_30"] == 2


# ── the page ────────────────────────────────────────────────────────────────

def test_page_shows_counts_usage_and_system_facts(owner_client, user_id):
    today = datetime.utcnow() + timedelta(hours=8)
    conn = _conn()
    aid = conn.execute("SELECT id FROM accounts WHERE user_id=? LIMIT 1", (user_id,)).fetchone()[0]
    for i in range(3):
        conn.execute(
            "INSERT INTO transactions(user_id,account_id,type,amount,category,note,date) VALUES(?,?,?,?,?,?,?)",
            (user_id, aid, "EXPENSE", 10, "Others", "n", today.strftime(STAMP)))
    conn.execute("INSERT INTO obligations(user_id,type,name,amount) VALUES(?,?,?,?)",
                 (user_id, "BILL", "Rent", 100))
    conn.execute("INSERT INTO error_log(user_id,endpoint,kind,location) VALUES(?,?,?,?)",
                 (user_id, "record", "ZeroDivisionError", "app.py:999"))
    conn.commit()
    conn.close()
    owner_client.get("/history")

    html = owner_client.get("/admin").get_data(as_text=True)
    for heading in ("People", "Usage", "Performance", "Errors", "System"):
        assert heading in html
    # the per-user row: username, 2 accounts, 3 records, 1 bill
    row = re.search(r"<tr[^>]*>\s*<td[^>]*>eli</td>(.*?)</tr>", html, re.S)
    assert row, "no row for eli"
    cells = re.findall(r"<td[^>]*>\s*(.*?)\s*</td>", row.group(1), re.S)
    assert cells[2:] == ["2", "3", "1"]
    assert "ZeroDivisionError" in html and "app.py:999" in html
    assert "History" in html                      # page views use the page's name
    assert today.strftime("%b %d, %Y") in html    # Philippine date, written out
    assert "Python" in html and "Flask" in html
    # the chart's data: 14 days, today last, with today's three records
    data = re.search(r'<script type="application/json" id="admin-records">(.*?)</script>', html, re.S)
    assert data
    import json
    series = json.loads(data.group(1))
    assert len(series["labels"]) == 14 and len(series["counts"]) == 14
    assert series["counts"][-1] == 3
    assert series["labels"][-1] == today.strftime("%b %d")


def test_admin_page_has_no_forms_and_writes_nothing_but_its_own_log_row(owner_client):
    before = {t: _rows(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"]
              for t in ("users", "accounts", "transactions", "obligations", "notifications", "error_log")}
    html = owner_client.get("/admin").get_data(as_text=True)
    assert "<form" not in html
    after = {t: _rows(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] for t in before}
    assert after == before
    assert owner_client.post("/admin").status_code == 405


def test_admin_page_never_shows_another_users_money_or_identity(owner_client, app_module, user_id):
    """PRIVACY. Usernames and counts only."""
    uid = _add_user("quietuser", email="zebra.private@secretmail.test", display="Zenobia Quartermaine")
    today = (datetime.utcnow() + timedelta(hours=8)).strftime(STAMP)
    amounts = [87654.32, 73915.57, 44172.25, 61284.44, 55123.99, 91827.36, 31415.92, 27182.81, 43210.98]
    bal, spent, bonus, due, total, target, saved, budget, planned = amounts
    conn = _conn()
    cur = conn.execute(
        "INSERT INTO accounts(user_id,name,balance,color,sort_order,is_visible) VALUES(?,?,?,?,?,1)",
        (uid, "Xanadu Vault", bal, "#123456", 0))
    aid = cur.lastrowid
    conn.execute(
        "INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (uid, aid, "EXPENSE", spent, "Kryptonite Fund", "paid Dr Moreau in cash",
         '{"Bonus":%s}' % bonus, today))
    conn.execute(
        "INSERT INTO obligations(user_id,type,name,amount,total_amount,category) VALUES(?,?,?,?,?,?)",
        (uid, "DEBT", "Loan from Tito Baltazar", due, total, "Hushmoney"))
    conn.execute("INSERT INTO goals(user_id,name,target_amount,current_amount) VALUES(?,?,?,?)",
                 (uid, "Operation Moonshot", target, saved))
    conn.execute("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)",
                 (uid, "Contraband", budget, today[:7]))
    conn.execute("INSERT INTO notifications(user_id,title,body) VALUES(?,?,?)",
                 (uid, "Low Balance: Xanadu Vault", "Only a little left"))
    conn.execute("INSERT INTO planned_expenses(user_id,name,amount,note) VALUES(?,?,?,?)",
                 (uid, "Yacht deposit", planned, "hush"))
    conn.commit()
    conn.close()
    # The second user really uses the app, so they appear in every section.
    assert _login(app_module, "quietuser").get("/history").status_code == 200

    html = owner_client.get("/admin").get_data(as_text=True)
    assert "quietuser" in html                    # the username IS shown
    secrets_ = [
        "zebra.private", "secretmail", "Zenobia", "Quartermaine",
        "Xanadu", "Kryptonite", "Moreau", "Bonus", "Tito Baltazar", "Hushmoney",
        "Moonshot", "Contraband", "Low Balance", "a little left", "Yacht", "hush",
    ]
    for value in amounts:
        whole = int(value)
        secrets_ += [str(whole), f"{whole:,}"]
    leaked = [s for s in secrets_ if s in html]
    assert leaked == []
    # and the owner's own email is not on it either
    assert "eli@example.com" not in html
