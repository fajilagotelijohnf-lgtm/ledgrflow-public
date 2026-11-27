"""Utang (debt) tools on Bills & Debts: a promised date, Settle Up, and a
reminder message to copy or share.

"Today" is pinned to Nov 10, 2026 in Manila, so the dates below read the way
the cards print them. User-facing tests load the page, read what the form or
link really contains, and submit that.
"""
import html as _html
import json
import os
import re
import sqlite3
from datetime import date, datetime

import pytest

TODAY = date(2026, 11, 10)


@pytest.fixture(autouse=True)
def _pin_today(app_module, monkeypatch):
    clock = {"now": datetime(2026, 11, 10, 12, 0, 0)}
    monkeypatch.setattr(app_module, "ph_now", lambda: clock["now"])
    return clock


def _db():
    c = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    c.row_factory = sqlite3.Row
    return c


def _ob(user_id, **kw):
    f = dict(type="RECEIVABLE", name="Juan", amount=850.0, total_amount=0.0,
             schedule_type="Exact Date", due_date="", frequency="", day_of_month=0,
             duration=0, start_date="", amount_paid=0.0, status="Pending",
             category="Debt Payment", promised_date=None, period_base=0, paid_base=0.0)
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


def _row(oid):
    c = _db()
    r = c.execute("SELECT * FROM obligations WHERE id=?", (oid,)).fetchone()
    c.close()
    return dict(r) if r else None


def _balance(user_id, name="GCash"):
    c = _db()
    b = c.execute("SELECT balance FROM accounts WHERE user_id=? AND name=?", (user_id, name)).fetchone()[0]
    c.close()
    return b


def _notes(user_id):
    c = _db()
    rows = [dict(r) for r in c.execute(
        "SELECT title, body, link, category FROM notifications WHERE user_id=? ORDER BY id", (user_id,))]
    c.close()
    return rows


def _set_prefs(user_id, **prefs):
    c = _db()
    p = json.loads(c.execute("SELECT preferences FROM users WHERE id=?", (user_id,)).fetchone()[0] or "{}")
    p.update(prefs)
    c.execute("UPDATE users SET preferences=? WHERE id=?", (json.dumps(p), user_id))
    c.commit()
    c.close()


def _page(client, view="active"):
    return client.get(f"/obligations?status={view}").get_data(as_text=True)


def _card(page, name):
    """The markup of one card, found by its title."""
    for chunk in page.split('<div class="ff-card mb-3 ob-item"')[1:]:
        title = re.search(r'<div class="ob-title">(.*?)</div>', chunk, re.S)
        if title and _html.unescape(title.group(1)).strip() == name:
            # the last card of a panel runs on into the rest of the page
            return re.split(r'class="(?:tab-panel|fab-container)"', chunk)[0]
    return None


def _form_names(page, form_id):
    form = re.search(r'<form[^>]*id="%s".*?</form>' % form_id, page, re.S)
    assert form, f"no #{form_id} on the page"
    return set(re.findall(r'name="([a-z_]+)"', form.group(0)))


def _settle_link(page, oid):
    m = re.search(r'<a[^>]*class="ob-act-btn ob-settle-btn"[^>]*href="(/record\?[^"]*obligation_id=%d&amp;[^"]*)"' % oid, page)
    return _html.unescape(m.group(1)) if m else None


def _submit_record_page(client, link):
    """Open the link, read the record form as rendered, and save it."""
    form = client.get(link).get_data(as_text=True)
    hidden = dict(re.findall(r'<input type="hidden" name="(obligation_id|_idem|category)"[^>]*value="([^"]*)"', form))
    amount = re.search(r'name="amount" id="mainAmountInput"[^>]*value="([^"]*)"', form, re.S).group(1)
    ttype = re.search(r'name="type" id="\w+" value="(\w+)" checked', form).group(1)
    note = re.search(r'name="note" id="noteInput"[^>]*value="([^"]*)"', form).group(1)
    aid = re.search(r'data-val="(\d+)"', form).group(1)
    data = {k: _html.unescape(v) for k, v in hidden.items()}
    data.update(amount=amount, type=ttype, note=_html.unescape(note), account_id=aid)
    resp = client.post("/record", data=data)
    assert resp.status_code == 302
    return data


# ── 1. promised date ─────────────────────────────────────────────────────────

