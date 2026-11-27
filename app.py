from flask import Flask, Response, abort, g, render_template, request, jsonify, redirect, url_for, flash, session
from flask_wtf.csrf import CSRFProtect, CSRFError, generate_csrf
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, date, timedelta
import sqlite3, json, os, platform, random, re, requests, secrets, time
from importlib import metadata
from urllib.parse import urlsplit

import schedule
import calendar_file
from db import get_db, init_db, DB_FILE
from security import money, positive_int, owned_row, rate_limit, reset_rate_limit, MAX_MONEY
import db as db_module

try:
    from pywebpush import webpush
except ImportError:
    webpush = None

app = Flask(__name__)
db_module.init_app(app)   # one connection per request, always closed

csrf = CSRFProtect(app)
# Tokens live as long as the session. The default one-hour expiry would break
# the offline outbox, which may replay a queued POST hours later; session
# expiry still bounds the token's life.
app.config['WTF_CSRF_TIME_LIMIT'] = None

# --- SECRETS (environment only) ---
# These were hardcoded and are published in this repository's history. They
# are rotated; nothing may fall back to a literal again.
SECRET_KEY = os.environ.get('SECRET_KEY')
if not SECRET_KEY:
    raise RuntimeError(
        "SECRET_KEY is not set. Set it in the PythonAnywhere Web tab under "
        "Environment variables, or export it locally. Refusing to start with a "
        "default: a known key lets anyone forge a session cookie for any user."
    )
app.secret_key = SECRET_KEY

# Optional. Absent keys disable their feature; they must not stop the app.
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY')
VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY')
VAPID_CLAIMS = {"sub": os.environ.get('VAPID_SUBJECT', 'mailto:owner@example.com')}
BREVO_API_KEY = os.environ.get('BREVO_API_KEY')

app.config['VAPID_PUBLIC_KEY'] = VAPID_PUBLIC_KEY or ''

# --- SESSION SECURITY ---
_DEV = os.environ.get('LEDGRFLOW_DEV') == '1'
app.config.update(
    PERMANENT_SESSION_LIFETIME=timedelta(minutes=15),
    REMEMBER_COOKIE_DURATION=timedelta(minutes=15),
    SESSION_COOKIE_SECURE=not _DEV,      # PythonAnywhere serves HTTPS
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    REMEMBER_COOKIE_SECURE=not _DEV,
    REMEMBER_COOKIE_HTTPONLY=True,
    REMEMBER_COOKIE_SAMESITE='Lax',
)

# --- OWNER DASHBOARD: who the owner is, and the request log behind it ---
def parse_owners(raw):
    """'eli, boss' -> {'eli', 'boss'}. Empty or absent means nobody."""
    return frozenset(name.strip() for name in (raw or '').split(',') if name.strip())


# Optional, like the keys above: unset, nobody is an owner and /admin does
# not exist for anyone. Deliberately not a column in the database -- nothing
# a web request can write should be able to grant this.
OWNER_USERNAMES = parse_owners(os.environ.get('LEDGRFLOW_OWNER'))


def is_owner(user):
    """True only for the account whose username is EXACTLY one of the names
    in LEDGRFLOW_OWNER.

    This was a case-insensitive match plus "of the accounts that match, the
    one registered first is the owner", to keep a look-alike ("Eli" beside
    "eli") out. That rule failed open: when the owner's account was deleted,
    or a case variant happened to register first, the look-alike became the
    owner without doing anything. Usernames are unique exactly as typed, so
    an exact match can only ever name one account.

    One thing this cannot prevent: if the owner's account is deleted, whoever
    registers that exact username next is the owner. Clear LEDGRFLOW_OWNER
    if that account is ever removed."""
    if not OWNER_USERNAMES or not getattr(user, 'is_authenticated', False):
        return False
    return (user.username or '') in OWNER_USERNAMES


# Never logged: files, and calls the pages make on their own.
UNLOGGED_ENDPOINTS = frozenset({'static', 'sw', 'assetlinks', 'csrf_token_refresh'})


def start_request_timer():
    g._req_t0 = time.perf_counter()


# First in line, ahead of the CSRF check that CSRFProtect registered above,
# so a rejected POST is timed and counted like any other request.
app.before_request_funcs.setdefault(None, []).insert(0, start_request_timer)


@app.after_request
def note_response_status(response):
    g._req_status = response.status_code
    return response


def _error_location(exc):
    """file:line of the innermost frame that is this app's own code."""
    root = db_module.BASE_DIR
    found = ''
    tb = exc.__traceback__
    while tb is not None:
        path = os.path.abspath(tb.tb_frame.f_code.co_filename)
        if path.startswith(root + os.sep):
            parts = os.path.relpath(path, root).split(os.sep)
            if ('site-packages' not in parts and not parts[0].startswith('.')
                    and parts[0] not in ('venv', 'env')):
                found = '%s:%d' % ('/'.join(parts), tb.tb_lineno)
        tb = tb.tb_next
    return found


@app.teardown_request
def queue_request_log(exc=None):
    """Describe this request for the owner dashboard. Nothing is written
    here: db.close_db() stores it once the request's own transaction has
    committed or rolled back (see the note there).

    What is kept: the endpoint NAME, the method, the status, the duration and
    the user id. Never the path, the query string, form values or the text of
    an exception -- all of those can carry what a user typed."""
    try:
        started = g.pop('_req_t0', None)
        status = g.pop('_req_status', None)
        endpoint = request.endpoint
        if started is None or not endpoint or endpoint in UNLOGGED_ENDPOINTS:
            return
        uid = session.get('_user_id')
        entry = {
            'user_id': int(uid) if str(uid or '').isdigit() else None,
            'endpoint': endpoint,
            'method': request.method,
            'status': 500 if exc is not None else status,
            'ms': round((time.perf_counter() - started) * 1000, 2),
        }
        if exc is not None:
            entry['kind'] = type(exc).__name__
            entry['location'] = _error_location(exc)
        g.request_log = entry
    except Exception:
        # Logging must never be the thing that breaks a request.
        app.logger.exception("could not describe the request for the log")


@app.before_request
def make_session_permanent():
    session.permanent = True # I-rereset ang 15 mins timer tuwing may pinipindot ang user sa app

