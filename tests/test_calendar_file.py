"""'Add to Calendar' on Bills & Debts: an .ics file the phone's own calendar
turns into a free reminder.

The clock is frozen at 18:00 UTC on Nov 9, 2026, which is already 02:00 on
Nov 10 in Manila. A file dated from the server's day would put the reminder
on the wrong calendar day, so the dates below are the Philippine ones.

The file is read the way a calendar app reads it: split on CRLF, unfold,
then look at the properties.
"""
import html as _html
import os
import re
import sqlite3
from datetime import date, datetime

import pytest

import calendar_file
import schedule

TODAY = date(2026, 11, 10)          # in Manila
UTC_NOW = datetime(2026, 11, 9, 18, 0, 0)


@pytest.fixture(autouse=True)
def _freeze_clock(app_module, monkeypatch):
    class Frozen(datetime):
        @classmethod
        def utcnow(cls):
            return UTC_NOW

    monkeypatch.setattr(app_module, "datetime", Frozen)


def _db():
    c = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    c.row_factory = sqlite3.Row
    return c


def _ob(user_id, **kw):
    f = dict(type="BILL", name="Meralco", amount=1500.0, total_amount=0.0,
             schedule_type="Continuous", due_date="", frequency="Monthly", day_of_month=15,
             duration=0, start_date="2026-01-15", amount_paid=0.0, status="Pending",
             category="Bills & Utilities", period_base=0, paid_base=0.0)
    f.update(kw)
    if not f["total_amount"]:
        f["total_amount"] = f["amount"]
    c = _db()
    cols = ",".join(f)
    oid = c.execute(f"INSERT INTO obligations(user_id,{cols}) VALUES(?,{','.join('?' * len(f))})",
                    (user_id, *f.values())).lastrowid
    c.commit()
    c.close()
    return oid


def _unfold(raw):
    """bytes -> list of logical lines, checking the wire format on the way."""
    assert raw.endswith(b"\r\n"), "the file must end with CRLF"
    assert b"\n" not in raw.replace(b"\r\n", b""), "a bare LF or CR is in the file"
    assert b"\r" not in raw.replace(b"\r\n", b"")
    physical = raw[:-2].split(b"\r\n")
    for line in physical:
        assert len(line) <= 75, f"line is {len(line)} octets: {line!r}"
        line.decode("utf-8")  # a fold must never cut a character in half
    logical = []
    for line in physical:
        if line[:1] in (b" ", b"\t"):
            logical[-1] += line[1:]
        else:
            logical.append(line)
    return [l.decode("utf-8") for l in logical]


def _props(lines):
    out = {}
    for l in lines:
        key, _, value = l.partition(":")
        out.setdefault(key, value)
    return out


def _unescape(value):
    return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def _get(client, oid):
    return client.get(f"/obligation/{oid}/calendar.ics")


def _file(client, oid):
    r = _get(client, oid)
    assert r.status_code == 200, r.status_code
    lines = _unfold(r.data)
    return lines, _props(lines)


# ── the pure text builder (no Flask) ────────────────────────────────────

def _build(**kw):
    args = dict(uid="ledgrflow-ob-1@example.com", summary="Pay Meralco",
                description="Amount: ₱1,500.00\nFrom LedgrFlow",
                start=date(2026, 11, 15), dtstamp=UTC_NOW)
    args.update(kw)
    return calendar_file.build_ics(**args)


def test_builder_makes_one_all_day_event_with_an_alarm():
    lines = _unfold(_build().encode("utf-8"))
    assert lines[0] == "BEGIN:VCALENDAR" and lines[-1] == "END:VCALENDAR"
    p = _props(lines)
    assert p["VERSION"] == "2.0"
    assert p["CALSCALE"] == "GREGORIAN"
    assert p["METHOD"] == "PUBLISH"
    assert p["PRODID"]
    assert p["UID"] == "ledgrflow-ob-1@example.com"
    assert p["DTSTAMP"] == "20261109T180000Z"
    assert p["DTSTART;VALUE=DATE"] == "20261115"
    assert p["DTEND;VALUE=DATE"] == "20261116"
    assert p["SUMMARY"] == "Pay Meralco"
    assert lines.count("BEGIN:VEVENT") == 1 and lines.count("END:VEVENT") == 1
    assert "RRULE" not in p
    a, b = lines.index("BEGIN:VALARM"), lines.index("END:VALARM")
    alarm = _props(lines[a:b])
    assert alarm["ACTION"] == "DISPLAY"
    assert alarm["TRIGGER"] == "-P1D"
    assert alarm["DESCRIPTION"] == "Pay Meralco"
    assert lines.index("BEGIN:VEVENT") < a < b < lines.index("END:VEVENT")


