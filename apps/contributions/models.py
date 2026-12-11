"""ContributionRecord: the ledger of credit a Lead has verified.

On a project that tracks contributions as CRediT, a record is written when
a Lead verifies an assignee's part, one per user behind that assignee. The
part must be marked done; a review is not required. Withdrawing the
verification, or the assignee undoing their done mark, takes it back. The
task being closed or reopened plays no part.

A Lead can duplicate an assignee's part (``tasks.PartDuplicate``) for work
done more than once: each duplicate is marked done, reviewed and verified
on its own, and each verified duplicate writes one more record, told apart
by ``copy_no`` and filed under that part's own type.

The task's assigned reviewers are credited too: one Validation record per
reviewer per task, once a part they marked reviewed has been verified by a
Lead (``source`` is ``REVIEWER`` on those rows). A review of one's own part
earns nothing. Withdrawing the review or the verification takes it back,
unless another part the same reviewer reviewed still stands verified.

The rows follow task state rather than standing apart from it, so every FK
cascades: deleting a task, a project or a user takes the credit recorded
against it. Leads can also correct a record by hand — credit is a claim
about who did what, and a wrong claim has to be fixable. A row a lead
entered themselves is marked ``added_by_hand``, and is left alone by the
automatic writer and its withdrawal.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models

from apps.core.enums import ContributionType


class ContributionSource(models.TextChoices):
    """What a record credits someone for: their own part, or reviewing others'."""

    ASSIGNEE = "ASSIGNEE", "Assignee"
    REVIEWER = "REVIEWER", "Reviewer"


class ContributionRecord(models.Model):
    task = models.ForeignKey(
        "tasks.Task",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="contributions",
        help_text=(
            "The task this credit was earned on. Null only on a record a "
            "lead entered by hand for work done outside any task."
        ),
    )
    task_log = models.ForeignKey(
        "tasks.TaskLog",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="contributions",
        help_text=(
            "The submission this credit was earned on. Null on a record a "
            "lead entered by hand, which stands on their say-so rather than "
            "on a mark someone made."
        ),
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="contributions",
    )
    project = models.ForeignKey(
        "projects.Project",
        on_delete=models.CASCADE,
        related_name="contributions",
    )
    contribution_type = models.CharField(
        max_length=32,
        choices=ContributionType.choices,
        default=ContributionType.OTHER,
    )
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="contributions_verified",
    )
    closed_at = models.DateTimeField()
    source = models.CharField(
        max_length=16,
        choices=ContributionSource.choices,
        default=ContributionSource.ASSIGNEE,
        help_text=(
            "ASSIGNEE for credit earned on one's own part (and every record "
            "a lead enters by hand); REVIEWER for the Validation credit an "
            "assigned reviewer earns once a part they reviewed is verified."
        ),
    )
    copy_no = models.PositiveSmallIntegerField(
        default=1,
        help_text=(
            "Which of the assignee's parts earned this credit: 1 for the part "
            "they were assigned (and every hand-entered or reviewer record), "
            "2 and up for a duplicate a Lead added. Each verified part earns "
            "its own record, so a duplicate is one more contribution."
        ),
    )
    added_by_hand = models.BooleanField(
        default=False,
        help_text=(
            "True when a lead entered this record themselves rather than it "
            "being written by a task closing."
        ),
    )
    notes = models.TextField(
        blank=True,
        default="",
        help_text="A lead's notes on this record, e.g. what the work was.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-closed_at", "-id"]
        indexes = [
            models.Index(fields=["user"]),
            models.Index(fields=["project"]),
            models.Index(fields=["user", "project"]),
            models.Index(fields=["contribution_type"]),
        ]
        constraints = [
            # One credit per person per task for each thing they can be
            # credited for there: each of their own parts (the original and
            # every duplicate, told apart by ``copy_no``), and reviewing
            # others'. Within one part the role comes from the task or the
            # part (or is Validation, for a review), so a second row would
            # only double-count. A reviewer's credit is always copy 1: it is
            # one per task however many parts they reviewed.
            # Keyed on the task rather than the submission because a
            # hand-entered record has no submission behind it, and a
            # reviewer's credit rests on whichever reviewed part stands. A
            # record with no task is not caught by it (NULLs are distinct),
            # so a person can hold several credits for work done outside
            # any task.
            models.UniqueConstraint(
                fields=["task", "user", "source", "copy_no"],
                name="contribution_unique_per_task_user_source_copy",
            ),
        ]

    @property
    def is_duplicate_credit(self) -> bool:
        """True for credit a duplicate part earned (``copy_no`` 2 and up)."""
        return self.copy_no > 1

    @property
    def is_review_credit(self) -> bool:
        """True for a reviewer's Validation credit rather than an assignee's."""
        return self.source == ContributionSource.REVIEWER

    def __str__(self) -> str:
        return f"Contribution #{self.pk} ({self.user_id} / {self.contribution_type})"
