"""Deleting your own account, through the form on the Settings page."""
import os
import re
import sqlite3


def _db():
    c = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    c.row_factory = sqlite3.Row
    return c


def _user_tables(c):
    out = []
    for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        if "user_id" in {r[1] for r in c.execute(f"PRAGMA table_info({t})")}:
            out.append(t)
    return out


def _seed_everything(user_id):
    c = _db()
    aid = c.execute("SELECT id FROM accounts WHERE user_id=?", (user_id,)).fetchone()[0]
    c.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) "
              "VALUES(?,?,'EXPENSE',100,'Food & Dining','','{}','2026-10-01 12:00:00')", (user_id, aid))
    c.execute("INSERT INTO obligations(user_id,type,name,amount,total_amount,schedule_type,status) "
              "VALUES(?,'BILL','Rent',100,100,'Continuous','Pending')", (user_id,))
    c.execute("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,'Food & Dining',100,'2026-10')", (user_id,))
    c.execute("INSERT INTO goals(user_id,name,target_amount) VALUES(?,'Bike',1000)", (user_id,))
    c.execute("INSERT INTO notifications(user_id,title,body) VALUES(?,'t','b')", (user_id,))
    c.execute("INSERT INTO user_categories(user_id,type,name) VALUES(?,'EXPENSE','Pets')", (user_id,))
    c.commit()
    c.close()


def _delete_form(client):
    page = client.get("/settings").get_data(as_text=True)
    m = re.search(r'<form[^>]*action="/account/delete"[^>]*>(.*?)</form>', page, re.S)
    assert m, "Settings has no delete-account form"
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', m.group(1)))
    names = set(re.findall(r'name="([^"]+)"', m.group(1)))
    assert {"password", "confirm_text", "csrf_token"} <= names
    return fields


def _count(user_id):
    c = _db()
    n = {t: c.execute(f"SELECT COUNT(*) FROM {t} WHERE user_id=?", (user_id,)).fetchone()[0]
         for t in _user_tables(c)}
    n["users"] = c.execute("SELECT COUNT(*) FROM users WHERE id=?", (user_id,)).fetchone()[0]
    c.close()
    return n


def test_delete_account_removes_every_row_and_logs_out(auth_client, user_id, other_user):
    _seed_everything(user_id)
    _seed_everything(other_user["user_id"])
    fields = _delete_form(auth_client)
    fields.update(password="secret123", confirm_text="DELETE")
    r = auth_client.post("/account/delete", data=fields)
    assert r.status_code == 302 and "/auth" in r.headers["Location"]
    assert set(_count(user_id).values()) == {0}
    assert auth_client.get("/dashboard").status_code == 302          # logged out
    survivor = _count(other_user["user_id"])
    assert survivor["users"] == 1 and survivor["accounts"] == 1 and survivor["transactions"] == 1


def test_wrong_password_deletes_nothing(auth_client, user_id):
    _seed_everything(user_id)
    fields = _delete_form(auth_client)
    fields.update(password="wrong", confirm_text="DELETE")
    auth_client.post("/account/delete", data=fields)
    assert _count(user_id)["users"] == 1 and _count(user_id)["transactions"] == 1
    assert auth_client.get("/dashboard").status_code == 200


def test_confirmation_word_is_required(auth_client, user_id):
    fields = _delete_form(auth_client)
    fields.update(password="secret123", confirm_text="delete me")
    auth_client.post("/account/delete", data=fields)
    assert _count(user_id)["users"] == 1


def test_delete_account_is_post_only(auth_client, user_id):
    assert auth_client.get("/account/delete").status_code == 405
    assert _count(user_id)["users"] == 1


def test_delete_account_attempts_are_rate_limited(auth_client, user_id):
    fields = _delete_form(auth_client)
    fields.update(password="wrong", confirm_text="DELETE")
    codes = [auth_client.post("/account/delete", data=fields).status_code for _ in range(7)]
    assert 429 in codes
    fields.update(password="secret123")
    auth_client.post("/account/delete", data=fields)
    assert _count(user_id)["users"] == 1                               # still locked out


def test_auth_page_forgets_the_saved_login_after_deletion(client):
    """Otherwise the PIN screen keeps greeting a user who no longer exists."""
    assert 'data-account-deleted="1"' in client.get("/auth?deleted=1").get_data(as_text=True)
    assert 'data-account-deleted' not in client.get("/auth").get_data(as_text=True)
