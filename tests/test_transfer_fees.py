"""Transfer fees (InstaPay, ATM and similar).

A bank charges for moving money. Without a fee field the user either left
the charge out, and the source account drifted away from the real one a few
pesos at a time, or recorded a second expense by hand. The fee is one extra
EXPENSE on the source account under 'Fees & Charges': it is spending, the
transfer itself is not.
"""

import os
import re
import sqlite3

import pytest

from tests.conftest import balance_of
from tests.test_credit_cards import account_id, flashes, form_at, make_card, txs

FEE_CAT = "Fees & Charges"


def _conn():
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.row_factory = sqlite3.Row
    return conn


def cents(value):
    return round(value * 100)


def transfer_form(client, query="?type=TRANSFER"):
    """The record form as the page really renders it."""
    page = client.get("/record" + query).get_data(as_text=True)
    fields, body = form_at(page, "/record")
    return fields, body


def post_transfer(client, src, dst, amount, fee=None, **extra):
    data = {"type": "TRANSFER", "account_id": src, "to_account_id": dst,
            "amount": amount, "note": ""}
    if fee is not None:
        data["transfer_fee"] = fee
    data.update(extra)
    return client.post("/record", data=data)


@pytest.fixture()
def accts(user_id):
    return account_id(user_id, "GCash"), account_id(user_id, "BPI")


# ── the path the user takes ──────────────────────────────────────────────────

def test_the_transfer_form_carries_an_enabled_fee_field(auth_client, accts):
    fields, body = transfer_form(auth_client)
    assert "transfer_fee" in fields, "no submittable transfer_fee input in the record form"
    tag = re.search(r'<input\b[^>]*name="transfer_fee"[^>]*>', body).group(0)
    assert "disabled" not in tag
    assert "Transfer Fee" in body
    # It lives in the section the Transfer tab shows and hides.
    section = body[body.index('id="transferToDiv"'):body.index('id="catWrapper"')]
    assert 'name="transfer_fee"' in section


def test_submitting_the_rendered_form_with_a_fee(auth_client, user_id, accts):
    gcash, bpi = accts
    fields, _ = transfer_form(auth_client)
    fields.update(account_id=str(gcash), to_account_id=str(bpi),
                  amount="1,000.00", transfer_fee="15.00", note="rent share")
    assert fields["type"] == "TRANSFER"
    auth_client.post("/record", data=fields)

    assert cents(balance_of(gcash)) == cents(10000 - 1015)
    assert cents(balance_of(bpi)) == cents(5000 + 1000)
    rows = txs(user_id)
    assert len(rows) == 3
    out, into, fee = rows
    assert (out["type"], out["category"], out["account_id"], out["amount"]) == ("EXPENSE", "Transfer", gcash, 1000.0)
    assert (into["type"], into["category"], into["account_id"], into["amount"]) == ("INCOME", "Transfer", bpi, 1000.0)
    assert (fee["type"], fee["category"], fee["account_id"], fee["amount"]) == ("EXPENSE", FEE_CAT, gcash, 15.0)
    assert fee["note"] == "Transfer fee: GCash to BPI"
    assert fee["date"] == out["date"] == into["date"]


def test_goal_transfers_do_not_show_the_fee_and_ignore_it(auth_client, user_id, accts):
    gcash, bpi = accts
    conn = _conn()
    gid = conn.execute("INSERT INTO goals(user_id,name,target_amount,current_amount) VALUES(?,?,?,0)",
                       (user_id, "Laptop", 50000)).lastrowid
    conn.commit()
    conn.close()
    fields, body = transfer_form(auth_client, "?type=TRANSFER&goal_id=%d&note=Laptop" % gid)
    assert "transfer_fee" not in fields
    assert "Transfer Fee" not in body

    fields.update(account_id=str(gcash), to_account_id=str(bpi), amount="500", transfer_fee="25")
    auth_client.post("/record", data=fields)
    assert cents(balance_of(gcash)) == cents(9500)
    assert cents(balance_of(bpi)) == cents(5500)
    assert len(txs(user_id)) == 2
    assert all(t["category"] == "Transfer" for t in txs(user_id))


# ── balances and rows ────────────────────────────────────────────────────────

def test_without_a_fee_nothing_changes(auth_client, user_id, accts):
    gcash, bpi = accts
    for fee in (None, "", "0", "0.00"):
        post_transfer(auth_client, gcash, bpi, "100.10", fee)
    assert cents(balance_of(gcash)) == cents(10000 - 400.40)
    assert cents(balance_of(bpi)) == cents(5000 + 400.40)
    rows = txs(user_id)
    assert len(rows) == 8
    assert all(t["category"] == "Transfer" for t in rows)


