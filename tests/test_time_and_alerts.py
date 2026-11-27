"""Philippine time everywhere, and the three alerts the settings page offered
but nothing ever sent (over budget, large transaction, low balance).

The server's clock is UTC. Every "today" used to come from it, so from
midnight to 8am in Manila the app still thought it was yesterday.
"""
import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta


def _db():
    c = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    c.row_factory = sqlite3.Row
    return c


def _exec(sql, *args):
    c = _db()
    cur = c.execute(sql, args)
    c.commit()
    c.close()
    return cur.lastrowid


def _titles(user_id):
    c = _db()
    t = [r["title"] for r in c.execute(
        "SELECT title FROM notifications WHERE user_id=? ORDER BY id", (user_id,))]
    c.close()
    return t


def _acct(user_id, name):
    c = _db()
    aid = c.execute("SELECT id FROM accounts WHERE user_id=? AND name=?", (user_id, name)).fetchone()[0]
    c.close()
    return aid


def _record(client, **fields):
    """Submit the record form the way the page does: fresh _idem token from it."""
    page = client.get("/record").get_data(as_text=True)
    token = re.search(r'name="_idem"\s+value="([^"]+)"', page).group(1)
    data = {"type": "EXPENSE", "category": "Food & Dining", "note": "", "_idem": token}
    data.update({k: str(v) for k, v in fields.items()})
    return client.post("/record", data=data)


def _set_prefs(user_id, **prefs):
    c = _db()
    p = json.loads(c.execute("SELECT preferences FROM users WHERE id=?", (user_id,)).fetchone()[0] or "{}")
    p.update(prefs)
    c.execute("UPDATE users SET preferences=? WHERE id=?", (json.dumps(p), user_id))
    c.commit()
    c.close()


# ── Philippine time ─────────────────────────────────────────────────────────

