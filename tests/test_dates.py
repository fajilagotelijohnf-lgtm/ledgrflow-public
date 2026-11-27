"""Dates the user reads: "Nov 10, 2026", on the Philippine calendar.

Two things went wrong, both visible on Home and History:

1. The SQL asked SQLite for strftime('%b %d, %Y', ...). SQLite has no %b, so
   the expression was NULL on every row and the COALESCE fell through to the
   raw ISO date: "2026-11-10".
2. Nothing pinned WHICH day that is. The app stamps a transaction with the
   Philippine wall clock on the server, so the day does not depend on the
   device that recorded it -- but no test said so.
"""

import os
import re
import sqlite3
from datetime import datetime

import pytest


def _first_account(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    aid = conn.execute("SELECT id FROM accounts WHERE user_id=? ORDER BY id LIMIT 1", (user_id,)).fetchone()[0]
    conn.close()
    return aid


def _freeze_utc(app_module, monkeypatch, utc):
    """Pin the SERVER clock (UTC), not ph_now(): the conversion is what is under test."""
    class Frozen(datetime):
        @classmethod
        def utcnow(cls):
            return utc
    monkeypatch.setattr(app_module, "datetime", Frozen)


def _visible(html):
    return re.sub(r"<script\b.*?</script>", "", html, flags=re.S)


# ── the filters ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("stored,expected", [
    ("2026-11-10 04:00:00", "Nov 10, 2026"),
    ("2026-11-10", "Nov 10, 2026"),
    ("2026-01-05 23:59:59", "Jan 05, 2026"),
    ("2026-11-10T04:00:00", "Nov 10, 2026"),
])
def test_ph_date_formats_a_stored_philippine_stamp(app_module, stored, expected):
    assert app_module.ph_date(stored) == expected


def test_ph_date_does_not_shift_the_day(app_module):
    """transactions.date is already Philippine wall-clock time. Adding eight
    hours again would push every evening entry into tomorrow."""
    assert app_module.ph_date("2026-11-10 23:30:00") == "Nov 10, 2026"


@pytest.mark.parametrize("junk", [None, "", "not a date", 12345])
def test_ph_date_survives_junk(app_module, junk):
    assert isinstance(app_module.ph_date(junk), str)


def test_ph_clock_converts_utc_and_reads_like_a_date(app_module):
    """created_at is SQLite CURRENT_TIMESTAMP, which is UTC: 20:26 on Monday
    there is 4:26 on Tuesday morning in Manila."""
    assert app_module.ph_clock("2026-11-09 20:26:00") == "Nov 10, 2026 4:26 AM"
    assert app_module.ph_clock("2026-11-10 04:05:00") == "Nov 10, 2026 12:05 PM"
    assert app_module.ph_clock("2026-11-10 16:00:00") == "Nov 11, 2026 12:00 AM"


# ── the pages ────────────────────────────────────────────────────────────────

def test_home_and_history_show_month_day_year(auth_client, user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,date) "
                 "VALUES(?,?,'EXPENSE',120,'Food & Dining','Lunch','2026-10-03 12:15:00')",
                 (user_id, _first_account(user_id)))
    conn.commit()
    conn.close()
    # History defaults to the last seven days; ask for the day explicitly so
    # this test does not depend on when it runs.
    for path in ("/dashboard", "/history?start_date=2026-10-01&end_date=2026-10-05"):
        page = _visible(auth_client.get(path).get_data(as_text=True))
        assert "Oct 03, 2026" in page, "%s does not show the readable date" % path
        assert not re.search(r">[^<]*2026-10-03", page), "%s still shows the raw ISO date as text" % path


