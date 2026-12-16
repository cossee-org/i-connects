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
# How long a task's event lasts when it has only one of its two dates.
TASK_EVENT_LENGTH = timedelta(minutes=30)
# What a task's event title starts with, so it stands out in a calendar.
TASK_EVENT_PREFIX = "i-CONNECTS: "
# The longest a task's event title gets; a longer task name is cut short
# and ends in "...".
TASK_EVENT_TITLE_MAX = 60


def task_event_title(name: str) -> str:
    """ "i-CONNECTS: <name>", the name cut short with "..." when the whole
    would run past ``TASK_EVENT_TITLE_MAX`` characters."""
    room = TASK_EVENT_TITLE_MAX - len(TASK_EVENT_PREFIX)
    if len(name) > room:
        name = name[: room - 3].rstrip() + "..."
    return TASK_EVENT_PREFIX + name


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
    """Build an RFC 5545 VCALENDAR string for one task, as one event.

    - Start date and deadline: one event spanning them.
    - Only one of the two: a short event at it.
    - Neither: no event.

    The event is titled "i-CONNECTS: <name>" (see :func:`task_event_title`).

    A start date that is not before the deadline cannot make a range, so the
    task is shown at its deadline alone. The dates are ``member``'s own where
    a Lead gave them some (their original part, see :meth:`Task.part_date`),
    else the task's; pass ``member=None`` for the task's own.

    The description is paragraphs separated by a blank line:
    'Schedule for task "<name>" in project "<project>".', then "Starts on
    <date> <zone>" (when set), "Ends on <date> <zone>" (when set) and
    "Access the task in i-CONNECTS <link>" (when given). The event's UID is
    the same
    across downloads, whichever shape it takes, so importing the file again
    replaces the event rather than adding a copy.
    """
    entries = task.date_entries()
    start, start_zone, _ = task.part_date(member, "start_date", entries=entries)
    due, due_zone, _ = task.part_date(member, "deadline", entries=entries)

    details = [f'Schedule for task "{task.name}" in project "{task.project.name}".']
    if start is not None:
        details.append(f"Starts on {format_when(start, start_zone)} ({start_zone})")
    if due is not None:
        details.append(f"Ends on {format_when(due, due_zone)} ({due_zone})")
    if url:
        details.append(f"Access the task in i-CONNECTS {url}")

    if start is not None and due is not None and start < due:
        begin, end = start, due
    elif due is not None:
        begin, end = due, due + TASK_EVENT_LENGTH
    elif start is not None:
        begin, end = start, start + TASK_EVENT_LENGTH
    else:
        begin = None

    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//i-CONNECTS//Tasks//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]
    if begin is not None:
        lines += [
            "BEGIN:VEVENT",
            f"UID:task-{task.pk}@iconnects",
            f"DTSTAMP:{_format_utc(timezone.now())}",
            f"DTSTART:{_format_utc(begin)}",
            f"DTEND:{_format_utc(end)}",
            f"SUMMARY:{_escape(task_event_title(task.name))}",
            f"DESCRIPTION:{_escape_multiline((chr(10) * 2).join(details))}",
        ]
        if url:
            lines.append(f"URL:{url}")
        lines += ["TRANSP:TRANSPARENT", "END:VEVENT"]

    lines.append("END:VCALENDAR")
    return _serialize(lines)
