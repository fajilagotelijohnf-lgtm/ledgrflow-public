import os
import sqlite3

import pytest


def test_same_connection_is_reused_within_one_request(app_module):
    with app_module.app.test_request_context("/"):
        first = app_module.get_db()
        second = app_module.get_db()
        assert first is second


def test_connection_is_closed_after_the_request(app_module):
    with app_module.app.test_request_context("/"):
        conn = app_module.get_db()
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_successful_request_commits(app_module, user_id):
    with app_module.app.test_request_context("/"):
        app_module.get_db().execute(
            "UPDATE accounts SET balance=777 WHERE user_id=?", (user_id,)
        )
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute("SELECT balance FROM accounts WHERE user_id=? LIMIT 1", (user_id,)).fetchone()
    conn.close()
    assert row[0] == 777


def test_failed_request_rolls_back(app_module, user_id):
    """A route that raises must not leave a half-applied money transfer."""
    before = _first_balance(user_id)
    try:
        with app_module.app.app_context():
            app_module.get_db().execute(
                "UPDATE accounts SET balance=balance-500 WHERE user_id=?", (user_id,)
            )
            raise RuntimeError("simulated route failure")
    except RuntimeError:
        pass
    assert _first_balance(user_id) == before


def test_foreign_keys_pragma_is_on(app_module):
    with app_module.app.test_request_context("/"):
        assert app_module.get_db().execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_wal_mode_is_active(app_module):
    with app_module.app.test_request_context("/"):
        mode = app_module.get_db().execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"


def test_no_leaking_with_get_db_blocks_remain():
    """Guard rail: one missed call site silently restores the leak."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "app.py"), encoding="utf-8") as fh:
        source = fh.read()
    assert "with get_db()" not in source, "found a `with get_db()` block; convert it to `c = get_db()`"


def _first_balance(user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute("SELECT balance FROM accounts WHERE user_id=? ORDER BY id LIMIT 1", (user_id,)).fetchone()
    conn.close()
    return row[0]


# ── spec 5.2 / 5.3: indexes and WAL growth ──────────────────────────────────
EXPECTED_INDEXES = {
    "idx_tx_user_date", "idx_tx_user_cat", "idx_ob_user_status",
    "idx_budgets_user_month",
    # added in Plan 1c
    "idx_ob_user", "idx_notif_user_date", "idx_tx_user_ob", "idx_tx_account",
}


def test_all_expected_indexes_exist(app_module, db):
    have = {r["name"] for r in
            db.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    missing = EXPECTED_INDEXES - have
    assert not missing, f"missing indexes: {sorted(missing)}"


def test_obligations_lookup_by_user_uses_an_index(app_module, db, user_id):
    """obligations is read on every page load but was indexed only on
    (user_id, status)."""
    plan = " ".join(str(r[-1]) for r in db.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM obligations WHERE user_id=? ORDER BY sort_order",
        (user_id,)).fetchall())
    assert "USING INDEX" in plan.upper(), f"full scan: {plan}"


def test_notifications_listing_uses_an_index(app_module, db, user_id):
    plan = " ".join(str(r[-1]) for r in db.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM notifications WHERE user_id=? ORDER BY created_at DESC",
        (user_id,)).fetchall())
    assert "USING INDEX" in plan.upper(), f"full scan: {plan}"


def test_deleting_an_account_can_find_its_transactions_by_index(app_module, db, user_id):
    plan = " ".join(str(r[-1]) for r in db.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM transactions WHERE account_id=?", (1,)).fetchall())
    assert "USING INDEX" in plan.upper(), f"full scan: {plan}"


def test_startup_truncates_the_write_ahead_log(app_module):
    """LedgrFlow.db-wal had grown to 4 MB against a 135 KB database because
    the leaked connections blocked checkpointing. The leak is fixed; this
    reclaims what it left behind."""
    import db as dbmod
    assert hasattr(dbmod, "checkpoint"), "db.checkpoint() is missing"
    dbmod.checkpoint()  # must not raise


# ── spec 5.1: bare except ───────────────────────────────────────────────────
def test_no_bare_except_remains_in_application_code():
    """A bare except swallows everything, including the AttributeError that
    hid bug 2 for as long as it existed. Catch what you expect; log the rest."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    offenders = []
    for mod in ("app.py", "db.py", "schedule.py", "security.py"):
        with open(os.path.join(root, mod), encoding="utf-8") as fh:
            for n, line in enumerate(fh, 1):
                stripped = line.strip()
                if stripped == "except:" or stripped.startswith("except:"):
                    offenders.append(f"{mod}:{n}")
    assert not offenders, f"bare except at: {offenders}"
