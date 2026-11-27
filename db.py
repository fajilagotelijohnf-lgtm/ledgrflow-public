"""Database connection lifecycle and schema management.

sqlite3's context manager commits on exit but does NOT close the
connection. app.py used `with get_db() as c:` in 63 places, several of
them two or three times per request, so connections accumulated until
garbage collection. That kept WAL checkpointing blocked and grew
LedgrFlow.db-wal to 4 MB against a 135 KB database.

One connection per request, cached on flask.g, always closed.
"""

import os
import sqlite3
from datetime import datetime, timedelta

from flask import current_app, g

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# LEDGRFLOW_DB lets the test suite point at a throwaway file.
DB_FILE = os.environ.get("LEDGRFLOW_DB") or os.path.join(BASE_DIR, "LedgrFlow.db")


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(DB_FILE, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-2000")
        conn.execute("PRAGMA foreign_keys=ON")
        g.db = conn
    return g.db


def close_db(exc=None):
    conn = g.pop("db", None)
    try:
        if conn is not None:
            try:
                if exc is None:
                    conn.commit()
                else:
                    conn.rollback()
            finally:
                conn.close()
    finally:
        # Only now: the request's own transaction is finished, so the log
        # write below cannot queue behind it, and a rollback cannot take the
        # log row with it.
        pending = g.pop("request_log", None)
        if pending is not None:
            write_request_log(pending)


# ── Owner dashboard: request and error log ──────────────────────────────────
# Written on a connection of its own, AFTER the request's connection has
# committed or rolled back and closed. Three reasons:
#   * a request that ends in a 500 is rolled back, and the row that says so
#     must survive that;
#   * routes that count rows, or that must write nothing, never see a log
#     row inside their own transaction;
#   * SQLite allows one writer. Writing earlier, while the request still held
#     its write lock, would make the log wait on the request itself.
# The wait for a lock is deliberately short: when another request is writing,
# the log row is dropped rather than making this user wait for it.
LOG_LOCK_WAIT = 0.2      # seconds
LOG_KEEP_DAYS = 30
STAMP = "%Y-%m-%d %H:%M:%S"     # the shape SQLite's CURRENT_TIMESTAMP writes
_last_prune = None       # UTC date of this process's last retention sweep


def write_request_log(entry):
    """Store one request (and its error, if it raised). Never raises: a
    failure to log must not change what the user gets back."""
    try:
        _insert_logs(entry)
    except sqlite3.Error:
        current_app.logger.exception("could not write the request log")


def _insert_logs(entry):
    global _last_prune
    conn = sqlite3.connect(DB_FILE, timeout=LOG_LOCK_WAIT)
    try:
        # Without this the connection defaults to a full disk sync on every
        # commit, which would add that to every page.
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            "INSERT INTO request_log(user_id,endpoint,method,status,ms) VALUES(?,?,?,?,?)",
            (entry.get("user_id"), entry.get("endpoint"), entry.get("method"),
             entry.get("status"), entry.get("ms")))
        if entry.get("kind"):
            conn.execute(
                "INSERT INTO error_log(user_id,endpoint,kind,location) VALUES(?,?,?,?)",
                (entry.get("user_id"), entry.get("endpoint"),
                 entry.get("kind"), entry.get("location")))
        today = datetime.utcnow().date()
        if _last_prune != today:
            prune_logs(conn)
        conn.commit()
        _last_prune = today
    finally:
        conn.close()


def prune_logs(conn):
    """Drop log rows older than LOG_KEEP_DAYS. Both deletes walk the ts
    index. ts is UTC, so the cutoff is too, passed in as a parameter."""
    cutoff = (datetime.utcnow() - timedelta(days=LOG_KEEP_DAYS)).strftime(STAMP)
    conn.execute("DELETE FROM request_log WHERE ts < ?", (cutoff,))
    conn.execute("DELETE FROM error_log WHERE ts < ?", (cutoff,))


def init_app(app):
    app.teardown_appcontext(close_db)


def init_db():
    """Create tables and indexes. Safe to call repeatedly."""
    conn = sqlite3.connect(DB_FILE, timeout=10)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
    migrate()
    create_indexes()
    checkpoint()


