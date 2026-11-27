"""Build an iCalendar (RFC 5545) file holding one all-day reminder.

Pure text-building: plain values in, a string out. No Flask and no database,
so it can be tested on its own. What to remind about (the date, how it
repeats) is decided by schedule.reminder_plan(); this module only writes it
down in the format a phone's calendar app will accept.
"""

import re
import unicodedata
from datetime import timedelta

PRODID = "-//LedgrFlow//Bill Reminder//EN"
FREQUENCIES = ("DAILY", "WEEKLY", "MONTHLY")
MAX_OCTETS = 75  # per line, not counting the CRLF (RFC 5545 section 3.1)

_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")


def escape_text(value):
    """Escape a TEXT value: backslash, semicolon, comma and newline.

    The backslash goes first, or the ones added for the others would be
    doubled. Other control characters have no escape and are dropped.
    """
    s = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    s = _CONTROL.sub("", s)
    return (s.replace("\\", "\\\\").replace(";", "\\;")
             .replace(",", "\\,").replace("\n", "\\n"))


def fold(line):
    """Fold one content line to at most 75 octets per physical line.

    The limit is in bytes, not characters (a peso sign is three), and a
    continuation line starts with a space that counts toward its 75. A fold
    never lands inside a multi-byte character: a calendar app that decodes
    line by line would show two broken halves.
    """
    raw = line.encode("utf-8")
    parts = []
    limit = MAX_OCTETS
    while len(raw) > limit:
        cut = limit
        while cut > 0 and (raw[cut] & 0xC0) == 0x80:
            cut -= 1
        parts.append(raw[:cut])
        raw = raw[cut:]
        limit = MAX_OCTETS - 1
    parts.append(raw)
    return "\r\n ".join(p.decode("utf-8") for p in parts)


def safe_filename(name, fallback="bill"):
    """An ASCII download name: letters, digits, hyphen, underscore, '.ics'.

    The name is the user's own text and goes into a response header, so
    quotes, slashes, line breaks and anything non-ASCII are taken out rather
    than escaped. Accents are reduced to their base letter first.
    """
    ascii_name = (unicodedata.normalize("NFKD", str(name or ""))
                  .encode("ascii", "ignore").decode("ascii"))
    slug = re.sub(r"[^A-Za-z0-9_]+", "-", ascii_name).strip("-_")[:60].strip("-_")
    return (slug or fallback) + ".ics"


def build_ics(*, uid, summary, description, start, dtstamp, freq=None, count=None):
    """The text of a VCALENDAR with one all-day VEVENT and a one-day-before alarm.

    start    date of the first (or only) occurrence. All-day dates carry no
             time zone on purpose: the reminder belongs to the calendar day.
    dtstamp  when the file was made, as a naive datetime in UTC.
    freq     None for a single event, or DAILY / WEEKLY / MONTHLY.
    count    how many occurrences in total, None for no end. One occurrence
             is written as a single event.
    """
    if freq is not None and freq not in FREQUENCIES:
        raise ValueError(f"unsupported frequency: {freq!r}")

    title = escape_text(summary)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:" + PRODID,
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        "UID:" + escape_text(uid),
        "DTSTAMP:" + dtstamp.strftime("%Y%m%dT%H%M%SZ"),
        "DTSTART;VALUE=DATE:" + start.strftime("%Y%m%d"),
        "DTEND;VALUE=DATE:" + (start + timedelta(days=1)).strftime("%Y%m%d"),
        "SUMMARY:" + title,
        "DESCRIPTION:" + escape_text(description),
        "TRANSP:TRANSPARENT",  # a reminder, not time the user is busy
    ]
    if freq and (count is None or count > 1):
        rule = "RRULE:FREQ=" + freq
        if count is not None:
            rule += f";COUNT={int(count)}"
        if freq == "MONTHLY":
            rule += f";BYMONTHDAY={start.day}"
        lines.append(rule)
    lines += [
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        "DESCRIPTION:" + title,
        "TRIGGER:-P1D",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "".join(fold(l) + "\r\n" for l in lines)
