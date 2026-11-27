"""Input coercion and (from Plan 1b) authorisation guards.

Four routes called float() on raw form input with no guard, returning
HTTP 500 on anything non-numeric. These helpers never raise.

NaN and Infinity are rejected explicitly: float("nan") parses fine but
poisons every later comparison, and a NaN written to a balance column is
not recoverable.
"""

import math

MAX_MONEY = 1e12


def money(raw, default=0.0, minimum=0.0, maximum=MAX_MONEY):
    """Parse a user-supplied amount. Never raises."""
    if raw is None or isinstance(raw, (list, dict, tuple, set)):
        return default
    if isinstance(raw, bool):
        return default
    try:
        if isinstance(raw, (int, float)):
            value = float(raw)
        else:
            cleaned = str(raw).replace(",", "").strip()
            if not cleaned:
                return default
            value = float(cleaned)
    except (ValueError, TypeError):
        return default

    if math.isnan(value) or math.isinf(value):
        return default
    return max(minimum, min(value, maximum))


def positive_int(raw, default=0, minimum=0, maximum=600):
    """Parse a user-supplied count such as a duration in months."""
    if raw is None or isinstance(raw, bool):
        return default
    try:
        value = int(str(raw).replace(",", "").strip())
    except (ValueError, TypeError):
        return default
    if value < minimum:
        return default
    return min(value, maximum)


# Tables a guard may query. The table name is interpolated into SQL, so it
# must never come from user input -- this whitelist is what enforces that.
_OWNED_TABLES = frozenset({
    "accounts", "obligations", "goals", "budgets",
    "transactions", "planned_expenses", "notifications",
})


def owned_row(conn, table, row_id, user_id):
    """Return the row if it exists and belongs to user_id, else None.

    Central authorisation check. record() previously used account ids
    straight from the form with no user_id filter, letting any authenticated
    user move money in another's account (spec 4.1).
    """
    if table not in _OWNED_TABLES:
        raise ValueError(f"{table!r} is not an ownable table")
    try:
        rid = int(row_id)
    except (TypeError, ValueError):
        return None
    return conn.execute(
        f"SELECT * FROM {table} WHERE id=? AND user_id=?", (rid, user_id)
    ).fetchone()


import time
from collections import defaultdict

# Fixed-window counters, in process.
#
# LIMITATION, stated so nobody assumes otherwise: this dict does not survive
# a worker restart and is not shared between workers. PythonAnywhere's free
# tier runs a single worker, so it is adequate there. Any multi-worker
# deployment must move this to a database table.
_RATE_BUCKETS = defaultdict(list)


def rate_limit(bucket, identifier, max_attempts, window_seconds, now=None):
    """Record an attempt. Return True if it is allowed, False if throttled."""
    now = time.time() if now is None else now
    key = (bucket, str(identifier))
    recent = [t for t in _RATE_BUCKETS[key] if now - t < window_seconds]
    if len(recent) >= max_attempts:
        _RATE_BUCKETS[key] = recent
        return False
    recent.append(now)
    _RATE_BUCKETS[key] = recent
    return True


def reset_rate_limit(bucket, identifier):
    """Clear a counter, e.g. after a successful login."""
    _RATE_BUCKETS.pop((bucket, str(identifier)), None)


def clear_all_rate_limits():
    """Test helper. Never call this from application code."""
    _RATE_BUCKETS.clear()
