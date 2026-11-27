"""Reports that tell the truth about spending and income.

The analytics page counted money moved to savings as spending and the
declared starting balance as income. A user who saved 5,000 was told they
had spent 5,000 more, and the insight asked them to "minimize spending" on
Savings / Investment; a user who declared 10,000 on day one looked as if
they had earned it.

What the page must say now:
  income   = INCOME rows, minus transfers, starting balances, adjustments
  spending = EXPENSE rows, minus the same three, minus savings
  saved    = EXPENSE in 'Savings / Investment' + transfers into a goal
and anything that projects CASH must not move at all: money sent to savings
still left the accounts.
"""

import json
import os
import re
import sqlite3
from datetime import datetime

import pytest

from tests.test_credit_cards import account_id, add_tx, form_at, freeze, make_card, txs
from tests.test_fix_balance import context_of

NOW = datetime(2026, 11, 10, 9, 0, 0)          # Manila
SAVINGS = "Savings / Investment"
FOOTNOTE = "Savings, transfers and starting balances are not counted as spending or income."


def _conn():
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.row_factory = sqlite3.Row
    return conn


def tile(page, label):
    """The figure a stat tile shows, as the user reads it: '₱58,000'."""
    m = re.search(r'<div class="val[^"]*"[^>]*>\s*([^<]*?)\s*</div>\s*<div class="lbl">%s</div>'
                  % re.escape(label), page)
    assert m, "no '%s' tile on the page" % label
    return m.group(1)


def digits(text):
    return re.sub(r"[^\d,.+\-−]", "", text)


def embedded(page, element_id):
    """A JSON block the page hands to its charts."""
    m = re.search(r'id="%s">(.*?)</script>' % re.escape(element_id), page, re.S)
    assert m, "no #%s block on the page" % element_id
    return json.loads(m.group(1))


def add_obligation(uid, otype, name, amount, schedule="Continuous", category="", status="Pending"):
    conn = _conn()
    conn.execute(
        "INSERT INTO obligations(user_id,type,name,amount,total_amount,schedule_type,due_date,"
        "frequency,start_date,amount_paid,status,category) VALUES(?,?,?,?,?,?,?,?,?,0,?,?)",
        (uid, otype, name, amount, amount, schedule, "2026-11-28", "Monthly", "2026-10-28",
         status, category))
    conn.commit()
    conn.close()


@pytest.fixture()
def gcash(user_id):
    return account_id(user_id, "GCash")


@pytest.fixture()
def ledger(app_module, auth_client, user_id, gcash, monkeypatch):
    """One fixed month of every kind of row the page has to tell apart.

    Income 58,000 (two salaries). Spending 2,500 (food). Saved 8,000 (5,000
    deposit + 3,000 into a goal). Everything else only moves money around."""
    freeze(app_module, monkeypatch, NOW)
    bpi = account_id(user_id, "BPI")
    add_tx(user_id, gcash, "INCOME", 10000, "Starting Balance", "2026-11-01 08:00:00")
    add_tx(user_id, gcash, "INCOME", 28000, "Salary", "2026-10-05 09:00:00")
    add_tx(user_id, gcash, "INCOME", 30000, "Salary", "2026-11-05 09:00:00")
    add_tx(user_id, gcash, "EXPENSE", 2500, "Food & Dining", "2026-11-06 12:00:00")
    add_tx(user_id, gcash, "EXPENSE", 5000, SAVINGS, "2026-11-07 10:00:00", "MP2")
    add_tx(user_id, gcash, "EXPENSE", 3000, "Transfer", "2026-11-08 10:00:00", "Added to goal: Japan")
    add_tx(user_id, bpi, "INCOME", 3000, "Transfer", "2026-11-08 10:00:00", "Goal fund from GCash")
    add_tx(user_id, gcash, "EXPENSE", 1000, "Transfer", "2026-11-08 11:00:00", "To BPI")
    add_tx(user_id, bpi, "INCOME", 1000, "Transfer", "2026-11-08 11:00:00", "From GCash")
    add_tx(user_id, gcash, "EXPENSE", 400, "Balance Adjustment", "2026-11-09 08:00:00")
    add_tx(user_id, bpi, "INCOME", 150, "Balance Adjustment", "2026-11-09 08:00:00")
    return user_id


# ── one definition ───────────────────────────────────────────────────────────

