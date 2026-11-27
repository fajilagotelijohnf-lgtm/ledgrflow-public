"""Fix balance.

The app's balance for an account drifts from the real one: a fee nobody
recorded, a purchase forgotten, interest the bank rounded differently. Until
now the only way to bring it back was to invent an expense or an income of
the missing amount, which then showed up in spending, in the category chart
and against a budget. Fix balance records the difference as a
'Balance Adjustment': it moves the balance and is neither spending nor income.
"""

import html as htmllib
import json
import os
import re
import sqlite3
from datetime import datetime

import pytest
from flask import template_rendered

from tests.conftest import balance_of
from tests.test_credit_cards import account_id, add_tx, flashes, freeze, make_card, txs

CAT = "Balance Adjustment"


def _conn():
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.row_factory = sqlite3.Row
    return conn


def cents(value):
    return round(value * 100)


def adjustments(uid):
    return [t for t in txs(uid) if t["category"] == CAT]


def notif_count(uid):
    conn = _conn()
    n = conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id=?", (uid,)).fetchone()[0]
    conn.close()
    return n


def set_balance(aid, value):
    conn = _conn()
    conn.execute("UPDATE accounts SET balance=? WHERE id=?", (value, aid))
    conn.commit()
    conn.close()


def fix(client, aid, value):
    return client.post("/fix_balance/%s" % aid, data={"actual_balance": value})


def context_of(app_module, client, url):
    """The variables a page was rendered with."""
    seen = []

    def grab(sender, template, context, **extra):
        seen.append(context)

    template_rendered.connect(grab, app_module.app)
    try:
        assert client.get(url).status_code == 200
    finally:
        template_rendered.disconnect(grab, app_module.app)
    return seen[0]


@pytest.fixture()
def gcash(user_id):
    return account_id(user_id, "GCash")          # 10,000.00


# ── the path the user takes ──────────────────────────────────────────────────

def dashboard_fix_form(client, aid):
    """What the dashboard really gives the browser for this account: the URL
    its tile carries (the script copies it into the form's action) and the
    fields of the one Fix Balance form."""
    page = client.get("/dashboard").get_data(as_text=True)
    tile = re.search(r'<div[^>]*\bdata-id="%s"[^>]*>' % aid, page)
    assert tile, "no account tile for %s" % aid
    url = re.search(r'data-fix-url="([^"]+)"', tile.group(0))
    assert url, "the account tile carries no fix-balance URL"
    form = re.search(r'<form[^>]*id="fixBalForm"[^>]*>(.*?)</form>', page, re.S)
    assert form, "no Fix Balance form on the dashboard"
    assert re.search(r'method="POST"', form.group(0), re.I)
    fields = {}
    for tag in re.findall(r"<input\b[^>]*>", form.group(1)):
        name = re.search(r'\bname="([^"]+)"', tag)
        if not name or re.search(r"\bdisabled\b", tag):
            continue
        value = re.search(r'\bvalue="([^"]*)"', tag)
        fields[name.group(1)] = htmllib.unescape(value.group(1)) if value else ""
    return htmllib.unescape(url.group(1)), fields, page, tile.group(0)


def test_submitting_the_form_the_dashboard_renders(auth_client, user_id, gcash):
    url, fields, page, tile = dashboard_fix_form(auth_client, gcash)
    assert url == "/fix_balance/%s" % gcash
    assert "csrf_token" in fields
    amount_fields = [k for k in fields if k != "csrf_token"]
    assert amount_fields == ["actual_balance"], amount_fields
    # The sheet is filled from the tile, so the tile must carry the numbers.
    assert 'data-balance="10000.00"' in tile
    assert 'data-name="GCash"' in tile
    assert "Fix Balance" in page and "Real balance" in page

    fields["actual_balance"] = "9,876.54"
    resp = auth_client.post(url, data=fields)
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/dashboard")
    assert cents(balance_of(gcash)) == 987654
    (tx,) = adjustments(user_id)
    assert tx["type"] == "EXPENSE" and cents(tx["amount"]) == 12346
    assert tx["account_id"] == gcash


def test_card_tile_tells_the_sheet_it_is_a_card(auth_client, user_id):
    card = make_card(user_id, owed=1500.0)
    url, _fields, page, tile = dashboard_fix_form(auth_client, card)
    assert url == "/fix_balance/%s" % card
    assert 'data-card="1"' in tile and 'data-balance="-1500.00"' in tile
    assert "Amount you really owe" in page


