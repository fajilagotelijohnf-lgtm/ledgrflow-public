"""Phase 4: notification categories and paging, account presets, greeting.

User-facing paths read the form off the rendered page and submit what it
contains (AGENTS.md, rule 7).
"""
import html as _html
import os
import re
import sqlite3
from datetime import date, datetime, timedelta


def _db():
    c = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    c.row_factory = sqlite3.Row
    return c


def _notifs(user_id, n, title="Note {i}", category="general", start=None):
    """Insert n notifications, newest last-numbered first."""
    base = start or datetime(2026, 10, 1, 8, 0, 0)
    c = _db()
    for i in range(n):
        c.execute("INSERT INTO notifications(user_id,title,body,type,created_at,category) "
                  "VALUES(?,?,?,?,?,?)",
                  (user_id, title.format(i=i), "body", "info",
                   (base + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S"), category))
    c.commit()
    c.close()


def _unread(user_id):
    c = _db()
    n = c.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0",
                  (user_id,)).fetchone()[0]
    c.close()
    return n


def _titles(page):
    return re.findall(r'<div class="notif-title"[^>]*>([^<]+)</div>', page)


def _form(page, action):
    """The fields a <form> posting to `action` would submit."""
    m = re.search(r'<form[^>]*action="%s"[^>]*>(.*?)</form>' % re.escape(action), page, re.S)
    assert m, "no form posting to %s" % action
    return dict(re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', m.group(1)))


# ── 1. notifications ────────────────────────────────────────────────────────

def test_migration_adds_notification_category(db):
    cols = {r["name"] for r in db.execute("PRAGMA table_info(notifications)").fetchall()}
    assert "category" in cols


def test_due_reminders_are_filed_under_bills(client, user_id):
    c = _db()
    c.execute("INSERT INTO obligations(user_id,type,name,amount,total_amount,schedule_type,"
              "due_date,frequency,start_date,amount_paid,status) "
              "VALUES(?,'BILL','Meralco',1500,1500,'Exact Date',?,'', ?,0,'Pending')",
              (user_id, (date.today() - timedelta(days=2)).isoformat(), date.today().isoformat()))
    c.commit()
    c.close()
    client.post("/auth", data={"action": "login", "username": "eli", "password": "secret123"})
    c = _db()
    rows = c.execute("SELECT title, category FROM notifications WHERE user_id=?", (user_id,)).fetchall()
    c.close()
    assert rows and all(r["category"] == "bills" for r in rows)


def test_the_page_shows_twenty_at_a_time(auth_client, user_id):
    _notifs(user_id, 45)
    p1 = auth_client.get("/notifications").get_data(as_text=True)
    assert len(_titles(p1)) == 20
    assert _titles(p1)[0] == "Note 44"           # newest first
    p3 = auth_client.get("/notifications?page=3").get_data(as_text=True)
    assert len(_titles(p3)) == 5
    assert "Page 3 of 3" in p3


def test_out_of_range_and_junk_pages_are_clamped(auth_client, user_id):
    _notifs(user_id, 25)
    last = auth_client.get("/notifications?page=99")
    assert last.status_code == 200
    assert "Page 2 of 2" in last.get_data(as_text=True)
    junk = auth_client.get("/notifications?page=abc").get_data(as_text=True)
    assert "Page 1 of 2" in junk


def test_next_link_on_the_page_reaches_page_two(auth_client, user_id):
    _notifs(user_id, 25)
    p1 = auth_client.get("/notifications").get_data(as_text=True)
    href = _html.unescape(re.search(r'<a[^>]*href="([^"]*page=2[^"]*)"', p1).group(1))
    p2 = auth_client.get(href).get_data(as_text=True)
    assert len(_titles(p2)) == 5


def test_only_the_notifications_shown_are_marked_read(auth_client, user_id):
    """It used to mark every notification read on open, including the ones
    the user never saw."""
    _notifs(user_id, 45)
    auth_client.get("/notifications")
    assert _unread(user_id) == 25


def test_unread_counts_on_the_pills_exclude_what_is_on_screen(auth_client, user_id):
    """The pills said 45 unread while the button below them said 25."""
    _notifs(user_id, 45, category="bills")
    page = auth_client.get("/notifications").get_data(as_text=True)
    pills = dict(re.findall(r'class="notif-pill[^"]*">([^<]+?) <span class="notif-count">(\d+)</span>', page))
    assert pills == {"All": "25", "Unread": "25", "Bills &amp; Debts": "25"}
    assert "Mark all as read (25)" in page


def test_mark_all_read_through_the_pages_own_form(auth_client, user_id):
    _notifs(user_id, 45)
    page = auth_client.get("/notifications").get_data(as_text=True)
    fields = _form(page, "/notifications/mark_read")
    assert "csrf_token" in fields
    auth_client.post("/notifications/mark_read", data=fields)
    assert _unread(user_id) == 0


def test_category_filter_and_legacy_rows(auth_client, user_id):
    _notifs(user_id, 3, title="Budget tip {i}", category="general")
    _notifs(user_id, 2, title="Goal {i}", category="goals")
    # Written before the column existed: NULL, classified from the title.
    c = _db()
    c.execute("INSERT INTO notifications(user_id,title,body,type) VALUES(?,?,?,?)",
              (user_id, "Overdue: Rent", "old", "danger"))
    c.execute("INSERT INTO notifications(user_id,title,body,type) VALUES(?,?,?,?)",
              (user_id, "🎉 Goal Achieved: Bike", "old", "success"))
    c.commit()
    c.close()
    bills = _titles(auth_client.get("/notifications?cat=bills").get_data(as_text=True))
    assert bills == ["Overdue: Rent"]
    goals = _titles(auth_client.get("/notifications?cat=goals").get_data(as_text=True))
    assert len(goals) == 3 and "🎉 Goal Achieved: Bike" in goals
    everything = _titles(auth_client.get("/notifications?cat=nonsense").get_data(as_text=True))
    assert len(everything) == 7


def test_unread_filter_and_empty_categories_hidden(auth_client, user_id):
    _notifs(user_id, 2, category="goals")
    page = auth_client.get("/notifications").get_data(as_text=True)
    assert "cat=goals" in page
    assert "cat=bills" not in page               # nothing to filter
    _notifs(user_id, 1, title="Fresh", category="general", start=datetime(2026, 10, 9))
    unread = _titles(auth_client.get("/notifications?cat=unread").get_data(as_text=True))
    assert unread == ["Fresh"]


def test_other_users_notifications_never_appear(auth_client, user_id, other_user):
    _notifs(other_user["user_id"], 3, title="Secret {i}")
    _notifs(user_id, 1, title="Mine")
    page = auth_client.get("/notifications").get_data(as_text=True)
    assert "Secret" not in page and "Mine" in page
    auth_client.post("/notifications/mark_read", data={})
    assert _unread(other_user["user_id"]) == 3


# ── 2. add account presets ──────────────────────────────────────────────────

def _presets(page):
    return {_html.unescape(m.group(1)): m for m in re.finditer(
        r'<option value="([^"]*)" data-name="[^"]*" data-color="(#[0-9a-fA-F]{6})" '
        r'data-rate="([0-9.]+)" data-freq="(None|Daily|Monthly)"', page)}


def test_dashboard_offers_bank_presets_with_rates(auth_client):
    page = auth_client.get("/dashboard").get_data(as_text=True)
    presets = _presets(page)
    assert "MariBank" in presets and presets["MariBank"].group(3) == "3.25"
    assert presets["MariBank"].group(4) == "Daily"
    assert presets["Cash on Hand"].group(3) == "0"
    for m in presets.values():
        assert 0 <= float(m.group(3)) <= 10
    assert "as of" in page.lower()


def test_adding_an_account_from_a_preset(auth_client, user_id):
    page = auth_client.get("/dashboard").get_data(as_text=True)
    fields = _form(page, "/add_account")
    m = _presets(page)["Maya Savings"]
    # What the dropdown's script copies into the form.
    fields.update(name=_html.unescape(m.group(1)), color=m.group(2),
                  interest_rate=m.group(3), interest_freq=m.group(4))
    auth_client.post("/add_account", data=fields)
    c = _db()
    a = c.execute("SELECT * FROM accounts WHERE user_id=? AND name='Maya Savings'", (user_id,)).fetchone()
    c.close()
    assert a and a["interest_rate"] == float(m.group(3)) and a["interest_freq"] == "Daily"


def test_add_account_rejects_bad_input(auth_client, user_id):
    auth_client.post("/add_account", data={"name": "  ", "interest_freq": "None"})
    auth_client.post("/add_account", data={"name": "Weird", "interest_rate": "3",
                                           "interest_freq": "Hourly",
                                           "color": 'red" onmouseover="x'})
    c = _db()
    rows = c.execute("SELECT name, interest_freq, color FROM accounts WHERE user_id=? "
                     "AND name NOT IN ('GCash','BPI')", (user_id,)).fetchall()
    c.close()
    assert [r["name"] for r in rows] == ["Weird"]
    assert rows[0]["interest_freq"] == "None" and rows[0]["color"] == "#0284c7"


def test_edit_account_sanitises_frequency_and_color(auth_client, user_id):
    c = _db()
    aid = c.execute("SELECT id FROM accounts WHERE user_id=? AND name='GCash'", (user_id,)).fetchone()[0]
    c.close()
    auth_client.post(f"/edit_account/{aid}", data={"color": "javascript:x", "interest_rate": "2",
                                                   "interest_freq": "Yearly"})
    c = _db()
    a = c.execute("SELECT color, interest_freq FROM accounts WHERE id=?", (aid,)).fetchone()
    c.close()
    assert a["interest_freq"] == "None" and re.fullmatch(r"#[0-9a-fA-F]{6}", a["color"])


# ── 3. greeting ─────────────────────────────────────────────────────────────

def test_greeting_boundaries(app_module):
    g = app_module.greeting_for
    assert [g(h) for h in (4, 5, 11, 12, 17, 18, 23)] == [
        "Good Evening", "Good Morning", "Good Morning", "Good Afternoon",
        "Good Afternoon", "Good Evening", "Good Evening"]


def test_dashboard_greets_by_first_name_in_philippine_time(app_module, auth_client, user_id, monkeypatch):
    c = _db()
    c.execute("UPDATE users SET display_name='Eli John' WHERE id=?", (user_id,))
    c.commit()
    c.close()
    monkeypatch.setattr(app_module, "ph_now", lambda: datetime(2026, 10, 17, 7, 30))
    page = auth_client.get("/dashboard").get_data(as_text=True)
    assert re.search(r'id="greetText"[^>]*>Hi Eli, Good Morning!<', page)


def test_greeting_escapes_the_name(auth_client, user_id):
    c = _db()
    c.execute("UPDATE users SET display_name='<img src=x onerror=alert(1)>' WHERE id=?", (user_id,))
    c.commit()
    c.close()
    page = auth_client.get("/dashboard").get_data(as_text=True)
    assert "<img src=x onerror" not in page


def test_new_copy_is_english_without_ellipses(auth_client, user_id):
    """The owner asked for English-only UI and no trailing "..." in labels."""
    dash = auth_client.get("/dashboard").get_data(as_text=True)
    assert "Choose a bank or e-wallet" in dash and "Digital bank (with interest)" in dash
    pages = dash + auth_client.get("/notifications").get_data(as_text=True)         + auth_client.get("/settings/notifications").get_data(as_text=True)
    for word in ("Pumili", "Iba pa", "Lahat", "Utang", "Gastos", "Aalertuhan", "I-check",
                 "maglalagay", "Wala nang", "karaniwan", "(may interest)", "…"):
        assert word not in pages, word