def test_builder_end_date_rolls_over_the_month_and_year():
    p = _props(_unfold(_build(start=date(2026, 12, 31)).encode("utf-8")))
    assert p["DTSTART;VALUE=DATE"] == "20261231"
    assert p["DTEND;VALUE=DATE"] == "20270101"


def test_builder_recurrence_rules():
    def rrule(**kw):
        return _props(_unfold(_build(**kw).encode("utf-8"))).get("RRULE")

    assert rrule(freq="MONTHLY") == "FREQ=MONTHLY;BYMONTHDAY=15"
    assert rrule(freq="WEEKLY") == "FREQ=WEEKLY"
    assert rrule(freq="DAILY") == "FREQ=DAILY"
    assert rrule(freq="MONTHLY", count=4) == "FREQ=MONTHLY;COUNT=4;BYMONTHDAY=15"
    # One payment left is a single event, not a rule that repeats once.
    assert rrule(freq="MONTHLY", count=1) is None
    with pytest.raises(ValueError):
        _build(freq="YEARLY")


def test_builder_escapes_text():
    name = "Juan, Jr.; c\\o Ana\r\nline two 🎉"
    raw = _build(summary="Pay " + name).encode("utf-8")
    p = _props(_unfold(raw))
    assert p["SUMMARY"] == "Pay Juan\\, Jr.\\; c\\\\o Ana\\nline two 🎉"
    assert _unescape(p["SUMMARY"]) == "Pay Juan, Jr.; c\\o Ana\nline two 🎉"


def test_builder_folds_long_lines_on_utf8_boundaries():
    summary = "Pay " + "₱🎉é" * 40
    raw = _build(summary=summary, description="₱" * 200).encode("utf-8")
    assert max(len(l) for l in raw.split(b"\r\n")) == 75  # folded as late as allowed
    p = _props(_unfold(raw))
    assert p["SUMMARY"] == summary
    assert p["DESCRIPTION"] == "₱" * 200


def test_safe_filename():
    fn = calendar_file.safe_filename
    assert fn("Meralco") == "Meralco.ics"
    assert fn('Juan "Boy" Peña / 7-11') == "Juan-Boy-Pena-7-11.ics"
    assert fn("🎉🎉") == "bill.ics"
    assert fn("") == "bill.ics"
    assert fn(None) == "bill.ics"
    assert fn("..\\..\\etc/passwd\r\nX: y") == "etc-passwd-X-y.ics"
    long = fn("a" * 300)
    assert len(long) <= 64 and long.endswith(".ics")
    for name in ('x"; filename="evil.exe', "a\r\nSet-Cookie: b", "ñ" * 50):
        assert re.fullmatch(r"[A-Za-z0-9_-]+\.ics", fn(name))


# ── schedule.reminder_plan: what to remind about, from the schedule ─────

def test_plan_monthly_bill_starts_on_its_next_due_date():
    ob = dict(schedule_type="Continuous", frequency="Monthly", day_of_month=15,
              start_date="2026-01-15", amount=1500, amount_paid=15000)
    assert schedule.next_due_date(ob, TODAY) == date(2026, 11, 15)
    assert schedule.reminder_plan(ob, TODAY) == {
        "start": date(2026, 11, 15), "freq": "MONTHLY", "count": None}


def test_plan_skips_the_missed_dates_when_behind():
    ob = dict(schedule_type="Continuous", frequency="Monthly", day_of_month=15,
              start_date="2026-01-15", amount=1500, amount_paid=3000)
    assert schedule.next_due_date(ob, TODAY) == date(2026, 3, 15)
    assert schedule.reminder_plan(ob, TODAY)["start"] == date(2026, 11, 15)
    # Due today is still "on or after today".
    ob["day_of_month"] = 10
    assert schedule.reminder_plan(ob, TODAY)["start"] == date(2026, 11, 10)
    ob["day_of_month"] = 9
    assert schedule.reminder_plan(ob, TODAY)["start"] == date(2026, 12, 9)


