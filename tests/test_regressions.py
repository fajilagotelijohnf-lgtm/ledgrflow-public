"""One named test per numbered audit finding.

Each fails before its fix and passes after. The name carries the spec
section so a future reader can trace it back.
"""
import os
import sqlite3


def _goal_id(user_id, name="Laptop", target=50000.0, current=0.0):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    cur = conn.execute(
        "INSERT INTO goals(user_id,name,target_amount,current_amount,goal_type,starting_amount,status) "
        "VALUES(?,?,?,?,'SAVINGS',?, 'Active')",
        (user_id, name, target, current, current),
    )
    gid = cur.lastrowid
    conn.commit()
    conn.close()
    return gid


def test_bug_3_7_add_goal_survives_non_numeric_target(auth_client, user_id):
    resp = auth_client.post("/add_goal", data={"name": "Trip", "target_amount": "abc", "current_amount": ""})
    assert resp.status_code in (200, 302), "add_goal returned 500 on non-numeric input"


def test_bug_3_7_add_goal_survives_missing_target(auth_client, user_id):
    resp = auth_client.post("/add_goal", data={"name": "Trip"})
    assert resp.status_code in (200, 302), "add_goal returned 500 on a missing field"


def test_bug_3_7_edit_goal_survives_non_numeric_target(auth_client, user_id):
    gid = _goal_id(user_id)
    resp = auth_client.post(f"/edit_goal/{gid}", data={"name": "X", "target_amount": "???", "current_amount": "x"})
    assert resp.status_code in (200, 302)


def test_bug_3_7_add_planned_survives_non_numeric_amount(auth_client, user_id):
    resp = auth_client.post("/add_planned", data={"name": "Gift", "amount": "1,0o0", "planned_date": "", "note": ""})
    assert resp.status_code in (200, 302)


def test_bug_3_7_garbage_amount_is_stored_as_zero_not_nan(auth_client, user_id):
    auth_client.post("/add_goal", data={"name": "NaNTest", "target_amount": "nan", "current_amount": "nan"})
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute("SELECT target_amount, current_amount FROM goals WHERE name='NaNTest'").fetchone()
    conn.close()
    assert row is not None
    assert row[0] == 0.0 and row[1] == 0.0, "NaN reached the database"


# ── spec 3.1 ────────────────────────────────────────────────────────────────
import json
from datetime import date, timedelta


def _obligation(user_id, **kw):
    fields = {
        "type": "BILL", "name": "Netflix", "amount": 500.0, "total_amount": 500.0,
        "schedule_type": "Continuous", "due_date": "", "frequency": "Monthly",
        # Anchored on today, not the 1st: with Phase 2's N-day return to
        # Active, a 1st-of-month anchor made these tests fail every month
        # from the 29th onward.
        "day_of_week": "", "day_of_month": 0, "duration": 0,
        "start_date": date.today().isoformat(),
        "amount_paid": 0.0, "status": "Pending", "sort_order": 0, "category": "Bills & Utilities",
    }
    fields.update(kw)
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    cols = ",".join(fields)
    marks = ",".join("?" * len(fields))
    cur = conn.execute(
        f"INSERT INTO obligations(user_id,{cols}) VALUES(?,{marks})",
        (user_id, *fields.values()),
    )
    oid = cur.lastrowid
    conn.commit()
    conn.close()
    return oid


def _status(oid):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute("SELECT status FROM obligations WHERE id=?", (oid,)).fetchone()
    conn.close()
    return row[0]