# 🚨 APP SPEED OPTIMIZATION: Inalis ang 'no-store' para payagan ang Service Worker
# na mag-cache ng local offline pages sa phone, habang fresh pa rin ang Turbo.js navigation.
@app.after_request
def add_header(response):
    if 'Cache-Control' not in response.headers:
        response.headers['Cache-Control'] = 'no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '-1'

    # Report-only. The codebase is heavily inline-scripted; an enforcing policy
    # would break it on day one. Enforcement follows once inline handlers are
    # gone (Phase 3/4).
    response.headers.setdefault(
        'Content-Security-Policy-Report-Only',
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('Referrer-Policy', 'same-origin')
    return response

@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    """A missing or stale token usually means the session expired."""
    app.logger.info("CSRF rejected on %s: %s", request.path, e.description)
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
        # The PIN screen parses this as JSON. An HTML page here made its parse
        # fail, and the failure was counted as a wrong PIN.
        return jsonify({'ok': False, 'csrf': True,
                        'error': 'Your session expired. Please try again.'}), 400
    flash('Your session expired. Please sign in again.', 'error')
    return render_template('auth.html', mode='login', last_user=''), 400


@app.route('/api/csrf-token')
def csrf_token_refresh():
    """A fresh token for a page that has been open longer than the session.

    The token lives in the session and the session lives 15 minutes, so a
    login screen left open past that -- typically right after the inactivity
    auto-logout -- held a token for a session that no longer existed. A user
    with the right password was refused and went to reset it. auth.html now
    calls this immediately before every submit.

    Under /api/ so the service worker never caches it. GET, so CSRF does not
    apply; the same-origin policy keeps other sites from reading the value.
    """
    resp = jsonify({'token': generate_csrf()})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'auth'
# No "Please log in to access this page." Flask-Login flashes it for every
# unauthenticated request to a protected URL, including ones no person made:
# the service worker precaching /dashboard and the rest while signed out, and
# the inactivity timer's own jump to /logout after the session had expired.
# Nothing rendered those, so the messages waited in the session and appeared
# on Home after the next sign-in. The login page needs no caption.
login_manager.login_message = None

DEFAULT_ACCOUNTS = [
    ("GCash", "#00a2e8", 0.0, "None"),
    ("BPI", "#c00000", 0.0, "None"),
    ("MariBank", "#7b2d8b", 3.25, "Daily"),
    ("Cash on Hand", "#16a34a", 0.0, "None"),
]

# Add-account dropdown: (group, name, color, rate % p.a., interest frequency).
# Base, unconditional rates only -- promo and mission rates change monthly.
# Traditional banks and wallet balances are 0/None on purpose: their savings
# rates are fractions of a percent behind a maintaining balance, and a wrong
# non-zero rate makes process_interest() post income that never happened.
RATES_AS_OF = 'Oct 2026'
ACCOUNT_PRESETS = [
    ("E-wallet", "GCash", "#007dfe", 0.0, "None"),
    ("E-wallet", "Maya Wallet", "#0b3d2e", 0.0, "None"),
    ("E-wallet", "ShopeePay", "#ee4d2d", 0.0, "None"),
    ("Digital bank (with interest)", "MariBank", "#7b2d8b", 3.25, "Daily"),
    ("Digital bank (with interest)", "Maya Savings", "#00b464", 3.5, "Daily"),
    ("Digital bank (with interest)", "GoTyme Go Save", "#00b2a9", 3.0, "Daily"),
    ("Digital bank (with interest)", "CIMB / GSave", "#c8102e", 2.3, "Monthly"),
    ("Digital bank (with interest)", "Tonik Solo Stash", "#7a3ff2", 4.0, "Monthly"),
    ("Bank", "BPI", "#c00000", 0.0, "None"),
    ("Bank", "BDO", "#003b8e", 0.0, "None"),
    ("Bank", "Metrobank", "#1f4e9c", 0.0, "None"),
    ("Bank", "UnionBank", "#f47a20", 0.0, "None"),
    ("Bank", "Landbank", "#0f7a3a", 0.0, "None"),
    ("Bank", "Security Bank", "#0f6db3", 0.0, "None"),
    ("Bank", "RCBC", "#1d3f91", 0.0, "None"),
    ("Other", "Cash on Hand", "#16a34a", 0.0, "None"),
]
# Grouped in the order written (Jinja's groupby would sort the groups).
ACCOUNT_PRESET_GROUPS = [(g, [p for p in ACCOUNT_PRESETS if p[0] == g])
                         for g in dict.fromkeys(p[0] for p in ACCOUNT_PRESETS)]
INTEREST_FREQS = ('None', 'Daily', 'Monthly')
DEFAULT_ACCOUNT_COLOR = '#0284c7'
_HEX_COLOR = re.compile(r'#[0-9a-fA-F]{6}')


def clean_color(raw):
    """Account colours land in style attributes; only #rrggbb gets through."""
    raw = (raw or '').strip()
    return raw if _HEX_COLOR.fullmatch(raw) else DEFAULT_ACCOUNT_COLOR


def clean_freq(raw):
    return raw if raw in INTEREST_FREQS else 'None'


# ── CREDIT CARDS ─────────────────────────────────────────────────────────────
# A card is an account whose balance is SIGNED: what is owed is -balance. An
# expense still subtracts and a payment still adds, so every existing sum of
# balances (Available Money, analytics' current cash) subtracts card debt
# without knowing about cards, and delete_transaction's reversal stays right.
CARD = 'credit'
NO_CREDIT_MSG = 'Not enough available credit on this card.'
CARD_SOURCE_MSG = 'You cannot move money out of a credit card.'


def is_card(account):
    return account is not None and account['account_type'] == CARD


def card_day(raw):
    """Statement / due day: 1-31, or 0 for "not set". 45 becomes 31."""
    return positive_int(raw, default=0, minimum=1, maximum=31)


def due_chip(due, today):
    """The chip bills use: overdue / today / soon (within 3 days) / ok."""
    diff = (due - today).days
    return 'overdue' if diff < 0 else 'today' if diff == 0 else 'soon' if diff <= 3 else 'ok'


def card_view(c, account, today):
    """What a credit card shows: owed, available credit, usage, and the
    statement balance with its due date (None when there is nothing to pay
    or the card has no statement / due day).

    Statement balance = what was owed at the end of the statement date, less
    everything paid into the card since. Worked backwards from the live
    balance: owed now, minus purchases dated after the cut-off. Credits after
    the cut-off cancel out of that sum, so it can never exceed what is owed
    now and never goes below zero. transactions.date is Philippine time.

    The opening debt ('Starting Balance') counts as already billed whatever
    day the card was added: the user owed it before the app knew the card,
    and hiding it until the next cut-off would hide a payment that is due."""
    bal = float(account['balance'] or 0)
    limit = float(account['credit_limit'] or 0)
    owed = max(-bal, 0.0)
    view = {
        'id': account['id'], 'name': account['name'], 'color': account['color'],
        'owed': round(owed, 2), 'overpaid': round(max(bal, 0.0), 2), 'limit': limit,
        'available': round(max(limit + bal, 0.0), 2),
        'used_pct': min(int(round(owed / limit * 100)), 100) if limit > 0 else 0,
        'statement': None,
    }
    dates = schedule.card_statement(account['statement_day'], account['due_day'], today)
    if dates and owed >= 0.01:
        stmt, due = dates
        later = c.execute(
            "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE user_id=? AND account_id=? "
            "AND type='EXPENSE' AND category NOT IN (%s) AND date(date) > ?"
            % ','.join('?' * len(ALREADY_BILLED)),
            (account['user_id'], account['id'], *ALREADY_BILLED, stmt.isoformat())).fetchone()[0]
        amount = round(owed - float(later or 0), 2)
        if amount >= 0.01:
            view['statement'] = {
                'amount': amount, 'due': due, 'due_display': due.strftime(DATE_DISPLAY),
                'due_status': due_chip(due, today)}
    return view


def card_views(c, accounts, today):
    return {a['id']: card_view(c, a, today) for a in accounts if is_card(a)}


LOW_BALANCE_DEFAULT = 500.0
LARGE_TX_MIN = 1000.0        # never call anything under this "large"
LARGE_TX_FACTOR = 3          # ...and only at 3x the user's own average
LARGE_TX_MIN_HISTORY = 5     # expenses in the last 90 days before judging
# What Fix Balance records. Reserved: it cannot be picked on the record page,
# budgeted, or saved as a custom category.
ADJUSTMENT_CATEGORY = 'Balance Adjustment'
RESERVED_CATEGORY_MSG = ('That category name is kept for Fix Balance. '
                         'Choose another category.')
# Categories that move a balance without being income or spending. Every
# report, chart, forecast and alert that leaves them out reads THIS tuple,
# through SQL placeholders. The names used to be typed out in seventeen
# queries, and a list like that only stays in step until the next category.
NOT_SPENDING = ('Transfer', 'Starting Balance', ADJUSTMENT_CATEGORY)
NOT_SPENDING_MARKS = ','.join('?' * len(NOT_SPENDING))     # for NOT IN (...)

# ── WHAT THE REPORTS CALL INCOME, SPENDING AND SAVED ─────────────────────────
# The analytics page used to count money moved to savings as spending and the
# declared starting balance as income: a user who saved 5,000 was told to
# "minimize spending" on Savings / Investment. Every figure on that page is
# built from the three conditions below, each with its own parameters, so
# the definitions cannot drift apart from one query to the next.
#
#   income   = INCOME rows outside NOT_INCOME
#   spending = EXPENSE rows outside NOT_SPENDING, and not savings
#   saved    = EXPENSE rows in SAVINGS_CATEGORY, plus transfers into a goal
#
# A card purchase is spending on the day it is made; paying the card is a
# 'Transfer' and is none of the three. Taking money back out of a goal
# ('Withdrawn from goal: ...') is a plain transfer too.
#
# These are REPORT measures only. Anything that works out how much cash is
# left reads account balances, where saved money has already gone. NOT_SPENDING
# itself is unchanged, so budgets and spend alerts still see a savings
# deposit: a budget on 'Savings / Investment' keeps tracking.
NOT_INCOME = NOT_SPENDING
SAVINGS_CATEGORY = 'Savings / Investment'
GOAL_TRANSFER_NOTE = 'Added to goal:'          # written by /record for a goal top-up

IS_INCOME = f"(type='INCOME' AND category NOT IN ({','.join('?' * len(NOT_INCOME))}))"
INCOME_ARGS = NOT_INCOME
IS_SPENDING = f"(type='EXPENSE' AND category NOT IN ({NOT_SPENDING_MARKS}) AND category != ?)"
SPENDING_ARGS = (*NOT_SPENDING, SAVINGS_CATEGORY)
IS_SAVINGS = "(type='EXPENSE' AND (category = ? OR (category = ? AND note LIKE ?)))"
SAVINGS_ARGS = (SAVINGS_CATEGORY, 'Transfer', GOAL_TRANSFER_NOTE + '%')

# "SUM(...) as income, SUM(...) as expense, SUM(...) as saved "; FLOW_ARGS
# are the values for its placeholders and go first in the parameters.
FLOW_SUMS = (
    f"SUM(CASE WHEN {IS_INCOME} THEN amount ELSE 0 END) as income,"
    f"SUM(CASE WHEN {IS_SPENDING} THEN amount ELSE 0 END) as expense,"
    f"SUM(CASE WHEN {IS_SAVINGS} THEN amount ELSE 0 END) as saved ")
FLOW_ARGS = INCOME_ARGS + SPENDING_ARGS + SAVINGS_ARGS
# On a credit card: the ones owed before the app heard of them. They belong
# to the statement already issued, not to the one still running.
ALREADY_BILLED = tuple(c for c in NOT_SPENDING if c != 'Transfer')


def is_reserved_category(name):
    return (name or '').strip().casefold() == ADJUSTMENT_CATEGORY.casefold()


def low_balance_limit(prefs):
    return money((prefs or {}).get('low_balance_limit'), default=LOW_BALANCE_DEFAULT)


def spend_alerts(c, prefs, account, bal_before, debit, category=None, when=None, tx_id=None,
                 scheduled=False):
    """Alerts after money leaves an account. Each fires once, on the
    crossing, not on every payment after it. category is None for a
    transfer: it moves money, it does not spend it. scheduled marks a bill or
    debt payment -- expected, so never "unusually large"."""
    uid, cur = current_user.id, current_user.currency
    bal_after = bal_before - debit
    limit = low_balance_limit(prefs)
    # Not for a card: its balance is what is owed, normally below zero, and
    # "Only -1,500.00 left" would be noise at best.
    if not is_card(account) and prefs.get('notif_lowbal', True) and bal_before >= limit > bal_after:
        notify(uid, f"Low Balance: {account['name']}",
               f"Only {cur}{bal_after:,.2f} left (limit {cur}{limit:,.2f}).",
               'warning', '/dashboard', cursor=c, category='balance')
    if category is None or category in NOT_SPENDING:
        return

    month = (when or ph_today().isoformat())[:7]
    if prefs.get('notif_overbudget', True):
        b = c.execute("SELECT amount FROM budgets WHERE user_id=? AND category=? AND month=?",
                      (uid, category, month)).fetchone()
        if b and b['amount'] > 0:
            # Includes the expense just recorded -- the same sum budgets() shows.
            spent = c.execute(
                "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE user_id=? "
                "AND type='EXPENSE' AND category=? AND strftime('%Y-%m',date)=?",
                (uid, category, month)).fetchone()[0]
            if spent - debit <= b['amount'] < spent:
                notify(uid, f"Over Budget: {category}",
                       f"{cur}{spent:,.2f} spent of your {cur}{b['amount']:,.2f} budget this month.",
                       'warning', '/budgets', cursor=c, category='budget')

    if prefs.get('notif_largetx', True) and not scheduled:
        n, avg = c.execute(
            "SELECT COUNT(*), AVG(amount) FROM transactions WHERE user_id=? AND type='EXPENSE' "
            f"AND category NOT IN ({NOT_SPENDING_MARKS}) AND date >= ? AND id != ?",
            (uid, *NOT_SPENDING, (ph_today() - timedelta(days=90)).isoformat(), tx_id or 0)).fetchone()
        if n >= LARGE_TX_MIN_HISTORY and avg and debit >= max(LARGE_TX_MIN, LARGE_TX_FACTOR * avg):
            notify(uid, f"Large Expense: {cur}{debit:,.2f}",
                   f"{category}: about {debit / avg:.0f}x your usual spending.",
                   'info', '/history', cursor=c, category='balance')


def ph_now():
    """Wall-clock time in the Philippines. The server's clock is UTC."""
    return datetime.utcnow() + timedelta(hours=8)


def record_time():
    """The moment a record was made, as a Philippine wall-clock string.

    Normally that is now. A record typed offline is replayed by the service
    worker hours later, and stamping the replay time put Monday night's
    expense on Tuesday -- across a month end, in the wrong budget month. The
    worker now sends X-Queued-At, the epoch milliseconds at which it queued
    the request. An epoch instant has no timezone, so the device's own zone
    still cannot move the day.

    It is a client-supplied value, so it is honoured only when it is plausible:
    not in the future (a minute of clock skew allowed) and not older than a
    week. Anything else falls back to now."""
    now = ph_now()
    raw = (request.headers.get('X-Queued-At') or '').strip()
    if raw.isdigit() and len(raw) <= 15:
        queued = datetime(1970, 1, 1) + timedelta(milliseconds=int(raw), hours=8)
        if now - timedelta(days=7) <= queued <= now + timedelta(minutes=1):
            now = queued
    return now.strftime('%Y-%m-%d %H:%M:%S')


def ph_today():
    """Today in the Philippines. Use this, never date.today(): on the server
    that is the UTC date, which is still yesterday until 8am in Manila --
    due-today alerts, status changes and interest all ran up to 8 hours late."""
    return ph_now().date()


@app.template_filter('ordinal')
def ordinal(n):
    """1 -> 1st, 2 -> 2nd, 11 -> 11th. Bill cards printed the due day followed
    by a hard-coded "th", so the 1st, 2nd and 3rd read as 1th, 2th and 3th."""
    try:
        n = int(n)
    except (ValueError, TypeError):
        return str(n or '')
    if 10 <= n % 100 <= 20:
        suffix = 'th'
    else:
        suffix = {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')
    return '%d%s' % (n, suffix)


def _parse_stamp(value):
    """A stored 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM:SS' (space or T) as a
    datetime, or None. Never raises: these render inside list rows."""
    text = str(value or '').strip().replace('T', ' ')[:19]
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


DATE_DISPLAY = '%b %d, %Y'          # Nov 10, 2026 -- the format bills already use


@app.template_filter('ph_date')
def ph_date(value):
    """'Nov 10, 2026' for a stamp that is ALREADY Philippine wall-clock time.

    transactions.date is written from ph_now() on the server, and obligation
    dates are plain calendar dates, so nothing is added here: shifting again
    would push every evening entry into the next day. For columns that default
    to SQLite CURRENT_TIMESTAMP (UTC), use ph_clock instead.

    This replaces strftime('%b %d, %Y', ...) inside the SQL. SQLite has no %b,
    so that expression was NULL on every row and the pages fell back to the
    raw ISO date."""
    when = _parse_stamp(value)
    return when.strftime(DATE_DISPLAY) if when else str(value or '')[:10]


@app.template_filter('ph_clock')
def ph_clock(ts):
    """'Nov 10, 2026 4:26 AM' in the Philippines, for created_at columns.
    Those default to SQLite CURRENT_TIMESTAMP, which is UTC."""
    when = _parse_stamp(ts)
    if not when:
        return str(ts or '')[:16]
    if len(str(ts).strip()) <= 10:
        # A bare date has no time to convert; adding eight hours would print
        # "8:00 AM", a time nobody stored.
        return when.strftime(DATE_DISPLAY)
    when += timedelta(hours=8)
    return '%s %d:%s' % (when.strftime(DATE_DISPLAY), when.hour % 12 or 12, when.strftime('%M %p'))


def period_label(period, kind):
    """Chart axis text for an analytics bucket: '2026-11' -> 'Nov 2026',
    '2026-11-10' -> 'Nov 10', '2026-45' (SQLite %Y-%W, weeks start Monday) ->
    'Week of Nov 09'. The bucket key itself stays as it is for sorting."""
    text = str(period or '')
    try:
        if kind == 'month':
            return datetime.strptime(text, '%Y-%m').strftime('%b %Y')
        if kind == 'day':
            return datetime.strptime(text, '%Y-%m-%d').strftime('%b %d')
        if kind == 'week':
            # SQLite splits the week that straddles New Year into '2026-52'
            # and '2027-00'. Both resolve to the same Monday, so week 00 is
            # labelled from 1 January instead of showing two bars with one name.
            monday = datetime.strptime(text + '-1', '%Y-%W-%w')
            new_year = datetime(int(text[:4]), 1, 1)
            return 'Week of ' + max(monday, new_year).strftime('%b %d')
    except ValueError:
        pass
    return text


def greeting_for(hour):
    if 5 <= hour < 12:
        return 'Good Morning'
    if 12 <= hour < 18:
        return 'Good Afternoon'
    return 'Good Evening'
DEFAULT_EXPENSE_CATS = [
    ("Food & Dining","🍽"), ("Bills & Utilities","💡"), ("Transportation","🚗"),
    ("Shopping","🛍"), ("Healthcare","🏥"), ("Entertainment","🎬"),
    ("Education","📚"), ("Personal Care","✂️"), ("Goals","🎯"),
    ("Savings / Investment","🏦"), ("Debt Payment","🤝"),
    ("Fees & Charges","🧾"), ("Others","📌")
]
# Where a transfer fee (InstaPay, ATM) is recorded. An ordinary expense
# category on purpose: a fee is money spent, unlike the transfer it rides on.
FEES_CATEGORY = 'Fees & Charges'
DEFAULT_INCOME_CATS = [
    ("Salary","💼"), ("Freelance / Side Income","💻"), ("Business Income","🏪"),
    ("Investment Returns","📈"), ("Starting Balance","🏦"), ("Debt Payment","🤝"), ("Others","📌")
]

class User(UserMixin):
    def __init__(self, row):
        d = dict(row)
        self.id            = d.get('id')
        self.username      = d.get('username')
        self.display_name  = d.get('display_name') or self.username
        self.currency      = d.get('currency') or '₱'
        self.theme         = d.get('theme') or 'light'
        self.pin_hash      = d.get('pin_hash')
        self.onboarded     = bool(d.get('onboarded', 0))
        try:
            self.preferences = json.loads(d.get('preferences') or '{}')
        except (ValueError, TypeError):
            self.preferences = {}

@login_manager.user_loader
def load_user(uid):
    c = get_db()
    r = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return User(r) if r else None

# ── HELPERS ───────────────────────────────────────────────────────────────────
def get_cats(uid, ctype):
    c = get_db()
    rows = c.execute("SELECT name,icon FROM user_categories WHERE user_id=? AND type=? ORDER BY sort_order", (uid, ctype)).fetchall()

    if rows:
        # A reserved name that got into the list is never offered.
        res = [dict(r) for r in rows if not is_reserved_category(r['name'])]
        names = [r['name'] for r in res]
        if ctype == 'EXPENSE':
            if 'Goals' not in names:
                c = get_db()
                c.execute("INSERT INTO user_categories(user_id,type,name,icon,sort_order) VALUES(?,'EXPENSE','Goals','🎯',99)", (uid,))
                res.append({'name':'Goals', 'icon':'🎯'})
            if 'Savings / Investment' not in names:
                c = get_db()
                c.execute("INSERT INTO user_categories(user_id,type,name,icon,sort_order) VALUES(?,'EXPENSE','Savings / Investment','🏦',100)", (uid,))
                res.append({'name':'Savings / Investment', 'icon':'🏦'})
            if 'Debt Payment' not in names:
                c = get_db()
                c.execute("INSERT INTO user_categories(user_id,type,name,icon,sort_order) VALUES(?,'EXPENSE','Debt Payment','🤝',101)", (uid,))
                res.append({'name':'Debt Payment', 'icon':'🤝'})
            # Transfer fees are recorded under this name, so a user who
            # customised their list before it existed must still have it --
            # otherwise the fee could not be budgeted or picked by hand.
            if FEES_CATEGORY not in names:
                c.execute("INSERT INTO user_categories(user_id,type,name,icon,sort_order) VALUES(?,'EXPENSE',?,'🧾',102)", (uid, FEES_CATEGORY))
                res.append({'name':FEES_CATEGORY, 'icon':'🧾'})
        if ctype == 'INCOME' and 'Debt Payment' not in names:
            c = get_db()
            c.execute("INSERT INTO user_categories(user_id,type,name,icon,sort_order) VALUES(?,'INCOME','Debt Payment','🤝',99)", (uid,))
            res.append({'name':'Debt Payment', 'icon':'🤝'})
        return res

    defs = DEFAULT_EXPENSE_CATS if ctype == 'EXPENSE' else DEFAULT_INCOME_CATS
    return [{'name':n,'icon':i} for n,i in defs]

def notify(uid, title, body, n_type='info', link=None, cursor=None, category='general'):
    sql = ("INSERT INTO notifications(user_id, title, body, type, link, category) "
           "VALUES(?,?,?,?,?,?)")
    (cursor or get_db()).execute(sql, (uid, title, body, n_type, link, category))

    # -- BAGO: I-trigger ang Native Web Push --
    try:
        if webpush and VAPID_PRIVATE_KEY and VAPID_PUBLIC_KEY:
            if cursor:
                user_row = cursor.execute("SELECT push_subscription FROM users WHERE id=?", (uid,)).fetchone()
            else:
                db_conn = get_db()
                user_row = db_conn.execute("SELECT push_subscription FROM users WHERE id=?", (uid,)).fetchone()

            if user_row and user_row['push_subscription']:
                sub_info = json.loads(user_row['push_subscription'])
                payload = json.dumps({"title": title, "body": body, "url": link or "/"})
                webpush(
                    subscription_info=sub_info,
                    data=payload,
                    vapid_private_key=VAPID_PRIVATE_KEY,
                    vapid_claims=VAPID_CLAIMS
                )
    except Exception as e:
        # 404/410 mean the browser dropped this subscription -- the user
        # uninstalled, cleared data, or it simply expired. Keeping it makes
        # every future notification retry a dead endpoint. Anything else is
        # transient and must NOT cost the user their subscription.
        status = getattr(getattr(e, 'response', None), 'status_code', None)
        if status in (404, 410):
            try:
                get_db().execute(
                    "UPDATE users SET push_subscription=NULL WHERE id=?", (uid,))
            except sqlite3.Error:
                app.logger.exception("could not clear dead push subscription for %s", uid)
        else:
            app.logger.warning("web push failed for user %s: %s", uid, e)

# How many days before the next due date a recurring obligation returns to
# Active. Chosen in Settings -> Notifications; stored in users.preferences.
REACTIVATE_CHOICES = (1, 3, 5, 7)
DEFAULT_REACTIVATE_DAYS = 3


def _lead_days(prefs):
    try:
        n = int((prefs or {}).get('reactivate_days', DEFAULT_REACTIVATE_DAYS))
    except (TypeError, ValueError):
        return DEFAULT_REACTIVATE_DAYS
    return n if n in REACTIVATE_CHOICES else DEFAULT_REACTIVATE_DAYS


# Utang tools. Only debts and receivables carry a promised date; a bill is
# owed to a company on its own schedule, nobody promised anything.
PROMISE_TYPES = ('DEBT', 'RECEIVABLE')
_ISO_DATE = re.compile(r'\d{4}-\d{2}-\d{2}')


def clean_promised_date(raw):
    """(ok, value) for a promised-date field: blank clears it (None), a real
    YYYY-MM-DD is kept, anything else is refused. The pattern comes first
    because date.fromisoformat() also accepts 20261115 and week dates."""
    raw = (raw or '').strip()
    if not raw:
        return True, None
    if not _ISO_DATE.fullmatch(raw):
        return False, None
    try:
        return True, date.fromisoformat(raw).isoformat()
    except ValueError:
        return False, None


def recalc_obligation_status(uid):
    """Recompute every obligation's status from its recorded payments.

    Ungated: safe and expected to run on every login and after every
    payment. Previously this lived inside check_due() behind a
    once-per-day notification gate, so a payment made after the day's
    notifications had fired did not update status until tomorrow.
    """
    today = ph_today()
    c = get_db()
    prow = c.execute("SELECT preferences FROM users WHERE id=?", (uid,)).fetchone()
    try:
        lead = _lead_days(json.loads(prow['preferences'] or '{}') if prow else {})
    except (ValueError, TypeError):
        lead = DEFAULT_REACTIVATE_DAYS
    for row in c.execute("SELECT * FROM obligations WHERE user_id=?", (uid,)).fetchall():
        ob = dict(row)
        try:
            if ob.get('schedule_type') not in ('Exact Date', 'Installment', 'Continuous'):
                continue
            # Recurring obligations go back to Active `lead` days before the
            # next due date and leave it once the period is paid (request #1).
            # Installments used to stay Pending until the whole loan was paid.
            new_status = schedule.status_for(ob, today, lead)

            if ob.get('type') == 'RECEIVABLE' and new_status == 'Paid':
                new_status = 'Collected'

            if ob.get('status') != new_status:
                c.execute("UPDATE obligations SET status=? WHERE id=?", (new_status, ob['id']))
        except (ValueError, TypeError, KeyError):
            app.logger.exception("status recalc failed for obligation %s", ob.get('id'))


def send_due_notifications(uid):
    """Send due/overdue notifications, at most once per calendar day.

    Currency is hardcoded to the peso sign, exactly as this code always
    did. Do not reach for current_user here: this runs from paths with no
    request context, where touching it raises.
    """
    today = ph_today()
    today_str = today.isoformat()
    c = get_db()

    row = c.execute("SELECT preferences FROM users WHERE id=?", (uid,)).fetchone()
    try:
        prefs = json.loads(row['preferences'] or '{}') if row else {}
    except (ValueError, TypeError):
        prefs = {}

    if prefs.get('last_notif_date') == today_str:
        return

    pending = c.execute(
        "SELECT * FROM obligations WHERE user_id=? AND status='Pending'", (uid,)).fetchall()
    for r in pending:
        ob = dict(r)
        try:
            due = schedule.next_due_date(ob, today)
            if not due:
                continue
            diff = (due - today).days
            amount = money(ob.get('amount'))
            if diff < 0 and prefs.get('notif_overdue', True):
                notify(uid, f"Overdue: {ob['name']}",
                       f"₱{amount:,.2f} was due on {due.strftime(DATE_DISPLAY)}",
                       'danger', '/obligations', category='bills')
            elif diff == 0 and prefs.get('notif_duetoday', True):
                notify(uid, f"Due Today: {ob['name']}",
                       f"₱{amount:,.2f} is due today!", 'warning', '/obligations', category='bills')
            elif 0 < diff <= 3 and prefs.get('notif_duesoon', True):
                notify(uid, f"Due Soon: {ob['name']}",
                       f"₱{amount:,.2f} due in {diff} day(s)", 'info', '/obligations', category='bills')
        except (ValueError, TypeError, KeyError):
            app.logger.exception("notification failed for obligation %s", ob.get('id'))

    # A promised date that has passed on a debt still unpaid. Sent once per
    # promise, not once per day like Overdue: promise_notified remembers
    # which date was announced, so a new promised date can be announced too.
    # Governed by the Overdue toggle -- it is the same kind of news. When
    # the toggle is off nothing is marked, so nothing is silently used up.
    if prefs.get('notif_overdue', True):
        for r in pending:
            ob = dict(r)
            try:
                raw = ob.get('promised_date')
                if ob.get('type') not in PROMISE_TYPES or not raw:
                    continue
                if ob.get('promise_notified') == raw:
                    continue
                promised = date.fromisoformat(str(raw)[:10])
                if promised >= today:
                    continue
                remaining = schedule.settle_amount(ob, today)
                if remaining <= 0:
                    continue
                by = promised.strftime(DATE_DISPLAY)
                if ob.get('type') == 'RECEIVABLE':
                    body = f"{ob['name']} promised to pay ₱{remaining:,.2f} by {by}."
                else:
                    body = f"You promised to pay {ob['name']} ₱{remaining:,.2f} by {by}."
                notify(uid, f"Promise passed: {ob['name']}", body,
                       'warning', '/obligations', category='bills')
                c.execute("UPDATE obligations SET promise_notified=? WHERE id=? AND user_id=?",
                          (raw, ob['id'], uid))
            except (ValueError, TypeError, KeyError):
                app.logger.exception("promise notification failed for obligation %s", ob.get('id'))

    prefs['last_notif_date'] = today_str
    c.execute("UPDATE users SET preferences=? WHERE id=?", (json.dumps(prefs), uid))

def process_interest(uid):
    today = ph_today()
    today_str = today.isoformat()

    c = get_db()
    # Kunin lang ang mga accounts na may laman at may interest
    accounts = c.execute("SELECT * FROM accounts WHERE user_id=? AND interest_freq != 'None' AND interest_rate > 0 AND balance > 0 "
                         "AND COALESCE(account_type,'regular') != 'credit'", (uid,)).fetchall()

    for acc in accounts:
        last_date_str = acc['last_interest_date']

        # Kung bago ang account at walang last_date, i-set sa araw na ito para bukas magsimula ang tubo
        if not last_date_str:
            c.execute("UPDATE accounts SET last_interest_date=? WHERE id=?", (today_str, acc['id']))
            continue

        try:
            last_date = date.fromisoformat(last_date_str[:10])
        except (ValueError, TypeError):
            app.logger.warning("account %s has an unparseable last_interest_date: %r",
                               acc['id'], last_date_str)
            continue

        if today <= last_date:
            continue # Tumubo na ngayong araw, skip na

        rate = float(acc['interest_rate'])
        balance = float(acc['balance'])
        freq = acc['interest_freq']
        earned = 0.0

        if freq == 'Daily':
            days_passed = (today - last_date).days
            if days_passed > 0:
                # PRO FORMULA: (Rate / 365 days) * 0.80 (para ibawas na agad ang 20% Tax)
                net_daily_rate = (rate / 100 / 365) * 0.80
                new_balance = balance * ((1 + net_daily_rate) ** days_passed) # Compound Interest
                earned = new_balance - balance

                if earned >= 0.01: # Para hindi mag-record ng sobrang liliit na butal
                    c.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) VALUES(?,?,?,?,?,?,?,?)",
                              (uid, acc['id'], 'INCOME', earned, 'Investment Returns', f'Interest Earned ({days_passed} day/s)', '{}', today_str))
                    c.execute("UPDATE accounts SET balance=balance+?, last_interest_date=? WHERE id=?", (earned, today_str, acc['id']))

        elif freq == 'Monthly':
            # Bibilangin kung ilang buwan na ang lumipas
            months_passed = (today.year - last_date.year) * 12 + (today.month - last_date.month)
            if months_passed > 0:
                net_monthly_rate = (rate / 100 / 12) * 0.80
                new_balance = balance * ((1 + net_monthly_rate) ** months_passed)
                earned = new_balance - balance

                if earned >= 0.01:
                    c.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) VALUES(?,?,?,?,?,?,?,?)",
                              (uid, acc['id'], 'INCOME', earned, 'Investment Returns', f'Interest Earned ({months_passed} mo/s)', '{}', today_str))
                    c.execute("UPDATE accounts SET balance=balance+?, last_interest_date=? WHERE id=?", (earned, today_str, acc['id']))

