"""Credit cards as an account type.

A card reuses accounts.balance as a SIGNED number: what you owe is -balance.
An expense still subtracts and a payment still adds, so "Available Money"
(the sum of visible balances) subtracts card debt on its own and
delete_transaction's reversal needs no special case.
"""

import html as htmllib
import os
import re
import sqlite3
from datetime import date, datetime

import pytest

import schedule
from tests.conftest import balance_of


# ── helpers ──────────────────────────────────────────────────────────────────

def _conn():
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.row_factory = sqlite3.Row
    return conn


def make_card(uid, name="BPI Gold", limit=50000.0, owed=0.0, sday=5, dday=25, visible=1):
    conn = _conn()
    aid = conn.execute(
        "INSERT INTO accounts(user_id,name,balance,color,sort_order,is_visible,"
        "account_type,credit_limit,statement_day,due_day) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (uid, name, -owed, "#7c3aed", 9, visible, "credit", limit, sday, dday)).lastrowid
    conn.commit()
    conn.close()
    return aid


def add_tx(uid, aid, ttype, amount, category, when, note=""):
    conn = _conn()
    conn.execute(
        "INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) "
        "VALUES(?,?,?,?,?,?,?,?)", (uid, aid, ttype, amount, category, note, "{}", when))
    conn.commit()
    conn.close()


def account_id(uid, name):
    conn = _conn()
    row = conn.execute("SELECT id FROM accounts WHERE user_id=? AND name=?", (uid, name)).fetchone()
    conn.close()
    return row["id"] if row else None


def account_row(aid):
    conn = _conn()
    row = conn.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    conn.close()
    return row


def txs(uid):
    conn = _conn()
    rows = conn.execute("SELECT * FROM transactions WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    conn.close()
    return rows


def flashes(client):
    with client.session_transaction() as s:
        return [m for _c, m in s.get("_flashes", [])]


def form_at(page, action):
    """Every named field of the form posting to `action`, as rendered."""
    m = re.search(r'<form[^>]*action="%s"[^>]*>(.*?)</form>' % re.escape(action), page, re.S)
    assert m, "no form posting to %s" % action
    body = m.group(1)
    fields = {}
    for tag in re.findall(r"<input\b[^>]*>", body):
        name = re.search(r'\bname="([^"]+)"', tag)
        if not name or re.search(r"\bdisabled\b", tag):
            continue
        kind = re.search(r'\btype="([^"]+)"', tag)
        value = re.search(r'\bvalue="([^"]*)"', tag)
        if kind and kind.group(1) in ("radio", "checkbox") and not re.search(r"\bchecked\b", tag):
            continue
        fields[name.group(1)] = htmllib.unescape(value.group(1)) if value else ""
    return fields, body


def freeze(app_module, monkeypatch, when):
    monkeypatch.setattr(app_module, "ph_now", lambda: when)


# ── the pure statement function ──────────────────────────────────────────────

def test_statement_dates_plain_month():
    assert schedule.card_statement(5, 25, date(2026, 11, 10)) == (date(2026, 11, 5), date(2026, 11, 25))
    # On the cut-off day itself the new statement exists.
    assert schedule.card_statement(5, 25, date(2026, 11, 5)) == (date(2026, 11, 5), date(2026, 11, 25))
    # The day before, the previous month's statement is still the latest.
    assert schedule.card_statement(5, 25, date(2026, 11, 4)) == (date(2026, 10, 5), date(2026, 10, 25))


def test_statement_due_day_before_cutoff_falls_in_the_next_month():
    assert schedule.card_statement(20, 10, date(2026, 11, 22)) == (date(2026, 11, 20), date(2026, 12, 10))
    assert schedule.card_statement(20, 10, date(2026, 11, 15)) == (date(2026, 10, 20), date(2026, 11, 10))
    # Same day for both: due one month after the cut-off, never the same day.
    assert schedule.card_statement(15, 15, date(2026, 11, 16)) == (date(2026, 11, 15), date(2026, 12, 15))


def test_statement_uses_the_last_day_of_a_short_month():
    # 31st in February: the 28th, or the 29th in a leap year.
    assert schedule.card_statement(31, 15, date(2027, 3, 1)) == (date(2027, 2, 28), date(2027, 3, 15))
    assert schedule.card_statement(31, 15, date(2028, 2, 29)) == (date(2028, 2, 29), date(2028, 3, 15))
    assert schedule.card_statement(31, 15, date(2028, 2, 28)) == (date(2028, 1, 31), date(2028, 2, 15))
    # 31st in a 30-day month.
    assert schedule.card_statement(31, 20, date(2026, 11, 30)) == (date(2026, 11, 30), date(2026, 12, 20))
    assert schedule.card_statement(31, 20, date(2026, 11, 29)) == (date(2026, 10, 31), date(2026, 11, 20))
    # A due day the following month does not have.
    assert schedule.card_statement(15, 31, date(2027, 2, 20)) == (date(2027, 2, 15), date(2027, 2, 28))
    assert schedule.card_statement(31, 30, date(2027, 2, 10)) == (date(2027, 1, 31), date(2027, 2, 28))


def test_statement_across_the_year_end():
    assert schedule.card_statement(28, 18, date(2026, 12, 30)) == (date(2026, 12, 28), date(2027, 1, 18))
    assert schedule.card_statement(10, 30, date(2027, 1, 3)) == (date(2026, 12, 10), date(2026, 12, 30))
    assert schedule.card_statement(31, 5, date(2027, 1, 1)) == (date(2026, 12, 31), date(2027, 1, 5))


def test_statement_needs_both_days():
    assert schedule.card_statement(0, 25, date(2026, 11, 10)) is None
    assert schedule.card_statement(5, 0, date(2026, 11, 10)) is None
    assert schedule.card_statement(None, None, date(2026, 11, 10)) is None
    assert schedule.card_statement(40, 25, date(2026, 11, 10)) is None
    assert schedule.card_statement("x", 25, date(2026, 11, 10)) is None


# ── schema ───────────────────────────────────────────────────────────────────

def test_existing_accounts_default_to_regular(auth_client, user_id):
    row = account_row(account_id(user_id, "GCash"))
    assert row["account_type"] == "regular"
    assert row["credit_limit"] == 0 and row["statement_day"] == 0 and row["due_day"] == 0


# ── adding a card: through the form the dashboard renders ────────────────────

def test_add_card_through_the_dashboard_form(auth_client, user_id):
    page = auth_client.get("/dashboard").get_data(as_text=True)
    fields, body = form_at(page, "/add_account")
    assert fields["account_type"] == "regular"        # the default choice
    assert "Cash, bank or e-wallet" in body and "Credit card" in body
    for name in ("credit_limit", "statement_day", "due_day", "opening_owed"):
        assert name in fields, name

    fields.update(name="BPI Gold", account_type="credit", credit_limit="50,000",
                  statement_day="5", due_day="25", opening_owed="12500",
                  interest_rate="9", interest_freq="Daily")
    auth_client.post("/add_account", data=fields)

    card = account_row(account_id(user_id, "BPI Gold"))
    assert card["account_type"] == "credit"
    assert card["credit_limit"] == 50000.0
    assert (card["statement_day"], card["due_day"]) == (5, 25)
    assert card["balance"] == -12500.0                 # debt is a NEGATIVE balance
    assert card["interest_rate"] == 0 and card["interest_freq"] == "None"

    opening = [t for t in txs(user_id) if t["account_id"] == card["id"]]
    assert len(opening) == 1
    assert (opening[0]["type"], opening[0]["category"], opening[0]["amount"]) == \
        ("EXPENSE", "Starting Balance", 12500.0)


def test_opening_debt_is_not_spending_in_reports(app_module, auth_client, user_id):
    auth_client.post("/add_account", data={
        "name": "BPI Gold", "account_type": "credit", "credit_limit": "50000",
        "statement_day": "5", "due_day": "25", "opening_owed": "12500"})
    page = auth_client.get("/analytics").get_data(as_text=True)
    out = re.search(r'text-exp">[^<]*?([\d,]+)</div><div class="lbl">Total Out', page)
    assert out and out.group(1) == "0"
    # Net Flow is income minus spending. It used to subtract this debt, but
    # only to cancel the starting balances Total In no longer counts.
    net = re.search(r'>([^<]*)</div><div class="lbl">Net Flow', page)
    assert "12,500" not in net.group(1) and "+" not in net.group(1)
    # ...but the debt is real: it still lowers Available Money.
    dash = auth_client.get("/dashboard").get_data(as_text=True)
    assert "2,500.00" in re.search(r'hero-amt">([^<]+)<', dash).group(1)   # 15,000 - 12,500


def test_add_card_without_opening_debt_records_no_transaction(auth_client, user_id):
    auth_client.post("/add_account", data={
        "name": "Visa", "account_type": "credit", "credit_limit": "20000"})
    card = account_row(account_id(user_id, "Visa"))
    assert card["balance"] == 0 and (card["statement_day"], card["due_day"]) == (0, 0)
    assert txs(user_id) == []


@pytest.mark.parametrize("limit", ["nan", "inf", "-5000", "0", "", "abc"])
def test_card_needs_a_real_positive_limit(auth_client, user_id, limit):
    auth_client.post("/add_account", data={
        "name": "Bad Card", "account_type": "credit", "credit_limit": limit,
        "opening_owed": "100"})
    assert account_id(user_id, "Bad Card") is None
    assert txs(user_id) == []
    assert any("credit limit" in m.lower() for m in flashes(auth_client))


@pytest.mark.parametrize("raw,stored", [("45", 31), ("0", 0), ("-3", 0), ("abc", 0),
                                       ("nan", 0), ("31", 31), ("1", 1), ("7.5", 0)])
def test_card_days_are_clamped_to_the_calendar(auth_client, user_id, raw, stored):
    auth_client.post("/add_account", data={
        "name": "Days", "account_type": "credit", "credit_limit": "1000",
        "statement_day": raw, "due_day": raw})
    card = account_row(account_id(user_id, "Days"))
    assert (card["statement_day"], card["due_day"]) == (stored, stored)


@pytest.mark.parametrize("owed", ["nan", "inf", "-200"])
def test_opening_debt_cannot_corrupt_the_balance(auth_client, user_id, owed):
    auth_client.post("/add_account", data={
        "name": "Safe", "account_type": "credit", "credit_limit": "1000", "opening_owed": owed})
    row = account_row(account_id(user_id, "Safe"))
    assert row["account_type"] == "credit" and row["balance"] == 0
    assert txs(user_id) == []


def test_regular_account_ignores_card_fields(auth_client, user_id):
    auth_client.post("/add_account", data={
        "name": "Wallet", "account_type": "regular", "credit_limit": "9999",
        "statement_day": "5", "due_day": "25", "opening_owed": "400",
        "interest_rate": "3", "interest_freq": "Daily"})
    row = account_row(account_id(user_id, "Wallet"))
    assert row["account_type"] == "regular" and row["credit_limit"] == 0
    assert row["balance"] == 0 and row["interest_freq"] == "Daily"
    auth_client.post("/add_account", data={"name": "Odd", "account_type": "loan"})
    assert account_row(account_id(user_id, "Odd"))["account_type"] == "regular"


# ── spending on a card ───────────────────────────────────────────────────────

def test_credit_limit_is_enforced_to_the_centavo(auth_client, user_id):
    card = make_card(user_id, limit=1000.0, owed=900.0)
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "100.01",
                                      "account_id": card, "category": "Shopping"})
    assert balance_of(card) == -900.0
    assert txs(user_id) == []
    assert "Not enough available credit on this card." in flashes(auth_client)

    auth_client.post("/record", data={"type": "EXPENSE", "amount": "100.00",
                                      "account_id": card, "category": "Shopping"})
    assert balance_of(card) == -1000.0
    assert len(txs(user_id)) == 1