def test_centavo_fee_balances(auth_client, user_id, accts):
    gcash, bpi = accts
    post_transfer(auth_client, gcash, bpi, "250.35", "12.50")
    assert cents(balance_of(gcash)) == cents(10000 - 262.85)
    assert cents(balance_of(bpi)) == cents(5250.35)
    assert len(txs(user_id)) == 3


def test_insufficient_when_the_amount_fits_but_amount_plus_fee_does_not(auth_client, user_id, accts):
    gcash, bpi = accts
    post_transfer(auth_client, bpi, gcash, "5000", "15")
    assert balance_of(bpi) == 5000.0
    assert balance_of(gcash) == 10000.0
    assert txs(user_id) == []
    assert any("Insufficient" in m for m in flashes(auth_client))
    # The same amount without the fee does fit.
    post_transfer(auth_client, bpi, gcash, "5000")
    assert balance_of(bpi) == 0.0


def test_exact_balance_with_fee_is_not_refused_by_float_noise(auth_client, user_id, accts):
    gcash, bpi = accts
    conn = _conn()
    conn.execute("UPDATE accounts SET balance=100.30 WHERE id=?", (bpi,))
    conn.commit()
    conn.close()
    # 100.10 + 0.20 is 100.30000000000001 in floating point.
    post_transfer(auth_client, bpi, gcash, "100.10", "0.20")
    assert len(txs(user_id)) == 3
    assert cents(balance_of(bpi)) == 0


def test_double_submit_with_the_same_token_is_one_transfer_and_one_fee(auth_client, user_id, accts):
    gcash, bpi = accts
    fields, _ = transfer_form(auth_client)
    assert fields["_idem"]
    fields.update(account_id=str(gcash), to_account_id=str(bpi), amount="1000", transfer_fee="15")
    auth_client.post("/record", data=fields)
    auth_client.post("/record", data=fields)
    assert cents(balance_of(gcash)) == cents(8985)
    assert cents(balance_of(bpi)) == cents(6000)
    assert len(txs(user_id)) == 3


@pytest.mark.parametrize("bad", ["nan", "NaN", "inf", "-inf", "-15", "abc"])
def test_a_bad_fee_is_no_fee_and_never_corrupts_a_balance(auth_client, user_id, accts, bad):
    gcash, bpi = accts
    post_transfer(auth_client, gcash, bpi, "100", bad)
    assert balance_of(gcash) == 9900.0     # not None, not more than before
    assert balance_of(bpi) == 5100.0
    assert len(txs(user_id)) == 2


def test_cross_tenant_accounts_move_nothing(auth_client, user_id, accts, other_user):
    gcash, _ = accts
    victim = other_user["account_id"]
    post_transfer(auth_client, victim, gcash, "100", "15")
    post_transfer(auth_client, gcash, victim, "100", "15")
    assert balance_of(victim) == 99999.0
    assert balance_of(gcash) == 10000.0
    conn = _conn()
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0
    conn.close()


def test_a_stale_fee_does_not_leak_into_an_expense_or_income(auth_client, user_id, accts):
    gcash, _ = accts
    for ttype, cat in (("EXPENSE", "Shopping"), ("INCOME", "Salary")):
        auth_client.post("/record", data={"type": ttype, "account_id": gcash, "amount": "100",
                                         "category": cat, "note": "", "transfer_fee": "15",
                                         "to_account_id": ""})
    assert balance_of(gcash) == 10000.0
    rows = txs(user_id)
    assert len(rows) == 2
    assert all(t["category"] != FEE_CAT and t["amount"] == 100.0 for t in rows)


# ── a fee is spending; the transfer is not ───────────────────────────────────

def test_fee_counts_as_spending_and_the_transfer_does_not(auth_client, user_id, accts):
    gcash, bpi = accts
    post_transfer(auth_client, gcash, bpi, "1000", "15")
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert FEE_CAT in page or "Fees &amp; Charges" in page or "Fees \\u0026 Charges" in page
    conn = _conn()
    spent = conn.execute(
        "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE user_id=? AND type='EXPENSE' "
        "AND category NOT IN ('Transfer','Starting Balance')", (user_id,)).fetchone()[0]
    conn.close()
    assert spent == 15.0
    assert "1,015" not in page and "1015" not in page