# ── CONTEXT PROCESSOR — injects unread_count into every template ──────────────
@app.context_processor
def inject_globals():
    unread = 0
    if current_user.is_authenticated:
        try:
            c = get_db()
            unread = c.execute(
                "SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0",
                (current_user.id,)).fetchone()[0]
        except sqlite3.Error:
            app.logger.exception("could not read the unread notification count")
    return {'unread_count': unread, 'is_owner': is_owner(current_user)}

# ── AUTH ──────────────────────────────────────────────────────────────────────
@app.route('/')
def index():
    return redirect(url_for('dashboard') if current_user.is_authenticated else url_for('auth'))

@app.route('/sw.js')
def sw():
    return app.send_static_file('sw.js')

@app.route('/.well-known/assetlinks.json')
def assetlinks():
    return app.send_static_file('assetlinks.json')

@app.route('/auth', methods=['GET','POST'])
def auth():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    mode = request.args.get('mode', 'login')
    # Pass last username for PIN login screen
    last_user = request.args.get('user', '')

    if request.method == 'POST':
        action = request.form.get('action', 'login')

        if action == 'login':
            uname = request.form.get('username','').strip()
            pw    = request.form.get('password','')

            # Unlimited attempts before this (spec 4.8). Keyed on
            # username+IP so one attacker cannot lock out a real user
            # from every address at once.
            ident = f"{uname}|{request.remote_addr}"
            if not rate_limit('login', ident, 8, 900):
                flash('Too many sign-in attempts. Please wait 15 minutes.', 'error')
                return render_template('auth.html', mode=mode, last_user=''), 429

            c = get_db()
            row = c.execute("SELECT * FROM users WHERE username=?", (uname,)).fetchone()
            if row and check_password_hash(row['password_hash'], pw):
                login_user(User(row), remember=True)
                recalc_obligation_status(row['id'])
                send_due_notifications(row['id'])
                process_interest(row['id']) # <-- AUTOMATIC INTEREST GENERATOR
                # Opportunistic prune; keys only need to outlive a retry window.
                get_db().execute(
                    "DELETE FROM idempotency_keys WHERE created_at < datetime('now','-7 days')")
                reset_rate_limit('login', ident)
                return redirect(url_for('dashboard'))
            # Generic on purpose: never distinguish an unknown user from a
            # wrong password.
            flash('Invalid username or password.', 'error')

        elif action == 'register':
            uname = request.form.get('username','').strip()
            email = request.form.get('email','').strip().lower()
            pw    = request.form.get('password','')

            fn    = request.form.get('first_name','').strip()
            ln    = request.form.get('last_name','').strip()
            dname = f"{fn} {ln}".strip() if fn or ln else uname

            pin   = request.form.get('setup_pin','').strip()

            def reg_failed():
                # Send back what was typed, so one wrong value does not cost
                # three steps of typing. Never the password, PIN or answer.
                session['reg_form'] = {k: request.form.get(k, '').strip()[:120] for k in
                                       ('first_name', 'middle_name', 'last_name', 'username', 'email')}
                return redirect(url_for('auth', mode='register'))

            # Usernames end up in HTML and in data attributes. Restricting the
            # charset removes the whole class of injection rather than relying
            # on every future output site escaping correctly (spec 4.6).
            if not re.fullmatch(r'[A-Za-z0-9_.\-]{3,32}', uname):
                flash('Username may use letters, numbers, dot, underscore and hyphen '
                      '(3-32 characters).', 'error')
                return reg_failed()

            if not email or '@' not in email:
                flash('Please provide a valid email address.', 'error')
                return reg_failed()

            if len(pw) < 6:
                flash('Password must be at least 6 characters.', 'error')
                return reg_failed()
            if pin and (len(pin) < 6 or not pin.isdigit()):
                flash('PIN must be at least 6 digits (numbers only).', 'error')
                return reg_failed()

            try:
                pin_hash = generate_password_hash(pin) if pin else None
                q = request.form.get('recovery_question', '').strip()
                a = request.form.get('recovery_answer', '').strip().lower()
                a_hash = generate_password_hash(a) if a else None
                c = get_db()
                # Check first if email is taken
                existing = c.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
                if existing:
                    flash('Email address is already in use.', 'error')
                    return reg_failed()

                c.execute("INSERT INTO users(username,email,password_hash,display_name,pin_hash,recovery_question,recovery_answer_hash,created_at) VALUES(?,?,?,?,?,?,?,?)",
                          (uname, email, generate_password_hash(pw), dname, pin_hash, q, a_hash,
                           datetime.utcnow().strftime(db_module.STAMP)))   # UTC, shown through ph_clock
                uid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
                today_str = ph_today().isoformat()
                for i, (name, color, rate, freq) in enumerate(DEFAULT_ACCOUNTS):
                    c.execute("INSERT INTO accounts(user_id,name,color,interest_rate,interest_freq,sort_order,last_interest_date) VALUES(?,?,?,?,?,?,?)",
                              (uid, name, color, rate, freq, i, today_str))
                flash('Account created! Please log in.', 'success')
                return redirect(url_for('auth', mode='login'))
            except sqlite3.IntegrityError:
                flash('Username already taken.', 'error')
                return reg_failed()

        elif action == 'pin_login':
            uname = request.form.get('username','').strip()
            pin   = request.form.get('pin','')
            is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

            # A six-digit PIN with unlimited attempts is not a secret.
            if not rate_limit('pin', uname, 5, 900):
                msg = 'Too many PIN attempts. Please wait 15 minutes.'
                if is_ajax:
                    return jsonify({'ok': False, 'error': msg}), 429
                flash(msg, 'pin_error')
                return render_template('auth.html', mode=mode, last_user=uname), 429

            c = get_db()
            row = c.execute("SELECT * FROM users WHERE username=?", (uname,)).fetchone()

            # FIX: Siguraduhing may laman ang 'pin_hash' bago i-verify para hindi mag-Internal Server Error!
            if row and row['pin_hash'] and check_password_hash(row['pin_hash'], pin):
                login_user(User(row), remember=True)
                recalc_obligation_status(row['id'])
                send_due_notifications(row['id'])
                process_interest(row['id'])
                reset_rate_limit('pin', uname)
                if is_ajax:
                    return jsonify({'ok': True, 'redirect': url_for('dashboard')})
                return redirect(url_for('dashboard'))

            if is_ajax:
                return jsonify({'ok': False, 'error': 'Incorrect PIN.'})

            flash('Incorrect PIN or no PIN set for this account.', 'pin_error')

    # Which name the PIN keypad should greet. Only a failed PIN attempt comes
    # back to the keypad. A failed PASSWORD login used to pass the typed name
    # here as well, which opened the keypad saying "Hi, <name>!" for a wrong
    # password -- and for an account that had just been deleted.
    if request.method == 'POST':
        last_user_tried = request.form.get('username', '') if request.form.get('action') == 'pin_login' else ''
    else:
        last_user_tried = request.args.get('user', '')
    reg_form = session.pop('reg_form', None) or {}

    # 🚨 TURBO.JS FIX: Kapag form submission (POST) at umabot dito (ibig sabihin may error gaya ng wrong password/PIN),
    # kailangang ibato ang HTTP 422 para i-render agad ng Turbo ang error message nang hindi kailangan ng refresh!
    if request.method == 'POST':
        return render_template('auth.html', mode=mode, last_user=last_user_tried, reg=reg_form), 422

    return render_template('auth.html', mode=mode, last_user=last_user_tried, reg=reg_form)

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('auth'))

@app.route('/account/delete', methods=['POST'])
@login_required
def delete_own_account():
    """Permanently delete the signed-in user and everything they own.

    Asks for the password and the word DELETE: a stolen unlocked phone or a
    mis-tap must not be able to erase someone's financial history."""
    uid = current_user.id
    if not rate_limit('delete_account', uid, 5, 900):
        flash('Too many attempts. Please wait 15 minutes.', 'error')
        return redirect(url_for('settings')), 429
    c = get_db()
    row = c.execute("SELECT password_hash FROM users WHERE id=?", (uid,)).fetchone()
    if (request.form.get('confirm_text') or '').strip() != 'DELETE':
        flash('Type DELETE to confirm.', 'error')
        return redirect(url_for('settings'))
    if not row or not check_password_hash(row['password_hash'], request.form.get('password') or ''):
        flash('Incorrect password. Your account was not deleted.', 'error')
        return redirect(url_for('settings'))

    # Every table with a user_id column, found at run time, so a table added
    # later cannot be forgotten here. Names come from sqlite_master, not input.
    tables = [t for (t,) in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        if 'user_id' in {r[1] for r in c.execute(f'PRAGMA table_info("{t}")').fetchall()}]
    for t in tables:
        c.execute(f'DELETE FROM "{t}" WHERE user_id=?', (uid,))
    c.execute("DELETE FROM users WHERE id=?", (uid,))
    app.logger.info("user %s deleted their account (%d tables cleared)", uid, len(tables))

    logout_user()
    session.clear()
    flash('Your account and all of its data have been deleted.', 'success')
    return redirect(url_for('auth', deleted=1))

@app.route('/complete_onboarding', methods=['POST'])
@login_required
def complete_onboarding():
    c = get_db()
    c.execute("UPDATE users SET onboarded=1 WHERE id=?", (current_user.id,))
    return jsonify({'ok': True})

@app.route('/reset_onboarding', methods=['POST'])
@login_required
def reset_onboarding():
    c = get_db()
    c.execute("UPDATE users SET onboarded=0 WHERE id=?",(current_user.id,))
    # Redirect sa dashboard para makita ang tutorial overlay!
    return redirect(url_for('dashboard'))

@app.route('/set_theme', methods=['POST'])
@login_required
def set_theme():
    theme = request.json.get('theme','light')
    c = get_db()
    c.execute("UPDATE users SET theme=? WHERE id=?", (theme, current_user.id))
    return jsonify({'ok': True})

# ── DASHBOARD & ACCOUNTS ──────────────────────────────────────────────────────
@app.route('/dashboard')
@login_required
def dashboard():
    c = get_db()
    accounts  = c.execute(
        "SELECT * FROM accounts WHERE user_id=? ORDER BY sort_order,id",
        (current_user.id,)).fetchall()
    recv_rows = c.execute("SELECT * FROM obligations WHERE user_id=? AND type='RECEIVABLE'", (current_user.id,)).fetchall()
    recv = 0
    for r in recv_rows:
        if r['schedule_type'] == 'Continuous':
            if r['status'] == 'Pending': recv += r['amount']
        else:
            bal = (r['total_amount'] or r['amount']) - (r['amount_paid'] or 0)
            if bal > 0: recv += bal

    # ── SAKTONG COMPUTATION NG SAVINGS KAGAYA SA ANALYTICS ──
    start_row = c.execute("SELECT COALESCE(SUM(starting_amount),0) FROM goals WHERE user_id=? AND goal_type='SAVINGS'", (current_user.id,)).fetchone()
    start_savings = start_row[0] if start_row else 0

    raw_tx = c.execute("SELECT amount, note FROM transactions WHERE user_id=? AND (category='Savings / Investment' OR (category='Transfer' AND note LIKE 'Added to goal:%')) AND type='EXPENSE'", (current_user.id,)).fetchall()
    tx_savings_total = sum(t['amount'] for t in raw_tx)

    # Hahanapin dito yung 45k mo sa Obligations
    ob_savings = c.execute("SELECT name as note, amount_paid FROM obligations WHERE user_id=? AND category='Savings / Investment' AND amount_paid > 0", (current_user.id,)).fetchall()

    ob_savings_total = 0
    for ob in ob_savings:
        tx_total = sum([t['amount'] for t in raw_tx if t['note'] == ob['note']])
        initial_paid = ob['amount_paid'] - tx_total
        if initial_paid > 0:
            ob_savings_total += initial_paid

    total_savings = start_savings + tx_savings_total + ob_savings_total
    # ───────────────────────────────────────────────────────────

    recent_tx = c.execute(
        "SELECT t.*, a.name as acct_name, "
        "t.date as short_date "
        "FROM transactions t JOIN accounts a ON t.account_id=a.id "
        "WHERE t.user_id=? ORDER BY t.date DESC LIMIT 5",
        (current_user.id,)).fetchall()
    mstr      = ph_today().strftime('%Y-%m')
    budgets   = c.execute(
        "SELECT * FROM budgets WHERE user_id=? AND month=?",
        (current_user.id, mstr)).fetchall()
    cat_spend = c.execute(
        "SELECT category, SUM(amount) as total FROM transactions "
        "WHERE user_id=? AND type='EXPENSE' AND category != ? "
        "AND strftime('%Y-%m',date)=? GROUP BY category",
        (current_user.id, ADJUSTMENT_CATEGORY, mstr)).fetchall()

    visible    = [a for a in accounts if a['is_visible']]
    total_cash = sum(a['balance'] for a in visible)
    spend_map  = {r['category']: r['total'] for r in cat_spend}
    budget_data = [{
        'name':   b['category'],
        'budget': b['amount'],
        'spent':  spend_map.get(b['category'], 0),
        'pct':    min(int(spend_map.get(b['category'],0) / b['amount'] * 100), 100) if b['amount'] else 0
    } for b in budgets]

    now = ph_now()
    first = ((current_user.display_name or '').split() or [current_user.username])[0]
    return render_template('dashboard.html',
        greet_name=first, greet_text=greeting_for(now.hour),
        greet_date=now.strftime('%A, %B ') + str(now.day),
        account_presets=ACCOUNT_PRESET_GROUPS, rates_as_of=RATES_AS_OF,
        accounts=accounts, cards=card_views(c, accounts, ph_today()),
        total_cash=total_cash,
        total_expected=total_cash + recv,
        total_savings=total_savings,
        receivables_total=recv,
        recent_tx=recent_tx, budget_data=budget_data,
        onboarded=current_user.onboarded)