def test_the_migration_adds_promised_date_and_old_rows_read_as_none(app_module, user_id):
    c = _db()
    cols = {r[1] for r in c.execute("PRAGMA table_info(obligations)")}
    oid = c.execute("INSERT INTO obligations(user_id,type,name,amount,schedule_type) "
                    "VALUES(?,'DEBT','Old row',100,'Exact Date')", (user_id,)).lastrowid
    c.commit()
    c.close()
    assert "promised_date" in cols
    assert _row(oid)["promised_date"] is None


def test_promised_date_is_saved_through_the_add_form(auth_client, user_id):
    page = _page(auth_client)
    names = _form_names(page, "addObForm")
    assert "promised_date" in names
    assert "Promised date" in page
    data = {n: "" for n in names if n != "csrf_token"}
    data.update(type="RECEIVABLE", schedule_type="Exact Date", name="Juan", amount="850",
                category="Debt Payment", promised_date="2026-11-15")
    auth_client.post("/add_obligation", data=data)
    c = _db()
    r = c.execute("SELECT * FROM obligations WHERE user_id=? AND name='Juan'", (user_id,)).fetchone()
    c.close()
    assert r["promised_date"] == "2026-11-15"


def test_add_rejects_an_invalid_promised_date(auth_client, user_id):
    for bad in ("2026-02-30", "soon", "20261115", "2026-11-15' OR 1=1"):
        resp = auth_client.post("/add_obligation", data={
            "type": "DEBT", "schedule_type": "Exact Date", "name": "Bad date", "amount": "100",
            "promised_date": bad}, follow_redirects=True)
        assert "Invalid promised date." in resp.get_data(as_text=True)
    c = _db()
    n = c.execute("SELECT COUNT(*) FROM obligations WHERE user_id=?", (user_id,)).fetchone()[0]
    c.close()
    assert n == 0


def test_a_bill_never_stores_a_promised_date(auth_client, user_id):
    auth_client.post("/add_obligation", data={
        "type": "BILL", "schedule_type": "Exact Date", "name": "Water", "amount": "100",
        "promised_date": "2026-11-15"})
    c = _db()
    r = c.execute("SELECT * FROM obligations WHERE user_id=? AND name='Water'", (user_id,)).fetchone()
    c.close()
    assert r is not None and r["promised_date"] is None
    auth_client.post(f"/edit_obligation/{r['id']}", data={
        "name": "Water", "category": "Others", "amount": "100", "promised_date": "2026-11-15"})
    assert _row(r["id"])["promised_date"] is None


def test_promised_date_is_edited_and_cleared_through_the_edit_form(auth_client, user_id):
    oid = _ob(user_id, type="DEBT", name="Tita Baby", amount=500.0)
    page = _page(auth_client)
    assert "promised_date" in _form_names(page, "editObForm")
    # the Edit button carries the stored value to the sheet
    assert re.search(r'class="ob-edit-btn"[^>]*data-id="%d"[^>]*data-type="DEBT"[^>]*data-promised=""' % oid, page)
    base = {"name": "Tita Baby", "category": "Debt Payment", "amount": "500.00", "due_date": ""}

    auth_client.post(f"/edit_obligation/{oid}", data={**base, "promised_date": "2026-11-15"})
    assert _row(oid)["promised_date"] == "2026-11-15"
    assert re.search(r'data-id="%d"[^>]*data-promised="2026-11-15"' % oid, _page(auth_client))

    auth_client.post(f"/edit_obligation/{oid}", data={**base, "promised_date": "2026-12-01"})
    assert _row(oid)["promised_date"] == "2026-12-01"

    auth_client.post(f"/edit_obligation/{oid}", data={**base, "promised_date": ""})
    assert _row(oid)["promised_date"] is None


def test_edit_rejects_an_invalid_promised_date_and_changes_nothing(auth_client, user_id):
    oid = _ob(user_id, type="DEBT", name="Tita Baby", amount=500.0, promised_date="2026-11-15")
    resp = auth_client.post(f"/edit_obligation/{oid}", data={
        "name": "Renamed", "category": "Debt Payment", "amount": "999", "promised_date": "2026-13-40"},
        follow_redirects=True)
    assert "Invalid promised date." in resp.get_data(as_text=True)
    r = _row(oid)
    assert (r["name"], r["amount"], r["promised_date"]) == ("Tita Baby", 500.0, "2026-11-15")


