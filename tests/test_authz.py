"""Cross-tenant access. Five real users share the production database, so
these are not hypothetical."""
import os
import sqlite3

import pytest

from tests.conftest import balance_of
from security import owned_row


def _own_account(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute("SELECT id FROM accounts WHERE user_id=? ORDER BY id LIMIT 1",
                       (user_id,)).fetchone()
    conn.close()
    return row[0]


def test_owned_row_returns_the_row_for_its_owner(app_module, user_id):
    with app_module.app.app_context():
        conn = app_module.get_db()
        row = owned_row(conn, "accounts", _own_account(user_id), user_id)
    assert row is not None
    assert row["user_id"] == user_id


def test_owned_row_returns_none_for_another_user(app_module, user_id, other_user):
    with app_module.app.app_context():
        conn = app_module.get_db()
        row = owned_row(conn, "accounts", other_user["account_id"], user_id)
    assert row is None


def test_owned_row_returns_none_for_a_missing_id(app_module, user_id):
    with app_module.app.app_context():
        row = owned_row(app_module.get_db(), "accounts", 999999, user_id)
    assert row is None


def test_owned_row_tolerates_a_non_numeric_id(app_module, user_id):
    with app_module.app.app_context():
        assert owned_row(app_module.get_db(), "accounts", "not-an-id", user_id) is None


def test_owned_row_rejects_a_table_outside_the_whitelist(app_module, user_id):
    """The table name is interpolated, so it must never come from user input."""
    with app_module.app.app_context():
        with pytest.raises(ValueError):
            owned_row(app_module.get_db(), "users; DROP TABLE users", 1, user_id)


def test_expense_cannot_debit_another_users_account(auth_client, user_id, other_user):
    before = balance_of(other_user["account_id"])
    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "500", "account_id": str(other_user["account_id"]),
        "category": "Others", "note": "idor"})
    assert balance_of(other_user["account_id"]) == before


def test_income_cannot_credit_another_users_account(auth_client, user_id, other_user):
    before = balance_of(other_user["account_id"])
    auth_client.post("/record", data={
        "type": "INCOME", "amount": "500", "account_id": str(other_user["account_id"]),
        "category": "Salary", "note": "idor"})
    assert balance_of(other_user["account_id"]) == before


def test_transfer_cannot_drain_another_users_account(auth_client, user_id, other_user):
    mine = _own_account(user_id)
    before_theirs, before_mine = balance_of(other_user["account_id"]), balance_of(mine)
    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "5000",
        "account_id": str(other_user["account_id"]), "to_account_id": str(mine), "note": "drain"})
    assert balance_of(other_user["account_id"]) == before_theirs
    assert balance_of(mine) == before_mine


def test_transfer_cannot_push_into_another_users_account(auth_client, user_id, other_user):
    mine = _own_account(user_id)
    before_theirs, before_mine = balance_of(other_user["account_id"]), balance_of(mine)
    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "100",
        "account_id": str(mine), "to_account_id": str(other_user["account_id"]), "note": "push"})
    assert balance_of(other_user["account_id"]) == before_theirs
    assert balance_of(mine) == before_mine


def test_no_transaction_is_written_against_another_users_account(auth_client, user_id, other_user):
    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "500", "account_id": str(other_user["account_id"]),
        "category": "Others", "note": "idor"})
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    n = conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id=?",
                     (other_user["account_id"],)).fetchone()[0]
    conn.close()
    assert n == 0, "a transaction was written against another user's account"


def test_paying_another_users_obligation_is_rejected(auth_client, user_id, other_user):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    cur = conn.execute(
        "INSERT INTO obligations(user_id,type,name,amount,total_amount,schedule_type,"
        "start_date,amount_paid,status) VALUES(?,'BILL','Theirs',500,500,'Exact Date','2026-01-01',0,'Pending')",
        (other_user["user_id"],))
    oid = cur.lastrowid
    conn.commit()
    conn.close()

    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "500", "account_id": str(_own_account(user_id)),
        "category": "Bills & Utilities", "note": "x", "obligation_id": str(oid)})

    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    paid = conn.execute("SELECT amount_paid FROM obligations WHERE id=?", (oid,)).fetchone()[0]
    conn.close()
    assert paid == 0, "settled another user's obligation"


def test_dead_mark_obligation_route_is_gone(auth_client, user_id):
    """It wrote an unvalidated <status> from the URL path into the database,
    and nothing linked to it (spec 4.7)."""
    assert auth_client.post("/mark_obligation/1/Paid").status_code == 404


def test_mark_obligation_cannot_be_used_to_inject_a_status(auth_client, user_id):
    assert auth_client.post("/mark_obligation/1/anything-at-all").status_code == 404


def test_dead_record_obligation_payment_route_is_gone(auth_client, user_id):
    """Unreferenced, and it mutated amount_paid and status directly."""
    assert auth_client.post("/record_obligation_payment/1",
                            data={"paid_amount": "100"}).status_code == 404