def test_limit_counts_the_convenience_fee(auth_client, user_id):
    card = make_card(user_id, limit=1000.0, owed=0.0)
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "990", "convenience_fee": "15",
                                      "account_id": card, "category": "Shopping"})
    assert balance_of(card) == 0 and txs(user_id) == []
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "990", "convenience_fee": "10",
                                      "account_id": card, "category": "Shopping"})
    assert balance_of(card) == -1000.0


def test_limit_survives_float_dust(auth_client, user_id):
    """0.1 + 0.2 style sums must not block the last centavo of credit."""
    card = make_card(user_id, limit=0.30, owed=0.0)
    for amt in ("0.10", "0.10", "0.10"):
        auth_client.post("/record", data={"type": "EXPENSE", "amount": amt,
                                          "account_id": card, "category": "Shopping"})
    assert round(balance_of(card), 2) == -0.30
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "0.01",
                                      "account_id": card, "category": "Shopping"})
    assert round(balance_of(card), 2) == -0.30


def test_card_expense_counts_as_spending_at_once(app_module, auth_client, user_id):
    card = make_card(user_id)
    month = app_module.ph_today().strftime("%Y-%m")
    conn = _conn()
    conn.execute("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)",
                 (user_id, "Shopping", 1000.0, month))
    conn.commit()
    conn.close()
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "1500",
                                      "account_id": card, "category": "Shopping"})
    assert balance_of(card) == -1500.0
    page = auth_client.get("/analytics").get_data(as_text=True)
    out = re.search(r'text-exp">[^<]*?([\d,]+)</div><div class="lbl">Total Out', page)
    assert out.group(1) == "1,500"
    conn = _conn()
    titles = [r["title"] for r in conn.execute("SELECT title FROM notifications WHERE user_id=?", (user_id,))]
    conn.close()
    assert "Over Budget: Shopping" in titles