def test_an_edit_that_does_not_send_the_field_leaves_the_promise_alone(auth_client, user_id):
    oid = _ob(user_id, type="DEBT", name="Tita Baby", amount=500.0, promised_date="2026-11-15")
    auth_client.post(f"/edit_obligation/{oid}", data={"name": "Tita B", "category": "Others", "amount": "500"})
    assert _row(oid)["promised_date"] == "2026-11-15"


def test_the_card_prints_the_promised_date(auth_client, user_id):
    _ob(user_id, name="Juan", promised_date="2026-11-15")
    _ob(user_id, name="Pedro")
    page = _page(auth_client)
    assert "Promised: Nov 15, 2026" in _card(page, "Juan")
    assert "Promised:" not in _card(page, "Pedro")


def test_the_past_promise_chip_shows_only_when_past_and_unpaid(auth_client, user_id):
    _ob(user_id, name="Late", promised_date="2026-11-09")
    _ob(user_id, name="Today", promised_date="2026-11-10")
    _ob(user_id, name="Future", promised_date="2026-11-15")
    _ob(user_id, name="Settled", promised_date="2026-11-01", amount_paid=850.0)
    active = _page(auth_client)
    chip = '<span class="due-overdue">Past promised date</span>'
    assert chip in _card(active, "Late")
    assert chip not in _card(active, "Today")
    assert chip not in _card(active, "Future")
    assert _card(active, "Settled") is None
    done = _card(_page(auth_client, "completed"), "Settled")
    assert done and "Past promised date" not in done


# ── notification ─────────────────────────────────────────────────────────────

def _sweep(app_module, user_id):
    with app_module.app.app_context():
        app_module.recalc_obligation_status(user_id)
        app_module.send_due_notifications(user_id)


def _promise_notes(user_id):
    return [n for n in _notes(user_id) if n["title"].startswith("Promise passed")]


def test_a_passed_promise_notifies_once_with_the_right_words(app_module, user_id, _pin_today):
    _ob(user_id, type="RECEIVABLE", name="Juan", amount=850.0, promised_date="2026-11-09")
    _ob(user_id, type="DEBT", name="Tita Baby", amount=1200.0, amount_paid=200.0, promised_date="2026-11-01")
    _ob(user_id, type="RECEIVABLE", name="Not yet", amount=10.0, promised_date="2026-11-10")
    _sweep(app_module, user_id)
    got = _promise_notes(user_id)
    assert [(n["title"], n["body"]) for n in got] == [
        ("Promise passed: Juan", "Juan promised to pay ₱850.00 by Nov 09, 2026."),
        ("Promise passed: Tita Baby", "You promised to pay Tita Baby ₱1,000.00 by Nov 01, 2026."),
    ]
    assert all(n["link"] == "/obligations" and n["category"] == "bills" for n in got)

    # the same day again (gate), then the days after: never a second one
    _sweep(app_module, user_id)
    for day in (11, 12, 13):
        _pin_today["now"] = datetime(2026, 11, day, 9, 0, 0)
        _sweep(app_module, user_id)
    titles = [n["title"] for n in _promise_notes(user_id)]
    assert titles == ["Promise passed: Juan", "Promise passed: Tita Baby", "Promise passed: Not yet"]


def test_clearing_notifications_does_not_bring_the_promise_alert_back(app_module, user_id, _pin_today):
    _ob(user_id, name="Juan", promised_date="2026-11-09")
    _sweep(app_module, user_id)
    c = _db()
    c.execute("DELETE FROM notifications WHERE user_id=?", (user_id,))
    c.commit()
    c.close()
    _pin_today["now"] = datetime(2026, 11, 11, 9, 0, 0)
    _sweep(app_module, user_id)
    assert _promise_notes(user_id) == []


