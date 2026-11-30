"""Reminders: the record of every reminder i-CONNECTS sent, and to whom.

A :class:`Reminder` is one send — a Lead reminding everyone not done on a
task, or one reviewer, say — and a :class:`ReminderRecipient` row is one
person it reached, with both channels recorded side by side: the in-app
notification it created and what became of the email (sent, failed, or
skipped and why, with the ``EmailLog`` row when one was written).

The record is built for more than the Lead's reminders on a task: ``kind``
and ``trigger`` leave room for automatic reminders (a deadline coming up, a
part gone overdue), and ``task`` is optional so a reminder can one day cover
a whole project.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models


class ReminderKind(models.TextChoices):
    # An assignee who has not marked their part done.
    PART_NOT_DONE = "part_not_done", "Part not done"
    # A reviewer on a task with parts marked done and not yet reviewed.
    PART_NOT_REVIEWED = "part_not_reviewed", "Parts awaiting review"


class ReminderTrigger(models.TextChoices):
    MANUAL = "manual", "Sent by a Lead"
    AUTOMATIC = "automatic", "Automatic"


class ReminderAudience(models.TextChoices):
    # Everyone the reminder could reach at the time it was sent.
    ALL = "all", "Everyone"
    # People the Lead picked, one or several.
    INDIVIDUAL = "individual", "Chosen people"


class ReminderEmailStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    SENT = "sent", "Sent"
    FAILED = "failed", "Failed"
    # The recipient turned reminder emails off in their profile.
    SKIPPED_PREFERENCE = "skipped_preference", "Not emailed: turned off"
    # By the time the email was due, there was nothing left to remind them of.
    SKIPPED_RESOLVED = "skipped_resolved", "Not emailed: already done"
    # An inactive account, or one with no address.
    NO_ADDRESS = "no_address", "Not emailed: no address"


# How long a note a Lead may add to a reminder can be.
MAX_NOTE_LENGTH = 1000


class Reminder(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    project = models.ForeignKey(
        "projects.Project", on_delete=models.CASCADE, related_name="reminders"
    )
    task = models.ForeignKey(
        "tasks.Task",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="reminders",
    )
    kind = models.CharField(max_length=32, choices=ReminderKind.choices)
    trigger = models.CharField(
        max_length=16, choices=ReminderTrigger.choices, default=ReminderTrigger.MANUAL
    )
    audience = models.CharField(max_length=16, choices=ReminderAudience.choices)
    # The Lead who sent it, as a membership (whose name the task pages show)
    # and as the account that clicked (the email log's "Triggered by"). Both
    # null for an automatic reminder.
    sent_by = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reminders_sent",
    )
    sent_by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reminders_sent",
    )
    note = models.TextField(max_length=MAX_NOTE_LENGTH, blank=True, default="")

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["project", "-created_at"]),
            models.Index(fields=["task", "kind"]),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} reminder #{self.pk}"


class ReminderRecipient(models.Model):
    """One person a reminder reached, over both channels."""

    reminder = models.ForeignKey(
        Reminder, on_delete=models.CASCADE, related_name="recipients"
    )
    # The membership they were reminded as: the assignee or reviewer. A team
    # membership reaches each of its users, one row each.
    member = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reminders_received",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reminders_received",
    )
    # What the reminder was about, as it stood when it was sent: the
    # assignee's own part, or the parts waiting for a reviewer.
    parts = models.ManyToManyField("tasks.TaskLog", blank=True, related_name="+")
    # In-app.
    notification = models.ForeignKey(
        "notifications.Notification",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Email.
    email_status = models.CharField(
        max_length=32,
        choices=ReminderEmailStatus.choices,
        default=ReminderEmailStatus.QUEUED,
    )
    email_log = models.ForeignKey(
        "communications.EmailLog",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    emailed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["member"]), models.Index(fields=["user"])]

    def __str__(self) -> str:
        return f"Reminder #{self.reminder_id} to user {self.user_id}"
