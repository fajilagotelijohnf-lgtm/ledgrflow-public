"""Obligation due-date arithmetic.

Single source of truth. Before this module the same calculation was copied
into check_due(), record(), and enrich(), and the copies had diverged --
which is how bug #2 (AttributeError on sqlite3.Row) went unnoticed.

Every function takes a plain dict. Passing a sqlite3.Row raises TypeError
rather than failing silently, because Row has no .get().
"""

import calendar
from datetime import date, timedelta

PERIOD_LABELS = {"Daily": "days", "Weekly": "weeks", "Monthly": "months"}

# Clamp every monthly due day to 28 so February can never produce an invalid
# date. Matches the behaviour app.py has always had.
MAX_MONTH_DAY = 28


def _require_dict(ob):
    if not isinstance(ob, dict):
        raise TypeError(
            f"schedule functions take a plain dict, got {type(ob).__name__}. "
            "Wrap sqlite3.Row with dict(row) at the call site."
        )


def _parse_date(raw, fallback):
    """Parse an ISO date, tolerating a trailing timestamp. None if unparseable."""
    if not raw:
        return fallback
    try:
        return date.fromisoformat(str(raw)[:10])
    except (ValueError, TypeError):
        return None


def _num(value, default=0.0):
    try:
        return float(value if value is not None else default)
    except (ValueError, TypeError):
        return default