def test_a_record_made_on_monday_in_hawaii_is_tuesday(app_module, auth_client, user_id, monkeypatch):
    """10:00 on Monday 9 November in Honolulu (UTC-10) is 20:00 UTC, which is
    04:00 on Tuesday 10 November in Manila. The device's own date is never
    sent: the server stamps the Philippine day, so every device -- the one in
    Hawaii and the phone back home -- shows Tuesday."""
    _freeze_utc(app_module, monkeypatch, datetime(2026, 11, 9, 20, 0, 0))

    # The path the user takes: load the form, then submit what it contains.
    form = auth_client.get("/record").get_data(as_text=True)
    assert 'name="date"' not in form, "the form now sends a date; this test must cover it"
    resp = auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "150", "account_id": str(_first_account(user_id)),
        "category": "Food & Dining", "note": "Poke bowl",
    })
    assert resp.status_code in (200, 302)

    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    stored = conn.execute("SELECT date FROM transactions WHERE user_id=? AND note='Poke bowl'",
                          (user_id,)).fetchone()[0]
    conn.close()
    assert stored.startswith("2026-11-10 04:00"), stored

    for path in ("/dashboard", "/history"):
        page = _visible(auth_client.get(path).get_data(as_text=True))
        assert "Nov 10, 2026" in page, path
        assert "Nov 09, 2026" not in page, "%s shows the Hawaii (or UTC) day" % path


def test_notifications_show_philippine_time(auth_client, user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("INSERT INTO notifications(user_id,title,body,type,is_read,created_at) "
                 "VALUES(?,'Hello','Body','info',0,'2026-11-09 20:26:00')", (user_id,))
    conn.commit()
    conn.close()
    page = _visible(auth_client.get("/notifications").get_data(as_text=True))
    assert "Nov 10, 2026 4:26 AM" in page
    assert "2026-11-" not in page


# ── analytics ────────────────────────────────────────────────────────────────

def test_analytics_periods_carry_a_readable_label(app_module):
    assert app_module.period_label("2026-11", "month") == "Nov 2026"
    assert app_module.period_label("2026-11-10", "day") == "Nov 10"
    # %W weeks start on Monday; week 45 of 2026 starts on 9 November.
    assert app_module.period_label("2026-45", "week") == "Week of Nov 09"
    assert app_module.period_label("garbage", "month") == "garbage"
    assert app_module.period_label(None, "day") == ""


def test_analytics_page_has_no_raw_iso_dates(auth_client, user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    aid = _first_account(user_id)
    conn.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) "
                 "VALUES(?,?,'INCOME',28500,'Salary','Payroll','{}','2026-11-09 09:00:00')", (user_id, aid))
    conn.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) "
                 "VALUES(?,?,'EXPENSE',5000,'Savings / Investment','MP2','{}','2026-11-08 09:00:00')", (user_id, aid))
    conn.commit()
    conn.close()
    html = auth_client.get("/analytics").get_data(as_text=True)
    page = _visible(html)
    assert "Nov 09, 2026" in page, "payslip date"
    assert "Nov 08, 2026" in page, "savings history date"
    assert not re.search(r">[^<]*\b2026-11-0[89]\b[^<]*<", page), "a raw ISO date is still shown as text"
    assert '"label": "Nov 2026"' in html, "the trend chart has no readable month label"


# ── second pass: what the review of the first pass found ─────────────────────

def test_evening_entries_stay_on_their_own_day(auth_client, user_id):
    """Every earlier page test used a morning time, so a second +8h shift on
    the page (ph_clock where ph_date belongs) would never cross midnight and
    never fail. 23:30 does."""
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,date) "
                 "VALUES(?,?,'EXPENSE',80,'Food & Dining','Late','2026-10-03 23:30:00')",
                 (user_id, _first_account(user_id)))
    conn.commit()
    conn.close()
    for path in ("/dashboard", "/history?start_date=2026-10-01&end_date=2026-10-05"):
        page = _visible(auth_client.get(path).get_data(as_text=True))
        assert "Oct 03, 2026" in page and "Oct 04, 2026" not in page, path