def test_plan_monthly_day_is_clamped_to_28_like_the_rest_of_the_app():
    ob = dict(schedule_type="Continuous", frequency="Monthly", day_of_month=31,
              start_date="2026-01-31", amount=100, amount_paid=0)
    plan = schedule.reminder_plan(ob, TODAY)
    assert plan["start"] == date(2026, 11, 28) == schedule.next_due_date(
        dict(ob, amount_paid=1000), TODAY)


def test_plan_weekly_and_daily_when_behind():
    wk = dict(schedule_type="Continuous", frequency="Weekly",
              start_date="2026-10-01", amount=100, amount_paid=0)  # Thursdays
    assert schedule.reminder_plan(wk, TODAY) == {
        "start": date(2026, 11, 12), "freq": "WEEKLY", "count": None}
    wk["start_date"] = "2026-10-06"                                 # Tuesdays
    assert schedule.reminder_plan(wk, TODAY)["start"] == TODAY
    dy = dict(schedule_type="Continuous", frequency="Daily",
              start_date="2026-10-01", amount=100, amount_paid=0)
    assert schedule.reminder_plan(dy, TODAY) == {
        "start": TODAY, "freq": "DAILY", "count": None}


def test_plan_installment_counts_the_payments_left():
    ob = dict(schedule_type="Installment", start_date="2026-09-20", duration=6,
              amount=1000, total_amount=6000, amount_paid=2000)
    assert schedule.reminder_plan(ob, TODAY) == {
        "start": date(2026, 11, 20), "freq": "MONTHLY", "count": 4}
    # Behind: Sep and Oct are missed, the dates still to come are Nov..Feb.
    ob["amount_paid"] = 0
    assert schedule.reminder_plan(ob, TODAY) == {
        "start": date(2026, 11, 20), "freq": "MONTHLY", "count": 4}
    # Paid off, or every date already passed: nothing to remind about.
    assert schedule.reminder_plan(dict(ob, amount_paid=6000), TODAY) is None
    assert schedule.reminder_plan(dict(ob, start_date="2025-01-20"), TODAY) is None


def test_plan_one_time_item():
    ob = dict(schedule_type="Exact Date", due_date="2026-11-25", amount=500, amount_paid=0)
    assert schedule.reminder_plan(ob, TODAY) == {
        "start": date(2026, 11, 25), "freq": None, "count": None}
    assert schedule.reminder_plan(dict(ob, due_date="2026-11-09"), TODAY) is None
    assert schedule.reminder_plan(dict(ob, due_date=""), TODAY) is None
    assert schedule.reminder_plan(dict(ob, amount_paid=500), TODAY) is None


def test_plan_refuses_a_row():
    with pytest.raises(TypeError):
        schedule.reminder_plan(object(), TODAY)


# ── the route ───────────────────────────────────────────────────────────

def test_headers(auth_client, user_id):
    r = _get(auth_client, _ob(user_id))
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "text/calendar; charset=utf-8"
    assert r.headers["Content-Disposition"] == 'attachment; filename="Meralco.ics"'
    assert r.headers["Cache-Control"] == "no-store"


def test_filename_header_is_safe_for_quotes_and_non_ascii(auth_client, user_id):
    r = _get(auth_client, _ob(user_id, name='Aling "Nena" Peña\r\nX-Evil: 1 🎉'))
    assert r.status_code == 200
    cd = r.headers["Content-Disposition"]
    assert re.fullmatch(r'attachment; filename="[A-Za-z0-9_-]+\.ics"', cd), cd
    assert cd == 'attachment; filename="Aling-Nena-Pena-X-Evil-1.ics"'
    assert "X-Evil" not in r.headers
    r = _get(auth_client, _ob(user_id, name="🎉"))
    assert r.headers["Content-Disposition"] == 'attachment; filename="bill.ics"'


