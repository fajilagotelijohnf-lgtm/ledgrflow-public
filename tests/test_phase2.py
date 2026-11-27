"""Phase 2: reactivation, editing, and schedule/history on every recurring card.

Where it matters these tests take the user's path -- read the link or form off
the rendered page, then submit what it contains -- rather than posting a body
they built themselves (AGENTS.md, rule 7).
"""
import html as _html
import json
import os
import re
import sqlite3
from datetime import date, timedelta


def _db():
    c = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    c.row_factory = sqlite3.Row
    return c


def _ob(user_id, **kw):
    f = {
        "type": "BILL", "name": "Netflix", "amount": 500.0, "total_amount": 500.0,
        "schedule_type": "Continuous", "due_date": "", "frequency": "Monthly",
        "day_of_week": "", "day_of_month": 0, "duration": 0,
        "start_date": date.today().isoformat(), "amount_paid": 0.0,
        "status": "Pending", "sort_order": 0, "category": "Bills & Utilities",
    }
    f.update(kw)
    c = _db()
    cur = c.execute(f"INSERT INTO obligations(user_id,{','.join(f)}) VALUES(?,{','.join('?' * len(f))})",
                    (user_id, *f.values()))
    oid = cur.lastrowid
    c.commit()
    c.close()
    return oid


def _row(oid):
    c = _db()
    r = dict(c.execute("SELECT * FROM obligations WHERE id=?", (oid,)).fetchone())
    c.close()
    return r


def _set_prefs(user_id, prefs):
    c = _db()
    c.execute("UPDATE users SET preferences=? WHERE id=?", (json.dumps(prefs), user_id))
    c.commit()
    c.close()


def _prefs(user_id):
    c = _db()
    p = json.loads(c.execute("SELECT preferences FROM users WHERE id=?", (user_id,)).fetchone()[0] or "{}")
    c.close()
    return p


def _names(page_html):
    return re.findall(r'<div class="ob-title">([^<]+)</div>', page_html)


def _tabs(client):
    return (_names(client.get("/obligations").get_data(as_text=True)),
            _names(client.get("/obligations?status=completed").get_data(as_text=True)))


# ── migration ───────────────────────────────────────────────────────────────

def test_migration_adds_the_rebase_columns(db):
    cols = {r["name"] for r in db.execute("PRAGMA table_info(obligations)").fetchall()}
    assert {"period_base", "paid_base"} <= cols


# ── request #1: back to Active N days before due, Completed once paid ───────

def test_a_paid_up_bill_due_within_three_days_is_back_in_active(auth_client, user_id):
    today = date.today()
    _ob(user_id, name="Soon", frequency="Weekly", amount=100.0, amount_paid=100.0,
        start_date=(today - timedelta(days=5)).isoformat(), status="Paid")     # next due today+2
    _ob(user_id, name="Later", frequency="Weekly", amount=100.0, amount_paid=200.0,
        start_date=(today - timedelta(days=5)).isoformat(), status="Pending")  # next due today+9
    active, completed = _tabs(auth_client)
    assert "Soon" in active and "Soon" not in completed
    assert "Later" in completed and "Later" not in active


def test_the_lead_days_preference_moves_the_boundary(auth_client, user_id):
    today = date.today()
    _ob(user_id, name="SixDays", frequency="Weekly", amount=100.0, amount_paid=100.0,
        start_date=(today - timedelta(days=1)).isoformat())                    # next due today+6
    assert "SixDays" in _tabs(auth_client)[1]
    _set_prefs(user_id, {"reactivate_days": 7})
    assert "SixDays" in _tabs(auth_client)[0]


def test_paying_this_months_instalment_moves_it_to_completed(auth_client, user_id):
    """Before Phase 2 an Installment stayed Active until the whole loan was
    paid. Pays through the card's own Pay Now link and the record form."""
    today = date.today()
    oid = _ob(user_id, name="Laptop", schedule_type="Installment", amount=1000.0,
              total_amount=6000.0, duration=6, start_date=(today - timedelta(days=10)).isoformat())
    page = auth_client.get("/obligations").get_data(as_text=True)
    assert "Laptop" in _names(page)
    link = _html.unescape(re.search(r'href="(/record\?[^"]*obligation_id=%d[^"]*)"' % oid, page).group(1))
    form = auth_client.get(link).get_data(as_text=True)
    fields = dict(re.findall(r'<input type="hidden" name="(obligation_id|_idem)" value="([^"]*)"', form))
    amount = re.search(r'name="amount" id="mainAmountInput"[^>]*value="([^"]*)"', form, re.S).group(1)
    aid = re.search(r'data-val="(\d+)"', form).group(1)
    auth_client.post("/record", data={**fields, "amount": amount, "account_id": aid, "type": "EXPENSE",
                                      "category": "Bills & Utilities", "note": "Laptop"})
    active, completed = _tabs(auth_client)
    assert "Laptop" in completed and "Laptop" not in active


