from tests.conftest import balance_of


def test_app_imports_against_temp_db(app_module):
    assert app_module.app is not None


def test_seeded_user_has_two_accounts(app_module, user_id, db):
    rows = db.execute("SELECT name, balance FROM accounts WHERE user_id=?", (user_id,)).fetchall()
    assert len(rows) == 2
    assert {r["name"] for r in rows} == {"GCash", "BPI"}


def test_auth_client_reaches_dashboard(auth_client):
    resp = auth_client.get("/dashboard")
    assert resp.status_code == 200


def test_unauthenticated_client_is_redirected(client):
    resp = client.get("/dashboard")
    assert resp.status_code == 302
    assert "/auth" in resp.headers["Location"]


def test_balance_helper_reads_seeded_value(app_module, user_id, db):
    row = db.execute(
        "SELECT id FROM accounts WHERE user_id=? AND name='GCash'", (user_id,)
    ).fetchone()
    assert balance_of(row["id"]) == 10000.0