def test_settings_manage_accounts_links_to_the_sheet(auth_client, user_id, gcash):
    page = auth_client.get("/settings/accounts").get_data(as_text=True)
    assert 'href="/dashboard?fix=%s"' % gcash in page
    assert "Fix balance" in page


def test_fix_route_needs_a_login(client, user_id, gcash):
    resp = fix(client, gcash, "1")
    assert resp.status_code in (302, 401)
    assert cents(balance_of(gcash)) == 1000000
    assert adjustments(user_id) == []


# ── the arithmetic ───────────────────────────────────────────────────────────

def test_adjust_up_to_the_centavo(app_module, auth_client, user_id, gcash, monkeypatch):
    freeze(app_module, monkeypatch, datetime(2026, 11, 10, 7, 30, 0))
    fix(auth_client, gcash, "10250.75")
    assert cents(balance_of(gcash)) == 1025075
    (tx,) = adjustments(user_id)
    assert tx["type"] == "INCOME"
    assert cents(tx["amount"]) == 25075
    assert tx["note"] == "Balance fixed from ₱10,000.00 to ₱10,250.75"
    assert tx["date"] == "2026-11-10 07:30:00"          # Philippine time, not UTC
    assert tx["user_id"] == user_id
    assert any("GCash" in m for m in flashes(auth_client))


def test_adjust_down_by_one_centavo(auth_client, user_id, gcash):
    fix(auth_client, gcash, "9999.99")
    assert cents(balance_of(gcash)) == 999999
    (tx,) = adjustments(user_id)
    assert tx["type"] == "EXPENSE" and cents(tx["amount"]) == 1
    assert tx["note"] == "Balance fixed from ₱10,000.00 to ₱9,999.99"


def test_adjust_down_to_zero(auth_client, user_id, gcash):
    fix(auth_client, gcash, "0")
    assert balance_of(gcash) == 0
    (tx,) = adjustments(user_id)
    assert tx["type"] == "EXPENSE" and cents(tx["amount"]) == 1000000


def test_the_note_uses_the_users_currency(auth_client, user_id, gcash, db):
    db.execute("UPDATE users SET currency='$' WHERE id=?", (user_id,))
    db.commit()
    fix(auth_client, gcash, "10001")
    assert adjustments(user_id)[0]["note"] == "Balance fixed from $10,000.00 to $10,001.00"


@pytest.mark.parametrize("typed", ["10000", "10,000.00", "10000.004", " 10000.00 "])
def test_no_op_when_it_already_matches(auth_client, user_id, gcash, typed):
    resp = fix(auth_client, gcash, typed)
    assert resp.status_code == 302
    assert balance_of(gcash) == 10000.0
    assert txs(user_id) == []
    assert flashes(auth_client) == ["Balance already matches."]


def test_float_dust_is_not_a_difference(auth_client, user_id, gcash):
    set_balance(gcash, 100.10 + 0.20)             # 100.30000000000001
    fix(auth_client, gcash, "100.30")
    assert txs(user_id) == []
    fix(auth_client, gcash, "100.31")
    (tx,) = adjustments(user_id)
    assert tx["type"] == "INCOME" and tx["amount"] == 0.01
    assert cents(balance_of(gcash)) == 10031


def test_the_difference_is_added_not_overwritten(app_module, auth_client, user_id, gcash):
    """balance = balance + diff. Checked on the SQL the route sends, because
    a lost concurrent update cannot be staged with one test client."""
    import inspect
    src = inspect.getsource(app_module.fix_balance)
    assert "balance=balance+?" in src.replace(" ", "")
    assert not re.search(r"SET\s+balance\s*=\s*\?", src)


# ── credit cards ─────────────────────────────────────────────────────────────

def test_card_owing_more_is_an_expense(auth_client, user_id):
    card = make_card(user_id, owed=1500.0)
    fix(auth_client, card, "2000")
    assert cents(balance_of(card)) == -200000
    (tx,) = adjustments(user_id)
    assert tx["type"] == "EXPENSE" and cents(tx["amount"]) == 50000
    assert tx["note"] == "Card balance fixed from ₱1,500.00 owed to ₱2,000.00 owed"


def test_card_owing_less_is_an_income(auth_client, user_id):
    card = make_card(user_id, owed=1500.0)
    fix(auth_client, card, "1,200.50")
    assert cents(balance_of(card)) == -120050
    (tx,) = adjustments(user_id)
    assert tx["type"] == "INCOME" and cents(tx["amount"]) == 29950