def _set_notifications_already_sent_today(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute(
        "UPDATE users SET preferences=? WHERE id=?",
        (json.dumps({"last_notif_date": date.today().isoformat()}), user_id),
    )
    conn.commit()
    conn.close()


def _notification_count(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    n = conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id=?", (user_id,)).fetchone()[0]
    conn.close()
    return n


def test_bug_3_1_status_recalculates_even_after_notifications_fired(app_module, user_id):
    """The once-per-day notification gate must not gate status recalculation."""
    oid = _obligation(user_id, amount=500.0, amount_paid=500.0)
    _set_notifications_already_sent_today(user_id)

    with app_module.app.app_context():
        app_module.recalc_obligation_status(user_id)

    assert _status(oid) != "Pending", "status was not recalculated because notifications had already run"


def test_bug_3_1_recalc_is_not_gated_by_last_notif_date(app_module, user_id):
    oid = _obligation(user_id, amount=500.0, amount_paid=0.0, status="Paid")
    _set_notifications_already_sent_today(user_id)

    with app_module.app.app_context():
        app_module.recalc_obligation_status(user_id)

    assert _status(oid) == "Pending"


def test_bug_3_1_notifications_still_fire_only_once_per_day(app_module, user_id):
    _obligation(user_id, amount=500.0, amount_paid=0.0,
                start_date=(date.today() - timedelta(days=40)).isoformat())

    with app_module.app.app_context():
        app_module.send_due_notifications(user_id)
    first = _notification_count(user_id)
    with app_module.app.app_context():
        app_module.send_due_notifications(user_id)
    second = _notification_count(user_id)

    assert first > 0, "no notification was sent at all"
    assert second == first, "notifications were sent twice in one day"


def test_bug_3_1_paying_a_bill_completes_it_the_same_day(app_module, auth_client, user_id):
    """End-to-end: the symptom the user reported."""
    _set_notifications_already_sent_today(user_id)
    oid = _obligation(user_id, amount=500.0, amount_paid=0.0)

    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    aid = conn.execute("SELECT id FROM accounts WHERE user_id=? ORDER BY id LIMIT 1", (user_id,)).fetchone()[0]
    conn.close()

    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "500", "account_id": str(aid),
        "category": "Bills & Utilities", "note": "Netflix", "obligation_id": str(oid),
    })

    assert _status(oid) != "Pending", "paid bill stayed Pending until the next day"


# ── spec 3.2 ────────────────────────────────────────────────────────────────
def _last_tx_date(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute(
        "SELECT date FROM transactions WHERE user_id=? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    conn.close()
    return row[0][:10] if row else None


def _first_account(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute("SELECT id FROM accounts WHERE user_id=? ORDER BY id LIMIT 1", (user_id,)).fetchone()
    conn.close()
    return row[0]


def test_bug_3_2_exact_date_payment_is_backdated_to_the_due_date(app_module, auth_client, user_id):
    """Regression: .get() on a sqlite3.Row raised AttributeError, swallowed
    by a bare except, so Exact Date payments were never backdated."""
    due = (date.today() - timedelta(days=20)).isoformat()
    oid = _obligation(user_id, schedule_type="Exact Date", due_date=due,
                      amount=1200.0, frequency="", day_of_month=0, start_date=due)
    aid = _first_account(user_id)

    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "1200", "account_id": str(aid),
        "category": "Bills & Utilities", "note": "Insurance", "obligation_id": str(oid),
    })

    assert _last_tx_date(user_id) == due, \
        f"transaction dated {_last_tx_date(user_id)}, expected backdate to {due}"


def test_bug_3_2_backdating_never_moves_a_payment_into_the_future(app_module, auth_client, user_id):
    future = (app_module.ph_today() + timedelta(days=30)).isoformat()
    oid = _obligation(user_id, schedule_type="Exact Date", due_date=future,
                      amount=800.0, frequency="", day_of_month=0, start_date=future)
    aid = _first_account(user_id)

    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "800", "account_id": str(aid),
        "category": "Bills & Utilities", "note": "Prepaid", "obligation_id": str(oid),
    })

    assert _last_tx_date(user_id) == app_module.ph_today().isoformat(), "a future-dated payment was backdated"


# ── spec 3.3 ────────────────────────────────────────────────────────────────
def _goal_amount(gid):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute("SELECT current_amount, status FROM goals WHERE id=?", (gid,)).fetchone()
    conn.close()
    return row[0], row[1]