def test_an_unpaid_one_time_bill_stays_active_however_far_off(auth_client, user_id):
    _ob(user_id, name="Insurance", schedule_type="Exact Date", amount=900.0,
        due_date=(date.today() + timedelta(days=60)).isoformat())
    assert "Insurance" in _tabs(auth_client)[0]


# ── request #3: editable obligations ─────────────────────────────────────────

def _edit_form_fields(client):
    page = client.get("/obligations").get_data(as_text=True)
    form = re.search(r'<form[^>]*id="editObForm".*?</form>', page, re.S)
    assert form, "no edit form on the Bills page"
    return set(re.findall(r'name="([a-z_]+)"', form.group(0))), page


def test_every_card_has_an_edit_button(auth_client, user_id):
    oid = _ob(user_id, name="Water")
    _, page = _edit_form_fields(auth_client)
    assert re.search(r'class="ob-edit-btn"[^>]*data-id="%d"' % oid, page)


def test_editing_name_category_and_amount_through_the_form(auth_client, user_id):
    oid = _ob(user_id, name="Water", amount=300.0)
    names, _ = _edit_form_fields(auth_client)
    assert {"name", "category", "amount", "csrf_token"} <= names
    auth_client.post(f"/edit_obligation/{oid}",
                     data={"name": "Water District", "category": "Others", "amount": "350"})
    r = _row(oid)
    assert (r["name"], r["category"], r["amount"]) == ("Water District", "Others", 350.0)


def test_raising_the_amount_does_not_rewrite_paid_periods(app_module, auth_client, user_id):
    import schedule
    today = date.today()
    oid = _ob(user_id, name="Internet", amount=1000.0, amount_paid=2000.0,
              start_date=(today - timedelta(days=40)).isoformat())
    before = schedule.next_due_date(_row(oid), today)
    auth_client.post(f"/edit_obligation/{oid}", data={"name": "Internet", "category": "Bills & Utilities",
                                                      "amount": "1500"})
    r = _row(oid)
    assert r["amount"] == 1500.0
    assert (r["period_base"], r["paid_base"]) == (2, 2000.0)
    assert schedule.next_due_date(r, today) == before, "editing the amount re-dated paid periods"


def test_installment_total_and_duration_are_editable(auth_client, user_id):
    oid = _ob(user_id, name="Phone", schedule_type="Installment", amount=1000.0,
              total_amount=12000.0, duration=12, amount_paid=2000.0)
    auth_client.post(f"/edit_obligation/{oid}", data={"name": "Phone", "category": "Others",
                                                      "total_amount": "10000", "duration": "10"})
    r = _row(oid)
    assert (r["total_amount"], r["duration"], r["amount"]) == (10000.0, 10, 1000.0)


def test_installment_duration_cannot_drop_below_months_already_paid(auth_client, user_id):
    oid = _ob(user_id, name="Phone", schedule_type="Installment", amount=1000.0,
              total_amount=6000.0, duration=6, amount_paid=3000.0)
    auth_client.post(f"/edit_obligation/{oid}", data={"name": "Phone", "category": "Others",
                                                      "total_amount": "6000", "duration": "2"})
    assert _row(oid)["duration"] == 6


def test_an_exact_date_due_date_is_editable(auth_client, user_id):
    oid = _ob(user_id, name="Tax", schedule_type="Exact Date", amount=900.0, due_date="2026-12-01")
    auth_client.post(f"/edit_obligation/{oid}", data={"name": "Tax", "category": "Others",
                                                      "amount": "900", "due_date": "2027-01-15"})
    assert _row(oid)["due_date"] == "2027-01-15"


def test_garbage_or_zero_amount_is_rejected_without_a_500(auth_client, user_id):
    oid = _ob(user_id, name="Gym", amount=800.0)
    for bad in ("abc", "nan", "0", "-5"):
        r = auth_client.post(f"/edit_obligation/{oid}", data={"name": "Gym", "category": "Others", "amount": bad})
        assert r.status_code in (200, 302)
    assert _row(oid)["amount"] == 800.0


def test_a_blank_name_is_rejected(auth_client, user_id):
    oid = _ob(user_id, name="Gym")
    auth_client.post(f"/edit_obligation/{oid}", data={"name": "  ", "category": "Others", "amount": "800"})
    assert _row(oid)["name"] == "Gym"