def test_regular_insufficient_balance_rule_is_unchanged(auth_client, user_id):
    gcash = account_id(user_id, "GCash")                      # 10,000
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "10000.01",
                                      "account_id": gcash, "category": "Shopping"})
    assert balance_of(gcash) == 10000.0
    assert "Insufficient balance including convenience fees." in flashes(auth_client)
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "10000",
                                      "account_id": gcash, "category": "Shopping"})
    assert balance_of(gcash) == 0


def test_a_limit_on_a_regular_account_gives_no_credit(auth_client, user_id):
    """credit_limit only means something on a card."""
    gcash = account_id(user_id, "GCash")
    conn = _conn()
    conn.execute("UPDATE accounts SET credit_limit=99999 WHERE id=?", (gcash,))
    conn.commit()
    conn.close()
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "10000.01",
                                      "account_id": gcash, "category": "Shopping"})
    assert balance_of(gcash) == 10000.0


def test_refund_to_a_card_reduces_what_is_owed(auth_client, user_id):
    card = make_card(user_id, owed=2000.0)
    auth_client.post("/record", data={"type": "INCOME", "amount": "500",
                                      "account_id": card, "category": "Others",
                                      "other_category_text": "Refund"})
    assert balance_of(card) == -1500.0


def test_deleting_a_card_expense_restores_available_credit(auth_client, user_id):
    card = make_card(user_id, limit=1000.0, owed=0.0)
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "1000",
                                      "account_id": card, "category": "Shopping"})
    assert balance_of(card) == -1000.0
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "1",
                                      "account_id": card, "category": "Shopping"})
    assert balance_of(card) == -1000.0                       # maxed out

    tid = txs(user_id)[0]["id"]
    auth_client.post("/delete_transaction/%d" % tid)
    assert balance_of(card) == 0
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "1000",
                                      "account_id": card, "category": "Shopping"})
    assert balance_of(card) == -1000.0                       # the credit is back