def test_a_row_with_no_date_says_so(auth_client, user_id):
    """The SQL used to supply 'Recent' / 'Old Record' for a NULL date."""
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,date) "
                 "VALUES(?,?,'EXPENSE',80,'Food & Dining','Legacy',NULL)", (user_id, _first_account(user_id)))
    conn.commit()
    conn.close()
    page = _visible(auth_client.get("/dashboard").get_data(as_text=True))
    assert "No date" in page
    assert not re.search(r"•\s*</div>", page), "a bullet with nothing after it"


def test_ph_date_shows_nothing_rather_than_none(app_module):
    assert app_module.ph_date(None) == ""
    assert app_module.ph_date("") == ""
    assert "None" not in app_module.ph_date("not a date")


def test_ph_clock_does_not_invent_a_time_for_a_bare_date(app_module):
    assert app_module.ph_clock("2026-11-10") == "Nov 10, 2026"


def test_the_week_that_straddles_new_year_gets_two_different_labels(app_module):
    """SQLite splits that week into '2026-52' and '2027-00'. Both used to be
    labelled with the same Monday, so the chart showed two bars with one name."""
    assert app_module.period_label("2026-52", "week") == "Week of Dec 28"
    assert app_module.period_label("2027-00", "week") == "Week of Jan 01"
    assert app_module.period_label("2027-01", "week") == "Week of Jan 04"


def test_week_and_day_labels_reach_the_page_and_the_charts_use_them(auth_client, user_id, app_module):
    today = app_module.ph_today()
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) "
                 "VALUES(?,?,'EXPENSE',99,'Food & Dining','x','{}',?)",
                 (user_id, _first_account(user_id), today.isoformat() + " 10:00:00"))
    conn.commit()
    conn.close()
    html = auth_client.get("/analytics").get_data(as_text=True)
    assert '"label": "%s"' % today.strftime("%b %d") in html, "daily label"
    assert '"label": "Week of ' in html, "weekly label"
    assert '"label": "%s"' % today.strftime("%b %Y") in html, "monthly label"
    # The label is useless if the charts keep reading the raw key.
    assert "return m.period;" not in html
    assert html.count("m.label || m.period") >= 2


def test_savings_chart_months_come_from_the_philippine_calendar(app_module, auth_client, monkeypatch):
    """The 12-month window was built from the device clock and labelled
    'YYYY-MM'. 17:00 UTC on 31 October is already 1 November in Manila."""
    _freeze_utc(app_module, monkeypatch, datetime(2026, 10, 31, 17, 0, 0))
    html = auth_client.get("/analytics").get_data(as_text=True)
    assert 'data-ph-month="2026-11"' in html
    script = html[html.index("var chartLabels = []"):][:900]
    assert "new Date()" not in script, "the window is still anchored on the device clock"


def test_home_greeting_follows_manila_not_the_device(app_module, auth_client, monkeypatch):
    """In Honolulu the header said Monday above a record dated Tuesday."""
    _freeze_utc(app_module, monkeypatch, datetime(2026, 11, 9, 20, 0, 0))
    html = auth_client.get("/dashboard").get_data(as_text=True)
    assert "Tuesday, November 10" in _visible(html), "the date is not rendered by the server"
    greeting = html[html.index('id="greetText"'):][:1400]
    assert "timeZone: 'Asia/Manila'" in greeting
    assert "getHours()" not in greeting