def test_cannot_edit_another_users_obligation(auth_client, user_id, other_user):
    oid = _ob(other_user["user_id"], name="Theirs", amount=500.0)
    auth_client.post(f"/edit_obligation/{oid}", data={"name": "Mine now", "category": "Others", "amount": "1"})
    r = _row(oid)
    assert (r["name"], r["amount"]) == ("Theirs", 500.0)


# ── request #4: schedule, pay-ahead and history on completed items ───────────

def _card(page_html, name):
    start = page_html.index('class="ob-title">%s</div>' % name)
    end = page_html.find('class="ff-card mb-3 ob-item"', start)
    return page_html[start:end if end != -1 else len(page_html)]


def test_a_completed_continuous_bill_offers_its_schedule_and_pay_ahead(auth_client, user_id):
    today = date.today()
    oid = _ob(user_id, name="Spotify", frequency="Weekly", amount=100.0, amount_paid=300.0,
              start_date=(today - timedelta(days=1)).isoformat())
    page = auth_client.get("/obligations?status=completed").get_data(as_text=True)
    card = _card(page, "Spotify")
    assert "View Payment Schedule" in card
    assert len(re.findall(r'href="/record\?[^"]*obligation_id=%d' % oid, card)) >= 6


def test_a_partial_payment_is_shown_against_the_current_period(auth_client, user_id):
    _ob(user_id, name="Rent", amount=1000.0, amount_paid=400.0,
        start_date=(date.today() - timedelta(days=3)).isoformat())
    card = _card(auth_client.get("/obligations").get_data(as_text=True), "Rent")
    assert re.search(r"400\.00\s*of\s*\S*1,000\.00", card), "partial payment is invisible"


def test_payment_history_lists_linked_payments_and_earlier_ones(auth_client, user_id):
    # Three periods paid on a start ~100 days back: behind, so it is Active.
    oid = _ob(user_id, name="Cable", amount=500.0, amount_paid=1500.0,
              start_date=(date.today() - timedelta(days=100)).isoformat())
    c = _db()
    aid = c.execute("SELECT id FROM accounts WHERE user_id=? ORDER BY id LIMIT 1", (user_id,)).fetchone()[0]
    c.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date,obligation_id) "
              "VALUES(?,?,'EXPENSE',500,'Bills & Utilities','Cable','{}','2026-09-03 10:00:00',?)", (user_id, aid, oid))
    c.commit()
    c.close()
    card = _card(auth_client.get("/obligations").get_data(as_text=True), "Cable")
    assert "Payment history" in card
    assert "Sep 03, 2026" in card
    assert re.search(r"Earlier payments[^<]*</[^>]+>\s*<[^>]+>\s*\S*1,000\.00", card) or "1,000.00" in card


def test_history_is_scoped_to_the_owner(auth_client, user_id, other_user):
    """A transaction of another user that happens to carry this obligation's
    id must not appear in its history."""
    oid = _ob(user_id, name="Phone bill", amount=500.0, amount_paid=0.0)
    c = _db()
    c.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date,obligation_id) "
              "VALUES(?,?,'EXPENSE',777,'Others','x','{}','2026-09-04 10:00:00',?)",
              (other_user["user_id"], other_user["account_id"], oid))
    c.commit()
    c.close()
    card = _card(auth_client.get("/obligations").get_data(as_text=True), "Phone bill")
    assert "777.00" not in card


# ── settings ──────────────────────────────────────────────────────────────────

def test_saving_notification_settings_keeps_other_preferences(auth_client, user_id):
    """It replaced the whole preferences blob, wiping last_notif_date -- so
    the day's notifications could fire again."""
    _set_prefs(user_id, {"last_notif_date": "2026-10-17", "reactivate_days": 5})
    auth_client.post("/settings/save", data={"action": "save_notifications", "notif_overdue": "on"})
    p = _prefs(user_id)
    assert p.get("last_notif_date") == "2026-10-17"
    assert p.get("reactivate_days") == 5
    assert p.get("notif_overdue") is True and p.get("notif_duesoon") is False


def test_reactivate_days_is_saved_from_the_settings_form(auth_client, user_id):
    page = auth_client.get("/settings/notifications").get_data(as_text=True)
    assert 'name="reactivate_days"' in page
    auth_client.post("/settings/save", data={"action": "save_notifications", "reactivate_days": "7"})
    assert _prefs(user_id)["reactivate_days"] == 7


def test_reactivate_days_outside_the_offered_choices_falls_back_to_three(auth_client, user_id):
    auth_client.post("/settings/save", data={"action": "save_notifications", "reactivate_days": "99"})
    assert _prefs(user_id)["reactivate_days"] == 3