def _add_months(anchor, months, day):
    m = anchor.month - 1 + months
    y = anchor.year + (m // 12)
    m = (m % 12) + 1
    return date(y, m, min(day, MAX_MONTH_DAY))


def is_recurring(ob):
    _require_dict(ob)
    return ob.get("schedule_type") in ("Continuous", "Installment")


# A payment within one centavo per period of the full amount counts as full.
# 5,000 over three months is 1,666.67 a month; three payments of 1,666.66
# make 4,999.98, and plain int(4999.98 / 1666.67) == 2 left the last month
# owing forever.
CENTAVO = 0.01


def periods_elapsed(ob, today):
    """How many whole periods the recorded payments cover.

    period_base / paid_base are set when the per-period amount is edited:
    the periods already settled at the old amount, and the money that
    settled them. Only the remainder is divided by the current amount, so an
    edit never re-counts the past (Phase 2).
    """
    _require_dict(ob)
    per = period_amount(ob)
    if per <= 0:
        return 0
    base_n = int(_num(ob.get("period_base")))
    rest = max(_num(ob.get("amount_paid")) - _num(ob.get("paid_base")), 0.0)
    n = int(rest / per)
    if rest + CENTAVO * (n + 1) >= per * (n + 1) - 1e-9:
        n += 1
    return base_n + n


def _due_for_index(ob, start, k):
    """The due date of period k (0-based) counted from the start date."""
    if ob.get("schedule_type") == "Installment":
        return _add_months(start, k, start.day)
    frequency = ob.get("frequency") or "Monthly"
    if frequency == "Daily":
        return start + timedelta(days=k)
    if frequency == "Weekly":
        return start + timedelta(weeks=k)
    due_day = int(_num(ob.get("day_of_month"))) or start.day
    return _add_months(start, k, due_day)


def next_due_date(ob, today):
    """The next unpaid period's due date, or None if there is none."""
    _require_dict(ob)
    stype = ob.get("schedule_type")

    if stype == "Exact Date":
        raw = ob.get("due_date")
        return _parse_date(raw, None) if raw else None

    start = _parse_date(ob.get("start_date"), today)
    if start is None:
        return None

    elapsed = periods_elapsed(ob, today)
    if stype == "Installment":
        duration = int(_num(ob.get("duration"), 1)) or 1
        if elapsed >= duration:
            return None
    return _due_for_index(ob, start, elapsed)


def period_amount(ob):
    """What one period of this obligation costs."""
    _require_dict(ob)
    if ob.get("schedule_type") == "Installment":
        duration = int(_num(ob.get("duration"), 1)) or 1
        total = _num(ob.get("total_amount")) or _num(ob.get("amount"))
        return round(total / duration, 2) if duration else total
    return _num(ob.get("amount"))


def periods_overdue(ob, today):
    """How many due dates have passed without payment.

    Paying once advances next_due by one period, which can still be in the
    past. Without this the UI can only show "Pending", and the user cannot
    tell whether the app is broken or they simply owe more than one period.
    """
    _require_dict(ob)
    due = next_due_date(ob, today)
    if due is None or due > today:
        return 0

    stype = ob.get("schedule_type")
    if stype == "Exact Date":
        return 1

    if stype == "Installment":
        # Never claim more periods than the term has left.
        duration = int(_num(ob.get("duration"), 1)) or 1
        remaining = max(duration - periods_elapsed(ob, today), 0)
        count = _elapsed_periods_between(due, today, "Monthly", ob)
        return min(count, remaining)

    return _elapsed_periods_between(due, today, ob.get("frequency") or "Monthly", ob)


def _elapsed_periods_between(due, today, frequency, ob):
    """Count k >= 0 where due + k periods still falls on or before today."""
    if frequency == "Daily":
        return (today - due).days + 1
    if frequency == "Weekly":
        return (today - due).days // 7 + 1

    months = (today.year - due.year) * 12 + (today.month - due.month)
    anchor = _add_months(due, months, due.day)
    if anchor > today:
        months -= 1
    return months + 1


def catchup_amount(ob, today):
    """What it would take to bring this obligation current."""
    _require_dict(ob)
    return round(periods_overdue(ob, today) * period_amount(ob), 2)


def settle_amount(ob, today):
    """The single payment that clears this obligation ("Settle Up").

    One-time and installment: everything still owed. Continuous has no end,
    so it is every overdue period, or the current one when nothing is
    overdue. Money already put toward the current period is taken off, so
    the payment lands exactly on a period boundary.

    An installment whose amount was edited (period_base / paid_base set) is
    priced from the periods left, not from total - paid: the periods settled
    before the edit were paid at the old amount, and total - paid would
    charge the difference a second time.
    """
    _require_dict(ob)
    stype = ob.get("schedule_type")
    paid = _num(ob.get("amount_paid"))
    if stype == "Exact Date":
        return max(round(_num(ob.get("amount")) - paid, 2), 0.0)
    if stype not in ("Installment", "Continuous"):
        return 0.0
    per = period_amount(ob)
    if per <= 0:
        return 0.0
    progress = period_progress(ob, today)[0]
    if stype == "Installment":
        duration = int(_num(ob.get("duration"), 1)) or 1
        left = duration - periods_elapsed(ob, today)
        if left <= 0:
            return 0.0
        if not int(_num(ob.get("period_base"))) and not _num(ob.get("paid_base")):
            total = _num(ob.get("total_amount")) or _num(ob.get("amount"))
            return max(round(total - paid, 2), 0.0)
        return max(round(left * per - progress, 2), 0.0)
    periods = max(periods_overdue(ob, today), 1)
    return max(round(periods * per - progress, 2), 0.0)


def rebase(ob, today):
    """Freeze what has been paid so far, before the per-period amount changes.

    Returns the period_base / paid_base to store alongside the new amount.
    Twelve months paid at 1,000 stay twelve months after the bill rises to
    1,200; a partial payment carries over into the next period.
    """
    _require_dict(ob)
    n = periods_elapsed(ob, today)
    consumed = (_num(ob.get("paid_base"))
                + (n - int(_num(ob.get("period_base")))) * period_amount(ob))
    consumed = min(consumed, _num(ob.get("amount_paid")))
    return {"period_base": n, "paid_base": round(consumed, 2)}


def period_progress(ob, today):
    """(paid toward the current period, cost of one period).

    Makes a partial payment visible: it does not move the due date, so
    without this it looked as if the money had disappeared.
    """
    _require_dict(ob)
    per = period_amount(ob)
    rest = max(_num(ob.get("amount_paid")) - _num(ob.get("paid_base")), 0.0)
    settled = periods_elapsed(ob, today) - int(_num(ob.get("period_base")))
    return (max(round(rest - settled * per, 2), 0.0), per)


def status_for(ob, today, lead_days=3):
    """'Paid' (shown under Completed) or 'Pending' (Active).

    Recurring obligations return to Active lead_days before the next due
    date and leave it as soon as the current period is paid. A fully paid
    installment stays Paid. Exact Date is one-time.
    """
    _require_dict(ob)
    if ob.get("schedule_type") == "Exact Date":
        amount = _num(ob.get("amount"))
        paid = _num(ob.get("amount_paid"))
        return "Paid" if amount > 0 and paid + CENTAVO >= amount else "Pending"
    due = next_due_date(ob, today)
    if due is None:
        return "Paid"
    return "Pending" if (due - today).days <= lead_days else "Paid"


def _first_index_from(ob, start, k, today):
    """The first period index >= k whose due date is on or after today."""
    due = _due_for_index(ob, start, k)
    if due >= today:
        return k
    gap = (today - due).days
    if ob.get("schedule_type") != "Installment":
        frequency = ob.get("frequency") or "Monthly"
        if frequency == "Daily":
            return k + gap
        if frequency == "Weekly":
            return k + (gap + 6) // 7
    k += (today.year - due.year) * 12 + (today.month - due.month)
    if _due_for_index(ob, start, k) < today:
        k += 1
    return k


def reminder_plan(ob, today):
    """What a calendar reminder for this obligation should say, or None.

    Returns {"start": date, "freq": None | "DAILY" | "WEEKLY" | "MONTHLY",
    "count": None | int}: the first due date on or after today, how it
    repeats, and for an installment how many due dates are left from there.

    The dates are the ones _due_for_index produces -- monthly days clamped
    to 28, weekly counted from the start date -- so the phone's calendar and
    the app never disagree about when something is due. When the item is
    behind, the missed dates are skipped: a reminder in the past never
    fires. None means there is nothing upcoming to remind about (paid off,
    no date, or a one-time date that has already passed).
    """
    _require_dict(ob)
    stype = ob.get("schedule_type")

    if stype == "Exact Date":
        due = next_due_date(ob, today)
        if due is None or due < today or status_for(ob, today) == "Paid":
            return None
        return {"start": due, "freq": None, "count": None}

    if stype not in ("Installment", "Continuous"):
        return None
    start = _parse_date(ob.get("start_date"), today)
    if start is None:
        return None
    k = _first_index_from(ob, start, periods_elapsed(ob, today), today)

    if stype == "Installment":
        duration = int(_num(ob.get("duration"), 1)) or 1
        if k >= duration:
            return None
        return {"start": _due_for_index(ob, start, k), "freq": "MONTHLY",
                "count": duration - k}

    frequency = ob.get("frequency") or "Monthly"
    freq = {"Daily": "DAILY", "Weekly": "WEEKLY"}.get(frequency, "MONTHLY")
    return {"start": _due_for_index(ob, start, k), "freq": freq, "count": None}


def schedule_rows(ob, today, count=6):
    """Rows for the payment-schedule view.

    Installment: every period of the term. Continuous: the next `count`
    unpaid periods, so paying ahead is one tap. Exact Date: none.
    """
    _require_dict(ob)
    stype = ob.get("schedule_type")
    if stype not in ("Continuous", "Installment"):
        return []
    start = _parse_date(ob.get("start_date"), today)
    if start is None:
        return []
    n = periods_elapsed(ob, today)
    per = period_amount(ob)
    if stype == "Installment":
        indexes = range(int(_num(ob.get("duration"), 1)) or 1)
    else:
        indexes = range(n, n + count)
    return [{"number": k + 1, "due": _due_for_index(ob, start, k),
             "paid": k < n, "amount": per} for k in indexes]


# ── CREDIT CARD STATEMENTS ───────────────────────────────────────────────────
# Plain values in, dates out: a card is an account, not an obligation, so
# there is no dict to pass. Unlike MAX_MONTH_DAY above, a card's days are NOT
# clamped to the 28th -- a bank that cuts off on the 31st cuts off on the last
# day of a shorter month, and telling the user the 28th would be a day early
# in the wrong direction for nothing.

def _card_day(raw):
    """A day of the month 1-31 as an int, or 0 when it is unset or unusable."""
    if isinstance(raw, bool):
        return 0
    try:
        day = int(raw)
    except (ValueError, TypeError):
        return 0
    return day if 1 <= day <= 31 else 0


def _day_in_month(year, month, day):
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def card_statement(statement_day, due_day, today):
    """(statement_date, due_date) for a credit card, or None.

    statement_date is the most recent cut-off on or before `today`; due_date
    is the first payment due day strictly after it. When a month is shorter
    than the day asked for, its last day is used. None when either day is
    unset (0) or out of range: the card then shows no statement line.
    """
    s_day, d_day = _card_day(statement_day), _card_day(due_day)
    if not s_day or not d_day or not isinstance(today, date):
        return None

    stmt = _day_in_month(today.year, today.month, s_day)
    if stmt > today:
        year, month = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
        stmt = _day_in_month(year, month, s_day)

    due = _day_in_month(stmt.year, stmt.month, d_day)
    if due <= stmt:
        year, month = (stmt.year, stmt.month + 1) if stmt.month < 12 else (stmt.year + 1, 1)
        due = _day_in_month(year, month, d_day)
    return stmt, due