def test_no_low_balance_alert_for_a_card(auth_client, user_id):
    """A card's balance is normally negative; 'Only -1,500.00 left' is noise.
    Seeded at +600 (overpaid) so the alert's crossing rule would really fire."""
    card = make_card(user_id, limit=5000.0, owed=-600.0)
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "300",
                                      "account_id": card, "category": "Shopping"})
    assert balance_of(card) == 300.0
    conn = _conn()
    titles = [r["title"] for r in conn.execute("SELECT title FROM notifications WHERE user_id=?", (user_id,))]
    conn.close()
    assert not any(t.startswith("Low Balance") for t in titles)


def test_low_balance_alert_still_fires_for_a_regular_account(auth_client, user_id):
    bpi = account_id(user_id, "BPI")                         # 5,000
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "4700",
                                      "account_id": bpi, "category": "Shopping"})
    conn = _conn()
    titles = [r["title"] for r in conn.execute("SELECT title FROM notifications WHERE user_id=?", (user_id,))]
    conn.close()
    assert "Low Balance: BPI" in titles


# ── paying a card ────────────────────────────────────────────────────────────

def test_pay_card_moves_money_and_is_not_an_expense(auth_client, user_id):
    card = make_card(user_id, name="BPI Gold", owed=12500.0)
    gcash = account_id(user_id, "GCash")
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "4000",
                                      "account_id": gcash, "to_account_id": card})
    assert balance_of(gcash) == 6000.0
    assert balance_of(card) == -8500.0

    legs = txs(user_id)
    assert [(t["type"], t["category"], t["account_id"]) for t in legs] == \
        [("EXPENSE", "Transfer", gcash), ("INCOME", "Transfer", card)]
    assert legs[0]["note"] == "Card payment to BPI Gold"
    assert legs[1]["note"] == "Card payment from GCash"

    page = auth_client.get("/analytics").get_data(as_text=True)
    out = re.search(r'text-exp">[^<]*?([\d,]+)</div><div class="lbl">Total Out', page)
    assert out.group(1) == "0"
    month = re.search(r"var monthlyData\s*=\s*(\[.*?\]);", page, re.S)
    if month:
        assert '"expense": 4000' not in month.group(1)