@app.route('/edit_account/<int:aid>', methods=['POST'])
@login_required
def edit_account(aid):
    color = clean_color(request.form.get('color'))
    rate = money(request.form.get('interest_rate'), maximum=1000)  # percent p.a.
    freq = clean_freq(request.form.get('interest_freq'))
    c = get_db()
    acct = owned_row(c, 'accounts', aid, current_user.id)
    if is_card(acct):
        # A card earns no interest, and its type never changes here.
        limit = money(request.form.get('credit_limit'))
        if limit <= 0:
            limit = acct['credit_limit']
            flash('Enter a credit limit greater than zero.', 'error')
        c.execute("UPDATE accounts SET color=?, credit_limit=?, statement_day=?, due_day=?, "
                  "interest_rate=0, interest_freq='None' WHERE id=? AND user_id=?",
                  (color, limit, card_day(request.form.get('statement_day')),
                   card_day(request.form.get('due_day')), aid, current_user.id))
        return redirect(url_for('dashboard'))
    c.execute("UPDATE accounts SET color=?, interest_rate=?, interest_freq=? WHERE id=? AND user_id=?",
              (color, rate, freq, aid, current_user.id))
    return redirect(url_for('dashboard'))

@app.route('/reorder_accounts', methods=['POST'])
@login_required
def reorder_accounts():
    order = request.json.get('order', [])
    c = get_db()
    for i, aid in enumerate(order):
        c.execute("UPDATE accounts SET sort_order=? WHERE id=? AND user_id=?", (i, aid, current_user.id))
    return jsonify({'ok': True})

@app.route('/toggle_account/<int:aid>', methods=['POST'])
@login_required
def toggle_account(aid):
    c = get_db()
    c.execute("UPDATE accounts SET is_visible=1-is_visible WHERE id=? AND user_id=?", (aid, current_user.id))
    return redirect(request.referrer or url_for('dashboard'))

@app.route('/delete_account/<int:aid>', methods=['POST'])
@login_required
def delete_account(aid):
    c = get_db()
    a = c.execute("SELECT * FROM accounts WHERE id=? AND user_id=?", (aid, current_user.id)).fetchone()
    if not a:
        flash('Account not found.', 'error')
        return redirect(url_for('dashboard'))

    if abs(float(a['balance'])) >= 0.01 and is_card(a):
        cur, bal = current_user.currency, float(a['balance'])
        if bal < 0:
            flash(f'Cannot delete: you still owe {cur}{-bal:,.2f} on this card. Pay it off first.', 'error')
        else:
            flash(f'Cannot delete: this card is overpaid by {cur}{bal:,.2f}. Use that up first.', 'error')
        return redirect(url_for('dashboard'))

    # Deleting an account deletes its transactions. A card is at zero after
    # every payment, so that would erase real purchases from History, budgets
    # and reports while the money that paid for them stays gone from the bank.
    # Payments into the card, its opening debt and adjustments are not spending,
    # so a card that only ever held those can still go.
    if is_card(a) and c.execute(
            "SELECT 1 FROM transactions WHERE account_id=? AND user_id=? "
            f"AND category NOT IN ({NOT_SPENDING_MARKS}) LIMIT 1",
            (aid, current_user.id) + tuple(NOT_SPENDING)).fetchone():
        flash('This card has purchases in your history, so it cannot be deleted. '
              'Hide it instead to keep your reports correct.', 'error')
        return redirect(url_for('dashboard'))

    if abs(float(a['balance'])) >= 0.01:
        flash(f'Cannot delete — account balance is {current_user.currency}{a["balance"]:,.2f}. Clear balance first.', 'error')
        return redirect(url_for('dashboard'))

    # One transaction: never leave transactions pointing at a deleted account.
    # Orphans disappear from History (which JOINs accounts) but still count in
    # analytics aggregates, so the two views silently disagree.
    n = c.execute("SELECT COUNT(*) FROM transactions WHERE account_id=? AND user_id=?",
                  (aid, current_user.id)).fetchone()[0]
    c.execute("DELETE FROM transactions WHERE account_id=? AND user_id=?", (aid, current_user.id))
    c.execute("DELETE FROM accounts WHERE id=? AND user_id=?", (aid, current_user.id))

    if n:
        flash(f'Account deleted along with {n} transaction(s).', 'success')
    else:
        flash('Account deleted successfully.', 'success')
    return redirect(url_for('dashboard'))

def _card_balance_words(cur, bal):
    """A card's stored balance in words. It is negative while money is owed,
    so it is never printed raw."""
    return f"{cur}{bal:,.2f} overpaid" if bal >= 0.005 else f"{cur}{abs(bal):,.2f} owed"


@app.route('/fix_balance/<int:aid>', methods=['POST'])
@login_required
def fix_balance(aid):
    """Bring the app's balance to the real one. The difference is recorded
    as one adjustment row (ADJUSTMENT_CATEGORY): it explains the change in History, can
    be deleted there to undo it, and is neither income nor spending."""
    # Refused, not clamped. money() alone would turn "-50" or junk into 0 and
    # a 13-digit typo into the maximum, and this route would then "fix" the
    # account to that. -1 marks anything that is not a usable amount.
    actual = money(request.form.get('actual_balance'), default=-1.0, minimum=-1.0,
                   maximum=MAX_MONEY * 2)
    c = get_db()
    # Take the write lock before reading the balance. Two taps on Save would
    # otherwise both read the old balance and both apply the difference.
    if not c.in_transaction:
        c.execute("BEGIN IMMEDIATE")
    acct = owned_row(c, 'accounts', aid, current_user.id)
    if not acct:
        flash('Account not found.', 'error')
        return redirect(url_for('dashboard'))
    if actual < 0 or actual > MAX_MONEY:
        flash('Enter the real amount as a number, zero or more.', 'error')
        return redirect(url_for('dashboard'))

    card = is_card(acct)
    current = float(acct['balance'] or 0)
    # A card is asked for what is owed; it is stored as a negative balance.
    target = round(-actual if card else actual, 2)
    diff = round(target - current, 2)
    if abs(diff) < 0.005:
        flash('Balance already matches.', 'info')
        return redirect(url_for('dashboard'))

    cur = current_user.currency
    if card:
        note = (f"Card balance fixed from {_card_balance_words(cur, current)} "
                f"to {_card_balance_words(cur, target)}")
        now_words = _card_balance_words(cur, target)
    else:
        note = f"Balance fixed from {cur}{current:,.2f} to {cur}{target:,.2f}"
        now_words = f"{cur}{target:,.2f}"
    c.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) "
              "VALUES(?,?,?,?,?,?,?,?)",
              (current_user.id, acct['id'], 'INCOME' if diff > 0 else 'EXPENSE', abs(diff),
               ADJUSTMENT_CATEGORY, note, '{}', ph_now().strftime('%Y-%m-%d %H:%M:%S')))
    # Added, never overwritten with the typed number: whatever else moved the
    # balance is kept. No spend_alerts: nothing was spent.
    c.execute("UPDATE accounts SET balance=balance+? WHERE id=? AND user_id=?",
              (diff, acct['id'], current_user.id))
    flash(f"Balance fixed. {acct['name']} is now {now_words}.", 'success')
    return redirect(url_for('dashboard'))


@app.route('/add_account', methods=['POST'])
@login_required
def add_account():
    name  = request.form.get('name','').strip()
    if not name or len(name) > 40:
        flash('Account name is required (max 40 characters).', 'error')
        return redirect(url_for('dashboard'))
    color = clean_color(request.form.get('color'))
    rate = money(request.form.get('interest_rate'), maximum=1000)  # percent p.a.
    freq = clean_freq(request.form.get('interest_freq'))
    today_str = ph_today().isoformat()
    c = get_db()
    mo = c.execute("SELECT COALESCE(MAX(sort_order),0) FROM accounts WHERE user_id=?",
                   (current_user.id,)).fetchone()[0]

    if request.form.get('account_type') == CARD:
        # money() turns NaN, Infinity and negatives into 0, which is refused.
        limit = money(request.form.get('credit_limit'))
        if limit <= 0:
            flash('Enter a credit limit greater than zero.', 'error')
            return redirect(url_for('dashboard'))
        owed = round(money(request.form.get('opening_owed')), 2)
        aid = c.execute(
            "INSERT INTO accounts(user_id,name,color,balance,interest_rate,interest_freq,sort_order,"
            "last_interest_date,account_type,credit_limit,statement_day,due_day) "
            "VALUES(?,?,?,?,0,'None',?,?,?,?,?,?)",
            (current_user.id, name, color, -owed, mo+1, today_str, CARD, limit,
             card_day(request.form.get('statement_day')),
             card_day(request.form.get('due_day')))).lastrowid
        if owed > 0:
            # The mirror of a 'Starting Balance' income on a normal account:
            # it explains the balance in History without counting as spending
            # (reports leave this category out), and deleting it reverses it.
            c.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) "
                      "VALUES(?,?,?,?,?,?,?,?)",
                      (current_user.id, aid, 'EXPENSE', owed, 'Starting Balance',
                       'Amount owed when the card was added', '{}',
                       ph_now().strftime('%Y-%m-%d %H:%M:%S')))
        return redirect(url_for('dashboard'))

    c.execute("INSERT INTO accounts(user_id,name,color,interest_rate,interest_freq,sort_order,last_interest_date) VALUES(?,?,?,?,?,?,?)",
              (current_user.id, name, color, rate, freq, mo+1, today_str))
    return redirect(url_for('dashboard'))

# ── RECORD ────────────────────────────────────────────────────────────────────
def back_to_record():
    """After a rejected record, return to the form the user was on.

    Pay Now, Settle Up and Pay Card open /record with the amount and the bill
    in the query string. A rejection used to redirect to a bare /record, which
    dropped the link to the bill: typing the amount again there saved a plain
    expense that paid nothing off. Only the query string is reused, and only
    when the referrer is this app's own /record page."""
    ref = urlsplit(request.referrer or '')
    if ref.query and ref.path == url_for('record') and ref.netloc == request.host:
        return redirect(url_for('record') + '?' + ref.query)
    return redirect(url_for('record'))