def _two_accounts(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    rows = conn.execute("SELECT id FROM accounts WHERE user_id=? ORDER BY id", (user_id,)).fetchall()
    conn.close()
    return rows[0][0], rows[1][0]


def test_bug_3_3_withdraw_decreases_the_goal(auth_client, user_id):
    """Regression: goal_action was never read, so withdraw ADDED to the goal."""
    gid = _goal_id(user_id, name="Emergency", target=50000.0, current=10000.0)
    src, dst = _two_accounts(user_id)

    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "2000", "account_id": str(src),
        "to_account_id": str(dst), "goal_id": str(gid), "goal_action": "withdraw", "note": "",
    })

    amount, _ = _goal_amount(gid)
    assert amount == 8000.0, f"withdraw left the goal at {amount}, expected 8000.0"


def test_bug_3_3_add_still_increases_the_goal(auth_client, user_id):
    gid = _goal_id(user_id, name="Emergency", target=50000.0, current=10000.0)
    src, dst = _two_accounts(user_id)

    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "2000", "account_id": str(src),
        "to_account_id": str(dst), "goal_id": str(gid), "goal_action": "add", "note": "",
    })

    amount, _ = _goal_amount(gid)
    assert amount == 12000.0


def test_bug_3_3_withdraw_never_drives_a_goal_negative(auth_client, user_id):
    gid = _goal_id(user_id, name="Small", target=5000.0, current=500.0)
    src, dst = _two_accounts(user_id)

    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "2000", "account_id": str(src),
        "to_account_id": str(dst), "goal_id": str(gid), "goal_action": "withdraw", "note": "",
    })

    amount, _ = _goal_amount(gid)
    assert amount == 0.0


def test_bug_3_3_withdrawing_below_target_clears_achieved_status(auth_client, user_id):
    gid = _goal_id(user_id, name="Done", target=10000.0, current=10000.0)
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("UPDATE goals SET status='Achieved' WHERE id=?", (gid,))
    conn.commit()
    conn.close()
    src, dst = _two_accounts(user_id)

    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "3000", "account_id": str(src),
        "to_account_id": str(dst), "goal_id": str(gid), "goal_action": "withdraw", "note": "",
    })

    amount, status = _goal_amount(gid)
    assert amount == 7000.0
    assert status == "Active", "goal stayed Achieved after dropping below target"


def test_bug_3_3_missing_goal_action_defaults_to_add(auth_client, user_id):
    """Backwards compatibility with any in-flight offline outbox entry."""
    gid = _goal_id(user_id, name="Legacy", target=50000.0, current=1000.0)
    src, dst = _two_accounts(user_id)

    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "500", "account_id": str(src),
        "to_account_id": str(dst), "goal_id": str(gid), "note": "",
    })

    amount, _ = _goal_amount(gid)
    assert amount == 1500.0


# ── bug 13 (found during route smoke testing, not in the original spec) ─────
def test_bug_13_dead_savings_insight_route_is_gone(auth_client):
    """It rendered savings_insight.html, which never existed -- not even in
    the baseline commit -- and no template or script ever linked to it."""
    assert auth_client.get("/savings_insight").status_code == 404


# ── spec 3.5 ────────────────────────────────────────────────────────────────
def _amount_paid(oid):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute("SELECT amount_paid FROM obligations WHERE id=?", (oid,)).fetchone()
    conn.close()
    return row[0]


def _last_transaction_id(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute(
        "SELECT id FROM transactions WHERE user_id=? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    conn.close()
    return row[0]


def _pay_bill(auth_client, user_id, oid, amount="500"):
    aid = _first_account(user_id)
    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": amount, "account_id": str(aid),
        "category": "Bills & Utilities", "note": "Netflix", "obligation_id": str(oid),
    })