def test_a_new_promised_date_can_notify_again(app_module, auth_client, user_id, _pin_today):
    oid = _ob(user_id, name="Juan", promised_date="2026-11-09")
    _set_prefs(user_id, last_notif_date="")      # logging in already ran today's sweep
    _sweep(app_module, user_id)
    assert len(_promise_notes(user_id)) == 1
    auth_client.post(f"/edit_obligation/{oid}", data={
        "name": "Juan", "category": "Debt Payment", "amount": "850", "promised_date": "2026-11-12"})
    _pin_today["now"] = datetime(2026, 11, 12, 9, 0, 0)
    _sweep(app_module, user_id)
    assert len(_promise_notes(user_id)) == 1, "the new date has not passed yet"
    _pin_today["now"] = datetime(2026, 11, 13, 9, 0, 0)
    _sweep(app_module, user_id)
    assert [n["body"] for n in _promise_notes(user_id)][-1] == "Juan promised to pay ₱850.00 by Nov 12, 2026."
    assert len(_promise_notes(user_id)) == 2


def test_no_promise_alert_when_the_overdue_toggle_is_off(app_module, user_id):
    _set_prefs(user_id, notif_overdue=False)
    _ob(user_id, name="Juan", promised_date="2026-11-09")
    _sweep(app_module, user_id)
    assert _promise_notes(user_id) == []


def test_no_promise_alert_after_the_debt_is_paid(app_module, auth_client, user_id):
    oid = _ob(user_id, name="Juan", amount=850.0, promised_date="2026-11-09")
    # Pay Now writes its query string with bare ampersands; use it as it is
    link = re.search(r'href="(/record\?[^"]*obligation_id=%d[^"]*)"' % oid, _page(auth_client)).group(1)
    _submit_record_page(auth_client, link)
    assert _row(oid)["status"] == "Collected"
    _set_prefs(user_id, last_notif_date="")
    _sweep(app_module, user_id)
    assert _promise_notes(user_id) == []


def test_bills_never_get_a_promise_alert(app_module, user_id):
    _ob(user_id, type="BILL", name="Water", promised_date="2026-11-01")
    _sweep(app_module, user_id)
    assert _promise_notes(user_id) == []


def test_the_daily_gate_and_the_status_recalc_stay_separate(app_module):
    import inspect
    src = inspect.getsource(app_module.recalc_obligation_status)
    assert "notify(" not in src and "last_notif_date" not in src


# ── 2. settle up: the amount ─────────────────────────────────────────────────

def _d(**kw):
    base = dict(schedule_type="Exact Date", amount=0.0, total_amount=0.0, amount_paid=0.0,
                duration=0, frequency="", day_of_month=0, start_date="", period_base=0, paid_base=0.0)
    base.update(kw)
    return base


def test_settle_amount_takes_a_dict_only():
    import schedule
    with pytest.raises(TypeError):
        schedule.settle_amount([("amount", 1)], TODAY)


@pytest.mark.parametrize("ob, expected", [
    # one-time: what is left of it
    (_d(amount=850.0), 850.0),
    (_d(amount=850.0, amount_paid=300.0), 550.0),
    (_d(amount=850.0, amount_paid=900.0), 0.0),
    # installment: the total owed minus what has been paid, however far behind
    (_d(schedule_type="Installment", amount=1000.0, total_amount=12000.0, duration=12,
        start_date="2026-05-05", amount_paid=2000.0), 10000.0),
    (_d(schedule_type="Installment", amount=1666.67, total_amount=5000.0, duration=3,
        start_date="2026-09-05", amount_paid=1666.66), 3333.34),
    (_d(schedule_type="Installment", amount=1000.0, total_amount=3000.0, duration=3,
        start_date="2026-05-05", amount_paid=3000.0), 0.0),
    # continuous, nothing overdue: one period
    (_d(schedule_type="Continuous", frequency="Monthly", amount=500.0,
        start_date="2026-09-20", amount_paid=1000.0), 500.0),
    # continuous, three months behind (Sep 5, Oct 5, Nov 5 unpaid)
    (_d(schedule_type="Continuous", frequency="Monthly", amount=500.0,
        start_date="2026-08-05", amount_paid=500.0), 1500.0),
    # ...less what was already put toward the oldest of them
    (_d(schedule_type="Continuous", frequency="Monthly", amount=500.0,
        start_date="2026-08-05", amount_paid=700.0), 1300.0),
    (_d(schedule_type="Continuous", frequency="Weekly", amount=100.0,
        start_date="2026-10-20", amount_paid=0.0), 400.0),
])
def test_settle_amount_for_each_schedule_type(ob, expected):
    import schedule
    assert schedule.settle_amount(ob, TODAY) == expected


