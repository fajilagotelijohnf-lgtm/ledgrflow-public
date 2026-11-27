"""Properties that must hold no matter which route ran.

These catch classes of defect rather than single instances, and guard
Plans 1b and 1c against regressions.
"""
import math
import os
import sqlite3

import pytest

from tests.conftest import balance_of

MONEY_ROUTES = [
    ("/record", {"type": "EXPENSE", "amount": "100", "category": "Food & Dining", "note": "t"}),
    ("/add_goal", {"name": "G", "target_amount": "1000", "current_amount": "0"}),
    ("/add_budget", {"category": "Food & Dining", "amount": "500"}),
    ("/add_planned", {"name": "P", "amount": "100", "planned_date": "", "note": ""}),
]


def _accounts(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    rows = conn.execute("SELECT id FROM accounts WHERE user_id=? ORDER BY id", (user_id,)).fetchall()
    conn.close()
    return rows[0][0], rows[1][0]


def _all_balances(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    rows = conn.execute("SELECT id, balance FROM accounts WHERE user_id=?", (user_id,)).fetchall()
    conn.close()
    return {r[0]: r[1] for r in rows}


def test_no_route_drives_a_balance_negative(auth_client, user_id):
    aid, _ = _accounts(user_id)
    for path, payload in MONEY_ROUTES:
        body = dict(payload)
        if path == "/record":
            body["account_id"] = str(aid)
            body["amount"] = "999999999"
        auth_client.post(path, data=body)
    for balance in _all_balances(user_id).values():
        assert balance >= 0, "a route drove an account balance negative"


def test_balance_equals_the_sum_of_its_transactions(auth_client, user_id):
    """Seeded balance plus recorded income minus recorded expense."""
    aid, _ = _accounts(user_id)
    opening = balance_of(aid)
    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "250", "account_id": str(aid),
        "category": "Food & Dining", "note": "a"})
    auth_client.post("/record", data={
        "type": "INCOME", "amount": "1000", "account_id": str(aid),
        "category": "Salary", "note": "b"})

    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    inc = conn.execute(
        "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE account_id=? AND type='INCOME'",
        (aid,)).fetchone()[0]
    exp = conn.execute(
        "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE account_id=? AND type='EXPENSE'",
        (aid,)).fetchone()[0]
    conn.close()

    assert balance_of(aid) == pytest.approx(opening + inc - exp, abs=0.01)


def test_deleting_a_transaction_restores_the_balance_exactly(auth_client, user_id):
    aid, _ = _accounts(user_id)
    before = balance_of(aid)
    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "432.10", "account_id": str(aid),
        "category": "Shopping", "note": "reversible"})
    assert balance_of(aid) == pytest.approx(before - 432.10, abs=0.01)

    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    tid = conn.execute(
        "SELECT id FROM transactions WHERE user_id=? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()[0]
    conn.close()

    auth_client.post(f"/delete_transaction/{tid}")
    assert balance_of(aid) == pytest.approx(before, abs=0.01)


def test_a_transfer_conserves_total_money(auth_client, user_id):
    src, dst = _accounts(user_id)
    total_before = sum(_all_balances(user_id).values())
    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "1500", "account_id": str(src),
        "to_account_id": str(dst), "note": "move"})
    assert sum(_all_balances(user_id).values()) == pytest.approx(total_before, abs=0.01)


def test_a_transfer_to_the_same_account_is_rejected(auth_client, user_id):
    src, _ = _accounts(user_id)
    before = balance_of(src)
    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "500", "account_id": str(src),
        "to_account_id": str(src), "note": "self"})
    assert balance_of(src) == before


def test_no_balance_is_nan_or_infinite(auth_client, user_id):
    aid, _ = _accounts(user_id)
    for bad in ["nan", "inf", "-inf", "1e400"]:
        auth_client.post("/record", data={
            "type": "EXPENSE", "amount": bad, "account_id": str(aid),
            "category": "Others", "note": "poison"})
    for balance in _all_balances(user_id).values():
        assert math.isfinite(balance), "a non-finite value reached a balance column"


def test_cannot_debit_another_users_account(auth_client, user_id, other_user):
    before = balance_of(other_user["account_id"])
    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "500", "account_id": str(other_user["account_id"]),
        "category": "Others", "note": "idor"})
    assert balance_of(other_user["account_id"]) == before