@app.route('/record', methods=['GET','POST'])
@login_required
def record():
    # ── BAGO: Kunin ang huling Salary breakdown para makaabang sa UI ──
    last_salary_bd = {}
    c = get_db()
    last_s = c.execute(
        "SELECT breakdown FROM transactions WHERE user_id=? AND category='Salary' "
        "ORDER BY date DESC LIMIT 1", (current_user.id,)).fetchone()
    if last_s and last_s['breakdown']:
        try:
            last_salary_bd = json.loads(last_s['breakdown'])
        except (ValueError, TypeError):
            app.logger.warning("transaction has an unparseable salary breakdown")

    prefill = {
        'amount':        request.args.get('amount',''),
        'category':      request.args.get('category','Bills & Utilities'),
        'note':          request.args.get('note',''),
        'obligation_id': request.args.get('obligation_id',''),
        'goal_id':       request.args.get('goal_id',''),
        'type':          request.args.get('type','EXPENSE'),
        'salary_template': last_salary_bd,
        'to_account_id': '', 'to_account_name': '', 'to_is_card': False,
    }
    if is_reserved_category(prefill['category']):
        prefill['category'] = 'Bills & Utilities'
    # Bills' "Pay Card" link: a transfer INTO this account. Only one of the
    # user's own accounts is ever selected, or named on the page.
    pay_to = owned_row(c, 'accounts', request.args.get('to_account_id'), current_user.id)
    if pay_to:
        prefill.update(to_account_id=pay_to['id'], to_account_name=pay_to['name'],
                       to_is_card=is_card(pay_to))
    if request.method == 'POST':
        # Consume the idempotency token FIRST, before any balance is read.
        # The insert and the money mutation share one transaction, so a
        # failure rolls both back together.
        idem = (request.form.get('_idem') or '').strip()
        if idem:
            try:
                get_db().execute(
                    "INSERT INTO idempotency_keys(key, user_id, endpoint) VALUES(?,?,?)",
                    (idem, current_user.id, 'record'))
            except sqlite3.IntegrityError:
                return redirect(url_for('dashboard'))

        aid    = request.form.get('account_id')
        to_aid = request.form.get('to_account_id')
        ttype  = request.form.get('type','EXPENSE')

        # These were guarded by try/except around float(), which catches
        # ValueError -- but float('nan') SUCCEEDS. `balance - nan` stores NULL,
        # permanently corrupting the account, and the amount field is type=text
        # so a user could type it. money() rejects NaN and Infinity.
        amount = money(request.form.get('amount'))
        fee = money(request.form.get('convenience_fee'))

        cat    = request.form.get('category','Others')
        note   = request.form.get('note','').strip()
        ob_id  = request.form.get('obligation_id')
        goal_id = request.form.get('goal_id')
        # record.html has always rendered this radio; app.py never read it,
        # so 'Spend / Withdraw' ran the add path and grew the goal (bug 3.3).
        goal_action = request.form.get('goal_action', 'add')

        if cat == 'Others':
            cat = request.form.get('other_category_text','Others').strip() or 'Others'
        # Only Fix Balance writes this category: reports leave it out, so a
        # purchase filed under it by hand would vanish from spending.
        if is_reserved_category(cat):
            flash(RESERVED_CATEGORY_MSG, 'error')
            return back_to_record()

        bd = {}
        if cat == 'Salary':
            add_names   = request.form.getlist('add_name[]')
            add_amounts = request.form.getlist('add_amount[]')
            ded_names   = request.form.getlist('ded_name[]')
            ded_amounts = request.form.getlist('ded_amount[]')
            bd = {
                'additions':  {n.strip(): money(a) for n, a in zip(add_names, add_amounts) if n.strip() and a},
                'deductions': {n.strip(): money(a) for n, a in zip(ded_names, ded_amounts) if n.strip() and a},
            }

        c = get_db()
        # ── 1. LOGIC PARA SA TRANSFER ──
        if ttype == 'TRANSFER':
            if not to_aid or aid == to_aid:
                flash('Invalid transfer accounts.', 'error')
                return back_to_record()

            acct_bal = owned_row(c, 'accounts', aid, current_user.id)
            to_acct = owned_row(c, 'accounts', to_aid, current_user.id)
            if not acct_bal or not to_acct:
                flash('Select one of your own accounts.', 'error')
                return back_to_record()

            # Before the balance check: an overpaid card has a positive
            # balance and would otherwise pass it. Covers goal funding and
            # goal withdrawals too, which are transfers with a goal_id.
            if is_card(acct_bal):
                flash(CARD_SOURCE_MSG, 'error')
                return back_to_record()

            # What the bank charged to move the money (InstaPay, ATM). It
            # leaves the source on top of the amount; the destination gets
            # the amount only. A goal transfer has no fee field, so a posted
            # one is ignored there. money() turns NaN, a negative or junk
            # into 0, which is simply "no fee".
            transfer_fee = 0.0 if goal_id else round(money(request.form.get('transfer_fee')), 2)

            # Whole centavos: 100.10 + 0.20 is 100.30000000000001, which would
            # refuse a transfer that empties the account exactly.
            if round(acct_bal['balance'], 2) < round(amount + transfer_fee, 2):
                flash('Insufficient balance for the transfer and its fee.' if transfer_fee > 0
                      else 'Insufficient balance for transfer.', 'error')
                return redirect(url_for('record'))

            ph_time = record_time()

            # BAGO: KUNG MAY GOAL_ID, GAWING TRANSFER ANG CATEGORY PARA HINDI MASIRA ANG EXPENSE CHARTS
            if goal_id:
                # Kung walang note na nilagay ang user, lalagyan natin ng default
                final_note = note if note else "Goal Fund"
                if goal_action == 'withdraw':
                    exp_note = f"Withdrawn from goal: {final_note}"
                    inc_note = f"Goal withdrawal to {to_acct['name']}"
                else:
                    exp_note = f"Added to goal: {final_note}"
                    inc_note = f"Goal fund from {acct_bal['name']}"

                c.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) VALUES(?,?,?,?,?,?,?,?)",
                          (current_user.id, aid, 'EXPENSE', amount, 'Transfer', exp_note, '{}', ph_time))
                c.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) VALUES(?,?,?,?,?,?,?,?)",
                          (current_user.id, to_aid, 'INCOME', amount, 'Transfer', inc_note, '{}', ph_time))
            else:
                if is_card(to_acct):
                    # Paying a card. Still category 'Transfer' on both legs:
                    # the purchases were counted as spending when they were
                    # made, so the payment must not count again.
                    tail = f': {note}' if note else ''
                    exp_note = f'Card payment to {to_acct["name"]}{tail}'
                    inc_note = f'Card payment from {acct_bal["name"]}{tail}'
                else:
                    exp_note = f'To {to_acct["name"]}: {note}'
                    inc_note = f'From {acct_bal["name"]}: {note}'
                c.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) VALUES(?,?,?,?,?,?,?,?)",
                          (current_user.id, aid, 'EXPENSE', amount, 'Transfer', exp_note, '{}', ph_time))
                c.execute("INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) VALUES(?,?,?,?,?,?,?,?)",
                          (current_user.id, to_aid, 'INCOME', amount, 'Transfer', inc_note, '{}', ph_time))

            # I-update ang Account Balances
            c.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (amount, aid))
            c.execute("UPDATE accounts SET balance=balance+? WHERE id=?", (amount, to_aid))

            # The fee is its own EXPENSE row, not folded into the transfer leg:
            # 'Transfer' rows are left out of spending everywhere, and a fee
            # is spending. Deleting the row in History refunds it through
            # delete_transaction like any other expense.
            fee_tx_id = None
            if transfer_fee > 0:
                fee_tx_id = c.execute(
                    "INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date) VALUES(?,?,?,?,?,?,?,?)",
                    (current_user.id, aid, 'EXPENSE', transfer_fee, FEES_CATEGORY,
                     f'Transfer fee: {acct_bal["name"]} to {to_acct["name"]}', '{}', ph_time)).lastrowid
                c.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (transfer_fee, aid))

            # I-update din ang Goal
            goal_achieved_info = None
            if goal_id:
                if goal_action == 'withdraw':
                    c.execute("UPDATE goals SET current_amount=MAX(0, current_amount-?) "
                              "WHERE id=? AND user_id=?", (amount, goal_id, current_user.id))
                    c.execute("UPDATE goals SET status='Active' "
                              "WHERE id=? AND user_id=? AND current_amount < target_amount",
                              (goal_id, current_user.id))
                else:
                    c.execute("UPDATE goals SET current_amount=current_amount+? WHERE id=? AND user_id=?", (amount, goal_id, current_user.id))
                    g = c.execute("SELECT * FROM goals WHERE id=? AND user_id=?",
                                  (goal_id, current_user.id)).fetchone()
                    if g and g['current_amount'] >= g['target_amount']:
                        c.execute("UPDATE goals SET status='Achieved' WHERE id=?", (goal_id,))
                        goal_achieved_info = g

            spend_alerts(c, current_user.preferences, acct_bal, acct_bal['balance'], amount)
            if fee_tx_id:
                # Second call starts where the first ended, so the low-balance
                # crossing is reported once whichever part crossed it, and the
                # fee is checked against a 'Fees & Charges' budget.
                spend_alerts(c, current_user.preferences, acct_bal,
                             acct_bal['balance'] - amount, transfer_fee,
                             FEES_CATEGORY, ph_time, fee_tx_id)

            # The Goal Achieved toggle was saved but never read.
            if goal_achieved_info and current_user.preferences.get('notif_goalmet', True):
                notify(current_user.id, f"🎉 Goal Achieved: {goal_achieved_info['name']}", f"You've reached {current_user.currency}{goal_achieved_info['target_amount']:,.0f}!", 'success', cursor=c, category='goals')
            else:
                flash('Fund transfer successful.', 'success')

            return redirect(url_for('dashboard'))

        # ── 2. LOGIC PARA SA NORMAL INCOME/EXPENSE ──
        total_record_amount = amount
        acct_before = owned_row(c, 'accounts', aid, current_user.id)
        if not acct_before:
            flash('Select one of your own accounts.', 'error')
            return back_to_record()
        # No 'else 0' fallback: that silently treated a missing account as
        # zero-balance and carried on.
        bal_before = acct_before['balance']

        if ttype == 'EXPENSE':
            total_record_amount = amount + fee
            if is_card(acct_before):
                # A card spends against its limit, not its balance. Compared
                # in whole centavos: -0.1 - 0.2 is not exactly -0.3.
                owed_after = round(-bal_before + total_record_amount, 2)
                if owed_after > round(float(acct_before['credit_limit'] or 0), 2):
                    flash(NO_CREDIT_MSG, 'error')
                    return back_to_record()
            elif bal_before < total_record_amount:
                flash('Insufficient balance including convenience fees.', 'error')
                return back_to_record()

        if fee > 0 and ttype == 'EXPENSE':
            bd['fees'] = {'Convenience Fee': fee}

        ph_time = record_time()

        # Backdate the transaction to the period it settles, so it lands in
        # the correct analytics month. Never move a payment into the future.
        ob = None
        if ob_id:
            row = owned_row(c, 'obligations', ob_id, current_user.id)
            ob = dict(row) if row else None
            # Not on a credit card: the charge happens today, and dating it
            # back put it before the cut-off, on a statement that had closed.
            if ob and not is_card(acct_before):
                target = schedule.next_due_date(ob, ph_today())
                if target and target <= ph_today():
                    clock = ph_now().strftime('%H:%M:%S')
                    ph_time = f"{target.isoformat()} {clock}"

        tx_id = c.execute(
            "INSERT INTO transactions(user_id,account_id,type,amount,category,note,breakdown,date,obligation_id) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (current_user.id, aid, ttype, total_record_amount, cat, note,
             json.dumps(bd), ph_time, int(ob_id) if ob_id and ob else None)).lastrowid

        if ttype == 'INCOME':
            c.execute("UPDATE accounts SET balance=balance+? WHERE id=?", (amount, aid))
        else:
            c.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (total_record_amount, aid))
            spend_alerts(c, current_user.preferences, acct_before, bal_before,
                         total_record_amount, cat, ph_time, tx_id, scheduled=bool(ob))

        # KUNG ITO AY GALING SA OBLIGATION / BILL (Hindi muna iha-hardcode ang status)
        if ob_id and ob:
            c.execute("UPDATE obligations SET amount_paid=COALESCE(amount_paid, 0)+? WHERE id=?", (amount, ob_id))

        # Recalculate only. A payment must not trigger the daily notification
        # sweep -- and must not be blocked by it either, which was bug 3.1.
        recalc_obligation_status(current_user.id)

        return redirect(url_for('dashboard'))

    c = get_db()
    # A hidden card still falls due: when Pay Card points at one, show it.
    accounts = c.execute("SELECT * FROM accounts WHERE user_id=? AND (is_visible=1 OR id=?) ORDER BY sort_order",
                         (current_user.id, prefill['to_account_id'] or 0)).fetchall()
    return render_template('record.html', accounts=accounts,
        cards=card_views(c, accounts, ph_today()),
        idem_token=secrets.token_urlsafe(16),
        expense_cats=get_cats(current_user.id,'EXPENSE'),
        income_cats=get_cats(current_user.id,'INCOME'), prefill=prefill)

# ── OBLIGATIONS ───────────────────────────────────────────────────────────────
@app.route('/obligations')
@login_required
def obligations():
    today = ph_today()
    # Status depends on the date (back to Active N days before due), so it
    # is recalculated on every visit, not only at login or after a payment.
    recalc_obligation_status(current_user.id)
    c = get_db()
    obs = c.execute(
        "SELECT * FROM obligations WHERE user_id=? ORDER BY sort_order,id",
        (current_user.id,)).fetchall()

    # Payment history per obligation, from transactions.obligation_id (linked
    # since Phase 1). Scoped by user_id: an obligation id alone is not enough.
    history = {}
    for t in c.execute(
            "SELECT t.obligation_id, t.amount, t.breakdown, t.date, a.name AS acct "
            "FROM transactions t LEFT JOIN accounts a ON a.id = t.account_id "
            "WHERE t.user_id=? AND t.obligation_id IS NOT NULL "
            "ORDER BY t.date DESC, t.id DESC", (current_user.id,)).fetchall():
        try:
            fee = float(sum((json.loads(t['breakdown'] or '{}').get('fees') or {}).values()))
        except (ValueError, TypeError, AttributeError):
            fee = 0.0
        try:
            when = date.fromisoformat(str(t['date'])[:10]).strftime('%b %d, %Y')
        except (ValueError, TypeError):
            when = str(t['date'] or '')[:10]
        history.setdefault(t['obligation_id'], []).append({
            'date_display': when, 'acct': t['acct'] or '—',
            # amount_paid grows by the payment without its convenience fee
            'amount': round(float(t['amount'] or 0) - fee, 2), 'fee': fee})

    def enrich(ob):
        d = dict(ob)
        paid = float(d.get('amount_paid') or 0)
        # One rule, in schedule.status_for: recurring items are Completed
        # while paid up and back in Active N days before the next due date.
        d['is_completed'] = d.get('status') in ('Paid', 'Collected')

        links = history.get(d['id'], [])
        d['history'] = links[:12]
        linked_total = sum(h['amount'] for h in links)
        # Payments from before Phase 1 were never linked to a transaction.
        d['earlier_paid'] = round(paid - linked_total, 2) if paid - linked_total > 0.009 else 0.0

        # Default Fallbacks
        d['due_status'] = 'ok'
        d['due_display'] = '—'

        # How far behind this actually is. Paying once advances the due date
        # by one period, which can still be in the past -- without this the
        # page can only say "Pending" and the user cannot tell whether the app
        # is broken or they simply owe more than one period.
        d['periods_behind'] = schedule.periods_overdue(d, today)
        d['catchup_amount'] = schedule.catchup_amount(d, today)
        d['period_noun'] = schedule.PERIOD_LABELS.get(
            d.get('frequency') or 'Monthly', 'periods')

        # 1. EXACT DATE
        if ob['schedule_type'] == 'Exact Date':
            if ob['due_date']:
                try:
                    due = date.fromisoformat(ob['due_date'])
                    d['due_display'] = due.strftime('%b %d, %Y')
                    if ob['status'] == 'Pending':
                        diff = (due - today).days
                        d['due_status'] = 'overdue' if diff < 0 else 'today' if diff == 0 else 'soon' if diff <= 3 else 'ok'
                except (ValueError, TypeError):
                    app.logger.warning("obligation %s has an unparseable due_date: %r",
                                       ob['id'], ob['due_date'])

        # 2/3. RECURRING -- dates and counts come from schedule.py, the single
        # source of truth. This was a third copy of that arithmetic, and it
        # ignored both the rebase columns and the centavo tolerance.
        elif ob['schedule_type'] in ('Installment', 'Continuous'):
            per = schedule.period_amount(d)
            n = schedule.periods_elapsed(d, today)
            nxt = schedule.next_due_date(d, today)
            if ob['schedule_type'] == 'Installment':
                dur = int(d.get('duration') or 1)
                d['per_month'] = per
                d['months_paid'] = min(n, dur)
                d['months_left'] = max(dur - n, 0)
                d['total_amount_display'] = float(d.get('total_amount') or d.get('amount') or 0)
            else:
                d['period_label'] = schedule.PERIOD_LABELS.get(d.get('frequency') or 'Monthly', 'periods')
                d['periods_elapsed'] = n
                d['total_tracked'] = paid
            if nxt:
                d['due_display'] = nxt.strftime('%b %d, %Y')
                if ob['status'] == 'Pending':
                    diff = (nxt - today).days
                    d['due_status'] = 'overdue' if diff < 0 else 'today' if diff == 0 else 'soon' if diff <= 3 else 'ok'
            else:
                d['due_display'] = 'Completed'
            d['schedule'] = [dict(r, due_display=r['due'].strftime('%b %d, %Y'))
                             for r in schedule.schedule_rows(d, today)]
            d['progress'], d['period_amt'] = schedule.period_progress(d, today)
            if nxt is None:
                d['progress'] = 0.0

        # Utang tools (I Owe / Owes Me only). The amounts come from
        # schedule.settle_amount -- no arithmetic here or in the template.
        d['is_utang'] = d.get('type') in PROMISE_TYPES
        d['promised_display'] = ''
        d['promise_passed'] = False
        d['settle_amount'] = 0.0
        d['show_settle'] = False
        if d['is_utang']:
            unpaid = not d['is_completed'] and d.get('status') == 'Pending'
            if d.get('promised_date'):
                try:
                    promised = date.fromisoformat(str(d['promised_date'])[:10])
                    d['promised_display'] = promised.strftime(DATE_DISPLAY)
                    d['promise_passed'] = unpaid and promised < today
                except (ValueError, TypeError):
                    app.logger.warning("obligation %s has an unparseable promised_date: %r",
                                       d['id'], d['promised_date'])
            if unpaid:
                d['settle_amount'] = schedule.settle_amount(d, today)
                # Pay Now already offers one payment of this size; a second
                # button for the same amount would only be noise.
                single = float(d.get('per_month', d.get('amount') or 0) or 0)
                d['show_settle'] = (d['settle_amount'] > 0
                                    and abs(d['settle_amount'] - single) > 0.004)

        # "Add to Calendar" is offered only where the file has something
        # to say; the route asks the same function, so the link never 404s.
        d['calendar_ok'] = _calendar_plan(d, today) is not None

        return d

    enriched = [enrich(o) for o in obs]

    # BAGO: ACTIVE AT COMPLETED FILTER
    view_status = request.args.get('status', 'active')
    if view_status == 'completed':
        filtered_enriched = [o for o in enriched if o.get('is_completed')]
    else:
        filtered_enriched = [o for o in enriched if not o.get('is_completed')]

    today2 = ph_today()
    c2 = get_db()
    planned = c2.execute(
        "SELECT * FROM planned_expenses WHERE user_id=? ORDER BY planned_date, id",
        (current_user.id,)).fetchall()

    planned_enriched = []
    for p in planned:
        pd = dict(p)
        if p['planned_date']:
            try:
                pdue = date.fromisoformat(p['planned_date'])
                diff = (pdue - today2).days
                pd['due_status'] = 'overdue' if diff < 0 else 'today' if diff == 0 else 'soon' if diff <= 3 else 'ok'
                pd['due_display'] = pdue.strftime('%b %d, %Y')
            except (ValueError, TypeError):
                app.logger.warning("planned expense %s has an unparseable date: %r",
                                   p['id'], p['planned_date'])
                pd['due_status'] = 'ok'; pd['due_display'] = '—'
        else:
            pd['due_status'] = 'ok'; pd['due_display'] = '—'
        planned_enriched.append(pd)

    # Cards with a statement balance to pay, soonest due first. Hidden cards
    # are included: hiding one from the dashboard does not move its due date.
    card_rows = c.execute(
        "SELECT * FROM accounts WHERE user_id=? AND account_type=? ORDER BY sort_order,id",
        (current_user.id, CARD)).fetchall()
    card_payments = sorted(
        (v for v in card_views(c, card_rows, today).values() if v['statement']),
        key=lambda v: v['statement']['due'])

    return render_template('obligations.html',
        card_payments=card_payments,
        bills=[o for o in filtered_enriched if o['type'] == 'BILL'],
        debts=[o for o in filtered_enriched if o['type'] == 'DEBT'],
        receivables=[o for o in filtered_enriched if o['type'] == 'RECEIVABLE'],
        planned=planned_enriched,
        today_display=today.strftime(DATE_DISPLAY),
        current_view=view_status)

# ── ADD TO CALENDAR ──
# A free reminder: the phone's own calendar does the notifying, so it works
# with web push switched off and with the app closed.
CALENDAR_HOST = 'financetrackerapp.pythonanywhere.com'


def _calendar_plan(ob, today):
    """schedule.reminder_plan(), or None for a one-time item already marked
    done. Recurring items are not filtered by status: a bill that is paid up
    for this period shows as Completed, and its next due date is exactly
    what the reminder is for."""
    if (ob.get('schedule_type') == 'Exact Date'
            and ob.get('status') in ('Paid', 'Collected')):
        return None
    return schedule.reminder_plan(ob, today)