@pytest.mark.parametrize("ob", [
    _d(amount=850.0, amount_paid=300.0),
    _d(schedule_type="Installment", amount=1000.0, total_amount=12000.0, duration=12,
       start_date="2026-05-05", amount_paid=2000.0),
    _d(schedule_type="Installment", amount=1666.67, total_amount=5000.0, duration=3,
       start_date="2026-09-05", amount_paid=1666.66),
    _d(schedule_type="Installment", amount=714.29, total_amount=5000.0, duration=7,
       start_date="2026-02-05", amount_paid=100.0),
    # edited after three payments: 12,000/12 became 15,000/12. Three months
    # stay paid at the old 1,000, so "total minus paid" (12,000) would be
    # 750 more than the nine remaining months cost.
    _d(schedule_type="Installment", amount=1250.0, total_amount=15000.0, duration=12,
       start_date="2026-01-05", amount_paid=3400.0, period_base=3, paid_base=3000.0),
    _d(schedule_type="Continuous", frequency="Monthly", amount=500.0,
       start_date="2026-08-05", amount_paid=700.0),
    _d(schedule_type="Continuous", frequency="Daily", amount=33.33,
       start_date="2026-10-01", amount_paid=40.0),
])
def test_paying_the_settle_amount_always_clears_it(ob):
    """The invariant: one payment of settle_amount leaves nothing overdue,
    and nothing at all for a one-time item or an installment."""
    import schedule
    amount = schedule.settle_amount(ob, TODAY)
    assert amount > 0
    after = dict(ob, amount_paid=round(ob["amount_paid"] + amount, 2))
    assert schedule.periods_overdue(after, TODAY) == 0
    assert schedule.settle_amount(after, TODAY) == (
        0.0 if ob["schedule_type"] != "Continuous" else ob["amount"])
    if ob["schedule_type"] != "Continuous":
        assert schedule.status_for(after, TODAY) == "Paid"


def test_settle_amount_after_an_edit_charges_only_the_months_left():
    import schedule
    ob = _d(schedule_type="Installment", amount=1250.0, total_amount=15000.0, duration=12,
            start_date="2026-01-05", amount_paid=3400.0, period_base=3, paid_base=3000.0)
    assert schedule.settle_amount(ob, TODAY) == 9 * 1250.0 - 400.0


# ── settle up: the page, the link, the form ──────────────────────────────────

def test_settle_up_on_an_installment_several_months_behind(auth_client, user_id):
    """Six months of 1,000 from May 5; only May is paid, so Jun-Nov are
    overdue. One Settle Up must finish the whole loan."""
    oid = _ob(user_id, type="DEBT", name="Motor loan", schedule_type="Installment", amount=1000.0,
              total_amount=6000.0, duration=6, start_date="2026-05-05", amount_paid=1000.0)
    page = _page(auth_client)
    assert "5 months behind" in _card(page, "Motor loan")
    link = _settle_link(page, oid)
    assert link, "no Settle Up on a debt that is behind"
    assert "amount=5000.00" in link and "type=EXPENSE" in link and "tab=debt" in link
    assert "category=Debt%20Payment" in link and "note=Motor%20loan" in link
    before = _balance(user_id)
    sent = _submit_record_page(auth_client, link)
    assert sent["amount"] == "5,000.00" and sent["obligation_id"] == str(oid) and sent["type"] == "EXPENSE"
    r = _row(oid)
    assert r["amount_paid"] == 6000.0 and r["status"] == "Paid"
    assert _balance(user_id) == before - 5000.0
    assert _card(_page(auth_client), "Motor loan") is None
    done = _card(_page(auth_client, "completed"), "Motor loan")
    assert done and "Settle Up" not in done and "ob-remind-btn" not in done
    c = _db()
    txs = c.execute("SELECT amount, type, obligation_id FROM transactions WHERE user_id=?", (user_id,)).fetchall()
    c.close()
    assert [(t["amount"], t["type"], t["obligation_id"]) for t in txs] == [(5000.0, "EXPENSE", oid)]


def test_settle_up_on_a_partly_paid_one_time_receivable_raises_the_balance(auth_client, user_id):
    oid = _ob(user_id, type="RECEIVABLE", name="Juan", amount=850.0, amount_paid=300.0)
    link = _settle_link(_page(auth_client), oid)
    assert "amount=550.00" in link and "type=INCOME" in link and "tab=recv" in link
    before = _balance(user_id)
    sent = _submit_record_page(auth_client, link)
    assert sent["type"] == "INCOME"
    r = _row(oid)
    assert r["amount_paid"] == 850.0 and r["status"] == "Collected"
    assert _balance(user_id) == before + 550.0


