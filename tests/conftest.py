"""Shared fixtures.

app.py has no application factory and calls init_db() at import time, so
LEDGRFLOW_DB must be set BEFORE the import -- hence importlib rather than a
plain module-level import.
"""

import importlib
import os
import sqlite3
import sys
import tempfile

import pytest
from werkzeug.security import generate_password_hash

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@pytest.fixture()
def app_module():
    """Import app.py fresh against a throwaway database file."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.environ["LEDGRFLOW_DB"] = path
    os.environ["SECRET_KEY"] = "test-only-key-not-a-real-secret"
    # Without this the Secure flag is set and the test client drops the
    # session cookie over plain HTTP, failing every authenticated test.
    os.environ["LEDGRFLOW_DEV"] = "1"

    for name in ("app", "db", "schedule", "security"):
        sys.modules.pop(name, None)
    module = importlib.import_module("app")
    module.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)

    yield module

    for name in ("app", "db", "schedule", "security"):
        sys.modules.pop(name, None)
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(path + suffix)
        except OSError:
            pass
    os.environ.pop("LEDGRFLOW_DB", None)
    os.environ.pop("LEDGRFLOW_DEV", None)


@pytest.fixture()
def db(app_module):
    """Raw connection to the test database."""
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


@pytest.fixture()
def user_id(app_module):
    """Seed one user with two accounts. Returns the user id."""
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    cur = conn.execute(
        "INSERT INTO users(username,email,password_hash,display_name,onboarded) "
        "VALUES(?,?,?,?,1)",
        ("eli", "eli@example.com", generate_password_hash("secret123"), "Eli"),
    )
    uid = cur.lastrowid
    conn.execute(
        "INSERT INTO accounts(user_id,name,balance,color,sort_order,is_visible) "
        "VALUES(?,?,?,?,?,1)",
        (uid, "GCash", 10000.0, "#00a2e8", 0),
    )
    conn.execute(
        "INSERT INTO accounts(user_id,name,balance,color,sort_order,is_visible) "
        "VALUES(?,?,?,?,?,1)",
        (uid, "BPI", 5000.0, "#c00000", 1),
    )
    conn.commit()
    conn.close()
    return uid


@pytest.fixture()
def client(app_module):
    return app_module.app.test_client()


@pytest.fixture()
def auth_client(app_module, user_id):
    """Test client with an active login session."""
    c = app_module.app.test_client()
    c.post("/auth", data={"action": "login", "username": "eli", "password": "secret123"})
    return c


@pytest.fixture()
def other_user(app_module):
    """A second user, for cross-tenant access tests."""
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    cur = conn.execute(
        "INSERT INTO users(username,email,password_hash,display_name,onboarded) "
        "VALUES(?,?,?,?,1)",
        ("mallory", "m@example.com", generate_password_hash("secret123"), "Mallory"),
    )
    uid = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO accounts(user_id,name,balance,color,sort_order,is_visible) "
        "VALUES(?,?,?,?,?,1)",
        (uid, "Victim Wallet", 99999.0, "#000000", 0),
    )
    aid = cur.lastrowid
    conn.commit()
    conn.close()
    return {"user_id": uid, "account_id": aid}


def balance_of(account_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    row = conn.execute("SELECT balance FROM accounts WHERE id=?", (account_id,)).fetchone()
    conn.close()
    return row[0] if row else None