def test_monthly_bill_uses_the_philippine_date(auth_client, user_id):
    # Due every 10th, nothing paid since October. In Manila it is already
    # Nov 10, so the reminder is today; on the server's UTC day (Nov 9) the
    # file would have said the same, but DTSTAMP shows the two clocks apart.
    oid = _ob(user_id, day_of_month=10, start_date="2026-01-10", amount_paid=15000.0)
    lines, p = _file(auth_client, oid)
    assert p["DTSTART;VALUE=DATE"] == "20261110"
    assert p["DTEND;VALUE=DATE"] == "20261111"
    assert p["DTSTAMP"] == "20261109T180000Z"
    assert p["RRULE"] == "FREQ=MONTHLY;BYMONTHDAY=10"
    assert p["UID"] == f"ledgrflow-ob-{oid}@financetrackerapp.pythonanywhere.com"
    assert p["SUMMARY"] == "Pay Meralco"
    assert _unescape(p["DESCRIPTION"]) == "Amount: ₱1,500.00\nFrom LedgrFlow"
    for key in ("PRODID", "VERSION", "CALSCALE", "METHOD"):
        assert key in p
    assert "BEGIN:VALARM" in lines


def test_daily_item_with_no_start_date_begins_on_the_philippine_today(auth_client, user_id):
    # No start date means "from today". On the server's clock that is still
    # Nov 9; the user's calendar day is Nov 10.
    _, p = _file(auth_client, _ob(user_id, frequency="Daily", start_date="", day_of_month=0))
    assert p["DTSTART;VALUE=DATE"] == "20261110"
    assert p["RRULE"] == "FREQ=DAILY"


def test_weekly_bill(auth_client, user_id):
    _, p = _file(auth_client, _ob(user_id, frequency="Weekly", start_date="2026-11-05",
                                  day_of_month=0, amount_paid=1500.0))
    assert p["DTSTART;VALUE=DATE"] == "20261112"
    assert p["RRULE"] == "FREQ=WEEKLY"


def test_day_31_follows_the_app_and_lands_on_the_28th(auth_client, user_id):
    _, p = _file(auth_client, _ob(user_id, day_of_month=31, start_date="2026-01-31",
                                  amount_paid=15000.0))
    assert p["DTSTART;VALUE=DATE"] == "20261128"
    assert p["RRULE"] == "FREQ=MONTHLY;BYMONTHDAY=28"


def test_installment_counts_what_is_left_after_payments(auth_client, user_id):
    oid = _ob(user_id, type="DEBT", name="Home Credit", schedule_type="Installment",
              frequency="", day_of_month=0, amount=1000.0, total_amount=6000.0,
              duration=6, start_date="2026-09-20", amount_paid=2000.0)
    _, p = _file(auth_client, oid)
    assert p["DTSTART;VALUE=DATE"] == "20261120"
    assert p["RRULE"] == "FREQ=MONTHLY;COUNT=4;BYMONTHDAY=20"
    assert p["SUMMARY"] == "Pay Home Credit"
    assert _unescape(p["DESCRIPTION"]).startswith("Amount: ₱1,000.00\n")


def test_one_time_receivable_has_no_rule_and_says_collect(auth_client, user_id):
    oid = _ob(user_id, type="RECEIVABLE", name="Juan", schedule_type="Exact Date",
              frequency="", day_of_month=0, start_date="", due_date="2026-11-25",
              amount=850.0, amount_paid=350.0)
    _, p = _file(auth_client, oid)
    assert p["DTSTART;VALUE=DATE"] == "20261125"
    assert "RRULE" not in p
    assert p["SUMMARY"] == "Collect from Juan"
    # What is still owed, not the original amount.
    assert _unescape(p["DESCRIPTION"]) == "Amount: ₱500.00\nFrom LedgrFlow"


def test_name_with_awkward_characters_survives_the_round_trip(auth_client, user_id):
    name = "Juan, Jr.; c\\o Ana\nNo. 2 🎉 " + "Peña " * 20 + "end"
    oid = _ob(user_id, type="DEBT", name=name)
    lines, p = _file(auth_client, oid)
    assert _unescape(p["SUMMARY"]) == "Pay " + name
    assert "\\," in p["SUMMARY"] and "\\;" in p["SUMMARY"] and "\\\\" in p["SUMMARY"]
    assert "\\n" in p["SUMMARY"]
    alarm = _props(lines[lines.index("BEGIN:VALARM"):])
    assert alarm["DESCRIPTION"] == p["SUMMARY"]


def test_another_users_obligation_is_404(auth_client, user_id, other_user):
    theirs = _ob(other_user["user_id"], name="Secret Loan")
    r = _get(auth_client, theirs)
    assert r.status_code == 404
    assert b"Secret Loan" not in r.data
    assert _get(auth_client, 999999).status_code == 404