def test_bug_3_5_transactions_table_has_obligation_id(db):
    cols = {r["name"] for r in db.execute("PRAGMA table_info(transactions)").fetchall()}
    assert "obligation_id" in cols


def test_bug_3_5_paying_a_bill_records_the_link(auth_client, user_id):
    oid = _obligation(user_id, amount=500.0)
    _pay_bill(auth_client, user_id, oid)
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute(
        "SELECT obligation_id FROM transactions WHERE user_id=? ORDER BY id DESC LIMIT 1",
        (user_id,)).fetchone()
    conn.close()
    assert row[0] == oid


def test_bug_3_5_deleting_a_payment_rolls_back_amount_paid(auth_client, user_id):
    oid = _obligation(user_id, amount=500.0)
    _pay_bill(auth_client, user_id, oid)
    assert _amount_paid(oid) == 500.0

    tid = _last_transaction_id(user_id)
    auth_client.post(f"/delete_transaction/{tid}")

    assert _amount_paid(oid) == 0.0, "obligation stayed paid after its payment was deleted"


def test_bug_3_5_deleting_a_payment_reverts_the_status(auth_client, user_id):
    oid = _obligation(user_id, amount=500.0)
    _pay_bill(auth_client, user_id, oid)
    tid = _last_transaction_id(user_id)
    auth_client.post(f"/delete_transaction/{tid}")

    assert _status(oid) == "Pending"


def test_bug_3_5_amount_paid_never_goes_negative(auth_client, user_id):
    oid = _obligation(user_id, amount=500.0, amount_paid=0.0)
    _pay_bill(auth_client, user_id, oid)
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("UPDATE obligations SET amount_paid=100 WHERE id=?", (oid,))
    conn.commit()
    conn.close()

    tid = _last_transaction_id(user_id)
    auth_client.post(f"/delete_transaction/{tid}")

    assert _amount_paid(oid) == 0.0


def test_bug_3_5_deleting_an_unlinked_transaction_touches_no_obligation(auth_client, user_id):
    oid = _obligation(user_id, amount=500.0, amount_paid=500.0)
    aid = _first_account(user_id)
    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "200", "account_id": str(aid),
        "category": "Food & Dining", "note": "Lunch",
    })
    tid = _last_transaction_id(user_id)
    auth_client.post(f"/delete_transaction/{tid}")

    assert _amount_paid(oid) == 500.0


# ── spec 3.6 ────────────────────────────────────────────────────────────────
def test_bug_3_6_deleting_an_account_removes_its_transactions(auth_client, user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    cur = conn.execute(
        "INSERT INTO accounts(user_id,name,balance,sort_order,is_visible) VALUES(?,?,?,?,1)",
        (user_id, "Scratch", 0.0, 9))
    aid = cur.lastrowid
    conn.execute(
        "INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) "
        "VALUES(?,?,'EXPENSE',250,'Food & Dining','Snack','{}','2026-05-01 10:00:00')", (user_id, aid))
    conn.commit()
    conn.close()

    auth_client.post(f"/delete_account/{aid}")

    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    orphans = conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id=?", (aid,)).fetchone()[0]
    account = conn.execute("SELECT COUNT(*) FROM accounts WHERE id=?", (aid,)).fetchone()[0]
    conn.close()

    assert account == 0, "account was not deleted"
    assert orphans == 0, "transactions were orphaned -- they vanish from History but still count in analytics"


def test_bug_3_6_nonzero_balance_account_is_not_deleted(auth_client, user_id):
    aid = _first_account(user_id)
    auth_client.post(f"/delete_account/{aid}")
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    still_there = conn.execute("SELECT COUNT(*) FROM accounts WHERE id=?", (aid,)).fetchone()[0]
    conn.close()
    assert still_there == 1, "an account with a balance was deleted"


def test_bug_3_6_cannot_delete_another_users_account(auth_client, user_id, other_user):
    auth_client.post(f"/delete_account/{other_user['account_id']}")
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    still_there = conn.execute(
        "SELECT COUNT(*) FROM accounts WHERE id=?", (other_user["account_id"],)).fetchone()[0]
    conn.close()
    assert still_there == 1, "deleted another user's account"


# ── spec 3.8 ────────────────────────────────────────────────────────────────
from tests.conftest import balance_of


def test_bug_3_8_dead_update_goal_route_is_gone(auth_client, user_id):
    """update_goal was an unreachable duplicate of the live goal path.

    No template linked to it; the UI adds to a goal through
    /record?type=TRANSFER&goal_id=N (budgets.html:96). It debited whichever
    account sorted first with no balance check, so it was strictly weaker
    than the path users actually reach.
    """
    gid = _goal_id(user_id, name="Gone", target=10000.0, current=0.0)
    assert auth_client.post(f"/update_goal/{gid}", data={"add_amount": "100"}).status_code == 404


def test_bug_3_8_live_goal_path_rejects_insufficient_balance(auth_client, user_id):
    """The protection update_goal lacked, verified where it actually runs."""
    gid = _goal_id(user_id, name="Car", target=999999.0, current=0.0)
    src, dst = _two_accounts(user_id)
    before = balance_of(src)

    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "999999", "account_id": str(src),
        "to_account_id": str(dst), "goal_id": str(gid), "goal_action": "add", "note": "",
    })

    assert balance_of(src) == before, "account was debited beyond its balance"
    amount, _ = _goal_amount(gid)
    assert amount == 0.0, "goal was credited despite insufficient funds"