def test_card_no_op_and_overpaid_card(auth_client, user_id):
    card = make_card(user_id, owed=1500.0)
    fix(auth_client, card, "1500.00")
    assert txs(user_id) == [] and flashes(auth_client) == ["Balance already matches."]
    set_balance(card, 300.0)                       # overpaid by 300
    fix(auth_client, card, "0")
    assert balance_of(card) == 0
    (tx,) = adjustments(user_id)
    assert tx["type"] == "EXPENSE" and cents(tx["amount"]) == 30000
    assert tx["note"] == "Card balance fixed from ₱300.00 overpaid to ₱0.00 owed"


def test_card_adjustment_counts_as_already_billed(app_module, auth_client, user_id, monkeypatch):
    """Like the opening debt: the user owed it before telling the app, so it
    must not hide from the statement until the next cut-off."""
    freeze(app_module, monkeypatch, datetime(2026, 11, 10, 9, 0, 0))
    card = make_card(user_id, owed=1000.0, sday=5, dday=25)
    fix(auth_client, card, "1400")
    ctx = context_of(app_module, auth_client, "/dashboard")
    assert ctx["cards"][card]["statement"]["amount"] == 1400.0


# ── neither spending nor income ──────────────────────────────────────────────

def test_absent_from_analytics_totals_trends_and_category_chart(app_module, auth_client, user_id, gcash):
    bpi = account_id(user_id, "BPI")
    auth_client.post("/record", data={"type": "EXPENSE", "account_id": gcash, "amount": "100",
                                      "category": "Food & Dining", "note": ""})
    auth_client.post("/record", data={"type": "INCOME", "account_id": gcash, "amount": "700",
                                      "category": "Salary", "note": ""})
    fix(auth_client, gcash, "4000")               # EXPENSE adjustment of 6,600
    fix(auth_client, bpi, "9000")                 # INCOME adjustment of 4,000
    assert len(adjustments(user_id)) == 2

    ctx = context_of(app_module, auth_client, "/analytics")
    assert ctx["totals"]["total_income"] == 700
    assert ctx["totals"]["total_expense"] == 100
    assert ctx["month_data"]["income"] == 700
    assert ctx["month_data"]["expense"] == 100
    for key in ("monthly", "weekly", "daily"):
        rows = json.loads(ctx[key])
        assert sum(r["income"] for r in rows) == 700, key
        assert sum(r["expense"] for r in rows) == 100, key
    for key in ("c_day", "c_week", "c_month"):
        rows = json.loads(ctx[key])
        assert rows == [{"category": "Food & Dining", "total": 100}], key
    assert ctx["avg_inc"] == 700                  # forecast income
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert CAT not in page


def test_neither_starting_balance_nor_adjustment_counts_in_total_in(app_module, auth_client, user_id, gcash):
    """Total In used to include the declared starting balance. It no longer
    does (tests/test_reports.py): money the user already had is not income,
    and neither is the correction that follows it."""
    add_tx(user_id, gcash, "INCOME", 10000, "Starting Balance", "2026-11-01 08:00:00")
    fix(auth_client, gcash, "10500")
    assert len(adjustments(user_id)) == 1
    ctx = context_of(app_module, auth_client, "/analytics")
    assert ctx["totals"]["total_income"] == 0


def test_absent_from_budget_spend(app_module, auth_client, user_id, gcash, db):
    month = app_module.ph_today().strftime("%Y-%m")
    # A budget row under the reserved name, as an older build could have saved.
    db.execute("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)",
               (user_id, CAT, 50, month))
    db.execute("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)",
               (user_id, "Food & Dining", 5000, month))
    db.commit()
    fix(auth_client, gcash, "2000")               # EXPENSE adjustment of 8,000
    assert [t["type"] for t in adjustments(user_id)] == ["EXPENSE"]
    for url in ("/budgets", "/dashboard"):
        ctx = context_of(app_module, auth_client, url)
        assert ctx["budget_data"], url
        for b in ctx["budget_data"]:
            assert b["spent"] == 0, (url, dict(b))
            assert b["pct"] == 0, url
    assert notif_count(user_id) == 0


def test_a_budget_cannot_be_made_for_the_adjustment_category(auth_client, user_id, db):
    auth_client.post("/add_budget", data={"category": CAT, "amount": "500"})
    auth_client.post("/add_budget", data={"category": "Others", "other_category": " balance adjustment ",
                                          "amount": "500"})
    assert db.execute("SELECT COUNT(*) FROM budgets WHERE user_id=?", (user_id,)).fetchone()[0] == 0