def test_settle_up_catches_a_continuous_debt_fully_up(auth_client, user_id):
    import schedule
    oid = _ob(user_id, type="DEBT", name="Paluwagan", schedule_type="Continuous", frequency="Monthly",
              amount=500.0, start_date="2026-08-05", day_of_month=5, amount_paid=500.0)
    page = _page(auth_client)
    assert "3 months behind" in _card(page, "Paluwagan")
    link = _settle_link(page, oid)
    assert "amount=1500.00" in link
    before = _balance(user_id)
    _submit_record_page(auth_client, link)
    r = _row(oid)
    assert r["amount_paid"] == 2000.0
    assert schedule.periods_overdue(r, TODAY) == 0
    assert schedule.next_due_date(r, TODAY) == date(2026, 12, 5)
    assert r["status"] == "Paid"
    assert _balance(user_id) == before - 1500.0


def test_settle_up_after_an_amount_edit_completes_the_installment(auth_client, user_id):
    oid = _ob(user_id, type="DEBT", name="Edited loan", schedule_type="Installment", amount=1250.0,
              total_amount=15000.0, duration=12, start_date="2026-01-05", amount_paid=3000.0,
              period_base=3, paid_base=3000.0)
    link = _settle_link(_page(auth_client), oid)
    assert "amount=11250.00" in link
    c = _db()
    c.execute("UPDATE accounts SET balance=20000 WHERE user_id=? AND name='GCash'", (user_id,))
    c.commit()
    c.close()
    _submit_record_page(auth_client, link)
    r = _row(oid)
    assert r["status"] == "Paid" and r["amount_paid"] == 14250.0


def test_settle_up_is_hidden_when_it_would_equal_the_normal_payment(auth_client, user_id):
    _ob(user_id, type="DEBT", name="One time", amount=400.0)
    _ob(user_id, type="DEBT", name="Current", schedule_type="Continuous", frequency="Monthly",
        amount=500.0, start_date="2026-08-12", day_of_month=12, amount_paid=1500.0)
    _ob(user_id, type="DEBT", name="Last month", schedule_type="Installment", amount=1000.0,
        total_amount=3000.0, duration=3, start_date="2026-09-08", amount_paid=2000.0)
    page = _page(auth_client)
    for name in ("One time", "Current", "Last month"):
        card = _card(page, name)
        assert "Pay Now" in card, name
        assert "Settle Up" not in card, name


def test_bills_get_neither_settle_up_nor_remind(auth_client, user_id):
    _ob(user_id, type="BILL", name="Internet", schedule_type="Continuous", frequency="Monthly",
        amount=500.0, start_date="2026-08-05", amount_paid=0.0, promised_date="2026-11-01")
    card = _card(_page(auth_client), "Internet")
    assert "Settle Up" not in card and "ob-remind-btn" not in card
    assert "Promised" not in card and "promised" not in card.replace('data-promised=""', "")


# ── 3. reminder message ──────────────────────────────────────────────────────

def _remind_attrs(card):
    m = re.search(r'<button type="button" class="ob-act-btn ob-remind-btn"([^>]*)>', card)
    return dict(re.findall(r'data-([a-z-]+)="([^"]*)"', m.group(1))) if m else None


def test_remind_is_on_unpaid_owes_me_cards_only(auth_client, user_id):
    _ob(user_id, type="RECEIVABLE", name="Juan", amount=850.0, promised_date="2026-11-15")
    _ob(user_id, type="RECEIVABLE", name="Maria", amount=5000.0, amount_paid=1500.0)
    _ob(user_id, type="DEBT", name="Tita Baby", amount=500.0)
    _ob(user_id, type="RECEIVABLE", name="Paid up", amount=100.0, amount_paid=100.0)
    page = _page(auth_client)
    juan = _remind_attrs(_card(page, "Juan"))
    assert juan == {"name": "Juan", "amount": "₱850.00", "today": "Nov 10, 2026",
                    "promised": "Nov 15, 2026"}
    maria = _remind_attrs(_card(page, "Maria"))
    assert maria["amount"] == "₱3,500.00" and maria["promised"] == ""
    assert _remind_attrs(_card(page, "Tita Baby")) is None
    assert _remind_attrs(_card(_page(auth_client, "completed"), "Paid up")) is None


