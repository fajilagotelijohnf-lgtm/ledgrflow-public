"""Small things the owner asked for on 2026-11-11 after using the deployed app."""

import os
import re
import sqlite3

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _css():
    with open(os.path.join(ROOT, "static", "css", "custom.css"), encoding="utf-8") as fh:
        return fh.read()


def _notes(user_id, n):
    conn = sqlite3.connect(os.environ["LEDGRFLOW_DB"])
    conn.executemany("INSERT INTO notifications(user_id,title,body,type,is_read) VALUES(?,?,?,'info',1)",
                     [(user_id, "Note %03d" % i, "b") for i in range(n)])
    conn.commit()
    conn.close()


def _rows(html):
    return len(re.findall(r'class="notif-row\b', html))


# ── notifications: how many per page ─────────────────────────────────────────

def test_notifications_default_to_twenty_per_page(auth_client, user_id):
    _notes(user_id, 45)
    assert _rows(auth_client.get("/notifications").get_data(as_text=True)) == 20


@pytest.mark.parametrize("size,first,last_page,last", [(10, 10, 5, 5), (50, 45, 1, 45)])
def test_the_page_size_setting_is_used(auth_client, user_id, size, first, last_page, last):
    _notes(user_id, 45)
    # The path the user takes: open the settings page, find the field, submit the form with it.
    form = auth_client.get("/settings/notifications").get_data(as_text=True)
    assert re.search(r'<select name="notif_page_size"', form)
    assert '<option value="%d"' % size in form
    auth_client.post("/settings/save", data={"action": "save_notifications", "notif_page_size": str(size),
                                             "notif_overdue": "on"})
    assert _rows(auth_client.get("/notifications").get_data(as_text=True)) == first
    assert _rows(auth_client.get("/notifications?page=%d" % last_page).get_data(as_text=True)) == last
    saved = auth_client.get("/settings/notifications").get_data(as_text=True)
    assert re.search(r'<option value="%d" selected' % size, saved)


@pytest.mark.parametrize("junk", ["0", "-5", "7", "100000", "abc", "nan", ""])
def test_a_page_size_that_is_not_on_the_list_falls_back_to_twenty(auth_client, user_id, junk):
    _notes(user_id, 45)
    auth_client.post("/settings/save", data={"action": "save_notifications", "notif_page_size": junk})
    assert _rows(auth_client.get("/notifications").get_data(as_text=True)) == 20


def test_saving_other_settings_does_not_reset_the_page_size(auth_client, user_id):
    _notes(user_id, 45)
    auth_client.post("/settings/save", data={"action": "save_notifications", "notif_page_size": "10"})
    auth_client.post("/settings/save", data={"action": "update_profile", "display_name": "Eli", "currency": "₱"})
    assert _rows(auth_client.get("/notifications").get_data(as_text=True)) == 10


# ── wording and layout ───────────────────────────────────────────────────────

def test_the_theme_switch_is_capitalised(auth_client):
    html = auth_client.get("/dashboard").get_data(as_text=True)
    assert "Light / Dark" in html and "Light / dark" not in html


def test_analytics_sheets_start_at_the_top_and_clear_the_status_bar(auth_client):
    """On computer the sheets were centred vertically (a rule meant for small
    dialogs), which pushes the top of a tall sheet off screen. On an iPhone
    the header sat under the status bar and Dynamic Island, so Back could not
    be tapped."""
    html = auth_client.get("/analytics").get_data(as_text=True)
    for sheet in ("savingsModal", "salaryModal", "forecastModal", "savingsHistoryModal"):
        tag = re.search(r'<div id="%s"[^>]*>' % sheet, html).group(0)
        assert "page-sheet" in tag, sheet
    assert html.count('class="page-sheet-head"') == 5
    css = _css()
    assert re.search(r"\.onboarding-overlay\.page-sheet\{[^}]*align-items:flex-start!important", css)
    assert re.search(r"\.page-sheet-head\{[^}]*env\(safe-area-inset-top", css)


def test_the_floating_button_clears_the_bottom_bar_on_phones_with_a_home_indicator():
    """The bar grows by the safe-area inset; the button's 90px did not."""
    assert re.search(r"\.fab-container\{bottom:calc\(\d+px \+ max\(10px, ?env\(safe-area-inset-bottom", _css())