def test_bug_3_8_live_goal_path_debits_the_chosen_account(auth_client, user_id):
    gid = _goal_id(user_id, name="Phone", target=30000.0, current=0.0)
    src, dst = _two_accounts(user_id)
    before_src, before_dst = balance_of(src), balance_of(dst)

    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "1000", "account_id": str(src),
        "to_account_id": str(dst), "goal_id": str(gid), "goal_action": "add", "note": "",
    })

    assert balance_of(src) == before_src - 1000
    assert balance_of(dst) == before_dst + 1000


# ── spec 3.4 ────────────────────────────────────────────────────────────────
import re


def _idem_token(auth_client):
    html = auth_client.get("/record").get_data(as_text=True)
    m = re.search(r'name="_idem"\s+value="([^"]+)"', html)
    assert m, "the record form does not carry an _idem token"
    return m.group(1)


def test_bug_3_4_record_form_carries_an_idempotency_token(auth_client, user_id):
    assert len(_idem_token(auth_client)) >= 16


def test_bug_3_4_replaying_the_same_token_does_not_double_charge(auth_client, user_id):
    aid, _ = _two_accounts(user_id)
    before = balance_of(aid)
    token = _idem_token(auth_client)
    payload = {
        "type": "EXPENSE", "amount": "300", "account_id": str(aid),
        "category": "Food & Dining", "note": "Lunch", "_idem": token,
    }

    auth_client.post("/record", data=payload)
    after_first = balance_of(aid)
    auth_client.post("/record", data=dict(payload))
    after_second = balance_of(aid)

    assert after_first == before - 300
    assert after_second == after_first, "replaying the same token charged the account twice"


def test_bug_3_4_replay_creates_only_one_transaction(auth_client, user_id):
    aid, _ = _two_accounts(user_id)
    token = _idem_token(auth_client)
    payload = {
        "type": "EXPENSE", "amount": "300", "account_id": str(aid),
        "category": "Food & Dining", "note": "Lunch", "_idem": token,
    }
    auth_client.post("/record", data=payload)
    auth_client.post("/record", data=dict(payload))

    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    n = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE user_id=? AND note='Lunch'", (user_id,)).fetchone()[0]
    conn.close()
    assert n == 1


