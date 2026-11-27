"""Redesign (branch redesign-responsive-ui): layout hooks, copy, and one
script-order bug.

Most of the redesign is CSS and is checked by eye with screenshots. These
tests pin the parts a template edit can silently undo: the computer layout
hooks, the copy the owner asked to fix, and the things that moved.
"""

import os
import re
import sqlite3

import pytest


def _add_bill(user_id, name, **cols):
    row = dict(user_id=user_id, type="BILL", name=name, amount=500, total_amount=0,
               schedule_type="Continuous", frequency="Monthly", day_of_month=1,
               start_date="2026-01-01", amount_paid=0, status="Pending")
    row.update(cols)
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.execute("INSERT INTO obligations(%s) VALUES(%s)" % (",".join(row), ",".join("?" * len(row))),
                 list(row.values()))
    conn.commit()
    conn.close()


def _scripts(html):
    return re.findall(r"<script\b[^>]*>(.*?)</script>", html, flags=re.S)


# ── copy ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("n,expected", [
    (1, "1st"), (2, "2nd"), (3, "3rd"), (4, "4th"), (10, "10th"),
    (11, "11th"), (12, "12th"), (13, "13th"),
    (21, "21st"), (22, "22nd"), (23, "23rd"), (28, "28th"), (31, "31st"),
])
def test_ordinal_filter(app_module, n, expected):
    assert app_module.ordinal(n) == expected


def test_ordinal_filter_survives_junk(app_module):
    """It renders inside a card; a bad value must not take the page down."""
    assert app_module.ordinal(None) == ""
    assert app_module.ordinal("abc") == "abc"
    assert app_module.ordinal("3") == "3rd"


@pytest.mark.parametrize("day,expected", [(1, "every 1st"), (2, "every 2nd"), (3, "every 3rd"),
                                          (11, "every 11th"), (22, "every 22nd")])
def test_monthly_bill_shows_a_real_ordinal(auth_client, user_id, day, expected):
    """The card used to print the day followed by a hard-coded "th": 1th, 2th, 3th."""
    _add_bill(user_id, "Meralco", day_of_month=day)
    html = auth_client.get("/obligations").get_data(as_text=True)
    assert expected in html
    assert not re.search(r"every \d+(1th|2th|3th)\b", html.replace("11th", "").replace("12th", "").replace("13th", ""))


def test_dashboard_spells_out_receivables(auth_client):
    html = auth_client.get("/dashboard").get_data(as_text=True)
    assert "Receiv." not in html
    assert "Total with Receivables & Savings" in html


# ── computer layout hooks ────────────────────────────────────────────────────

def test_dashboard_has_the_two_column_wrappers(auth_client):
    html = auth_client.get("/dashboard").get_data(as_text=True)
    assert 'class="dash-grid"' in html
    assert html.count('class="dash-main"') == 2, "hero+accounts, then recent activity"
    assert 'class="dash-side"' in html
    # Phone order must not change: budget stays between accounts and activity.
    assert html.index('id="acctGrid"') < html.index('class="dash-side"')


@pytest.mark.parametrize("path,title", [
    ("/record", "Record"),
    ("/obligations", "Bills & Debts"),
    ("/history", "History"),
    ("/budgets", "Budgets & Goals"),
    ("/analytics", "Analytics"),
    ("/notifications", "Notifications"),
    ("/settings", "Settings"),
])
def test_every_page_has_a_computer_title(auth_client, path, title):
    """The header is hidden at >=1024px, so without this the page has no name."""
    html = auth_client.get(path).get_data(as_text=True)
    m = re.search(r'<div class="page-head">\s*<div>\s*<h1>([^<]+)</h1>', html)
    assert m, "no .page-head on %s" % path
    assert m.group(1).strip() == title


def test_auth_page_has_a_brand_panel_and_no_sidebar_gutter(client):
    html = client.get("/auth").get_data(as_text=True)
    assert 'class="auth-brand"' in html
    # custom.css pads the body for the sidebar at >=1024px; the auth page has
    # no sidebar and was pushed 252px off-centre by it.
    assert re.search(r'<body class="[^"]*\bpage-auth\b', html)


# ── quieter destructive actions ──────────────────────────────────────────────

def test_bill_cards_no_longer_carry_a_delete_button_each(auth_client, user_id):
    """Delete moved into the Edit sheet: one data-driven button for the page,
    filled in from the card's data attributes, never from a name in JS."""
    for name in ("Meralco", "PLDT", "Netflix"):
        _add_bill(user_id, name)
    html = auth_client.get("/obligations").get_data(as_text=True)
    assert html.count('class="ob-del-btn"') == 1
    assert html.count('class="ob-edit-btn"') == 3
    sheet = html[html.index('id="editObModal"'):]
    assert 'class="ob-del-btn"' in sheet[:sheet.index("</form>") + 2000]


def test_history_delete_is_a_quiet_icon(auth_client, user_id):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    aid = conn.execute("SELECT id FROM accounts WHERE user_id=? LIMIT 1", (user_id,)).fetchone()[0]
    conn.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note) "
                 "VALUES(?,?,'EXPENSE',120,'Food & Dining','Lunch')", (user_id, aid))
    conn.commit()
    conn.close()
    html = auth_client.get("/history").get_data(as_text=True)
    btn = re.search(r'<button[^>]*class="tx-del"[^>]*>', html)
    assert btn, "the delete control lost its class"
    assert "var(--red)" not in btn.group(0)
    assert 'aria-label="Delete transaction"' in btn.group(0), "an icon-only button needs a name"
    assert "confirmDelTx(" in btn.group(0), "it must still open the confirmation"


def test_analytics_tiles_are_neutral(auth_client):
    html = auth_client.get("/analytics").get_data(as_text=True)
    assert html.count('class="insight-tile"') == 3
    head = html[:html.index('id="savingsModal"')]
    assert "linear-gradient(135deg, var(--green)" not in head
    assert "linear-gradient(135deg, var(--purple)" not in head


# ── initHistory is not defined ───────────────────────────────────────────────

def test_history_never_calls_initHistory_before_defining_it(auth_client):
    """Function declarations hoist within one script element, not across
    them. An earlier block called initHistory() while the declaration lived
    in the next block, so every load of /history threw a ReferenceError and
    the rest of that block was skipped."""
    html = auth_client.get("/history").get_data(as_text=True)
    defined = False
    calls = 0
    for body in _scripts(html):
        if "function initHistory" in body:
            defined = True
        n = len(re.findall(r"(?<!function )\binitHistory\(\)", body))
        assert not n or defined, "initHistory() is called before the script that declares it"
        calls += n
    assert defined and calls == 1
