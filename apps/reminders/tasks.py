"""Celery tasks for the reminders app."""

from __future__ import annotations

import logging

from celery import shared_task
from django.urls import reverse
from django.utils import timezone

from apps.communications.models import EmailKind, EmailStatus
from apps.core.emails import absolute_url, send_email
from apps.tasks.timezones import get_zone

from .models import ReminderEmailStatus, ReminderKind, ReminderRecipient

logger = logging.getLogger(__name__)

_TEMPLATES = {
    ReminderKind.PART_NOT_DONE: ("part_reminder", EmailKind.PART_REMINDER),
    ReminderKind.PART_NOT_REVIEWED: ("review_reminder", EmailKind.REVIEW_REMINDER),
}


def _finish(recipient, status, *, log=None) -> None:
    recipient.email_status = status
    recipient.email_log = log
    if status in (ReminderEmailStatus.SENT, ReminderEmailStatus.FAILED):
        recipient.emailed_at = timezone.now()
    recipient.save(update_fields=["email_status", "email_log", "emailed_at"])


@shared_task(name="reminders.send_reminder_email")
def send_reminder_email_task(recipient_id: int) -> None:
    """Email one person the reminder recorded on ``recipient_id``, and record
    how that went on the same row.

    Queued by :func:`apps.reminders.services.send_reminders`. Everything is
    read again at send time: the recipient's account and their
    ``email_reminders`` preference, and whether there is still anything to
    remind them of — an assignee who marked their part done, or a reviewer
    whose waiting parts were all reviewed, before the worker got here is not
    emailed (``skipped_resolved``). A row already past ``queued`` is left
    alone, so a task delivered twice sends once.
    """
    from . import services

    recipient = (
        ReminderRecipient.objects.select_related(
            "reminder__project",
            "reminder__task__project",
            "reminder__sent_by",
            "reminder__sent_by_user",
            "member",
            "user",
        )
        .filter(pk=recipient_id)
        .first()
    )
    if recipient is None:
        logger.warning("send_reminder_email_task: recipient %s not found", recipient_id)
        return
    if recipient.email_status != ReminderEmailStatus.QUEUED:
        return

    reminder = recipient.reminder
    user = recipient.user
    if user is None or not user.is_active or not user.email:
        _finish(recipient, ReminderEmailStatus.NO_ADDRESS)
        return
    if not user.email_reminders:
        _finish(recipient, ReminderEmailStatus.SKIPPED_PREFERENCE)
        return

    task = reminder.task
    member = recipient.member
    parts = None
    if task is not None and member is not None:
        parts = next(
            (
                p
                for m, p in services.candidates(task, reminder.kind)
                if m.pk == member.pk
            ),
            None,
        )
    if parts is None:
        _finish(recipient, ReminderEmailStatus.SKIPPED_RESOLVED)
        return

    template, kind = _TEMPLATES[reminder.kind]
    # What they are due on next: the earliest deadline among their parts
    # not done (each part's own, a duplicate's original's, or the task's).
    deadline, deadline_zone, _copy_no, _source = task.next_deadline_for(member)
    context = {
        "user": user,
        "sent_by": reminder.sent_by_user,
        "sender_name": services._sender_label(reminder.sent_by, reminder.sent_by_user),
        "task": task,
        "project": task.project,
        "note": reminder.note,
        # Their own deadline where a Lead gave them one, in its zone.
        "deadline": (
            timezone.localtime(deadline, get_zone(deadline_zone))
            if deadline is not None
            else None
        ),
        # Whose parts are waiting, for a reviewer. A team goes by its own name.
        "assignees": [services._member_label(log.assigned_to) for log in parts]
        if reminder.kind == ReminderKind.PART_NOT_REVIEWED
        else [],
        "url": absolute_url(
            reverse("tasks:detail", kwargs={"project_pk": task.project_id, "pk": task.pk})
        ),
    }
    logs: list = []
    send_email(
        template,
        context,
        [user.email],
        kind=kind,
        project=reminder.project,
        triggered_by=reminder.sent_by_user,
        # A failure is recorded on the row (and the email log), not raised:
        # the in-app reminder has gone either way.
        fail_silently=True,
        logs=logs,
    )
    log = logs[0] if logs else None
    sent = log is not None and log.status == EmailStatus.SENT
    _finish(
        recipient,
        ReminderEmailStatus.SENT if sent else ReminderEmailStatus.FAILED,
        log=log,
    )