INDEXES = """
        CREATE INDEX IF NOT EXISTS idx_tx_user_date ON transactions(user_id, date);
        CREATE INDEX IF NOT EXISTS idx_tx_user_cat ON transactions(user_id, category);
        CREATE INDEX IF NOT EXISTS idx_ob_user_status ON obligations(user_id, status);
        CREATE INDEX IF NOT EXISTS idx_budgets_user_month ON budgets(user_id, month);
        CREATE INDEX IF NOT EXISTS idx_ob_user ON obligations(user_id, sort_order);
        CREATE INDEX IF NOT EXISTS idx_notif_user_date ON notifications(user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_tx_user_ob ON transactions(user_id, obligation_id);
        CREATE INDEX IF NOT EXISTS idx_tx_account ON transactions(account_id);
        CREATE INDEX IF NOT EXISTS idx_reqlog_ts ON request_log(ts);
        CREATE INDEX IF NOT EXISTS idx_errlog_ts ON error_log(ts);
"""


def create_indexes():
    """Run AFTER migrate(): some indexes cover columns that migrate() adds,
    and on a fresh database those columns do not exist until it has run."""
    conn = sqlite3.connect(DB_FILE, timeout=10)
    try:
        conn.executescript(INDEXES)
        conn.commit()
    finally:
        conn.close()


def checkpoint():
    """Fold the write-ahead log back into the database and truncate it.

    The leaked connections kept checkpointing blocked, and LedgrFlow.db-wal
    grew to 4 MB against a 135 KB database. The leak is fixed; this reclaims
    what it left behind, and keeps the file from creeping up again.
    """
    try:
        conn = sqlite3.connect(DB_FILE, timeout=10)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    except sqlite3.Error:
        pass  # a checkpoint is housekeeping; never block startup on it


def migrate():
    """Additive-only column adds. Never rewrites or drops."""
    conn = sqlite3.connect(DB_FILE, timeout=10)
    try:
        for table, columns in MIGRATIONS.items():
            for column, definition in columns:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                except sqlite3.OperationalError:
                    pass  # column already exists -- the only expected failure
        conn.commit()
    finally:
        conn.close()


SCHEMA = '''
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY, username TEXT UNIQUE,
            password_hash TEXT, display_name TEXT,
            currency TEXT DEFAULT '₱', theme TEXT DEFAULT 'light',
            pin_hash TEXT, onboarded INTEGER DEFAULT 0,
            recovery_question TEXT, recovery_answer_hash TEXT
        );
        CREATE TABLE IF NOT EXISTS accounts(
            id INTEGER PRIMARY KEY, user_id INTEGER,
            name TEXT, balance REAL DEFAULT 0,
            color TEXT DEFAULT '#0284c7',
            sort_order INTEGER DEFAULT 0, is_visible INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS transactions(
            id INTEGER PRIMARY KEY, user_id INTEGER,
            account_id INTEGER, type TEXT, amount REAL,
            category TEXT, note TEXT, breakdown TEXT,
            date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS obligations(
            id INTEGER PRIMARY KEY, user_id INTEGER,
            type TEXT, name TEXT, amount REAL,
            total_amount REAL DEFAULT 0,
            schedule_type TEXT, due_date TEXT,
            frequency TEXT, day_of_week TEXT,
            day_of_month INTEGER DEFAULT 0,
            duration INTEGER DEFAULT 0, start_date TEXT,
            amount_paid REAL DEFAULT 0,
            status TEXT DEFAULT 'Pending', sort_order INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS budgets(
            id INTEGER PRIMARY KEY, user_id INTEGER,
            category TEXT, amount REAL, month TEXT,
            UNIQUE(user_id, category, month)
        );
        CREATE TABLE IF NOT EXISTS goals(
            id INTEGER PRIMARY KEY, user_id INTEGER,
            name TEXT, target_amount REAL,
            current_amount REAL DEFAULT 0,
            target_date TEXT, color TEXT DEFAULT '#0284c7',
            status TEXT DEFAULT 'Active'
        );
        CREATE TABLE IF NOT EXISTS notifications(
            id INTEGER PRIMARY KEY, user_id INTEGER,
            title TEXT, body TEXT, type TEXT DEFAULT 'info',
            is_read INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, link TEXT
        );
        CREATE TABLE IF NOT EXISTS user_categories(
            id INTEGER PRIMARY KEY, user_id INTEGER,
            type TEXT, name TEXT, icon TEXT, sort_order INTEGER DEFAULT 0
        );
        -- Guards against double-charging: a double tap, or the service
        -- worker outbox replaying a POST the server had in fact received.
        -- Keyed on (key, user_id) so one user's token cannot block another's.
        CREATE TABLE IF NOT EXISTS idempotency_keys(
            key TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            endpoint TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(key, user_id)
        );
        CREATE TABLE IF NOT EXISTS planned_expenses(
            id INTEGER PRIMARY KEY, user_id INTEGER,
            name TEXT, amount REAL, planned_date TEXT,
            note TEXT, status TEXT DEFAULT 'Pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        -- Owner dashboard. One row per page request: the Flask endpoint NAME
        -- (never the path, which carries ids), how long it took and how it
        -- ended. ts is UTC.
        CREATE TABLE IF NOT EXISTS request_log(
            id INTEGER PRIMARY KEY,
            ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            user_id INTEGER, endpoint TEXT, method TEXT,
            status INTEGER, ms REAL
        );
        -- One row per request that raised. kind is the exception class,
        -- location is file:line inside this app. Deliberately no message:
        -- exception text can quote what a user typed.
        CREATE TABLE IF NOT EXISTS error_log(
            id INTEGER PRIMARY KEY,
            ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            user_id INTEGER, endpoint TEXT, kind TEXT, location TEXT
        );

        -- APP SPEED OPTIMIZATION: Database Indexes para mabilis ang loading ng Analytics at History
        -- Added in Plan 1c. obligations is read on every page load but was
        -- indexed only on (user_id, status); notifications was ordered by
        -- created_at with nothing to support it; and deleting an account
        -- scans transactions by account_id.
'''