def test_the_definitions_live_in_one_place(app_module):
    assert set(app_module.NOT_INCOME) == {"Transfer", "Starting Balance", "Balance Adjustment"}
    assert set(app_module.NOT_SPENDING) == {"Transfer", "Starting Balance", "Balance Adjustment"}
    assert app_module.SAVINGS_CATEGORY == SAVINGS
    assert app_module.GOAL_TRANSFER_NOTE == "Added to goal:"
    src = open(os.path.join(os.path.dirname(app_module.__file__), "app.py"), encoding="utf-8").read()
    route = src[src.index("def analytics():"):src.index("# ── SAVINGS INSIGHT")]
    # The route asks the helpers; it does not spell the lists out again.
    for literal in ("'Transfer'", "'Starting Balance'", "Added to goal", "NOT IN"):
        assert literal not in route, "analytics() repeats %s instead of using the shared definition" % literal


# ── the four tiles ───────────────────────────────────────────────────────────

def test_starting_balance_is_not_in_total_in(auth_client, ledger):
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert digits(tile(page, "Total In")) == "58,000"


def test_savings_are_not_in_total_out_and_show_as_saved(auth_client, ledger):
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert digits(tile(page, "Total Out")) == "2,500"
    assert digits(tile(page, "Saved")) == "8,000"


def test_net_flow_is_income_minus_spending(auth_client, ledger):
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert digits(tile(page, "Net Flow")) == "+55,500"


def test_goal_transfer_is_saved_not_spent(app_module, auth_client, user_id, gcash, monkeypatch):
    freeze(app_module, monkeypatch, NOW)
    add_tx(user_id, gcash, "EXPENSE", 3000, "Transfer", "2026-11-08 10:00:00", "Added to goal: Japan")
    add_tx(user_id, gcash, "INCOME", 3000, "Transfer", "2026-11-08 10:00:00", "Goal fund from GCash")
    # Taking money back out of a goal is neither saving nor spending.
    add_tx(user_id, gcash, "EXPENSE", 700, "Transfer", "2026-11-09 10:00:00", "Withdrawn from goal: Japan")
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert digits(tile(page, "Saved")) == "3,000"
    assert digits(tile(page, "Total Out")) == "0"
    assert digits(tile(page, "Total In")) == "0"
    assert embedded(page, "cat-month") == []


def test_transfer_and_adjustment_are_in_neither_total(app_module, auth_client, user_id, gcash, monkeypatch):
    freeze(app_module, monkeypatch, NOW)
    for ttype in ("EXPENSE", "INCOME"):
        add_tx(user_id, gcash, ttype, 1000, "Transfer", "2026-11-08 11:00:00", "between my accounts")
        add_tx(user_id, gcash, ttype, 400, "Balance Adjustment", "2026-11-09 08:00:00")
    page = auth_client.get("/analytics").get_data(as_text=True)
    for label in ("Total In", "Total Out", "Saved"):
        assert digits(tile(page, label)) == "0", label
    assert digits(tile(page, "Net Flow")) == "0"


def test_the_footnote_says_what_is_left_out(auth_client, ledger):
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert FOOTNOTE in page
    assert "includes your declared Starting Balance" not in page


def test_four_tiles_sit_two_by_two_on_a_phone(auth_client, ledger):
    page = auth_client.get("/analytics").get_data(as_text=True)
    row = page[page.rindex('<div class="row', 0, page.index("Total In")):page.index(FOOTNOTE)]
    assert row.count('class="stat-pill') == 4
    assert row.count("col-6") == 4 and "col-4" not in row


# ── charts and the insight ───────────────────────────────────────────────────

def test_trend_series_use_the_same_definitions(auth_client, ledger):
    page = auth_client.get("/analytics").get_data(as_text=True)
    months = {r["period"]: r for r in embedded(page, "data-monthly")}
    assert (months["2026-11"]["income"], months["2026-11"]["expense"]) == (30000, 2500)
    assert months["2026-11"]["saved"] == 8000
    assert (months["2026-10"]["income"], months["2026-10"]["expense"]) == (28000, 0)
    # Twelve weeks reach back to the October salary; fourteen days do not.
    for block, income in (("data-weekly", 58000), ("data-daily", 30000)):
        rows = embedded(page, block)
        assert sum(r["expense"] for r in rows) == 2500, block
        assert sum(r["saved"] for r in rows) == 8000, block
        assert sum(r["income"] for r in rows) == income, block


def test_category_chart_and_insight_never_name_savings(app_module, auth_client, ledger, gcash):
    # Make savings the biggest outflow of the day, the week and the month:
    # exactly the case where the insight used to scold the user for saving.
    add_tx(ledger, gcash, "EXPENSE", 9000, SAVINGS, "2026-11-10 08:00:00")
    add_tx(ledger, gcash, "EXPENSE", 120, "Transportation", "2026-11-10 08:30:00")
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert embedded(page, "cat-month") == [{"category": "Food & Dining", "total": 2500},
                                           {"category": "Transportation", "total": 120}]
    assert embedded(page, "cat-week") == [{"category": "Food & Dining", "total": 2500},
                                          {"category": "Transportation", "total": 120}]
    assert embedded(page, "cat-day") == [{"category": "Transportation", "total": 120}]
    # The insight is written in the browser from those three blocks and
    # nothing else, so it cannot name a category they do not contain.
    script = page[page.index("window.showAnalyticTab"):page.index("window.setTrendType")]
    assert "highestCat" in script and "catData" in script
    assert SAVINGS not in script