@app.route('/obligation/<int:oid>/calendar.ics')
@login_required
def obligation_calendar(oid):
    row = owned_row(get_db(), 'obligations', oid, current_user.id)
    if row is None:
        abort(404)
    ob = dict(row)
    today = ph_today()
    plan = _calendar_plan(ob, today)
    if plan is None:
        # Nothing upcoming: a 404 rather than a calendar with no event in it.
        abort(404)

    name = (ob.get('name') or '').strip() or 'Bill'
    verb = 'Collect from' if ob.get('type') == 'RECEIVABLE' else 'Pay'
    if ob.get('schedule_type') == 'Exact Date':
        amount = schedule.settle_amount(ob, today)   # what is still owed
    else:
        amount = schedule.period_amount(ob)
    text = calendar_file.build_ics(
        uid=f'ledgrflow-ob-{ob["id"]}@{CALENDAR_HOST}',
        summary=f'{verb} {name}',
        description=f'Amount: {current_user.currency}{amount:,.2f}\nFrom LedgrFlow',
        start=plan['start'],
        # DTSTAMP is an instant and must be UTC. The date of the event itself
        # comes from ph_today() above.
        dtstamp=datetime.utcnow(),
        freq=plan['freq'], count=plan['count'])
    return Response(text.encode('utf-8'), headers={
        'Content-Type': 'text/calendar; charset=utf-8',
        'Content-Disposition':
            f'attachment; filename="{calendar_file.safe_filename(ob.get("name"))}"',
        # The due date moves with every payment; a stored copy would be wrong.
        'Cache-Control': 'no-store',
    })


@app.route('/add_obligation', methods=['POST'])
@login_required
def add_obligation():
    stype = request.form.get('schedule_type','')

    initial_paid = money(request.form.get('amount_paid_initial'))
    install_mode = request.form.get('install_mode', 'total')

    if stype == 'Installment':
        if install_mode == 'monthly':
            amount = money(request.form.get('amount_monthly'))
            dur = positive_int(request.form.get('duration_monthly'))
            total_amt = amount * dur
        else:
            total_amt = money(request.form.get('total_amount'))
            dur = positive_int(request.form.get('duration'))
            amount = round(total_amt / dur, 2) if dur > 0 else total_amt
    else:
        amount = money(request.form.get('amount'))
        total_amt = amount
        dur = positive_int(request.form.get('duration'))

    category = request.form.get('category', 'Others')
    # The field is in the form for every type (hidden for bills), so the
    # server decides: only I Owe / Owes Me keep it.
    promised = None
    if request.form.get('type') in PROMISE_TYPES:
        ok, promised = clean_promised_date(request.form.get('promised_date'))
        if not ok:
            flash('Invalid promised date.', 'error')
            return redirect(url_for('obligations'))
    c = get_db()
    mo = c.execute("SELECT COALESCE(MAX(sort_order),0) FROM obligations WHERE user_id=?", (current_user.id,)).fetchone()[0]
    c.execute(
        "INSERT INTO obligations(user_id,type,name,amount,total_amount,schedule_type,"
        "due_date,frequency,day_of_week,day_of_month,duration,start_date,amount_paid,sort_order,category,"
        "promised_date) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (current_user.id, request.form.get('type'), request.form.get('name','').strip(), amount,
         total_amt, stype, request.form.get('exact_date',''),
         request.form.get('frequency',''), request.form.get('day_of_week',''),
         request.form.get('day_of_month') or 0, dur, request.form.get('start_date',''), initial_paid, mo+1, category, promised))

    ob_type = request.form.get('type','BILL')
    tab = 'debt' if ob_type == 'DEBT' else 'recv' if ob_type == 'RECEIVABLE' else 'bill'
    return redirect(url_for('obligations') + '#tab-' + tab)

@app.route('/edit_obligation/<int:oid>', methods=['POST'])
@login_required
def edit_obligation(oid):
    """Edit a bill, debt or receivable (request #3; there was no edit at all).

    Name, category and the money terms. Schedule type, frequency and start
    date are not editable: changing them would re-date periods already paid.
    When the per-period amount changes, schedule.rebase() freezes the periods
    already settled at the old amount so history is not re-counted.
    """
    back = redirect(url_for('obligations'))
    c = get_db()
    row = owned_row(c, 'obligations', oid, current_user.id)
    if not row:
        flash('Obligation not found.', 'error')
        return back
    ob = dict(row)
    today = ph_today()

    name = (request.form.get('name') or '').strip()
    if not name:
        flash('Name is required.', 'error')
        return back
    updates = {'name': name[:120],
               'category': ((request.form.get('category') or '').strip() or ob.get('category') or 'Others')[:60]}

    # Blank clears the promise. A request that does not send the field at
    # all leaves it alone, and a bill never has one.
    if ob.get('type') in PROMISE_TYPES and 'promised_date' in request.form:
        ok, promised = clean_promised_date(request.form.get('promised_date'))
        if not ok:
            flash('Invalid promised date.', 'error')
            return back
        updates['promised_date'] = promised

    stype = ob.get('schedule_type')
    if stype == 'Installment':
        total = money(request.form.get('total_amount'))
        dur = positive_int(request.form.get('duration'))
        if total <= 0 or dur <= 0:
            flash('Enter a total amount and a duration greater than zero.', 'error')
            return back
        paid_n = schedule.periods_elapsed(ob, today)
        if dur < paid_n:
            flash(f'Duration cannot be less than the {paid_n} month(s) already paid.', 'error')
            return back
        new_per = round(total / dur, 2)
        updates.update(total_amount=total, duration=dur, amount=new_per)
    else:
        new_per = money(request.form.get('amount'))
        if new_per <= 0:
            flash('Enter an amount greater than zero.', 'error')
            return back
        updates['amount'] = new_per
        if stype == 'Exact Date':
            updates['total_amount'] = new_per
            raw_due = (request.form.get('due_date') or '').strip()
            if raw_due:
                try:
                    date.fromisoformat(raw_due)
                except ValueError:
                    flash('Invalid due date.', 'error')
                    return back
                updates['due_date'] = raw_due
        elif stype == 'Continuous' and (ob.get('frequency') or 'Monthly') == 'Monthly':
            dom = positive_int(request.form.get('day_of_month'), maximum=31)
            if dom:
                updates['day_of_month'] = dom

    if stype != 'Exact Date' and abs(new_per - schedule.period_amount(ob)) > 0.004:
        updates.update(schedule.rebase(ob, today))

    # Column names come from the fixed keys above, never from the request.
    assignments = ', '.join(f'{k}=?' for k in updates)
    c.execute(f"UPDATE obligations SET {assignments} WHERE id=? AND user_id=?",
              (*updates.values(), oid, current_user.id))
    recalc_obligation_status(current_user.id)
    flash('Obligation updated.', 'success')
    return back

@app.route('/delete_obligation/<int:oid>', methods=['POST'])
@login_required
def delete_obligation(oid):
    c = get_db()
    c.execute("DELETE FROM obligations WHERE id=? AND user_id=?", (oid, current_user.id))
    return redirect(request.referrer or url_for('obligations'))

@app.route('/edit_goal/<int:gid>', methods=['POST'])
@login_required
def edit_goal(gid):
    name = request.form.get('name', '').strip()
    ta = money(request.form.get('target_amount'))
    ca = money(request.form.get('current_amount'))

    c = get_db()
    c.execute("UPDATE goals SET name=?, target_amount=?, current_amount=?, starting_amount=? WHERE id=? AND user_id=?",
              (name, ta, ca, ca, gid, current_user.id))
    flash('Goal updated successfully.', 'success')
    return redirect(url_for('budgets') + '#tab-goal')

@app.route('/delete_transaction/<int:tid>', methods=['POST'])
@login_required
def delete_transaction(tid):
    c = get_db()
    tx = c.execute("SELECT * FROM transactions WHERE id=? AND user_id=?", (tid, current_user.id)).fetchone()
    if tx:
        # Ibalik ang pera sa account bago burahin ang history
        if tx['type'] == 'INCOME':
            c.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (tx['amount'], tx['account_id']))
        else:
            c.execute("UPDATE accounts SET balance=balance+? WHERE id=?", (tx['amount'], tx['account_id']))

        # BAGO: Mas matibay na Goal deduction kahit Expense o Transfer pa ang dinelete
        if tx['category'] in ('Goals', 'Savings / Investment', 'Transfer') and tx['note']:
            g_name = tx['note'].replace('Added to goal: ', '').strip()

            # I-deduct ang idinelete na amount sa current_amount ng goal
            c.execute("UPDATE goals SET current_amount=MAX(0, current_amount-?) WHERE name=? AND user_id=?", (tx['amount'], g_name, current_user.id))

            # BAGO: Ibalik sa 'Active' kung sakaling bumaba na ulit ang ipon sa target amount dahil sa deletion
            c.execute("UPDATE goals SET status='Active' WHERE name=? AND user_id=? AND current_amount < target_amount", (g_name, current_user.id))

        # Roll back the obligation this payment settled. Without the
        # obligation_id link the bill stayed "paid" though the money came back.
        linked_ob = tx['obligation_id'] if 'obligation_id' in tx.keys() else None
        if linked_ob:
            # The payment credited the bill with the amount only; the stored
            # row is amount + convenience fee. Taking the whole row back left
            # a fully paid period short by the fee.
            credited = tx['amount']
            try:
                fee_paid = money((json.loads(tx['breakdown'] or '{}').get('fees') or {}).get('Convenience Fee'))
            except (ValueError, TypeError, AttributeError):
                fee_paid = 0.0
            if 0 < fee_paid < credited:
                credited = round(credited - fee_paid, 2)
            c.execute(
                "UPDATE obligations SET amount_paid=MAX(0, COALESCE(amount_paid,0)-?) "
                "WHERE id=? AND user_id=?",
                (credited, linked_ob, current_user.id))

        c.execute("DELETE FROM transactions WHERE id=?", (tid,))

        if linked_ob:
            recalc_obligation_status(current_user.id)
    flash('Transaction deleted & balance restored.', 'success')
    return redirect(request.referrer or url_for('history'))

# ── HISTORY ───────────────────────────────────────────────────────────────────
@app.route('/history')
@login_required
def history():
    sd    = request.args.get('start_date','')
    ed    = request.args.get('end_date','')

    # 🚨 FIX: Kapag walang nakalagay na date, automatic na 7-day span (e.g. Last week Monday to Today Monday)
    if not sd:
        sd = (ph_today() - timedelta(days=7)).isoformat()
    if not ed:
        ed = ph_today().isoformat()

    ftype = request.args.get('type','ALL')
    fcat  = request.args.get('category','ALL')
    c = get_db()
    q    = ("SELECT t.*, a.name as acct_name, "
            "t.date as short_date "
            "FROM transactions t JOIN accounts a ON t.account_id=a.id "
            "WHERE t.user_id=?")
    args = [current_user.id]
    if ftype in ('INCOME','EXPENSE'): q += " AND t.type=?"; args.append(ftype)
    if fcat != 'ALL':                 q += " AND t.category=?"; args.append(fcat)
    if sd: q += " AND date(t.date)>=?"; args.append(sd)
    if ed: q += " AND date(t.date)<=?"; args.append(ed)
    q   += " ORDER BY t.date DESC LIMIT 200"
    txs  = c.execute(q, args).fetchall()
    cats = c.execute(
        "SELECT DISTINCT category FROM transactions WHERE user_id=? ORDER BY category",
        (current_user.id,)).fetchall()
    return render_template('history.html',
        transactions=txs, categories=cats,
        filter_type=ftype, filter_cat=fcat,
        start_date=sd, end_date=ed)

# ── ANALYTICS ─────────────────────────────────────────────────────────────────
@app.route('/analytics')
@login_required
def analytics():
    today = ph_today()
    mstr  = today.strftime('%Y-%m')
    ystr  = today.strftime('%Y')
    c = get_db()
    # Time-based Trend Data: income, spending and saved as FLOW_SUMS defines them
    monthly        = c.execute(
        "SELECT strftime('%Y-%m',date) as period," + FLOW_SUMS +
        "FROM transactions WHERE user_id=? GROUP BY period ORDER BY period DESC LIMIT 12",
        (*FLOW_ARGS, current_user.id)).fetchall()

    weekly_data    = c.execute(
        "SELECT strftime('%Y-%W',date) as period," + FLOW_SUMS +
        "FROM transactions WHERE user_id=? GROUP BY period ORDER BY period DESC LIMIT 12",
        (*FLOW_ARGS, current_user.id)).fetchall()

    daily_data     = c.execute(
        "SELECT date(date) as period," + FLOW_SUMS +
        "FROM transactions WHERE user_id=? AND date >= ? GROUP BY period ORDER BY period DESC LIMIT 14",
        (*FLOW_ARGS, current_user.id, (today - timedelta(days=14)).isoformat())).fetchall()

    yearly_data    = c.execute(
        "SELECT strftime('%Y',date) as period," + FLOW_SUMS +
        "FROM transactions WHERE user_id=? GROUP BY period ORDER BY period DESC LIMIT 5",
        (*FLOW_ARGS, current_user.id)).fetchall()

    def group_others(data, user_cats):
        grouped = {}
        for r in data:
            c = r['category']
            if c not in user_cats: c = 'Others'
            grouped[c] = grouped.get(c, 0) + r['total']
        return [{'category': k, 'total': v} for k, v in sorted(grouped.items(), key=lambda item: item[1], reverse=True)]

    user_cats_list = [c['name'] for c in get_cats(current_user.id, 'EXPENSE')]

    # Category Data per Timeframe (Grouped Others + Removed Year). Spending
    # only: the insight under this chart names the biggest slice and asks the
    # user to cut it, which must never be their savings.
    def spending_by_category(when, value):
        return c.execute(
            f"SELECT category, SUM(amount) as total FROM transactions WHERE user_id=? AND {IS_SPENDING} "
            f"AND {when} GROUP BY category", (current_user.id, *SPENDING_ARGS, value)).fetchall()

    raw_c_day   = spending_by_category("date(date) = ?", today.isoformat())
    raw_c_week  = spending_by_category("date >= ?", (today - timedelta(days=7)).isoformat())
    raw_c_month = spending_by_category("strftime('%Y-%m',date)=?", mstr)

    c_day = group_others(raw_c_day, user_cats_list)
    c_week = group_others(raw_c_week, user_cats_list)
    c_month = group_others(raw_c_month, user_cats_list)

    salary_records = c.execute(
        "SELECT amount,breakdown,date FROM transactions "
        "WHERE user_id=? AND category='Salary' ORDER BY date DESC LIMIT 20",
        (current_user.id,)).fetchall()

    # All-time totals. The declared starting balance is not income (Total In
    # used to include it) and a card's opening debt is not spending, so
    # neither is here and Net Flow is simply income minus spending.
    totals         = c.execute(
        "SELECT SUM(CASE WHEN " + IS_INCOME + " THEN amount ELSE 0 END) as total_income,"
        "SUM(CASE WHEN " + IS_SPENDING + " THEN amount ELSE 0 END) as total_expense,"
        "SUM(CASE WHEN " + IS_SAVINGS + " THEN amount ELSE 0 END) as total_saved,"
        "COUNT(*) as total_tx FROM transactions WHERE user_id=?",
        (*FLOW_ARGS, current_user.id)).fetchone()

    mdata          = c.execute(
        "SELECT " + FLOW_SUMS +
        "FROM transactions WHERE user_id=? AND strftime('%Y-%m',date)=?",
        (*FLOW_ARGS, current_user.id, mstr)).fetchone()

    avg_daily = ((mdata['expense'] or 0) / today.day) if today.day else 0

    # ── CALCULATE SAVINGS (FIXED DOUBLE COUNTING & CHART DATA) ──
    tx_savings_list = c.execute(
        "SELECT id as tx_id, note, amount as total, date as start_date FROM transactions "
        "WHERE user_id=? AND " + IS_SAVINGS + " ORDER BY date DESC",
        (current_user.id, *SAVINGS_ARGS)).fetchall()

    ob_savings = c.execute(
        "SELECT id, name as note, amount_paid, start_date, amount as monthly_due FROM obligations "
        "WHERE user_id=? AND category=? AND amount_paid > 0",
        (current_user.id, SAVINGS_CATEGORY)).fetchall()

    raw_tx = c.execute("SELECT amount, date, note FROM transactions WHERE user_id=? AND " + IS_SAVINGS,
                       (current_user.id, *SAVINGS_ARGS)).fetchall()

    tx_formatted = []
    chart_savings_data = []

    for r in raw_tx:
        chart_savings_data.append({'amount': r['amount'], 'date': str(r['date'])[:10] if r['date'] else today.isoformat()})

    for r in tx_savings_list:
        d = dict(r)
        d['start_date'] = str(d['start_date'])[:10] if d['start_date'] else today.isoformat()
        d['monthly_due'] = float(d['total'])
        d['is_tx'] = True
        tx_formatted.append(d)

    ob_formatted = []
    for ob in ob_savings:
        tx_total = sum([t['amount'] for t in raw_tx if t['note'] == ob['note']])
        initial_paid = ob['amount_paid'] - tx_total
        if initial_paid > 0:
            start_d = str(ob['start_date'])[:10] if ob['start_date'] else today.isoformat()
            ob_formatted.append({
                'tx_id': ob['id'],
                'is_ob': True,
                'note': ob['note'] + " (Initial)",
                'total': initial_paid,
                'start_date': start_d,
                'monthly_due': float(ob['monthly_due']) if ob['monthly_due'] else initial_paid
            })
            chart_savings_data.append({'amount': initial_paid, 'date': start_d})

    tx_savings_list = sorted(tx_formatted + ob_formatted, key=lambda x: x['start_date'], reverse=True)

    start_row = c.execute("SELECT COALESCE(SUM(starting_amount),0) FROM goals WHERE user_id=? AND goal_type='SAVINGS'", (current_user.id,)).fetchone()
    start_savings = start_row[0] if start_row and start_row[0] is not None else 0

    ti = totals['total_income'] or 0
    te = totals['total_expense'] or 0
    m_inc = mdata['income'] or 0
    m_exp = mdata['expense'] or 0

    tx_savings_val = sum(r['total'] for r in tx_savings_list) if tx_savings_list else 0
    tot_savings_val = tx_savings_val + start_savings

    # Savings rate: ti is income as IS_INCOME defines it, so a declared
    # starting balance no longer waters the rate down.
    sr = round((tx_savings_val / ti) * 100, 1) if ti > 0 else 0

    # ── OPTIMIZED FORECASTING ANALYSIS ──
    # Everything below projects CASH and is deliberately untouched by the
    # spending/saved split: current_cash is the sum of account balances (money
    # moved to savings has already left them), fixed_bills_total counts every
    # bill including one filed under savings (that money still goes out), and
    # avg_inc is income, which never included savings. Only avg_daily and
    # projected_expense above are "spending" measures and follow IS_SPENDING.
    active_bills = c.execute("SELECT * FROM obligations WHERE user_id=? AND type='BILL'", (current_user.id,)).fetchall()
    current_cash = c.execute("SELECT SUM(balance) FROM accounts WHERE user_id=? AND is_visible=1", (current_user.id,)).fetchone()[0] or 0

    # BAGO: Mas eksaktong computation ng Pending Debts at Receivables para walang sumablay sa True Cash computation
    pending_obs = c.execute("SELECT * FROM obligations WHERE user_id=? AND status='Pending'", (current_user.id,)).fetchall()
    active_debts = 0
    active_recv = 0

    for ob in pending_obs:
        if ob['schedule_type'] == 'Continuous':
            rem = ob['amount']
        elif ob['schedule_type'] == 'Installment':
            total = ob['total_amount'] or ob['amount']
            rem = max(total - float(ob['amount_paid'] or 0), 0)
        else:
            rem = max(ob['amount'] - float(ob['amount_paid'] or 0), 0)

        if ob['type'] == 'DEBT':
            active_debts += rem
        elif ob['type'] == 'RECEIVABLE':
            active_recv += rem

    fixed_bills_total = 0
    for b in active_bills:
        if b['schedule_type'] == 'Continuous':
            fixed_bills_total += b['amount']
        elif b['schedule_type'] == 'Installment':
            total_amt = float(b['total_amount'] or b['amount'])
            if float(b['amount_paid'] or 0) < total_amt:
                dur = int(b['duration'] or 1)
                fixed_bills_total += total_amt / dur if dur > 0 else 0
        elif b['schedule_type'] == 'Exact Date' and b['status'] == 'Pending':
            fixed_bills_total += b['amount']

    recent_incomes = [m['income'] for m in monthly[:3] if m['income'] > 0]
    avg_inc = sum(recent_incomes)/len(recent_incomes) if recent_incomes else 0
    forecast_left = avg_inc - fixed_bills_total
    forecast_pct = min(int((fixed_bills_total / avg_inc) * 100), 100) if avg_inc > 0 else 0

    try:
        dim = (today.replace(month=today.month%12+1, day=1) - timedelta(days=1)).day if today.month < 12 else 31
    except ValueError:
        dim = 30

    sal_list = []
    for r in salary_records:
        bd = {}
        ded_total = 0
        try:
            if r['breakdown']:
                bd = json.loads(r['breakdown'])
                ded_total = sum(bd.get('deductions', {}).values())
        except (ValueError, TypeError, AttributeError):
            app.logger.warning("transaction %s has an unparseable breakdown", r['id'])
        sal_list.append({'amount':r['amount'],'date':r['date'][:10],'date_display':ph_date(r['date']),
                         'breakdown':bd, 'ded_total':ded_total})

    def labelled(rows, kind):
        return json.dumps([dict(r, label=period_label(r['period'], kind)) for r in reversed(rows)])

    return render_template('analytics.html',
        ph_month=today.strftime('%Y-%m'),
        monthly=labelled(monthly, 'month'),
        weekly=labelled(weekly_data, 'week'),
        daily=labelled(daily_data, 'day'),
        c_day=json.dumps([dict(r) for r in c_day]),
        c_week=json.dumps([dict(r) for r in c_week]),
        c_month=json.dumps([dict(r) for r in c_month]),
        salary_records=sal_list, totals=totals, month_data=mdata,
        avg_daily=avg_daily, projected_expense=avg_daily*dim,
        tot_savings=tot_savings_val, savings_rate=sr, tx_savings_list=tx_savings_list, start_savings=start_savings,
        fixed_bills_total=fixed_bills_total, avg_inc=avg_inc, forecast_left=forecast_left, forecast_pct=forecast_pct,
        active_debts=active_debts, active_recv=active_recv, current_cash=current_cash,
        chart_savings_data=json.dumps(chart_savings_data))