def test_pay_card_keeps_the_users_note(auth_client, user_id):
    card = make_card(user_id, name="BPI Gold", owed=500.0)
    gcash = account_id(user_id, "GCash")
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "100", "note": "October bill",
                                      "account_id": gcash, "to_account_id": card})
    assert txs(user_id)[0]["note"] == "Card payment to BPI Gold: October bill"


def test_pay_card_needs_enough_in_the_source(auth_client, user_id):
    card = make_card(user_id, owed=12500.0)
    bpi = account_id(user_id, "BPI")                         # 5,000
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "5000.01",
                                      "account_id": bpi, "to_account_id": card})
    assert balance_of(bpi) == 5000.0 and balance_of(card) == -12500.0
    assert "Insufficient balance for transfer." in flashes(auth_client)


def test_overpaying_a_card_is_allowed(auth_client, user_id):
    card = make_card(user_id, owed=100.0)
    gcash = account_id(user_id, "GCash")
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "250",
                                      "account_id": gcash, "to_account_id": card})
    assert balance_of(card) == 150.0


def test_a_card_cannot_be_a_transfer_source(auth_client, user_id):
    card = make_card(user_id, limit=50000.0, owed=0.0)
    gcash = account_id(user_id, "GCash")
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "1000",
                                      "account_id": card, "to_account_id": gcash})
    assert balance_of(card) == 0 and balance_of(gcash) == 10000.0
    assert txs(user_id) == []
    assert "You cannot move money out of a credit card." in flashes(auth_client)


def test_an_overpaid_card_still_cannot_be_a_transfer_source(auth_client, user_id):
    card = make_card(user_id, owed=-5000.0)                  # +5,000 on the card
    gcash = account_id(user_id, "GCash")
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "1000",
                                      "account_id": card, "to_account_id": gcash})
    assert balance_of(card) == 5000.0 and balance_of(gcash) == 10000.0


@pytest.mark.parametrize("action", ["add", "withdraw"])
def test_a_card_cannot_be_a_goal_source(auth_client, user_id, action):
    card = make_card(user_id, owed=-5000.0)
    gcash = account_id(user_id, "GCash")
    conn = _conn()
    gid = conn.execute("INSERT INTO goals(user_id,name,target_amount,current_amount) VALUES(?,?,?,?)",
                       (user_id, "Laptop", 50000.0, 2000.0)).lastrowid
    conn.commit()
    conn.close()
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "1000", "goal_id": gid,
                                      "goal_action": action, "note": "Laptop",
                                      "account_id": card, "to_account_id": gcash})
    conn = _conn()
    goal = conn.execute("SELECT current_amount FROM goals WHERE id=?", (gid,)).fetchone()[0]
    conn.close()
    assert goal == 2000.0
    assert balance_of(card) == 5000.0 and balance_of(gcash) == 10000.0
    assert "You cannot move money out of a credit card." in flashes(auth_client)


def test_record_page_does_not_offer_a_card_as_a_transfer_source(auth_client, user_id):
    card = make_card(user_id, name="BPI Gold", limit=50000.0, owed=12500.0)
    page = auth_client.get("/record").get_data(as_text=True)
    src = re.search(r'id="accountPicker">(.*?)<div id="transferToDiv"', page, re.S).group(1)
    tile = re.search(r'<div class="picker-card[^>]*data-val="%d"[^>]*>' % card, src).group(0)
    assert 'data-card="1"' in tile
    # The picker shows available credit, never a negative balance.
    assert "37,500.00 available" in src
    assert "-12,500" not in page


# ── other people's cards ─────────────────────────────────────────────────────

def test_another_users_card_is_refused_everywhere(auth_client, user_id, other_user):
    theirs = make_card(other_user["user_id"], name="Their Card", limit=50000.0, owed=1000.0)
    gcash = account_id(user_id, "GCash")

    auth_client.post("/record", data={"type": "EXPENSE", "amount": "100",
                                      "account_id": theirs, "category": "Shopping"})
    auth_client.post("/record", data={"type": "INCOME", "amount": "100",
                                      "account_id": theirs, "category": "Salary"})
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "100",
                                      "account_id": gcash, "to_account_id": theirs})
    auth_client.post("/edit_account/%d" % theirs, data={
        "color": "#000000", "credit_limit": "1", "statement_day": "1", "due_day": "2"})
    auth_client.post("/delete_account/%d" % theirs)

    row = account_row(theirs)
    assert row["balance"] == -1000.0 and row["credit_limit"] == 50000.0
    assert (row["statement_day"], row["due_day"], row["color"]) == (5, 25, "#7c3aed")
    assert balance_of(gcash) == 10000.0
    assert txs(user_id) == [] and txs(other_user["user_id"]) == []

    # The Pay Card prefill must not reveal or select someone else's card.
    page = auth_client.get("/record?type=TRANSFER&to_account_id=%d&amount=1000" % theirs).get_data(as_text=True)
    assert "Their Card" not in page
    fields, _ = form_at(page, "/record")
    assert fields.get("to_account_id", "") == ""
    assert "Their Card" not in auth_client.get("/obligations").get_data(as_text=True)
    assert "Their Card" not in auth_client.get("/dashboard").get_data(as_text=True)