def test_the_reminder_sheet_is_english_and_offers_copy_and_share(auth_client, user_id):
    _ob(user_id, name="Juan")
    page = _page(auth_client)
    sheet = re.search(r'<div id="remindModal".*?</textarea>.*?</div>\s*</div>\s*</div>', page, re.S).group(0)
    assert '<textarea id="remindText"' in sheet
    assert 'id="remindCopyBtn"' in sheet and 'id="remindShareBtn"' in sheet
    # Share starts hidden; the script shows it only where navigator.share exists
    assert re.search(r'id="remindShareBtn"[^>]*style="display:none', sheet)
    assert "navigator.share" in page and "navigator.clipboard" in page
    assert "Friendly reminder: your balance is " in page and "Thank you!" in page
    assert "Salamat" not in page


def test_reminder_data_is_escaped_for_a_hostile_name(auth_client, user_id):
    name = 'Ju"an\\\' </script><script>alert(1)</script>'
    oid = _ob(user_id, name=name, promised_date="2026-11-15")
    page = _page(auth_client)
    assert "<script>alert(1)" not in page
    assert "</script><script>" not in page
    card = _card(page, name)
    attrs = _remind_attrs(card)
    assert attrs["name"] == "Ju&#34;an\\&#39; &lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;"
    assert _html.unescape(attrs["name"]) == name
    # the name reaches JavaScript only through dataset, never as source
    for script in re.findall(r"<script\b[^>]*>(.*?)</script\s*>", page, re.S | re.I):
        assert "Ju" + '"an' not in script and "alert(1)" not in script
    assert not re.search(r'on(click|change|input)="[^"]*Ju', page)
    # ...and the Settle Up link carries it URL-encoded
    link = re.search(r'href="(/record\?[^"]*obligation_id=%d[^"]*)"' % oid, page).group(1)
    assert "<" not in link and "'" not in link and "\\" not in link


def test_the_page_script_builds_the_message_from_dataset(auth_client, user_id):
    _ob(user_id, name="Juan")
    page = _page(auth_client)
    script = "\n".join(re.findall(r"<script\b[^>]*>(.*?)</script\s*>", page, re.S | re.I))
    assert "function buildReminder(d)" in script
    body = script.split("function buildReminder(d)")[1].split("\n}\n")[0]
    assert "d.name" in body and "d.amount" in body and "d.today" in body and "d.promised" in body
    assert "innerHTML" not in body


# ── another user's obligation ────────────────────────────────────────────────

def test_another_users_obligation_is_refused_everywhere(app_module, auth_client, user_id, other_user):
    theirs = _ob(other_user["user_id"], type="RECEIVABLE", name="Victim loan", amount=900.0,
                 promised_date="2026-11-01")
    # not on my page in any form
    page = _page(auth_client)
    assert "Victim loan" not in page and f"obligation_id={theirs}&" not in page

    # the promised date cannot be set or cleared
    for value in ("2026-12-25", ""):
        resp = auth_client.post(f"/edit_obligation/{theirs}", data={
            "name": "Mine now", "category": "Others", "amount": "1", "promised_date": value},
            follow_redirects=True)
        assert "Obligation not found." in resp.get_data(as_text=True)
    r = _row(theirs)
    assert (r["name"], r["amount"], r["promised_date"]) == ("Victim loan", 900.0, "2026-11-01")

    # a hand-made Settle Up link cannot settle it
    link = f"/record?amount=900.00&category=Debt+Payment&note=x&obligation_id={theirs}&type=INCOME&tab=recv"
    _submit_record_page(auth_client, link)
    r = _row(theirs)
    assert r["amount_paid"] == 0.0 and r["status"] == "Pending"
    c = _db()
    linked = c.execute("SELECT COUNT(*) FROM transactions WHERE obligation_id=?", (theirs,)).fetchone()[0]
    c.close()
    assert linked == 0

    # and my sweep never notifies me about, or marks, their promise
    with app_module.app.app_context():
        app_module.send_due_notifications(user_id)
    assert _promise_notes(user_id) == []
    assert _row(theirs).get("promise_notified") in (None, "")