def test_budgets_page_dates_are_readable(auth_client, user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("INSERT INTO goals(user_id,name,target_amount,current_amount,target_date,status) "
                 "VALUES(?,'Trip',1000,10,'2026-12-25','Active')", (user_id,))
    conn.commit()
    conn.close()
    page = _visible(auth_client.get("/budgets?month=2026-03").get_data(as_text=True))
    assert "Target: Dec 25, 2026" in page
    assert "No budgets set for Mar 2026" in page
    assert not re.search(r">[^<]*2026-(12-25|03)\b", page)


def test_overdue_notification_carries_the_year(app_module, user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("INSERT INTO obligations(user_id,type,name,amount,total_amount,schedule_type,due_date,"
                 "start_date,amount_paid,status) VALUES(?,'BILL','Old bill',500,500,'Exact Date',"
                 "'2025-12-28','2025-12-01',0,'Pending')", (user_id,))
    conn.execute("UPDATE users SET preferences='{}' WHERE id=?", (user_id,))
    conn.commit()
    conn.close()
    with app_module.app.app_context():
        app_module.send_due_notifications(user_id)
        app_module.get_db().commit()
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    body = conn.execute("SELECT body FROM notifications WHERE user_id=? AND title='Overdue: Old bill'",
                        (user_id,)).fetchone()
    conn.close()
    assert body and "Dec 28, 2025" in body[0], body


# ── entries made offline ─────────────────────────────────────────────────────

def _record(client, aid, note, **headers):
    return client.post("/record", data={"type": "EXPENSE", "amount": "50", "account_id": str(aid),
                                        "category": "Food & Dining", "note": note}, headers=headers)


def _stamp(user_id, note):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute("SELECT date FROM transactions WHERE user_id=? AND note=?", (user_id, note)).fetchone()
    conn.close()
    return row[0]


def _ms(utc):
    return str(int((utc - datetime(1970, 1, 1)).total_seconds() * 1000))


def test_an_offline_entry_keeps_the_time_it_was_made(app_module, auth_client, user_id, monkeypatch):
    """Typed offline at 23:30 on Monday 30 November (Manila), synced at 07:10
    on Tuesday. The server used to stamp the sync time, which put the expense
    in the wrong day and, here, the wrong month's budget. The service worker
    now sends the moment it queued the request; an epoch instant has no
    timezone, so the device's own zone still cannot change the day."""
    _freeze_utc(app_module, monkeypatch, datetime(2026, 11, 30, 23, 10, 0))      # 07:10 Tue in Manila
    queued = datetime(2026, 11, 30, 15, 30, 0)                                   # 23:30 Mon in Manila
    _record(auth_client, _first_account(user_id), "offline", **{"X-Queued-At": _ms(queued)})
    assert _stamp(user_id, "offline") == "2026-11-30 23:30:00"


@pytest.mark.parametrize("label,queued", [
    ("future", datetime(2026, 12, 2, 0, 0, 0)),
    ("too old", datetime(2026, 11, 1, 0, 0, 0)),
])
def test_an_implausible_queued_time_is_ignored(app_module, auth_client, user_id, monkeypatch, label, queued):
    """It is a client-supplied value: honour it only inside a week, never ahead."""
    _freeze_utc(app_module, monkeypatch, datetime(2026, 11, 30, 23, 10, 0))
    _record(auth_client, _first_account(user_id), label, **{"X-Queued-At": _ms(queued)})
    assert _stamp(user_id, label) == "2026-12-01 07:10:00"


@pytest.mark.parametrize("junk", ["", "abc", "nan", "-5", "1e400", "99999999999999999999999"])
def test_a_junk_queued_time_is_ignored(app_module, auth_client, user_id, monkeypatch, junk):
    _freeze_utc(app_module, monkeypatch, datetime(2026, 11, 30, 23, 10, 0))
    resp = _record(auth_client, _first_account(user_id), "junk", **{"X-Queued-At": junk})
    assert resp.status_code == 302
    assert _stamp(user_id, "junk") == "2026-12-01 07:10:00"


def test_the_service_worker_sends_the_queue_time():
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "sw.js"),
              encoding="utf-8") as fh:
        sw = fh.read()
    assert "queuedAt: Date.now()" in sw
    assert "X-Queued-At" in sw


def test_the_service_worker_never_caches_the_admin_page_or_calendar_files():
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "sw.js"),
              encoding="utf-8") as fh:
        sw = fh.read()
    guard = sw.index("path === '/admin'")
    assert "calendar.ics" in sw[guard:guard + 200]
    assert guard < sw.index("c.put(e.request, clone)"), "the guard must come before the page cache"