# ── SAVINGS INSIGHT ───────────────────────────────────────────────────────────
# ── BUDGETS & GOALS ───────────────────────────────────────────────────────────
@app.route('/budgets')
@login_required
def budgets():
    # BAGO: Hayaan ang user na pumili ng buwan
    mstr = request.args.get('month', ph_today().strftime('%Y-%m'))
    c = get_db()
    bl = c.execute("SELECT * FROM budgets WHERE user_id=? AND month=?",
                   (current_user.id, mstr)).fetchall()
    gl = c.execute("SELECT * FROM goals WHERE user_id=? ORDER BY status,target_date",
                   (current_user.id,)).fetchall()
    cs = c.execute(
        "SELECT category, SUM(amount) as total FROM transactions "
        "WHERE user_id=? AND type='EXPENSE' AND category != ? "
        "AND strftime('%Y-%m',date)=? GROUP BY category",
        (current_user.id, ADJUSTMENT_CATEGORY, mstr)).fetchall()
    total_income = c.execute(
        "SELECT COALESCE(SUM(amount),0) FROM transactions "
        "WHERE user_id=? AND type='INCOME' AND strftime('%Y-%m',date)=?",
        (current_user.id, mstr)).fetchone()[0]
    sm = {r['category']: r['total'] for r in cs}
    total_budgeted = sum(b['amount'] for b in bl)
    bd = [{
        **dict(b),
        'spent': sm.get(b['category'], 0),
        'pct':   min(int(sm.get(b['category'],0)/b['amount']*100),100) if b['amount'] else 0,
        'over':  sm.get(b['category'],0) > b['amount']
    } for b in bl]
    return render_template('budgets.html',
        budget_data=bd, goals=gl,
        expense_cats=get_cats(current_user.id,'EXPENSE'),
        month=mstr, month_label=period_label(mstr, 'month'),
        total_budgeted=total_budgeted,
        total_income=total_income)

@app.route('/add_budget', methods=['POST'])
@login_required
def add_budget():
    mstr = ph_today().strftime('%Y-%m')
    cat = request.form.get('category')
    if cat == 'Others':
        cat = request.form.get('other_category', 'Others').strip() or 'Others'
    if is_reserved_category(cat):
        flash(RESERVED_CATEGORY_MSG, 'error')
        return redirect(url_for('budgets') + '#tab-bud')

    # Already guarded, but routed through money() so every amount in the app
    # is parsed the same way -- including the NaN/Infinity rejection that a
    # bare try/except around float() does not give you.
    amount = money(request.form.get('amount'))

    c = get_db()
    c.execute("INSERT OR REPLACE INTO budgets(user_id,category,amount,month) VALUES(?,?,?,?)", (current_user.id, cat, amount, mstr))
    return redirect(url_for('budgets') + '#tab-bud')

@app.route('/delete_budget/<int:bid>', methods=['POST'])
@login_required
def delete_budget(bid):
    c = get_db()
    c.execute("DELETE FROM budgets WHERE id=? AND user_id=?", (bid, current_user.id))
    return redirect(url_for('budgets') + '#tab-bud')

@app.route('/add_goal', methods=['POST'])
@login_required
def add_goal():
    ta = money(request.form.get('target_amount'))
    ca = money(request.form.get('current_amount'))
    gtype = request.form.get('goal_type', 'SAVINGS')
    c = get_db()
    c.execute("INSERT INTO goals(user_id,name,target_amount,current_amount,target_date,color,goal_type,starting_amount) VALUES(?,?,?,?,?,?,?,?)",
        (current_user.id, request.form['name'].strip(), ta, ca, request.form.get('target_date',''), request.form.get('color','#0284c7'), gtype, ca))
    return redirect(url_for('budgets') + '#tab-goal')

@app.route('/delete_goal/<int:gid>', methods=['POST'])
@login_required
def delete_goal(gid):
    c = get_db()
    c.execute("DELETE FROM goals WHERE id=? AND user_id=?", (gid, current_user.id))
    return redirect(url_for('budgets') + '#tab-goal')

# ── PLANNED EXPENSES ─────────────────────────────────────────────────────────
@app.route('/add_planned', methods=['POST'])
@login_required
def add_planned():
    c = get_db()
    c.execute("INSERT INTO planned_expenses(user_id,name,amount,planned_date,note) VALUES(?,?,?,?,?)",
        (current_user.id,
         request.form.get('name','').strip(),
         money(request.form.get('amount')),
         request.form.get('planned_date',''),
         request.form.get('note','').strip()))
    return redirect(url_for('obligations') + '#tab-planned')

@app.route('/delete_planned/<int:pid>', methods=['POST'])
@login_required
def delete_planned(pid):
    c = get_db()
    c.execute("DELETE FROM planned_expenses WHERE id=? AND user_id=?", (pid, current_user.id))
    return redirect(request.referrer or url_for('obligations'))

# ── NOTIFICATIONS ─────────────────────────────────────────────────────────────
NOTIF_PER_PAGE = 20
NOTIF_PAGE_SIZES = (10, 20, 50)


def notif_page_size(prefs):
    """How many notifications the user asked to see per page. Anything that is
    not one of the offered sizes is the default."""
    try:
        size = int((prefs or {}).get('notif_page_size', NOTIF_PER_PAGE))
    except (ValueError, TypeError):
        return NOTIF_PER_PAGE
    return size if size in NOTIF_PAGE_SIZES else NOTIF_PER_PAGE
NOTIF_CATEGORIES = [('bills', 'Bills & Debts'), ('goals', 'Goals'), ('budget', 'Budget'),
                    ('balance', 'Balance & Spending'), ('general', 'Other')]
# Rows from before the category column existed are NULL: classify them by the
# titles notify() has always used. Read-only -- nothing is rewritten.
NOTIF_CAT_SQL = ("COALESCE(category, CASE "
                 "WHEN title LIKE 'Overdue:%' OR title LIKE 'Due Today:%' "
                 "OR title LIKE 'Due Soon:%' THEN 'bills' "
                 "WHEN title LIKE '%Goal Achieved%' THEN 'goals' "
                 "ELSE 'general' END)")


def _notif_counts(c, uid):
    """{category: (total, unread)} for one user."""
    return {r['cat']: (r['n'], r['unread'] or 0) for r in c.execute(
        f"SELECT {NOTIF_CAT_SQL} AS cat, COUNT(*) AS n, SUM(is_read=0) AS unread "
        "FROM notifications WHERE user_id=? GROUP BY cat", (uid,)).fetchall()}


