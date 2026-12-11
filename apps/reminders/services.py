"""Sending reminders, and reading back who was reminded.

A Lead reminds, on an open task:

- **assignees** who have not marked their part done
  (:data:`ReminderKind.PART_NOT_DONE`), and
- **reviewers**, while parts marked done are waiting for a review
  (:data:`ReminderKind.PART_NOT_REVIEWED`). Each current reviewer is
  reminded of the parts waiting that they may review: every part, unless a
  Lead assigned the part to other reviewers only (``AssigneeReviewer``) —
  and never their own.

Either goes to everyone it can reach (:func:`send_reminders` with no
``member_ids``) or to the people the Lead picked. Each person gets an in-app
notification of their own straight away, and an email queued for after the
transaction commits (:func:`apps.reminders.tasks.send_reminder_email_task`).
Both are recorded on a :class:`ReminderRecipient` row.

Who can be reminded is always read from the task as it is now; nothing is
stored to go stale. A completed task reminds no one, and the Lead sending a
reminder is never sent it themselves. A member reminded of the same thing on
the same task within ``settings.REMINDER_COOLDOWN_MINUTES`` is skipped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Iterable

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.core.enums import TaskStatus

from .models import (
    MAX_NOTE_LENGTH,
    Reminder,
    ReminderAudience,
    ReminderKind,
    ReminderRecipient,
)


@dataclass
class ReminderOutcome:
    """What one :func:`send_reminders` call did."""

    # None when nobody was reminded.
    reminder: Reminder | None = None
    # The members reminded, and those skipped because they were reminded of
    # the same thing too recently.
    reminded: list = field(default_factory=list)
    cooling_down: list = field(default_factory=list)


# ---------------------------------------------------------------------------
# Who can be reminded
# ---------------------------------------------------------------------------


def _current_parts(task) -> dict:
    """Each part's current TaskLog, keyed by ``(member id, copy_no)``: every
    assignee's original and each duplicate (``tasks.models.current_parts_of``)."""
    from apps.tasks.models import current_parts_of

    return current_parts_of(task.task_logs.order_by("-created_at", "-id"))


def reachable_users(member, *, exclude_user=None) -> list:
    """The active accounts a reminder to ``member`` reaches — each user of a
    team membership — less ``exclude_user`` (the Lead sending it)."""
    users = member.users.filter(is_active=True)
    if exclude_user is not None:
        users = users.exclude(pk=exclude_user.pk)
    return list(users.order_by("id"))


def remindable_assignees(task, *, exclude_user=None) -> list[tuple]:
    """``(member, parts)`` for each current assignee who has not marked every
    part of theirs done, where ``parts`` are their parts still not done --
    the original and any duplicate -- (empty if they have no entry yet).
    Nobody on a completed task, and nobody the reminder could reach only
    through ``exclude_user``."""
    from apps.tasks.models import parts_of

    if task.status == TaskStatus.COMPLETED:
        return []
    members = list(task.assigned_members.filter(deleted=False).order_by("id"))
    undone: dict[int, list] = {}
    for member, _copy_no, log in parts_of(members, _current_parts(task)):
        if log is not None and log.status == TaskStatus.COMPLETED:
            continue
        logs = undone.setdefault(member.pk, [])
        if log is not None:
            logs.append(log)
    result = []
    for member in members:
        if member.pk not in undone:
            continue
        if not reachable_users(member, exclude_user=exclude_user):
            continue
        result.append((member, undone[member.pk]))
    return result


def parts_awaiting_review(task) -> list:
    """Current assignees' parts marked done and not yet reviewed, on a task
    under review. A verified part is left out: it takes no review."""
    if not task.needs_review:
        return []
    current = _current_parts(task)
    assigned = set(task.assigned_members.values_list("pk", flat=True))
    return [
        log
        for (member_id, _copy_no), log in sorted(current.items())
        if member_id in assigned
        and log.status == TaskStatus.COMPLETED
        and log.reviewed_at is None
        and log.verified_at is None
    ]


def remindable_reviewers(task, *, exclude_user=None) -> list[tuple]:
    """``(member, parts)`` for each current reviewer, while parts wait for a
    review: ``parts`` are the waiting parts, less the reviewer's own. A
    reviewer whose own part is the only one waiting has nothing to review
    and is left out, as is everyone on a completed task.

    A part a Lead assigned reviewers to waits on them alone, so it is left
    out of every other reviewer's list (``Task.may_review_part``)."""
    if task.status == TaskStatus.COMPLETED:
        return []
    awaiting = parts_awaiting_review(task)
    if not awaiting:
        return []
    from apps.tasks.models import resolve_part_reviewers

    by_part = task.part_reviewers_by_part()
    # Each waiting part's reviewers: its own, a duplicate's original's, or
    # none (open to every reviewer).
    assigned = {
        log.pk: resolve_part_reviewers(by_part, log.assigned_to_id, log.copy_no)[0]
        for log in awaiting
    }
    result = []
    for member in task.reviewers.filter(deleted=False).order_by("id"):
        theirs = [
            log
            for log in awaiting
            if log.assigned_to_id != member.pk
            and (not assigned[log.pk] or member.pk in assigned[log.pk])
        ]
        if not theirs:
            continue
        if not reachable_users(member, exclude_user=exclude_user):
            continue
        result.append((member, theirs))
    return result


def candidates(task, kind, *, exclude_user=None) -> list[tuple]:
    if kind == ReminderKind.PART_NOT_DONE:
        return remindable_assignees(task, exclude_user=exclude_user)
    if kind == ReminderKind.PART_NOT_REVIEWED:
        return remindable_reviewers(task, exclude_user=exclude_user)
    raise ValueError(f"Unknown reminder kind: {kind!r}")