# ── editing and deleting ─────────────────────────────────────────────────────

def test_edit_card_limit_and_days_from_the_dashboard_menu(auth_client, user_id):
    card = make_card(user_id, limit=50000.0, owed=100.0, sday=5, dday=25)
    page = auth_client.get("/dashboard").get_data(as_text=True)
    m = re.search(r'<form id="acctEditForm"[^>]*>(.*?)</form>', page, re.S)
    names = set(re.findall(r'name="([^"]+)"', m.group(1)))
    assert {"credit_limit", "statement_day", "due_day", "color", "csrf_token"} <= names
    # The menu is opened with this card's current values.
    opener = re.search(r'data-id="%d".*?acctMenu\(([^)]*)\)' % card, page, re.S).group(1)
    assert "'credit'" in opener and "50000" in opener

    auth_client.post("/edit_account/%d" % card, data={
        "color": "#16a34a", "credit_limit": "80,000", "statement_day": "12", "due_day": "45",
        "interest_rate": "12", "interest_freq": "Daily"})
    row = account_row(card)
    assert row["credit_limit"] == 80000.0
    assert (row["statement_day"], row["due_day"]) == (12, 31)
    assert row["color"] == "#16a34a" and row["balance"] == -100.0
    assert row["interest_rate"] == 0 and row["interest_freq"] == "None"
    assert row["account_type"] == "credit"


@pytest.mark.parametrize("limit", ["nan", "inf", "-1", "0", ""])
def test_edit_card_keeps_the_old_limit_when_the_new_one_is_bad(auth_client, user_id, limit):
    card = make_card(user_id, limit=50000.0)
    auth_client.post("/edit_account/%d" % card, data={
        "color": "#16a34a", "credit_limit": limit, "statement_day": "12", "due_day": "20"})
    assert account_row(card)["credit_limit"] == 50000.0


def test_editing_a_regular_account_cannot_turn_it_into_a_card(auth_client, user_id):
    gcash = account_id(user_id, "GCash")
    auth_client.post("/edit_account/%d" % gcash, data={
        "color": "#16a34a", "interest_rate": "3", "interest_freq": "Daily",
        "account_type": "credit", "credit_limit": "50000", "statement_day": "5", "due_day": "25"})
    row = account_row(gcash)
    assert row["account_type"] == "regular" and row["credit_limit"] == 0
    assert row["interest_rate"] == 3 and row["interest_freq"] == "Daily"


def test_delete_card_needs_a_zero_balance(auth_client, user_id):
    card = make_card(user_id, owed=100.0)
    auth_client.post("/delete_account/%d" % card)
    assert account_row(card) is not None
    msg = " ".join(flashes(auth_client))
    assert "100.00" in msg and "-100" not in msg

    gcash = account_id(user_id, "GCash")
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "100",
                                      "account_id": gcash, "to_account_id": card})
    auth_client.post("/delete_account/%d" % card)
    assert account_row(card) is None


def test_interest_never_posts_to_a_card(app_module, auth_client, user_id):
    card = make_card(user_id, owed=-10000.0)                 # overpaid: positive balance
    conn = _conn()
    conn.execute("UPDATE accounts SET interest_rate=5, interest_freq='Daily', "
                 "last_interest_date='2020-01-01' WHERE id=?", (card,))
    conn.commit()
    conn.close()
    with app_module.app.app_context():
        app_module.process_interest(user_id)
    assert balance_of(card) == 10000.0
    assert txs(user_id) == []


# ── statement balance ────────────────────────────────────────────────────────

NOV10 = datetime(2026, 11, 10, 9, 0, 0)