def test_an_adjustment_creates_no_notifications(app_module, auth_client, user_id, gcash, monkeypatch):
    """Would trip all three if it were an expense: it drops the account under
    the low-balance limit, it is far above the usual expense, and the
    category has a budget it blows through."""
    freeze(app_module, monkeypatch, datetime(2026, 11, 10, 9, 0, 0))
    for day in range(1, 7):
        add_tx(user_id, gcash, "EXPENSE", 50, "Food & Dining", "2026-11-0%d 12:00:00" % day)
    conn = _conn()
    conn.execute("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)",
                 (user_id, CAT, 10, "2026-11"))
    conn.commit()
    conn.close()
    fix(auth_client, gcash, "100")                # 9,900 gone, 100 left
    assert len(adjustments(user_id)) == 1
    assert notif_count(user_id) == 0
    fix(auth_client, gcash, "25000")
    assert notif_count(user_id) == 0


def test_adjustments_do_not_skew_the_large_expense_average(app_module, auth_client, user_id, gcash, monkeypatch):
    """Five small expenses and one huge adjustment: a 2,000 expense is still
    40x the usual, and must still be called large."""
    freeze(app_module, monkeypatch, datetime(2026, 11, 10, 9, 0, 0))
    for day in range(1, 6):
        add_tx(user_id, gcash, "EXPENSE", 50, "Food & Dining", "2026-11-0%d 12:00:00" % day)
    set_balance(gcash, 200000.0)
    fix(auth_client, gcash, "100000")             # EXPENSE adjustment of 100,000
    assert notif_count(user_id) == 0
    auth_client.post("/record", data={"type": "EXPENSE", "account_id": gcash, "amount": "2000",
                                      "category": "Shopping", "note": ""})
    conn = _conn()
    titles = [r["title"] for r in conn.execute("SELECT title FROM notifications WHERE user_id=?", (user_id,))]
    conn.close()
    assert any(t.startswith("Large Expense") for t in titles), titles


def test_spend_alerts_treats_the_category_as_not_spending(app_module):
    assert CAT in app_module.NOT_SPENDING
    assert app_module.ADJUSTMENT_CATEGORY == CAT


def test_the_exclusion_list_is_written_once(app_module):
    """The same pair of names was typed out in seventeen queries. One of them
    missing a name is how a category ends up in one chart and not another."""
    import inspect
    src = inspect.getsource(app_module)
    assert not re.search(r"NOT IN\s*\(\s*'", src), "a literal category exclusion list is back in app.py"
    assert src.count("'Balance Adjustment'") == 1


# ── not a category the user can pick ─────────────────────────────────────────

def test_not_offered_on_the_record_page(auth_client, user_id, gcash, db):
    # Even if it got into the user's own category list.
    for i, (ctype, name) in enumerate([("EXPENSE", "Food & Dining"), ("EXPENSE", CAT),
                                       ("INCOME", "Salary"), ("INCOME", CAT)]):
        db.execute("INSERT INTO user_categories(user_id,type,name,icon,sort_order) VALUES(?,?,?,?,?)",
                   (user_id, ctype, name, "x", i))
    db.commit()
    fix(auth_client, gcash, "9000")
    page = htmllib.unescape(auth_client.get("/record").get_data(as_text=True))
    assert "Food & Dining" in page and CAT not in page
    page = auth_client.get("/record?category=Balance+Adjustment&type=INCOME").get_data(as_text=True)
    assert CAT not in page


@pytest.mark.parametrize("data", [
    {"category": CAT},
    {"category": "Others", "other_category_text": CAT},
    {"category": "Others", "other_category_text": "  balance adjustment "},
])
@pytest.mark.parametrize("ttype", ["EXPENSE", "INCOME"])
def test_cannot_be_recorded_by_hand(auth_client, user_id, gcash, data, ttype):
    resp = auth_client.post("/record", data=dict(data, type=ttype, account_id=gcash, amount="100", note=""))
    assert resp.status_code == 302
    assert txs(user_id) == []
    assert balance_of(gcash) == 10000.0
    assert any("Fix Balance" in m for m in flashes(auth_client))


def test_cannot_be_saved_as_a_custom_category(auth_client, user_id, db):
    auth_client.post("/settings/save", data={"action": "save_categories", "cat_type": "EXPENSE",
                                             "cat_name[]": ["Food & Dining", CAT],
                                             "cat_icon[]": ["x", "y"]})
    names = [r["name"] for r in db.execute(
        "SELECT name FROM user_categories WHERE user_id=? AND type='EXPENSE'", (user_id,))]
    assert "Food & Dining" in names and CAT not in names