def test_no_utc_today_left_in_the_code():
    """date.today() and SQLite date('now') are UTC on the server."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    offenders = []
    for name in ("app.py", "db.py", "schedule.py", "security.py"):
        with open(os.path.join(root, name), encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                if ("date.today()" in line and "never date.today()" not in line) \
                        or "date('now'" in line or "datetime.now()" in line:
                    offenders.append(f"{name}:{n}: {line.strip()}")
    assert offenders == []


def test_due_today_follows_the_philippine_date(app_module, client, user_id, monkeypatch):
    """At 1am in Manila the UTC date is still yesterday."""
    manila = datetime.combine(date.today() + timedelta(days=1), datetime.min.time()) + timedelta(hours=1)
    monkeypatch.setattr(app_module, "ph_now", lambda: manila)
    _exec("INSERT INTO obligations(user_id,type,name,amount,total_amount,schedule_type,due_date,"
          "frequency,start_date,amount_paid,status) VALUES(?,'BILL','Water',300,300,'Exact Date',?,'',?,0,'Pending')",
          user_id, manila.date().isoformat(), date.today().isoformat())
    client.post("/auth", data={"action": "login", "username": "eli", "password": "secret123"})
    assert "Due Today: Water" in _titles(user_id)


def test_analytics_today_follows_the_philippine_date(app_module, auth_client, user_id, monkeypatch):
    manila = datetime.combine(date.today() + timedelta(days=1), datetime.min.time()) + timedelta(minutes=40)
    monkeypatch.setattr(app_module, "ph_now", lambda: manila)
    _exec("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) "
          "VALUES(?,?,'EXPENSE',250,'Food & Dining','Breakfast','{}',?)",
          user_id, _acct(user_id, "GCash"), manila.strftime("%Y-%m-%d %H:%M:%S"))
    page = auth_client.get("/analytics").get_data(as_text=True)
    day = json.loads(re.search(r'id="cat-day">(.*?)</script>', page, re.S).group(1))
    assert [d["category"] for d in day] == ["Food & Dining"]


def test_notification_times_are_shown_in_philippine_time(auth_client, user_id):
    """created_at is SQLite CURRENT_TIMESTAMP, which is UTC."""
    _exec("INSERT INTO notifications(user_id,title,body,type,created_at) VALUES(?,?,?,?,?)",
          user_id, "Hello", "b", "info", "2026-10-17 17:30:00")
    page = auth_client.get("/notifications").get_data(as_text=True)
    # 17:30 UTC on the 17th is 1:30 in the morning of the 18th in Manila.
    assert "Oct 18, 2026 1:30 AM" in page
    assert "Oct 17, 2026" not in page and "2026-10-17 17:30" not in page


# ── over budget ─────────────────────────────────────────────────────────────

def test_over_budget_alerts_once_when_the_budget_is_crossed(app_module, auth_client, user_id):
    month = app_module.ph_today().strftime("%Y-%m")
    _exec("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)",
          user_id, "Food & Dining", 1000.0, month)
    gcash = _acct(user_id, "GCash")
    _record(auth_client, account_id=gcash, amount=600)
    assert not any(t.startswith("Over Budget") for t in _titles(user_id))
    _record(auth_client, account_id=gcash, amount=500)
    _record(auth_client, account_id=gcash, amount=100)
    assert [t for t in _titles(user_id) if t.startswith("Over Budget")] == ["Over Budget: Food & Dining"]


def test_over_budget_respects_the_toggle(app_module, auth_client, user_id):
    _set_prefs(user_id, notif_overbudget=False)
    _exec("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)",
          user_id, "Food & Dining", 100.0, app_module.ph_today().strftime("%Y-%m"))
    _record(auth_client, account_id=_acct(user_id, "GCash"), amount=500)
    assert not any(t.startswith("Over Budget") for t in _titles(user_id))


# ── large transaction ───────────────────────────────────────────────────────

def _history(user_id, n, amount=200.0):
    aid = _acct(user_id, "BPI")
    for i in range(n):
        _exec("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) "
              "VALUES(?,?,'EXPENSE',?,'Food & Dining','',  '{}',?)",
              user_id, aid, amount, (date.today() - timedelta(days=i + 1)).isoformat() + " 12:00:00")


def test_large_expense_alerts_against_the_users_own_average(auth_client, user_id):
    _history(user_id, 5)                       # average 200 -> threshold max(600, 1000)
    gcash = _acct(user_id, "GCash")
    _record(auth_client, account_id=gcash, amount=800)
    assert not any(t.startswith("Large Expense") for t in _titles(user_id))
    _record(auth_client, account_id=gcash, amount=1500)
    assert "Large Expense: ₱1,500.00" in _titles(user_id)


def test_paying_a_scheduled_bill_is_not_a_large_expense(auth_client, user_id):
    """Rent is big every month; it is not unusual. Paid through the bill's
    own Pay Now link, as the user does."""
    import html as _html
    _history(user_id, 5)
    oid = _exec("INSERT INTO obligations(user_id,type,name,amount,total_amount,schedule_type,due_date,"
                "frequency,day_of_month,start_date,amount_paid,status,category) "
                "VALUES(?,'BILL','Rent',3000,3000,'Continuous','','Monthly',0,?,0,'Pending','Bills & Utilities')",
                user_id, date.today().isoformat())
    page = auth_client.get("/obligations").get_data(as_text=True)
    link = _html.unescape(re.search(r'href="(/record\?[^"]*obligation_id=%d[^"]*)"' % oid, page).group(1))
    form = auth_client.get(link).get_data(as_text=True)
    token = re.search(r'name="_idem"\s+value="([^"]+)"', form).group(1)
    auth_client.post("/record", data={"type": "EXPENSE", "account_id": _acct(user_id, "GCash"),
                                      "amount": "3000", "category": "Bills & Utilities",
                                      "obligation_id": str(oid), "_idem": token})
    c = _db()
    assert c.execute("SELECT amount_paid FROM obligations WHERE id=?", (oid,)).fetchone()[0] == 3000
    c.close()
    assert not any(t.startswith("Large Expense") for t in _titles(user_id))


def test_large_expense_needs_some_history(auth_client, user_id):
    _history(user_id, 4)
    _record(auth_client, account_id=_acct(user_id, "GCash"), amount=5000)
    assert not any(t.startswith("Large Expense") for t in _titles(user_id))


# ── low balance ─────────────────────────────────────────────────────────────

def test_low_balance_alerts_once_when_the_limit_is_crossed(auth_client, user_id):
    gcash = _acct(user_id, "GCash")            # 10,000; default limit 500
    _record(auth_client, account_id=gcash, amount=9600)
    _record(auth_client, account_id=gcash, amount=100)
    assert [t for t in _titles(user_id) if t.startswith("Low Balance")] == ["Low Balance: GCash"]


def test_low_balance_on_a_transfer_out(auth_client, user_id):
    _record(auth_client, type="TRANSFER", account_id=_acct(user_id, "BPI"),
            to_account_id=_acct(user_id, "GCash"), amount=4800, category="Transfer")
    assert "Low Balance: BPI" in _titles(user_id)


def test_low_balance_limit_is_set_through_the_settings_form(auth_client, user_id):
    page = auth_client.get("/settings/notifications").get_data(as_text=True)
    form = re.search(r'<form[^>]*action="/settings/save"[^>]*>(.*?)</form>', page, re.S).group(1)
    assert 'name="low_balance_limit"' in form
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
    fields.update({k: "on" for k in re.findall(r'type="checkbox" name="([^"]+)"[^>]*checked', form)})
    fields.update(reactivate_days="3", low_balance_limit="2,000")
    auth_client.post("/settings/save", data=fields)
    _record(auth_client, account_id=_acct(user_id, "BPI"), amount=3100)    # 5,000 -> 1,900
    assert "Low Balance: BPI" in _titles(user_id)


def test_low_balance_respects_the_toggle(auth_client, user_id):
    _set_prefs(user_id, notif_lowbal=False)
    _record(auth_client, account_id=_acct(user_id, "GCash"), amount=9900)
    assert not any(t.startswith("Low Balance") for t in _titles(user_id))


# ── goal achieved ───────────────────────────────────────────────────────────

def _goal(user_id):
    return _exec("INSERT INTO goals(user_id,name,target_amount,current_amount,status) "
                 "VALUES(?,'Bike',1000,900,'Active')", user_id)


def test_goal_achieved_respects_the_toggle(auth_client, user_id):
    """The toggle was saved but never read."""
    _set_prefs(user_id, notif_goalmet=False)
    gid = _goal(user_id)
    _record(auth_client, type="TRANSFER", account_id=_acct(user_id, "GCash"),
            to_account_id=_acct(user_id, "BPI"), amount=200, category="Transfer", goal_id=gid)
    assert not any("Goal Achieved" in t for t in _titles(user_id))


def test_goal_achieved_still_notifies_when_on(auth_client, user_id):
    gid = _goal(user_id)
    _record(auth_client, type="TRANSFER", account_id=_acct(user_id, "GCash"),
            to_account_id=_acct(user_id, "BPI"), amount=200, category="Transfer", goal_id=gid)
    assert any("Goal Achieved: Bike" in t for t in _titles(user_id))


def test_alert_messages_are_english(app_module, auth_client, user_id):
    _exec("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)",
          user_id, "Shopping", 100.0, app_module.ph_today().strftime("%Y-%m"))
    _history(user_id, 5)                       # Food & Dining, so Shopping starts under budget
    _record(auth_client, account_id=_acct(user_id, "GCash"), amount=9900, category="Shopping")
    c = _db()
    bodies = [r["body"] for r in c.execute("SELECT body FROM notifications WHERE user_id=?", (user_id,))]
    c.close()
    assert len(bodies) == 3
    assert any(b.startswith("Only ") and " left (limit " in b for b in bodies)
    assert any(" spent of your " in b and "budget this month" in b for b in bodies)
    assert any("your usual spending" in b for b in bodies)


def test_new_alerts_have_their_own_filters(app_module, auth_client, user_id):
    _exec("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)",
          user_id, "Food & Dining", 100.0, app_module.ph_today().strftime("%Y-%m"))
    _record(auth_client, account_id=_acct(user_id, "GCash"), amount=9900)
    page = auth_client.get("/notifications").get_data(as_text=True)
    assert "cat=budget" in page and "cat=balance" in page