MIGRATIONS = {
        'users': [
            ('email', 'TEXT'), ('display_name','TEXT'), ('currency',"TEXT DEFAULT '₱'"),
            ('theme',"TEXT DEFAULT 'light'"), ('pin_hash','TEXT'),
            ('onboarded','INTEGER DEFAULT 0'),
            ('preferences',"TEXT DEFAULT '{}'"),
            ('recovery_question', "TEXT"),
            ('recovery_answer_hash', "TEXT"),
            ('push_subscription', "TEXT"),
            # UTC, written at registration. NULL for everyone who signed up
            # before the owner dashboard existed.
            ('created_at', "TEXT"),
        ],
        'obligations': [
            ('start_date','TEXT'), ('sort_order','INTEGER DEFAULT 0'),
            ('day_of_week','TEXT'), ('day_of_month','INTEGER DEFAULT 0'),
            ('frequency','TEXT'), ('total_amount','REAL DEFAULT 0'),
            ('amount_paid','REAL DEFAULT 0'),
            ('category', "TEXT DEFAULT 'Others'"),
            # Phase 2: periods already settled when the per-period amount was
            # last edited, and the money that settled them (schedule.rebase).
            ('period_base','INTEGER DEFAULT 0'), ('paid_base','REAL DEFAULT 0'),
            # Utang tools: the date the other side said they would pay (ISO,
            # NULL when none), and the promised_date a "Promise passed"
            # notification was already sent for, so it is sent once and not
            # every day after. Kept on the row, not in the notifications
            # table: the user can clear that, which would have re-sent it.
            ('promised_date','TEXT'), ('promise_notified','TEXT'),
        ],
        'accounts': [
            ('color','TEXT DEFAULT "#0284c7"'),
            ('sort_order','INTEGER DEFAULT 0'),
            ('is_visible','INTEGER DEFAULT 1'),
            ('interest_rate','REAL DEFAULT 0'),
            ('interest_freq',"TEXT DEFAULT 'None'"),
            ('last_interest_date',"TEXT"),
            # Credit cards. A card keeps using `balance`, as a SIGNED number:
            # what is owed is -balance. Existing rows become 'regular'.
            ('account_type', "TEXT DEFAULT 'regular'"),
            ('credit_limit', 'REAL DEFAULT 0'),
            ('statement_day', 'INTEGER DEFAULT 0'),
            ('due_day', 'INTEGER DEFAULT 0'),
        ],
        # obligation_id ties a payment back to the bill it settles, so deleting
        # the payment can roll the obligation back (spec 3.5). Rows predating
        # this column keep NULL; their link was never recorded.
        'transactions': [('note','TEXT'), ('breakdown','TEXT'), ('obligation_id','INTEGER')],
        'goals': [('color',"TEXT DEFAULT '#0284c7'"), ('goal_type',"TEXT DEFAULT 'SAVINGS'"), ('starting_amount',"REAL DEFAULT 0")],
        # Phase 4: bills / goals / general. Rows written before this column
        # stay NULL and are classified from their title when read.
        'notifications': [('category', 'TEXT')],
}