def test_fee_counts_toward_a_fees_budget(auth_client, app_module, user_id, accts):
    gcash, bpi = accts
    month = app_module.ph_today().isoformat()[:7]
    conn = _conn()
    conn.execute("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)",
                 (user_id, FEE_CAT, 20, month))
    conn.commit()
    conn.close()
    post_transfer(auth_client, gcash, bpi, "1000", "15")
    post_transfer(auth_client, gcash, bpi, "1000", "15")
    conn = _conn()
    titles = [r["title"] for r in conn.execute(
        "SELECT title FROM notifications WHERE user_id=?", (user_id,))]
    conn.close()
    assert titles.count("Over Budget: " + FEE_CAT) == 1


def test_deleting_the_fee_row_gives_the_fee_back(auth_client, user_id, accts):
    gcash, bpi = accts
    post_transfer(auth_client, gcash, bpi, "1000", "15")
    fee = [t for t in txs(user_id) if t["category"] == FEE_CAT][0]
    # History's delete button for that row; its script posts to
    # /delete_transaction/<id> (the real click is checked in a browser).
    page = auth_client.get("/history").get_data(as_text=True)
    assert "confirmDelTx('%d')" % fee["id"] in page
    auth_client.post("/delete_transaction/%d" % fee["id"])
    assert cents(balance_of(gcash)) == cents(9000)
    assert cents(balance_of(bpi)) == cents(6000)
    assert len(txs(user_id)) == 2


def test_low_balance_alert_sees_the_fee_and_fires_once(auth_client, app_module, user_id, accts):
    gcash, bpi = accts
    limit = app_module.low_balance_limit({})
    conn = _conn()
    conn.execute("UPDATE accounts SET balance=? WHERE id=?", (limit + 110, bpi))
    conn.commit()
    conn.close()
    # 100 alone stays above the limit; the fee is what crosses it.
    post_transfer(auth_client, bpi, gcash, "100", "15")
    conn = _conn()
    titles = [r["title"] for r in conn.execute(
        "SELECT title FROM notifications WHERE user_id=?", (user_id,))]
    conn.close()
    assert titles.count("Low Balance: BPI") == 1


# ── paying a credit card ─────────────────────────────────────────────────────

def test_paying_a_card_with_a_fee(auth_client, user_id, accts):
    gcash, _ = accts
    card = make_card(user_id, owed=3000.0)
    fields, body = transfer_form(auth_client, "?type=TRANSFER&to_account_id=%d" % card)
    assert fields["to_account_id"] == str(card)
    assert "transfer_fee" in fields
    fields.update(account_id=str(gcash), amount="3000", transfer_fee="25")
    auth_client.post("/record", data=fields)
    assert cents(balance_of(gcash)) == cents(10000 - 3025)
    assert cents(balance_of(card)) == 0
    rows = txs(user_id)
    assert len(rows) == 3
    assert rows[2]["category"] == FEE_CAT and rows[2]["account_id"] == gcash
    assert rows[2]["note"] == "Transfer fee: GCash to BPI Gold"


# ── the category ─────────────────────────────────────────────────────────────

def test_fees_is_a_default_expense_category(auth_client, app_module):
    assert FEE_CAT in [n for n, _ in app_module.DEFAULT_EXPENSE_CATS]
    assert FEE_CAT not in [n for n, _ in app_module.DEFAULT_INCOME_CATS]
    _, body = transfer_form(auth_client, "")
    assert 'data-name="Fees &amp; Charges"' in body


def test_users_with_custom_categories_get_fees_added_once(auth_client, user_id):
    conn = _conn()
    conn.execute("INSERT INTO user_categories(user_id,type,name,icon,sort_order) "
                 "VALUES(?,'EXPENSE','Coffee','☕',0)", (user_id,))
    conn.commit()
    conn.close()
    auth_client.get("/record")
    auth_client.get("/record")
    conn = _conn()
    names = [r["name"] for r in conn.execute(
        "SELECT name FROM user_categories WHERE user_id=? AND type='EXPENSE'", (user_id,))]
    conn.close()
    assert names.count(FEE_CAT) == 1
    assert "Coffee" in names


@pytest.mark.parametrize("path", ["/history", "/dashboard"])
def test_fee_rows_have_their_own_icon(auth_client, user_id, accts, path):
    gcash, bpi = accts
    post_transfer(auth_client, gcash, bpi, "1000", "15")
    page = auth_client.get(path).get_data(as_text=True)
    assert "Fees &amp; Charges" in page
    assert 'data-icon="fees"' in page