def test_savings_only_month_shows_no_spending_insight(app_module, auth_client, user_id, gcash, monkeypatch):
    freeze(app_module, monkeypatch, NOW)
    add_tx(user_id, gcash, "EXPENSE", 5000, SAVINGS, "2026-11-07 10:00:00")
    page = auth_client.get("/analytics").get_data(as_text=True)
    for block in ("cat-day", "cat-week", "cat-month"):
        assert embedded(page, block) == [], block


# ── savings rate ─────────────────────────────────────────────────────────────

def test_savings_rate_divides_by_income_without_starting_balance(app_module, auth_client, ledger):
    ctx = context_of(app_module, auth_client, "/analytics")
    assert ctx["savings_rate"] == 13.8          # 8,000 / 58,000, not / 68,000 (11.8)


# ── forecast: cash is cash ───────────────────────────────────────────────────

# Read off the page BEFORE this change (commit a669e67) for the `ledger`
# data set plus the four obligations below. Reclassifying savings changes
# what is called spending; it must not change how much money is left.
OLD_FORECAST = {
    "current_cash": 15000.0, "active_recv": 700.0, "active_debts": 1500.0,
    "fixed_bills_total": 10000.0, "avg_inc": 29000.0,
    "forecast_left": 19000.0, "forecast_pct": 34,
}
OLD_TRUE_CASH = "4,200.00"            # 15,000 + 700 - (1,500 + 10,000)
OLD_PROJECTED = "23,200.00"           # 4,200 + 29,000 - 10,000


def test_forecast_cash_is_unchanged_by_reclassification(app_module, auth_client, ledger):
    add_obligation(ledger, "BILL", "Rent", 8000)
    # A savings plan paid as a bill: not spending, but the money still goes.
    add_obligation(ledger, "BILL", "Pag-IBIG MP2", 2000, category=SAVINGS)
    add_obligation(ledger, "DEBT", "Loan from Ana", 1500, schedule="Exact Date")
    add_obligation(ledger, "RECEIVABLE", "Ben owes me", 700, schedule="Exact Date")
    ctx = context_of(app_module, auth_client, "/analytics")
    for key, value in OLD_FORECAST.items():
        assert ctx[key] == value, key
    page = auth_client.get("/analytics").get_data(as_text=True)
    forecast = page[page.index('id="forecastModal"'):page.index('id="delTxModal"')]
    true_cash = re.search(r"True Cash After Obligations</div>\s*<div[^>]*>([^<]+)<", forecast).group(1)
    projected = re.search(r"Projected Future Capacity</div>\s*<div[^>]*>([^<]+)<", forecast, re.S).group(1)
    assert OLD_TRUE_CASH in true_cash
    assert OLD_PROJECTED in projected


def test_projected_spending_no_longer_includes_savings(app_module, auth_client, ledger):
    ctx = context_of(app_module, auth_client, "/analytics")
    assert ctx["month_data"]["expense"] == 2500
    assert ctx["avg_daily"] == 250              # 2,500 over 10 days, not 7,500
    assert ctx["projected_expense"] == 7500     # x 30 days of November


# ── month boundaries ─────────────────────────────────────────────────────────

def test_month_boundary_follows_the_philippine_date(app_module, auth_client, user_id, gcash, monkeypatch):
    """00:40 on 1 December in Manila is still 30 November on the server."""
    freeze(app_module, monkeypatch, datetime(2026, 12, 1, 0, 40, 0))
    add_tx(user_id, gcash, "EXPENSE", 900, "Food & Dining", "2026-11-30 23:50:00")
    add_tx(user_id, gcash, "EXPENSE", 4000, SAVINGS, "2026-11-30 23:55:00")
    add_tx(user_id, gcash, "EXPENSE", 250, "Food & Dining", "2026-12-01 00:10:00")
    add_tx(user_id, gcash, "EXPENSE", 600, SAVINGS, "2026-12-01 00:20:00")
    ctx = context_of(app_module, auth_client, "/analytics")
    assert ctx["month_data"]["expense"] == 250
    assert ctx["month_data"]["saved"] == 600
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert embedded(page, "cat-month") == [{"category": "Food & Dining", "total": 250}]
    assert embedded(page, "cat-day") == [{"category": "Food & Dining", "total": 250}]
    months = {r["period"]: r for r in embedded(page, "data-monthly")}
    assert (months["2026-12"]["expense"], months["2026-12"]["saved"]) == (250, 600)
    assert (months["2026-11"]["expense"], months["2026-11"]["saved"]) == (900, 4000)


