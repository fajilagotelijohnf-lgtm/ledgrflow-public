"""Defects found by the review of the merged features: each sits where a new
feature meets older code, which is why no single feature's tests saw it."""

import os
import sqlite3
from datetime import timedelta


def _q(sql, *args):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    rows = conn.execute(sql, args).fetchall()
    conn.commit()
    conn.close()
    return rows


def _card(user_id, balance=0.0):
    _q("INSERT INTO accounts(user_id,name,balance,color,sort_order,is_visible,account_type,credit_limit,"
       "statement_day,due_day) VALUES(?,'Visa',?,'#7c3aed',9,1,'credit',50000,5,25)", user_id, balance)
    return _q("SELECT id FROM accounts WHERE user_id=? AND name='Visa'", user_id)[0][0]


def _bank(user_id):
    return _q("SELECT id FROM accounts WHERE user_id=? AND name='GCash'", user_id)[0][0]


def _overdue_bill(app_module, user_id, paid=0.0):
    today = app_module.ph_today()
    start = (today - timedelta(days=75)).isoformat()
    _q("INSERT INTO obligations(user_id,type,name,amount,total_amount,schedule_type,frequency,day_of_month,"
       "start_date,amount_paid,status,category) VALUES(?,'BILL','Internet',1000,0,'Continuous','Monthly',1,?,?,"
       "'Pending','Bills & Utilities')", user_id, start, paid)
    return _q("SELECT id FROM obligations WHERE user_id=? AND name='Internet'", user_id)[0][0]


def _pay(client, account_id, oid, fee=""):
    return client.post("/record", data={
        "type": "EXPENSE", "amount": "1000", "account_id": str(account_id), "convenience_fee": fee,
        "category": "Bills & Utilities", "note": "Internet", "obligation_id": str(oid)})


# ── 1. backdating x credit cards ─────────────────────────────────────────────

def test_an_overdue_bill_paid_by_card_is_charged_today(app_module, auth_client, user_id):
    """A bill payment is dated on the bill's due date so it lands in the month
    it belongs to. On a card that put today's charge before the cut-off, on a
    statement that had already closed, and the tile asked for it by the 25th."""
    card = _card(user_id)
    oid = _overdue_bill(app_module, user_id)
    _pay(auth_client, card, oid)
    stored = _q("SELECT date FROM transactions WHERE account_id=?", card)[0][0]
    assert stored[:10] == app_module.ph_today().isoformat()


def test_an_overdue_bill_paid_from_a_bank_is_still_backdated(app_module, auth_client, user_id):
    oid = _overdue_bill(app_module, user_id)
    _pay(auth_client, _bank(user_id), oid)
    stored = _q("SELECT date FROM transactions WHERE obligation_id=?", oid)[0][0]
    assert stored[:10] < app_module.ph_today().isoformat()


# ── 2. delete_account x credit cards ─────────────────────────────────────────

def test_a_paid_off_card_with_purchases_cannot_be_deleted(auth_client, user_id):
    """Deleting an account deletes its transactions. For a bank account, a zero
    balance made that rare. A card is at zero after every payment, so deleting
    it would erase real spending from History, budgets and reports while the
    money that paid for it stays gone from the bank."""
    card = _card(user_id)
    _q("INSERT INTO transactions(user_id,account_id,type,amount,category,note,date) "
       "VALUES(?,?,'EXPENSE',1000,'Shopping','Shoes','2026-11-01 10:00:00')", user_id, card)
    _q("INSERT INTO transactions(user_id,account_id,type,amount,category,note,date) "
       "VALUES(?,?,'INCOME',1000,'Transfer','Card payment from GCash','2026-11-02 10:00:00')", user_id, card)
    resp = auth_client.post("/delete_account/%d" % card, follow_redirects=True)
    assert "hide" in resp.get_data(as_text=True).lower()
    assert _q("SELECT COUNT(*) FROM accounts WHERE id=?", card)[0][0] == 1
    assert _q("SELECT COUNT(*) FROM transactions WHERE account_id=?", card)[0][0] == 2


def test_an_unused_card_can_still_be_deleted(auth_client, user_id):
    card = _card(user_id)
    auth_client.post("/delete_account/%d" % card)
    assert _q("SELECT COUNT(*) FROM accounts WHERE id=?", card)[0][0] == 0