def test_bug_3_4_distinct_tokens_both_apply(auth_client, user_id):
    """Two genuine payments of the same amount must not be deduplicated."""
    aid, _ = _two_accounts(user_id)
    before = balance_of(aid)
    for _ in range(2):
        token = _idem_token(auth_client)
        auth_client.post("/record", data={
            "type": "EXPENSE", "amount": "300", "account_id": str(aid),
            "category": "Food & Dining", "note": "Coffee", "_idem": token,
        })
    assert balance_of(aid) == before - 600


def test_bug_3_4_a_request_without_a_token_still_works(auth_client, user_id):
    """Backwards compatibility with an outbox entry queued before this change."""
    aid, _ = _two_accounts(user_id)
    before = balance_of(aid)
    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "150", "account_id": str(aid),
        "category": "Food & Dining", "note": "Legacy",
    })
    assert balance_of(aid) == before - 150


def test_bug_3_4_another_users_token_cannot_be_consumed(auth_client, user_id, other_user):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute(
        "INSERT INTO idempotency_keys(key,user_id,endpoint) VALUES('shared-token',?, 'record')",
        (other_user["user_id"],))
    conn.commit()
    conn.close()

    aid, _ = _two_accounts(user_id)
    before = balance_of(aid)
    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "100", "account_id": str(aid),
        "category": "Food & Dining", "note": "Cross", "_idem": "shared-token",
    })
    assert balance_of(aid) == before - 100, "another user's token blocked a legitimate payment"


# ── bug 14 (found by the invariant suite, not in the original spec) ─────────
def test_bug_14_nan_amount_does_not_destroy_the_account_balance(auth_client, user_id):
    """record() guarded float() with try/except ValueError, but float('nan')
    SUCCEEDS. `balance - nan` stores NULL, permanently corrupting the account:
    every later operation on it then raised TypeError. The amount field is
    type=text, so a user could type this directly."""
    aid = _first_account(user_id)
    before = balance_of(aid)

    for bad in ["nan", "inf", "-inf", "1e400", "NaN", "Infinity"]:
        auth_client.post("/record", data={
            "type": "EXPENSE", "amount": bad, "account_id": str(aid),
            "category": "Others", "note": "poison"})
        assert balance_of(aid) == before, f"amount={bad!r} corrupted the balance"


def test_bug_14_nan_convenience_fee_does_not_corrupt_the_balance(auth_client, user_id):
    oid = _obligation(user_id, amount=100.0)
    aid = _first_account(user_id)
    before = balance_of(aid)

    auth_client.post("/record", data={
        "type": "EXPENSE", "amount": "100", "account_id": str(aid),
        "category": "Bills & Utilities", "note": "Netflix",
        "obligation_id": str(oid), "convenience_fee": "nan"})

    assert balance_of(aid) == before - 100, "a NaN fee corrupted the balance"


def test_bug_14_nan_transfer_amount_does_not_corrupt_either_account(auth_client, user_id):
    src, dst = _two_accounts(user_id)
    before_src, before_dst = balance_of(src), balance_of(dst)

    auth_client.post("/record", data={
        "type": "TRANSFER", "amount": "nan", "account_id": str(src),
        "to_account_id": str(dst), "note": "poison"})

    assert balance_of(src) == before_src
    assert balance_of(dst) == before_dst


def test_bug_14_nan_interest_rate_cannot_reach_an_account(auth_client, user_id):
    """A NaN interest_rate is worse than a crash: process_interest computes
    balance * (1 + rate)**n on it, writing NaN straight into the balance."""
    aid = _first_account(user_id)
    auth_client.post(f"/edit_account/{aid}",
                     data={"color": "#000000", "interest_rate": "nan", "interest_freq": "Daily"})

    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    rate = conn.execute("SELECT interest_rate FROM accounts WHERE id=?", (aid,)).fetchone()[0]
    conn.close()
    assert rate == 0.0, f"stored interest_rate={rate!r}"