# ── credit cards ─────────────────────────────────────────────────────────────

def test_card_purchase_is_spending_and_paying_the_card_is_not(app_module, auth_client, user_id, gcash):
    card = make_card(user_id)
    auth_client.post("/record", data={"type": "EXPENSE", "amount": "1500",
                                      "account_id": card, "category": "Shopping"})
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert digits(tile(page, "Total Out")) == "1,500"
    auth_client.post("/record", data={"type": "TRANSFER", "amount": "1500", "account_id": gcash,
                                      "to_account_id": card, "note": ""})
    assert [t["category"] for t in txs(user_id)] == ["Shopping", "Transfer", "Transfer"]
    page = auth_client.get("/analytics").get_data(as_text=True)
    assert digits(tile(page, "Total Out")) == "1,500"
    assert digits(tile(page, "Total In")) == "0"
    assert digits(tile(page, "Saved")) == "0"


def test_opening_card_debt_is_in_no_total(auth_client, user_id):
    auth_client.post("/add_account", data={
        "name": "BPI Gold", "account_type": "credit", "credit_limit": "50000",
        "statement_day": "5", "due_day": "25", "opening_owed": "12500"})
    page = auth_client.get("/analytics").get_data(as_text=True)
    for label in ("Total In", "Total Out", "Saved", "Net Flow"):
        assert digits(tile(page, label)) == "0", label
    assert "already owed on credit cards" not in page


# ── the path the user takes ──────────────────────────────────────────────────

def test_saving_through_the_real_record_form_shows_as_saved(auth_client, user_id, gcash):
    """Load the record page, submit what its form really holds."""
    page = auth_client.get("/record?type=EXPENSE").get_data(as_text=True)
    fields, body = form_at(page, "/record")
    assert fields["type"] == "EXPENSE"
    assert SAVINGS in body, "the record form no longer offers the savings category"
    fields.update(account_id=str(gcash), amount="2,000.00", category=SAVINGS, note="MP2")
    auth_client.post("/record", data=fields)
    saved = [t for t in txs(user_id) if t["category"] == SAVINGS]
    assert [(t["type"], t["amount"]) for t in saved] == [("EXPENSE", 2000.0)]

    page = auth_client.get("/analytics").get_data(as_text=True)
    assert digits(tile(page, "Saved")) == "2,000"
    assert digits(tile(page, "Total Out")) == "0"


def test_funding_a_goal_through_the_real_form_shows_as_saved(auth_client, user_id, gcash, db):
    bpi = account_id(user_id, "BPI")
    gid = db.execute("INSERT INTO goals(user_id,name,target_amount,current_amount) VALUES(?,?,?,0)",
                     (user_id, "Japan", 50000)).lastrowid
    db.commit()
    page = auth_client.get("/record?type=TRANSFER&category=Transfer&note=Japan&goal_id=%s" % gid
                           ).get_data(as_text=True)
    fields, _ = form_at(page, "/record")
    assert fields["goal_id"] == str(gid) and fields["type"] == "TRANSFER"
    fields.update(account_id=str(gcash), to_account_id=str(bpi), amount="3,000.00")
    auth_client.post("/record", data=fields)
    legs = txs(user_id)
    assert [(t["type"], t["category"]) for t in legs] == [("EXPENSE", "Transfer"), ("INCOME", "Transfer")]
    assert legs[0]["note"].startswith("Added to goal:")

    page = auth_client.get("/analytics").get_data(as_text=True)
    assert digits(tile(page, "Saved")) == "3,000"
    assert digits(tile(page, "Total Out")) == "0"
    assert digits(tile(page, "Total In")) == "0"


# ── untouched: a savings budget still tracks ─────────────────────────────────

def test_a_budget_on_savings_still_tracks(app_module, auth_client, ledger, db):
    db.execute("INSERT INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)",
               (ledger, SAVINGS, 6000, "2026-11"))
    db.commit()
    ctx = context_of(app_module, auth_client, "/budgets")
    spent = {r["category"]: r["total"] for r in ctx["cat_spending"]} if "cat_spending" in ctx else None
    page = auth_client.get("/budgets").get_data(as_text=True)
    assert SAVINGS in page or "Savings &amp; Investment" in page
    if spent is not None:
        assert spent[SAVINGS] == 5000
    else:
        assert "5,000" in page