# ── 3. delete_transaction x convenience fee ──────────────────────────────────

def test_deleting_a_bill_payment_with_a_fee_takes_back_only_what_was_credited(app_module, auth_client, user_id):
    """The payment credits the bill with the amount, but the stored row is
    amount + fee, and delete subtracted the whole row: 2000 -> 3000 -> 1985.
    A fully paid month then read as 985 of 1,000 and one more month overdue."""
    oid = _overdue_bill(app_module, user_id, paid=2000.0)
    _pay(auth_client, _bank(user_id), oid, fee="15")
    assert _q("SELECT amount_paid FROM obligations WHERE id=?", oid)[0][0] == 3000.0
    tid, amount = _q("SELECT id, amount FROM transactions WHERE obligation_id=?", oid)[0]
    assert amount == 1015.0
    before = _q("SELECT balance FROM accounts WHERE id=?", _bank(user_id))[0][0]
    auth_client.post("/delete_transaction/%d" % tid)
    assert _q("SELECT amount_paid FROM obligations WHERE id=?", oid)[0][0] == 2000.0
    assert _q("SELECT balance FROM accounts WHERE id=?", _bank(user_id))[0][0] == before + 1015.0


# ── found by clicking through the app ────────────────────────────────────────

def test_a_rejected_bill_payment_goes_back_to_the_prefilled_form(app_module, auth_client, user_id):
    """Settle Up for more than the account held bounced to a blank Record
    page: no amount, no note and no link to the debt. Typing the amount again
    there would have saved a plain expense that pays nothing off."""
    oid = _overdue_bill(app_module, user_id)
    url = "/record?amount=999999.00&category=Bills+%%26+Utilities&note=Internet&obligation_id=%d&type=EXPENSE&tab=bill" % oid
    resp = auth_client.post("/record", headers={"Referer": "http://localhost" + url}, data={
        "type": "EXPENSE", "amount": "999999", "account_id": str(_bank(user_id)),
        "category": "Bills & Utilities", "note": "Internet", "obligation_id": str(oid)})
    assert resp.status_code == 302
    assert "obligation_id=%d" % oid in resp.headers["Location"]
    assert resp.headers["Location"].startswith("/record?")


def test_the_way_back_cannot_be_pointed_at_another_site(app_module, auth_client, user_id):
    for ref in ("https://evil.example/record?x=1", "http://localhost/dashboard?x=1", "//evil.example/record?x=1"):
        resp = auth_client.post("/record", headers={"Referer": ref}, data={
            "type": "EXPENSE", "amount": "999999", "account_id": str(_bank(user_id)), "category": "Others"})
        assert resp.headers["Location"] == "/record", ref


def test_a_successful_transfer_does_not_reopen_the_prefilled_form(auth_client, user_id):
    """Only failures go back. After Pay Card succeeds, landing on the same
    prefilled page again would invite paying twice."""
    bpi = _q("SELECT id FROM accounts WHERE user_id=? AND name='BPI'", user_id)[0][0]
    resp = auth_client.post("/record", headers={"Referer": "http://localhost/record?type=TRANSFER&amount=100"}, data={
        "type": "TRANSFER", "amount": "100", "account_id": str(_bank(user_id)), "to_account_id": str(bpi)})
    assert "amount=" not in resp.headers["Location"]


def test_history_shows_enough_of_a_note_to_read_it(auth_client, user_id, app_module):
    note = "Transfer fee: GCash to BPI Savings account"
    _q("INSERT INTO transactions(user_id,account_id,type,amount,category,note,date) VALUES(?,?,'EXPENSE',15,"
       "'Fees & Charges',?,?)", user_id, _bank(user_id), note, app_module.ph_now().strftime("%Y-%m-%d %H:%M:%S"))
    page = auth_client.get("/history").get_data(as_text=True)
    assert "Transfer fee: GCash to BPI Savings" in page
    assert "Transfer fee: G " not in page


def test_new_debts_default_to_the_debt_category(auth_client):
    """The add form posted 'Bills & Utilities' for I Owe and Owes Me, so money
    collected from a friend was filed, and reported, as a utility bill."""
    page = auth_client.get("/obligations").get_data(as_text=True)
    assert "type === 'BILL' ? 'Bills & Utilities' : 'Debt Payment'" in page