def test_bug_14_garbage_interest_rate_does_not_500(auth_client, user_id):
    aid = _first_account(user_id)
    r = auth_client.post(f"/edit_account/{aid}",
                         data={"color": "#000000", "interest_rate": "abc", "interest_freq": "None"})
    assert r.status_code in (200, 302)


def test_bug_14_add_account_survives_garbage_interest_rate(auth_client, user_id):
    r = auth_client.post("/add_account",
                         data={"name": "Weird", "color": "#000000",
                               "interest_rate": "???", "interest_freq": "None"})
    assert r.status_code in (200, 302)


def test_bug_14_garbage_salary_breakdown_does_not_500(auth_client, user_id):
    aid = _first_account(user_id)
    r = auth_client.post("/record", data={
        "type": "INCOME", "amount": "20000", "account_id": str(aid),
        "category": "Salary", "note": "payday",
        "add_name[]": "Overtime", "add_amount[]": "abc",
        "ded_name[]": "SSS", "ded_amount[]": "nan"})
    assert r.status_code in (200, 302)


# ── bug 16: the form stripped goal_id before it reached the fixed handler ───
def test_bug_16_record_form_never_disables_the_goal_id_input():
    """Found in production after the spec 3.3 fix appeared to work.

    toggleGoalAction() set hiddenGoalId.disabled = true on withdraw. A
    disabled input is not submitted, so goal_id never reached the server and
    the request fell through to the plain-transfer branch -- leaving the goal
    untouched. The backend fix was correct and simply never ran.

    A leftover from when the backend ignored goal_action: withdrawing used to
    INCREASE the goal, so someone stopped the id being sent at all.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "templates", "record.html"), encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if "goalInput" in line and ".disabled" in line and "true" in line:
                raise AssertionError(
                    f"record.html:{n} disables the goal_id input; it will not be "
                    f"submitted and the withdraw will silently do nothing."
                )


def test_bug_16_withdraw_page_submits_goal_id(auth_client, user_id):
    """The rendered form must carry goal_id, with no disabled attribute."""
    gid = _goal_id(user_id, name="Emergency", target=50000.0, current=30000.0)
    html = auth_client.get(f"/record?type=TRANSFER&goal_id={gid}").get_data(as_text=True)
    m = re.search(r'<input[^>]*name="goal_id"[^>]*>', html)
    assert m, "the goal_id hidden input is missing from the form"
    assert "disabled" not in m.group(0), f"goal_id input is disabled: {m.group(0)}"
    assert f'value="{gid}"' in m.group(0)


# ── periods-behind indicator (pulled forward from Phase 2) ──────────────────
def test_a_bill_several_periods_behind_says_so_on_the_page(auth_client, user_id):
    """Paying once advances the due date one period, which can still be past.
    The page must explain that rather than just showing Pending."""
    oid = _obligation(user_id, name="Royal Internet", amount=1399.0,
                      frequency="Monthly", day_of_month=5, amount_paid=0.0,
                      start_date=(date.today() - timedelta(days=75)).isoformat())
    html = auth_client.get("/obligations").get_data(as_text=True)
    assert "behind" in html, "no catch-up hint for a bill that is multiple periods behind"
    assert "to catch up" in html


def test_a_bill_one_period_behind_shows_no_catchup_hint(auth_client, user_id):
    """One period behind is what 'Overdue' already says; do not double up."""
    _obligation(user_id, name="Single", amount=500.0, frequency="Monthly",
                day_of_month=date.today().day, amount_paid=0.0,
                start_date=date.today().isoformat())
    html = auth_client.get("/obligations").get_data(as_text=True)
    assert "to catch up" not in html


def test_a_current_bill_shows_no_catchup_hint(auth_client, user_id):
    _obligation(user_id, name="Current", amount=500.0, frequency="Monthly",
                day_of_month=5, amount_paid=0.0,
                start_date=(date.today() + timedelta(days=20)).isoformat())
    html = auth_client.get("/obligations").get_data(as_text=True)
    assert "to catch up" not in html
