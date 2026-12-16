"""ICS (iCalendar, RFC 5545) export for project milestones and single tasks.

Hand-rolled because the output is simple enough not to warrant a new
dependency. Produces a ``text/calendar`` payload that researchers can
import into Google Calendar, Apple Calendar, or Outlook.

Times are written in UTC, so each event lands on the right instant and the
calendar app shows it in the reader's own zone. A task's own zone does not
travel with the event; :func:`build_task_ics` names it in the description.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Iterable

from django.utils import timezone

from apps.tasks.models import Milestone, Task
from apps.tasks.timezones import format_when


_LINE_ENDING = "\r\n"
# RFC 5545 §3.1: content lines longer than this many octets are folded.
_FOLD_OCTETS = 75
# How long a task's "Starts" and "Due" events last.
TASK_EVENT_LENGTH = timedelta(minutes=30)
# What a task's event titles start with, so they stand out in a calendar.
TASK_EVENT_PREFIX = "i-CONNECTS Task"


def _escape(value: str) -> str:
    """Escape special characters for an iCalendar TEXT value (RFC 5545 §3.3.11)."""
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _escape_multiline(value: str) -> str:
    """Escape TEXT value and fold newlines to the literal ``\\n`` sequence."""
    return _escape(value).replace("\r\n", "\\n").replace("\n", "\\n")


def _format_utc(dt: datetime) -> str:
    """Format a datetime as a UTC iCalendar ``DATE-TIME`` (``YYYYMMDDTHHMMSSZ``)."""
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt.astimezone(dt_timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _fold(line: str) -> str:
    """Fold a content line at 75 octets (RFC 5545 §3.1): each continuation
    starts with a space. Never splits a multi-byte UTF-8 character."""
    if len(line.encode("utf-8")) <= _FOLD_OCTETS:
        return line
    pieces: list[str] = []
    current = ""
    size = 0
    limit = _FOLD_OCTETS
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > limit:
            pieces.append(current)
            # Continuation lines spend one octet on the leading space.
            current, size, limit = char, width, _FOLD_OCTETS - 1
        else:
            current += char
            size += width
    pieces.append(current)
    return (_LINE_ENDING + " ").join(pieces)


def _serialize(lines: list[str]) -> str:
    return _LINE_ENDING.join(_fold(line) for line in lines) + _LINE_ENDING


def build_ics(milestones: Iterable[Milestone], *, calendar_name: str) -> str:
    """Build an RFC 5545 VCALENDAR string from an iterable of milestones.

    Milestones with no ``start_date`` and no ``end_date`` are skipped
    (there is nothing to subscribe to). If only one endpoint is set, it
    is used for both DTSTART and DTEND so the event shows at a single
    point in time.
    """
    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//i-CONNECTS//Milestones//EN",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{_escape(calendar_name)}",
    ]

    dtstamp = _format_utc(timezone.now())

    for milestone in milestones:
        start = milestone.start_date
        end = milestone.end_date
        if start is None and end is None:
            continue
        if start is None:
            start = end
        if end is None:
            end = start

        lines.append("BEGIN:VEVENT")
        lines.append(f"UID:milestone-{milestone.pk}@iconnects")
        lines.append(f"DTSTAMP:{dtstamp}")
        lines.append(f"DTSTART:{_format_utc(start)}")
        lines.append(f"DTEND:{_format_utc(end)}")
        lines.append(f"SUMMARY:{_escape(milestone.name)}")
        if milestone.description:
            lines.append(f"DESCRIPTION:{_escape_multiline(milestone.description)}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return _serialize(lines)


def build_task_ics(task: Task, member=None, *, url: str = "") -> str:
    """Build an RFC 5545 VCALENDAR string for one task.

    The task becomes up to two short events, titled "i-CONNECTS Task –
    Starts: <name>" at its start date and "i-CONNECTS Task – Due: <name>" at
    its deadline, each left out when that date is not set. The dates are
    ``member``'s own where a Lead gave them some (their original part, see
    :meth:`Task.part_date`), else the task's; pass ``member=None`` for the
    task's own.

    Both events carry the same labelled description, one line each:
    Task, Project, Starts (when set), Due (when set) and Link (when given).

    Each event keeps the same UID across downloads, so importing the file
    again updates the events rather than adding copies.
    """
    entries = task.date_entries()
    dates = []
    for field, kind, label in (
        ("start_date", "start", "Starts"),
        ("deadline", "due", "Due"),
    ):
        value, zone, _source = task.part_date(member, field, entries=entries)
        if value is not None:
            dates.append((kind, label, value, zone))

    details = [f"Task: {task.name}", f"Project: {task.project.name}"]
    details += [f"{label}: {format_when(value, zone)} ({zone})" for _k, label, value, zone in dates]
    if url:
        details.append(f"Link: {url}")
    description = _escape_multiline("\n".join(details))

    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//i-CONNECTS//Tasks//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]
    dtstamp = _format_utc(timezone.now())

    for kind, label, value, _zone in dates:
        lines.append("BEGIN:VEVENT")
        lines.append(f"UID:task-{task.pk}-{kind}@iconnects")
        lines.append(f"DTSTAMP:{dtstamp}")
        lines.append(f"DTSTART:{_format_utc(value)}")
        lines.append(f"DTEND:{_format_utc(value + TASK_EVENT_LENGTH)}")
        lines.append(f"SUMMARY:{_escape(f'{TASK_EVENT_PREFIX} – {label}: {task.name}')}")
        lines.append(f"DESCRIPTION:{description}")
        if url:
            lines.append(f"URL:{url}")
        lines.append("TRANSP:TRANSPARENT")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return _serialize(lines)