def test_login_is_required(client, user_id):
    r = _get(client, _ob(user_id))
    assert r.status_code in (301, 302, 401)
    assert b"VCALENDAR" not in r.data


def test_completed_is_404(auth_client, user_id):
    paid_once = _ob(user_id, schedule_type="Exact Date", frequency="", day_of_month=0,
                    start_date="", due_date="2026-11-25", amount=500.0, amount_paid=500.0,
                    status="Paid")
    assert _get(auth_client, paid_once).status_code == 404
    # Marked done by hand in an older version: status says so, the money does not.
    marked = _ob(user_id, type="RECEIVABLE", schedule_type="Exact Date", frequency="",
                 day_of_month=0, start_date="", due_date="2026-11-25", amount=500.0,
                 amount_paid=0.0, status="Collected")
    assert _get(auth_client, marked).status_code == 404
    loan_done = _ob(user_id, type="DEBT", schedule_type="Installment", frequency="",
                    day_of_month=0, amount=1000.0, total_amount=3000.0, duration=3,
                    start_date="2026-09-20", amount_paid=3000.0, status="Paid")
    assert _get(auth_client, loan_done).status_code == 404


def test_no_upcoming_date_is_404(auth_client, user_id):
    overdue = _ob(user_id, schedule_type="Exact Date", frequency="", day_of_month=0,
                  start_date="", due_date="2026-11-01")
    assert _get(auth_client, overdue).status_code == 404
    undated = _ob(user_id, schedule_type="Exact Date", frequency="", day_of_month=0,
                  start_date="", due_date="")
    assert _get(auth_client, undated).status_code == 404


def test_the_request_changes_nothing(auth_client, user_id):
    oid = _ob(user_id)
    c = _db()
    before = [tuple(r) for r in c.execute("SELECT * FROM obligations ORDER BY id")]
    c.close()
    _file(auth_client, oid)
    c = _db()
    after = [tuple(r) for r in c.execute("SELECT * FROM obligations ORDER BY id")]
    c.close()
    assert before == after


# ── the page: follow the link the card really prints ────────────────────

_LINK = re.compile(r'<a\b[^>]*\bclass="[^"]*\bob-cal-btn\b[^"]*"[^>]*>', re.S)


def _links(page):
    return _LINK.findall(page)


def test_card_link_downloads_the_file_and_is_kept_away_from_turbo(auth_client, user_id):
    oid = _ob(user_id, name="Meralco")
    page = auth_client.get("/obligations").get_data(as_text=True)
    links = _links(page)
    assert len(links) == 1, links
    tag = links[0]
    assert re.search(r'\sdownload(="[^"]*")?[\s>]', tag), tag
    assert 'data-turbo="false"' in tag
    href = _html.unescape(re.search(r'href="([^"]+)"', tag).group(1))
    assert href == f"/obligation/{oid}/calendar.ics"
    assert "Add to Calendar" in page

    r = auth_client.get(href)
    assert r.status_code == 200
    assert _props(_unfold(r.data))["SUMMARY"] == "Pay Meralco"


def test_every_kind_of_active_card_gets_a_link_that_works(auth_client, user_id):
    _ob(user_id, type="BILL", name="Water")
    _ob(user_id, type="DEBT", name="Tita Baby")
    _ob(user_id, type="RECEIVABLE", name="Juan")
    page = auth_client.get("/obligations").get_data(as_text=True)
    hrefs = [re.search(r'href="([^"]+)"', t).group(1) for t in _links(page)]
    assert len(hrefs) == 3
    summaries = set()
    for h in hrefs:
        r = auth_client.get(_html.unescape(h))
        assert r.status_code == 200
        summaries.add(_props(_unfold(r.data))["SUMMARY"])
    assert summaries == {"Pay Water", "Pay Tita Baby", "Collect from Juan"}


def test_no_link_is_printed_where_the_file_would_be_404(auth_client, user_id):
    _ob(user_id, name="Overdue one-off", schedule_type="Exact Date", frequency="",
        day_of_month=0, start_date="", due_date="2026-11-01")
    _ob(user_id, name="Paid one-off", schedule_type="Exact Date", frequency="",
        day_of_month=0, start_date="", due_date="2026-11-25", amount=500.0,
        amount_paid=500.0, status="Paid")
    for view in ("active", "completed"):
        page = auth_client.get(f"/obligations?status={view}").get_data(as_text=True)
        assert _links(page) == [], view