def test_statement_balance_is_what_was_owed_at_the_cutoff(app_module, auth_client, user_id, monkeypatch):
    freeze(app_module, monkeypatch, NOV10)
    card = make_card(user_id, name="BPI Gold", limit=50000.0, owed=7000.0, sday=5, dday=25)
    add_tx(user_id, card, "EXPENSE", 5000.0, "Shopping", "2026-11-05 23:30:00")   # on the cut-off day
    add_tx(user_id, card, "EXPENSE", 2000.0, "Shopping", "2026-11-06 00:10:00")   # next statement

    page = auth_client.get("/dashboard").get_data(as_text=True)
    assert "You owe" in page and "7,000.00" in page
    assert "43,000.00 available of" in page and "50,000.00" in page
    assert re.search(r"Statement\s+₱5,000\.00\s+·\s+due Nov 25, 2026", page)
    assert "-7,000" not in page

    # A payment after the cut-off comes off the statement balance.
    gcash = account_id(user_id, "GCash")
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "1500",
                                      "account_id": gcash, "to_account_id": card})
    page = auth_client.get("/dashboard").get_data(as_text=True)
    assert re.search(r"Statement\s+₱3,500\.00\s+·\s+due Nov 25, 2026", page)

    # Paid in full (and a little more): no statement line, never negative.
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "3600",
                                      "account_id": gcash, "to_account_id": card})
    page = auth_client.get("/dashboard").get_data(as_text=True)
    assert "Statement" not in re.search(r'id="acctGrid">(.*?)id="acctMenuPop"', page, re.S).group(1)
    assert "1,900.00" in page                                 # still owes the new purchase


def test_no_statement_line_without_both_days(app_module, auth_client, user_id, monkeypatch):
    freeze(app_module, monkeypatch, NOV10)
    make_card(user_id, owed=7000.0, sday=0, dday=25)
    page = auth_client.get("/dashboard").get_data(as_text=True)
    grid = re.search(r'id="acctGrid">(.*?)id="acctMenuPop"', page, re.S).group(1)
    assert "You owe" in grid and "Statement" not in grid
    assert "Card payments" not in auth_client.get("/obligations").get_data(as_text=True)


def test_settings_accounts_shows_no_negative_number(auth_client, user_id):
    make_card(user_id, name="BPI Gold", owed=12500.0)
    page = auth_client.get("/settings/accounts").get_data(as_text=True)
    assert "-12,500" not in page
    assert "Owes" in page and "12,500.00" in page


def test_totals_stay_correct_with_card_debt(app_module, auth_client, user_id):
    make_card(user_id, owed=4000.0)
    make_card(user_id, name="Hidden", owed=9000.0, visible=0)
    dash = auth_client.get("/dashboard").get_data(as_text=True)
    assert "11,000.00" in re.search(r'hero-amt">([^<]+)<', dash).group(1)   # 15,000 - 4,000
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert "11,000.00" in page                                # Current Cash / True Cash


# ── Bills page: Card payments ────────────────────────────────────────────────

def _bills_block(page):
    m = re.search(r'<div class="card-pay-block".*?<!-- /card-pay-block -->', page, re.S)
    return m.group(0) if m else ""


def test_bills_lists_cards_with_a_statement_balance(app_module, auth_client, user_id, monkeypatch):
    freeze(app_module, monkeypatch, NOV10)
    due = make_card(user_id, name="BPI Gold", owed=5000.0, sday=5, dday=25)
    make_card(user_id, name="Clean Card", owed=0.0, sday=5, dday=25)
    late = make_card(user_id, name="Late Card", owed=800.0, sday=20, dday=8)     # due Nov 8
    today = make_card(user_id, name="Today Card", owed=300.0, sday=20, dday=10)  # due Nov 10
    soon = make_card(user_id, name="Soon Card", owed=200.0, sday=20, dday=12)    # due Nov 12

    page = auth_client.get("/obligations").get_data(as_text=True)
    block = _bills_block(page)
    assert "Card payments" in block
    assert "BPI Gold" in block and "5,000.00" in block and "Nov 25, 2026" in block
    assert "Clean Card" not in block
    rows = {name: re.search(r'data-card="%d".*?<!-- /card-pay-row -->' % cid, block, re.S).group(0)
            for name, cid in (("due", due), ("late", late), ("today", today), ("soon", soon))}
    assert "due-overdue" in rows["late"] and "Nov 08, 2026" in rows["late"]
    assert "due-today" in rows["today"]
    assert "due-soon" in rows["soon"]
    assert not re.search(r"due-(overdue|today|soon)", rows["due"])
    # It sits in the Bills tab, above the bill cards.
    assert page.index('id="panel-bill"') < page.index('class="card-pay-block"') < page.index('id="panel-debt"')

    # Completed view: no block.
    assert _bills_block(auth_client.get("/obligations?status=completed").get_data(as_text=True)) == ""