# ── history and delete ───────────────────────────────────────────────────────

def history_delete(client, uid):
    """Delete the adjustment the way History does: the row's button names the
    id, the script puts it in the one delete form's action."""
    page = client.get("/history").get_data(as_text=True)
    assert CAT in page, "the adjustment is not listed in History"
    (tx,) = adjustments(uid)
    assert "confirmDelTx('%s')" % tx["id"] in page
    form = re.search(r'<form[^>]*id="realTxDeleteForm"[^>]*>(.*?)</form>', page, re.S)
    token = re.search(r'name="csrf_token" value="([^"]*)"', form.group(1))
    return client.post("/delete_transaction/%s" % tx["id"],
                       data={"csrf_token": token.group(1) if token else ""})


@pytest.mark.parametrize("typed,start", [("12345.67", 10000.0), ("1234.56", 10000.0)])
def test_deleting_the_adjustment_puts_the_balance_back(auth_client, user_id, gcash, typed, start):
    fix(auth_client, gcash, typed)
    assert cents(balance_of(gcash)) == cents(float(typed))
    history_delete(auth_client, user_id)
    assert adjustments(user_id) == []
    assert cents(balance_of(gcash)) == cents(start)


def test_deleting_a_card_adjustment_puts_the_debt_back(auth_client, user_id):
    card = make_card(user_id, owed=1500.0)
    fix(auth_client, card, "900")
    history_delete(auth_client, user_id)
    assert cents(balance_of(card)) == -150000


def test_deleting_an_adjustment_leaves_goals_alone(auth_client, user_id, gcash, db):
    db.execute("INSERT INTO goals(user_id,name,target_amount,current_amount) VALUES(?,?,?,?)",
               (user_id, "Balance fixed from ₱10,000.00 to ₱9,000.00", 5000, 3000))
    db.commit()
    fix(auth_client, gcash, "9000")
    history_delete(auth_client, user_id)
    assert db.execute("SELECT current_amount FROM goals WHERE user_id=?", (user_id,)).fetchone()[0] == 3000


# ── input that must change nothing ───────────────────────────────────────────

@pytest.mark.parametrize("typed", [
    "nan", "NaN", "inf", "-inf", "Infinity", "1e400", "-1", "-0.01", "-5000", "",
    "   ", "abc", "1e13", "99999999999999999999", "10000 pesos", "₱500", None,
])
def test_bad_amounts_change_nothing(auth_client, user_id, gcash, typed):
    data = {} if typed is None else {"actual_balance": typed}
    resp = auth_client.post("/fix_balance/%s" % gcash, data=data)
    assert resp.status_code == 302
    assert balance_of(gcash) == 10000.0
    assert txs(user_id) == []
    assert notif_count(user_id) == 0
    assert any("zero or more" in m for m in flashes(auth_client)), flashes(auth_client)


@pytest.mark.parametrize("typed", ["nan", "inf", "-1", "", "1e13"])
def test_bad_amounts_change_nothing_on_a_card(auth_client, user_id, typed):
    card = make_card(user_id, owed=1500.0)
    assert fix(auth_client, card, typed).status_code == 302
    assert any("zero or more" in m for m in flashes(auth_client))
    assert balance_of(card) == -1500.0
    assert txs(user_id) == []


def test_the_largest_accepted_amount_stays_a_number(auth_client, user_id, gcash):
    fix(auth_client, gcash, "1000000000000")      # security.MAX_MONEY
    assert balance_of(gcash) == 1e12
    fix(auth_client, gcash, "250.25")
    assert cents(balance_of(gcash)) == 25025
    assert len(adjustments(user_id)) == 2


def test_another_users_account_is_refused_and_unchanged(auth_client, user_id, other_user):
    victim = other_user["account_id"]
    resp = fix(auth_client, victim, "1")
    assert resp.status_code == 302
    assert balance_of(victim) == 99999.0
    assert txs(user_id) == [] and txs(other_user["user_id"]) == []
    assert flashes(auth_client) == ["Account not found."]
    resp = fix(auth_client, 987654, "1")
    assert resp.status_code == 302


def test_the_dashboard_does_not_carry_another_users_account(auth_client, user_id, other_user):
    page = auth_client.get("/dashboard?fix=%s" % other_user["account_id"]).get_data(as_text=True)
    assert "/fix_balance/%s" % account_id(user_id, "GCash") in page
    assert "/fix_balance/%s" % other_user["account_id"] not in page
    assert "Victim Wallet" not in page