def recently_reminded(task, kind, *, now=None) -> set[int]:
    """Ids of the members reminded of ``kind`` on ``task`` within the
    cooldown."""
    now = now or timezone.now()
    since = now - timedelta(minutes=settings.REMINDER_COOLDOWN_MINUTES)
    return set(
        ReminderRecipient.objects.filter(
            reminder__task=task,
            reminder__kind=kind,
            reminder__created_at__gte=since,
            member__isnull=False,
        ).values_list("member_id", flat=True)
    )


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def _member_label(member) -> str:
    """How a member is named in a reminder: a team by its own name."""
    return member.name or member.display_name


def _sender_label(sent_by, sent_by_user) -> str:
    if sent_by is not None:
        return sent_by.display_name
    if sent_by_user is not None:
        return sent_by_user.name or sent_by_user.email
    return "A Lead"


def _notification_text(task, kind, parts, sender: str, note: str) -> tuple[str, str]:
    project = task.project.name
    if kind == ReminderKind.PART_NOT_DONE:
        title = f"Reminder: your part of {task.name}"
        if len(parts) > 1:
            body = (
                f"{sender} reminded you to finish your {len(parts)} parts "
                f"still open and mark them done. In project {project}."
            )
        else:
            body = (
                f"{sender} reminded you to finish your part and mark it done. "
                f"In project {project}."
            )
    else:
        names = ", ".join(_member_label(log.assigned_to) for log in parts)
        title = f"Reminder: parts waiting for your review on {task.name}"
        body = (
            f"{sender} reminded you to review the parts marked done: {names}. "
            f"In project {project}."
        )
    if note:
        body += f"\n\nNote from {sender}: {note}"
    return title, body


def _queue_email(recipient_id: int):
    """An ``on_commit`` callback that queues one reminder email. A named
    function, so a test capturing callbacks can tell what it queues."""
    from .tasks import send_reminder_email_task

    def queue_reminder_email() -> None:
        send_reminder_email_task.delay(recipient_id)

    return queue_reminder_email


def send_reminders(
    task,
    *,
    kind: str,
    sent_by=None,
    sent_by_user=None,
    member_ids: Iterable[int] | None = None,
    note: str = "",
) -> ReminderOutcome:
    """Remind the assignees or reviewers of ``task``, in-app and by email.

    ``member_ids`` None reminds everyone :func:`candidates` names (audience
    *all*); otherwise those of them whose ids are given (audience
    *individual*) — an id that cannot be reminded is ignored. ``sent_by`` is
    the Lead's membership and ``sent_by_user`` their account, who is never
    reminded themselves. Members within the cooldown are skipped and listed
    in the outcome. When nobody is left, nothing is written.
    """
    note = (note or "").strip()[:MAX_NOTE_LENGTH]
    eligible = candidates(task, kind, exclude_user=sent_by_user)
    audience = ReminderAudience.ALL
    if member_ids is not None:
        wanted = {int(pk) for pk in member_ids}
        eligible = [(m, parts) for m, parts in eligible if m.pk in wanted]
        audience = ReminderAudience.INDIVIDUAL

    cooling = recently_reminded(task, kind)
    outcome = ReminderOutcome(
        cooling_down=[m for m, _ in eligible if m.pk in cooling]
    )
    eligible = [(m, parts) for m, parts in eligible if m.pk not in cooling]
    if not eligible:
        return outcome

    from apps.notifications.services import create_notification

    sender = _sender_label(sent_by, sent_by_user)
    with transaction.atomic():
        reminder = Reminder.objects.create(
            project=task.project,
            task=task,
            kind=kind,
            audience=audience,
            sent_by=sent_by,
            sent_by_user=sent_by_user,
            note=note,
        )
        for member, parts in eligible:
            title, body = _notification_text(task, kind, parts, sender, note)
            for user in reachable_users(member, exclude_user=sent_by_user):
                # One notification per person, so each reads their own.
                notification = create_notification(
                    users=[user],
                    title=title,
                    body=body,
                    project=task.project,
                    route="tasks:detail",
                    route_kwargs={"project_pk": task.project_id, "pk": task.pk},
                )
                recipient = ReminderRecipient.objects.create(
                    reminder=reminder,
                    member=member,
                    user=user,
                    notification=notification,
                )
                recipient.parts.set(parts)
                transaction.on_commit(
                    _queue_email(recipient.pk),
                    # A broker that is down must not undo a reminder recorded.
                    robust=True,
                )
            outcome.reminded.append(member)
    outcome.reminder = reminder
    return outcome


# ---------------------------------------------------------------------------
# Reading back
# ---------------------------------------------------------------------------


@dataclass
class ReminderSummary:
    """A member's reminders of one kind on one task: the latest and how many."""

    last_at: object
    last_by: object  # ProjectMember or None
    count: int


def reminder_history(task, kind) -> dict[int, ReminderSummary]:
    """``{member id: ReminderSummary}`` for everyone reminded of ``kind`` on
    ``task``. One reminder reaching several users of a team counts once."""
    seen: dict[int, set[int]] = {}
    latest: dict[int, Reminder] = {}
    rows = (
        ReminderRecipient.objects.filter(
            reminder__task=task, reminder__kind=kind, member__isnull=False
        )
        .select_related("reminder__sent_by")
        .order_by("-reminder__created_at", "-id")
    )
    for row in rows:
        seen.setdefault(row.member_id, set()).add(row.reminder_id)
        latest.setdefault(row.member_id, row.reminder)
    return {
        member_id: ReminderSummary(
            last_at=reminder.created_at,
            last_by=reminder.sent_by,
            count=len(seen[member_id]),
        )
        for member_id, reminder in latest.items()
    }