@app.route('/notifications')
@login_required
def notifications():
    c = get_db()
    uid = current_user.id
    counts = _notif_counts(c, uid)
    total = sum(n for n, _ in counts.values())
    total_unread = sum(u for _, u in counts.values())

    cat = request.args.get('cat', 'all')
    where, params = "user_id=?", [uid]
    if cat == 'unread':
        where += " AND is_read=0"
        n_rows = total_unread
    elif cat in dict(NOTIF_CATEGORIES):
        where += f" AND {NOTIF_CAT_SQL}=?"
        params.append(cat)
        n_rows = counts.get(cat, (0, 0))[0]
    else:
        cat, n_rows = 'all', total

    per_page = notif_page_size(current_user.preferences)
    pages = max(1, -(-n_rows // per_page))
    page = min(positive_int(request.args.get('page'), default=1, minimum=1, maximum=10**6), pages)
    # In the Unread view the rows shown become read, so the next batch is
    # always the first page again.
    offset = 0 if cat == 'unread' else (page - 1) * per_page
    notifs = c.execute(
        f"SELECT *, {NOTIF_CAT_SQL} AS cat FROM notifications WHERE {where} "
        "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        (*params, per_page, offset)).fetchall()

    # Only what is on screen counts as seen; this used to mark every
    # notification read, including pages the user never opened.
    shown = [n['id'] for n in notifs if not n['is_read']]
    if shown:
        c.execute("UPDATE notifications SET is_read=1 WHERE user_id=? AND id IN "
                  f"({','.join('?' * len(shown))})", (uid, *shown))

        # Counted again: the pills must agree with what is still unread.
        counts = _notif_counts(c, uid)
    unread_left = sum(u for _, u in counts.values())
    filters = [('all', 'All', total, unread_left),
               ('unread', 'Unread', unread_left, unread_left)]
    filters += [(k, label, counts[k][0], counts[k][1])
                for k, label in NOTIF_CATEGORIES if k in counts]
    return render_template('notifications.html', notifs=notifs, cat=cat, page=page,
                           pages=pages, filters=filters, unread_left=unread_left)


@app.route('/notifications/mark_read', methods=['POST'])
@login_required
def mark_notifications_read():
    get_db().execute("UPDATE notifications SET is_read=1 WHERE user_id=? AND is_read=0",
                     (current_user.id,))
    return redirect(url_for('notifications'))

@app.route('/clear_notifications', methods=['POST'])
@login_required
def clear_notifications():
    c = get_db()
    c.execute("DELETE FROM notifications WHERE user_id=?", (current_user.id,))
    return redirect(url_for('notifications'))

# ── SETTINGS ─────────────────────────────────────────────────────────────────
@app.route('/settings')
@app.route('/settings/<section>')
@login_required
def settings(section=None):
    c = get_db()
    accounts = c.execute("SELECT * FROM accounts WHERE user_id=? ORDER BY sort_order",
                         (current_user.id,)).fetchall()
    return render_template('settings.html', section=section, accounts=accounts,
        cards=card_views(c, accounts, ph_today()) if section == 'accounts' else {},
        expense_cats=get_cats(current_user.id,'EXPENSE'),
        income_cats=get_cats(current_user.id,'INCOME'),
        notif_page_sizes=NOTIF_PAGE_SIZES, notif_page_size=notif_page_size(current_user.preferences))

@app.route('/settings/save', methods=['POST'])
@login_required
def settings_save():
    action = request.form.get('action')
    if action == 'update_profile':
        c = get_db()
        c.execute("UPDATE users SET display_name=?,currency=? WHERE id=?",
            (request.form.get('display_name','').strip() or current_user.username,
             request.form.get('currency','₱'), current_user.id))
        flash('Profile saved.', 'success')
        return redirect(url_for('settings', section='profile'))
    elif action == 'change_password':
        cur = request.form.get('current_password','')
        nw  = request.form.get('new_password','')
        cnf = request.form.get('confirm_password','')
        c = get_db()
        row = c.execute("SELECT * FROM users WHERE id=?", (current_user.id,)).fetchone()
        if not check_password_hash(row['password_hash'], cur):
            flash('Current password is incorrect.', 'error')
        elif nw != cnf:
            flash('New passwords do not match.', 'error')
        elif len(nw) < 6:
            flash('Password must be at least 6 characters.', 'error')
        else:
            c = get_db()
            c.execute("UPDATE users SET password_hash=? WHERE id=?",
                      (generate_password_hash(nw), current_user.id))
            flash('Password changed successfully.', 'success')
        return redirect(url_for('settings', section='security'))
    elif action == 'set_pin':
        pin = request.form.get('pin','')
        if len(pin) >= 6 and pin.isdigit():
            c = get_db()
            c.execute("UPDATE users SET pin_hash=? WHERE id=?",
                      (generate_password_hash(pin), current_user.id))
            flash('PIN set successfully.', 'success')
        else:
            flash('PIN must be at least 6 digits.', 'error')
        return redirect(url_for('settings', section='security'))
    elif action == 'save_categories':
        # Ang Form sa Settings ngayon ay magkahiwalay na para hindi mag-mix!
        ct    = request.form.get('cat_type','EXPENSE')
        names = request.form.getlist('cat_name[]')
        icons = request.form.getlist('cat_icon[]')
        c = get_db()
        c.execute("DELETE FROM user_categories WHERE user_id=? AND type=?", (current_user.id, ct))
        for i, (n, ic) in enumerate(zip(names, icons)):
            if n.strip() and not is_reserved_category(n):
                c.execute("INSERT INTO user_categories(user_id,type,name,icon,sort_order) VALUES(?,?,?,?,?)",
                          (current_user.id, ct, n.strip(), ic or '📌', i))
        flash(f'{ct.capitalize()} categories saved.', 'success')
        return redirect(url_for('settings', section='categories'))
    elif action == 'save_notifications':
        c = get_db()
        # Merge, never replace: this used to overwrite the whole blob and so
        # wiped last_notif_date, letting the day's notifications fire again.
        row = c.execute("SELECT preferences FROM users WHERE id=?", (current_user.id,)).fetchone()
        try:
            prefs = json.loads(row['preferences'] or '{}') if row else {}
        except (ValueError, TypeError):
            prefs = {}
        for k in ['notif_overdue','notif_duesoon','notif_duetoday','notif_overbudget','notif_goalmet','notif_largetx','notif_lowbal']:
            prefs[k] = bool(request.form.get(k))
        if 'notif_page_size' in request.form:
            prefs['notif_page_size'] = notif_page_size({'notif_page_size': request.form.get('notif_page_size')})
        if 'reactivate_days' in request.form:
            prefs['reactivate_days'] = _lead_days({'reactivate_days': request.form.get('reactivate_days')})
        if 'low_balance_limit' in request.form:
            prefs['low_balance_limit'] = money(request.form.get('low_balance_limit'),
                                               default=LOW_BALANCE_DEFAULT)
        c.execute("UPDATE users SET preferences=? WHERE id=?", (json.dumps(prefs), current_user.id))
        recalc_obligation_status(current_user.id)
        flash('Notification preferences saved.', 'success')
        return redirect(url_for('settings', section='notifications'))

@app.route('/get_name', methods=['POST'])
@csrf.exempt
def get_name():
    """Greeting for the PIN-login screen.

    Echoes the submitted username on a miss so a hit and a miss are
    indistinguishable -- this used to confirm which accounts exist (spec 4.5).
    """
    uname = (request.json or {}).get('username', '').strip()
    if not rate_limit('get_name', request.remote_addr, 30, 900):
        return jsonify({'display_name': uname})

    c = get_db()
    row = c.execute("SELECT display_name FROM users WHERE username=?", (uname,)).fetchone()
    if row and row['display_name']:
        return jsonify({'display_name': row['display_name']})
    return jsonify({'display_name': uname})

@app.route('/api/send_otp', methods=['POST'])
@csrf.exempt
def send_otp():
    identifier = (request.json or {}).get('identifier', '').strip()

    if not rate_limit('otp_send', identifier, 3, 3600):
        return jsonify({'ok': False, 'error': 'Too many code requests. Please try again later.'})

    c = get_db()
    row = c.execute("SELECT * FROM users WHERE email=? OR username=?", (identifier, identifier)).fetchone()

    if not row or not row['email']:
        return jsonify({'ok': False, 'error': 'Account or linked email not found.'})

    # secrets, not random: random is a Mersenne Twister and is predictable
    # from enough prior output. Store a hash so a session disclosure does not
    # hand over a working code (spec 4.4).
    otp_code = f"{secrets.randbelow(1000000):06d}"
    session['reset_otp_hash'] = generate_password_hash(otp_code)
    session['reset_otp_expires'] = time.time() + 600
    session['reset_otp_attempts'] = 0
    session['reset_user_id'] = row['id']
    session.pop('otp_verified', None)

    # --- BREVO REST API (Works perfectly on PythonAnywhere Free Tier) ---
    # Key comes from the environment. Absent, email delivery is simply off --
    # that must not take the rest of the app down with it.
    if not BREVO_API_KEY:
        return jsonify({'ok': False, 'error': 'Email delivery is not configured.'})

    SENDER_EMAIL = os.environ.get('SENDER_EMAIL', 'noreply@example.com')
    SENDER_NAME = "LedgrFlow"

    html_content = f"""
    <div style="font-family: Arial, sans-serif; max-width: 400px; margin: 0 auto; padding: 20px; border: 1px solid #e2e8f0; border-radius: 12px; text-align: center;">
        <h2 style="color: #0284c7; margin-bottom: 10px;">LedgrFlow</h2>
        <p style="color: #475569; font-size: 15px; margin-bottom: 20px;">Someone requested to reset the password for your account.</p>
        <div style="background: #f1f5f9; padding: 15px; border-radius: 8px; margin-bottom: 20px;">
            <p style="margin: 0; font-size: 12px; color: #64748b; text-transform: uppercase; letter-spacing: 1px;">Your OTP Code</p>
            <div style="font-size: 28px; font-weight: bold; color: #0f172a; letter-spacing: 4px;">{otp_code}</div>
        </div>
        <p style="color: #94a3b8; font-size: 12px;">If you did not request this, you can safely ignore this email. Do not share this code with anyone.</p>
    </div>
    """

    payload = {
        "sender": {"name": SENDER_NAME, "email": SENDER_EMAIL},
        "to": [{"email": row['email']}],
        "subject": "LedgrFlow - Password Recovery OTP",
        "htmlContent": html_content
    }

    headers = {
        "accept": "application/json",
        "api-key": BREVO_API_KEY,
        "content-type": "application/json"
    }

    try:
        # PANG-OPTIMIZE: Pinabilis ang timeout to 5 seconds para hindi mastuck ang app kung mabagal ang internet
        response = requests.post("https://api.brevo.com/v3/smtp/email", json=payload, headers=headers, timeout=5)

        if response.status_code == 201:
            return jsonify({'ok': True, 'email': _mask_email(row['email'])})
        # Keep Brevo's own reason. In October every send failed with a 401
        # for an unrecognised IP (Brevo's Authorised-IPs check after
        # PythonAnywhere's outbound address changed), while this endpoint
        # blamed the API key and logged nothing.
        app.logger.warning("Brevo refused the OTP email: HTTP %s %s",
                           response.status_code, (response.text or '')[:300])
        return jsonify({'ok': False, 'error': "We couldn't send the code right now. Please try again later."})

    except requests.exceptions.RequestException as exc:
        app.logger.warning("Brevo unreachable for the OTP email: %s", exc)
        return jsonify({'ok': False, 'error': "We couldn't reach the email service. Please try again later."})


def _mask_email(email):
    """e***@example.com -- enough to recognise your own address, not enough to
    learn someone else's by typing their username."""
    local, _, domain = (email or '').partition('@')
    if not domain:
        return '***'
    return (local[:1] or '*') + '***@' + domain

@app.route('/api/verify_otp', methods=['POST'])
@csrf.exempt
def verify_otp():
    code = (request.json or {}).get('code', '').strip()
    stored = session.get('reset_otp_hash')
    expires = session.get('reset_otp_expires', 0)
    attempts = session.get('reset_otp_attempts', 0)

    if not stored or time.time() > expires:
        _clear_otp()
        return jsonify({'ok': False, 'error': 'This code has expired. Request a new one.'})

    if attempts >= 5:
        _clear_otp()
        return jsonify({'ok': False, 'error': 'Too many attempts. Request a new code.'})

    session['reset_otp_attempts'] = attempts + 1
    if check_password_hash(stored, code):
        session['otp_verified'] = True
        return jsonify({'ok': True})
    return jsonify({'ok': False, 'error': 'Invalid OTP Code.'})


def _clear_otp():
    for key in ('reset_otp_hash', 'reset_otp_expires', 'reset_otp_attempts',
                'otp_verified', 'reset_user_id'):
        session.pop(key, None)

@app.route('/api/reset_password_otp', methods=['POST'])
@csrf.exempt
def reset_password_otp():
    if not session.get('otp_verified'):
        return jsonify({'ok': False, 'error': 'OTP not verified.'})

    new_pw = request.json.get('new_password', '')
    uid = session.get('reset_user_id')
    if len(new_pw) < 6:
        return jsonify({'ok': False, 'error': 'Password too short.'})

    c = get_db()
    c.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new_pw), uid))

    _clear_otp()
    return jsonify({'ok': True})

@app.route('/api/get_recovery', methods=['POST'])
@csrf.exempt
def get_recovery():
    uname = (request.json or {}).get('username', '').strip()
    if not rate_limit('recovery', uname, 5, 3600):
        return jsonify({'ok': False, 'error': 'Too many attempts. Please try again later.'})

    c = get_db()
    row = c.execute("SELECT recovery_question FROM users WHERE username=?", (uname,)).fetchone()
    if row and row['recovery_question']:
        return jsonify({'ok': True, 'question': row['recovery_question']})
    # Deliberately generic: naming the reason confirms the account's existence.
    return jsonify({'ok': False, 'error': 'Recovery is unavailable for this account.'})

@app.route('/api/reset_password', methods=['POST'])
@csrf.exempt
def reset_password():
    uname = (request.json or {}).get('username', '').strip()
    if not rate_limit('recovery_reset', uname, 5, 3600):
        return jsonify({'ok': False, 'error': 'Too many attempts. Please try again later.'})

    ans = request.json.get('answer', '').strip().lower()
    new_pw = request.json.get('new_password', '')
    c = get_db()
    row = c.execute("SELECT * FROM users WHERE username=?", (uname,)).fetchone()
    if row and row['recovery_answer_hash'] and check_password_hash(row['recovery_answer_hash'], ans):
        if len(new_pw) < 6:
            return jsonify({'ok': False, 'error': 'Password must be at least 6 characters.'})
        c.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new_pw), row['id']))
        return jsonify({'ok': True})
    return jsonify({'ok': False, 'error': 'Incorrect answer.'})

@app.route('/api/save_subscription', methods=['POST'])
@login_required
def save_subscription():
    sub_info = request.json
    if sub_info:
        c = get_db()
        c.execute("UPDATE users SET push_subscription=? WHERE id=?", (json.dumps(sub_info), current_user.id))
        return jsonify({'ok': True})
    return jsonify({'ok': False})

# ── ADMIN (owner dashboard) ──────────────────────────────────────────────────
# PRIVACY: everything below reads usernames, timestamps and COUNTS. It must
# never select a balance, an amount, a note, a category, an obligation or
# goal name, an email address or a display name. A test seeds a second user
# with distinctive values in all of those and checks none reach the page.
PAGE_NAMES = {
    'dashboard': 'Home', 'record': 'Record', 'obligations': 'Bills & Debts',
    'history': 'History', 'budgets': 'Budgets & Goals', 'analytics': 'Analytics',
    'notifications': 'Notifications', 'settings': 'Settings', 'auth': 'Sign in',
    'admin': 'Admin', 'index': 'Start page', 'logout': 'Log out',
}
ADMIN_TABLES = ('users', 'accounts', 'transactions', 'obligations', 'budgets', 'goals',
                'notifications', 'request_log', 'error_log')


@app.template_filter('page_name')
def page_name(endpoint):
    """'add_obligation' -> 'Add obligation'; the main pages by their menu name."""
    endpoint = str(endpoint or '')
    return PAGE_NAMES.get(endpoint) or endpoint.replace('_', ' ').capitalize()


@app.template_filter('ms')
def format_ms(value):
    """1234.5 -> '1,235 ms'."""
    try:
        return '{:,.0f} ms'.format(float(value))
    except (ValueError, TypeError):
        return '-'


def percentile(values, pct):
    """Nearest-rank percentile: the smallest value that at least pct percent
    of the values do not exceed. None for an empty list."""
    ordered = sorted(values)
    if not ordered:
        return None
    rank = -(-len(ordered) * pct // 100)          # ceiling, without floats
    return ordered[min(len(ordered), max(1, int(rank))) - 1]


def _utc_stamp(when):
    return when.strftime(db_module.STAMP)


def _ph_day_start_utc(day):
    """Midnight in the Philippines at the start of `day`, as the UTC stamp
    the log tables store. Comparing ts against it keeps the ts index usable."""
    return _utc_stamp(datetime.combine(day, datetime.min.time()) - timedelta(hours=8))


def _ph_date_of(utc_stamp):
    """'Nov 10, 2026' in the Philippines for a stored UTC stamp, or ''."""
    when = _parse_stamp(utc_stamp)
    return (when + timedelta(hours=8)).strftime(DATE_DISPLAY) if when else ''


def _human_size(n):
    for unit in ('bytes', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return ('%d %s' % (n, unit)) if unit == 'bytes' else ('%.1f %s' % (n, unit))
        n /= 1024.0


def admin_stats(c):
    now_ph = ph_now()
    today = now_ph.date()
    now_utc = now_ph - timedelta(hours=8)
    today_start = _ph_day_start_utc(today)
    week_start = _ph_day_start_utc(today - timedelta(days=6))
    month_start = _ph_day_start_utc(today - timedelta(days=29))
    day_ago = _utc_stamp(now_utc - timedelta(hours=24))
    week_ago = _utc_stamp(now_utc - timedelta(days=7))

    # ── People ──
    def per_user(table):
        return dict(c.execute("SELECT user_id, COUNT(*) FROM %s GROUP BY user_id" % table).fetchall())
    n_accounts, n_records, n_bills = per_user('accounts'), per_user('transactions'), per_user('obligations')
    last_seen = dict(c.execute(
        "SELECT user_id, MAX(ts) FROM request_log WHERE user_id IS NOT NULL GROUP BY user_id").fetchall())
    people = c.execute("SELECT id, username, created_at FROM users ORDER BY id").fetchall()
    users = [{
        'username': u['username'],
        'joined': _ph_date_of(u['created_at']),
        'last_active': ph_clock(last_seen[u['id']]) if last_seen.get(u['id']) else '',
        'accounts': n_accounts.get(u['id'], 0),
        'records': n_records.get(u['id'], 0),
        'bills': n_bills.get(u['id'], 0),
    } for u in people]

    def joined_since(stamp):
        return sum(1 for u in people if u['created_at'] and str(u['created_at']) >= stamp)

    def active_since(stamp):
        return c.execute("SELECT COUNT(DISTINCT user_id) FROM request_log "
                         "WHERE user_id IS NOT NULL AND ts >= ?", (stamp,)).fetchone()[0]

    # ── Usage ──
    # transactions.date is already Philippine wall-clock time. It is the
    # record's own date (a user may back-date one); there is no separate
    # "created" stamp on a transaction.
    first_day = today - timedelta(days=13)
    by_day = dict(c.execute(
        "SELECT substr(date,1,10), COUNT(*) FROM transactions WHERE date >= ? AND date < ? GROUP BY 1",
        (first_day.isoformat(), (today + timedelta(days=1)).isoformat())).fetchall())
    days = [first_day + timedelta(days=i) for i in range(14)]
    records_chart = {'labels': [d.strftime('%b %d') for d in days],
                     'counts': [by_day.get(d.isoformat(), 0) for d in days]}
    page_views = [dict(r) for r in c.execute(
        "SELECT endpoint, COUNT(*) AS views, COUNT(DISTINCT user_id) AS people FROM request_log "
        "WHERE ts >= ? AND method='GET' AND status < 300 GROUP BY endpoint ORDER BY views DESC",
        (week_start,)).fetchall()]

    # ── Performance ──
    timings = {}
    for endpoint, ms in c.execute(
            "SELECT endpoint, ms FROM request_log WHERE ts >= ? AND ms IS NOT NULL", (week_start,)):
        timings.setdefault(endpoint, []).append(ms)
    perf = sorted(({'endpoint': endpoint, 'count': len(v), 'avg': sum(v) / len(v),
                    'p95': percentile(v, 95), 'max': max(v)} for endpoint, v in timings.items()),
                  key=lambda row: row['avg'], reverse=True)
    slowest = [dict(r) for r in c.execute(
        "SELECT ts, endpoint, method, status, ms FROM request_log WHERE ts >= ? "
        "ORDER BY ms DESC LIMIT 10", (day_ago,)).fetchall()]
    avg_today, requests_today = c.execute(
        "SELECT AVG(ms), COUNT(*) FROM request_log WHERE ts >= ?", (today_start,)).fetchone()

    # ── Errors ──
    def errors_since(stamp):
        return c.execute("SELECT COUNT(*) FROM error_log WHERE ts >= ?", (stamp,)).fetchone()[0]
    errors = [dict(r) for r in c.execute(
        "SELECT ts, endpoint, kind, location FROM error_log ORDER BY id DESC LIMIT 20").fetchall()]

    # ── System ──
    try:
        db_size = _human_size(os.path.getsize(DB_FILE))
    except OSError:
        db_size = 'unknown'
    try:
        flask_version = metadata.version('flask')
    except metadata.PackageNotFoundError:
        flask_version = 'unknown'
    tables = [(t, c.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]) for t in ADMIN_TABLES]

    return {
        'total_users': len(people),
        'new_7': joined_since(week_start), 'new_30': joined_since(month_start),
        'active_today': active_since(today_start),
        'active_7': active_since(week_start), 'active_30': active_since(month_start),
        'users': users,
        'records_chart': records_chart, 'records_14': sum(records_chart['counts']),
        'page_views': page_views,
        'perf': perf, 'slowest': slowest,
        'avg_today': avg_today, 'requests_today': requests_today,
        'errors_24h': errors_since(day_ago), 'errors_7d': errors_since(week_ago),
        'errors': errors,
        'db_size': db_size, 'tables': tables,
        'python_version': platform.python_version(), 'flask_version': flask_version,
        'utc_now': _utc_stamp(now_utc),
    }


@app.route('/admin')
@login_required
def admin():
    # 404, not 403: to everyone but the owner this page does not exist.
    if not is_owner(current_user):
        abort(404)
    return render_template('admin.html', s=admin_stats(get_db()))


# INITIALIZATION PARA SA PYTHONANYWHERE
init_db()