def test_pay_card_link_loads_a_form_that_pays_the_card(app_module, auth_client, user_id, monkeypatch):
    """The path the user takes: Bills -> Pay Card -> pick a source -> Save."""
    freeze(app_module, monkeypatch, NOV10)
    card = make_card(user_id, name="BPI Gold", owed=7000.0, sday=5, dday=25)
    add_tx(user_id, card, "EXPENSE", 2000.0, "Shopping", "2026-11-07 10:00:00")  # after the cut-off

    bills = auth_client.get("/obligations").get_data(as_text=True)
    row = re.search(r'data-card="%d".*?<!-- /card-pay-row -->' % card, _bills_block(bills), re.S).group(0)
    link = htmllib.unescape(re.search(r'href="(/record\?[^"]+)"', row).group(1))
    assert "Pay Card" in row

    page = auth_client.get(link).get_data(as_text=True)
    fields, body = form_at(page, "/record")
    assert fields["type"] == "TRANSFER"                      # the Transfer radio is the checked one
    assert fields["to_account_id"] == str(card)
    assert fields["amount"] == "5,000.00"
    assert fields["account_id"] == ""                        # the user still chooses the source
    assert "obligation_id" not in fields and "goal_id" not in fields
    # The destination tile is rendered selected, and the page's own script
    # is told to open the Transfer tab.
    to_picker = re.search(r'id="toAccountPicker">(.*?)</div>\s*</div>\s*<div id="catWrapper"', page, re.S).group(1)
    assert re.search(r'class="picker-card selected"[^>]*data-val="%d"' % card, to_picker)
    assert 'var presetType = "TRANSFER"' in page
    assert "BPI Gold" in re.search(r'class="record-banner"[^>]*>(.*?)</div>', page, re.S).group(1)

    # Submitting it untouched must not move money: no source was chosen.
    auth_client.post("/record", data=dict(fields))
    assert balance_of(card) == -7000.0 and txs(user_id)[1:] == []

    # A fresh page (the idempotency token above is spent), plus a source.
    fields, _ = form_at(auth_client.get(link).get_data(as_text=True), "/record")
    gcash = account_id(user_id, "GCash")
    fields["account_id"] = str(gcash)
    auth_client.post("/record", data=fields)
    assert balance_of(card) == -2000.0
    assert balance_of(gcash) == 5000.0
    legs = txs(user_id)[1:]
    assert [(t["type"], t["category"]) for t in legs] == [("EXPENSE", "Transfer"), ("INCOME", "Transfer")]
    assert legs[0]["note"] == "Card payment to BPI Gold"

    # Paid: the card leaves the Bills block.
    assert "BPI Gold" not in _bills_block(auth_client.get("/obligations").get_data(as_text=True))


def test_pay_card_link_works_for_a_hidden_card(app_module, auth_client, user_id, monkeypatch):
    """A hidden card still has a due date; its Pay Card link must not land on
    a record page that lacks the destination tile."""
    freeze(app_module, monkeypatch, NOV10)
    card = make_card(user_id, name="Drawer Card", owed=900.0, sday=5, dday=25, visible=0)
    block = _bills_block(auth_client.get("/obligations").get_data(as_text=True))
    link = htmllib.unescape(re.search(r'href="(/record\?[^"]+)"', block).group(1))
    fields, body = form_at(auth_client.get(link).get_data(as_text=True), "/record")
    assert fields["to_account_id"] == str(card) and "Drawer Card" in body
    fields["account_id"] = str(account_id(user_id, "GCash"))
    auth_client.post("/record", data=fields)
    assert balance_of(card) == 0


def test_save_button_is_not_locked_by_a_cancelled_submit(auth_client, user_id):
    """Found by clicking: Pay Card -> Save with no source -> the page asked
    for a source, but the double-submit guard had already disabled Save for
    good. The guard must leave a submit that validation cancelled alone."""
    page = auth_client.get("/record").get_data(as_text=True)
    guard = page[page.index("form.dataset.guarded = '1'"):]
    assert guard.index("if (e.defaultPrevented) return;") < guard.index("btn.disabled = true")
    # ...and validation is registered before the guard, so the flag is set by then.
    assert page.index("form.addEventListener('submit', validateRecordForm)") < page.index("form.dataset.guarded = '1'")
