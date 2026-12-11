"""Signal handlers for the tasks app.

What a Lead sets for one assignee — their individual dates
(``AssigneeDeadline``), their own contribution type
(``AssigneeContributionType``) and the reviewers assigned to their part
(``AssigneeReviewer``) — belongs to the assignment, so it goes when
the member comes off the task — however that happens: the assign control,
the task form, a CSV import or the reverse side of the relation.

A reviewer assigned to a part is also one of the task's reviewers, so their
part assignments go too when they come off the task's reviewers (which is
also how unticking Require review clears them all). A part left with no
assigned reviewer is open to every reviewer again.
"""

from __future__ import annotations

from django.db.models.signals import m2m_changed
from django.dispatch import receiver

from apps.tasks.models import (
    AssigneeContributionType,
    AssigneeDeadline,
    AssigneeReviewer,
    Task,
)

_PER_ASSIGNEE_MODELS = (AssigneeDeadline, AssigneeContributionType, AssigneeReviewer)


@receiver(m2m_changed, sender=Task.assigned_members.through)
def drop_deadlines_of_unassigned(sender, instance, action, reverse, pk_set, **kwargs):
    for model in _PER_ASSIGNEE_MODELS:
        if action == "post_remove" and pk_set:
            if reverse:  # instance is a ProjectMember; pk_set holds task ids
                model.objects.filter(member=instance, task_id__in=pk_set).delete()
            else:
                model.objects.filter(task=instance, member_id__in=pk_set).delete()
        elif action == "post_clear":
            if reverse:
                model.objects.filter(member=instance).delete()
            else:
                model.objects.filter(task=instance).delete()


@receiver(m2m_changed, sender=Task.assigned_members.through)
def cancel_duplicate_requests_of_unassigned(
    sender, instance, action, reverse, pk_set, **kwargs
):
    """A member taken off the task has no part left to duplicate: their
    pending request to duplicate it is cancelled. The record of duplicates
    already made stays (``PartDuplicate``)."""
    from apps.tasks.models import PartDuplicate, PartDuplicateStatus
    from django.utils import timezone

    pending = PartDuplicate.objects.filter(status=PartDuplicateStatus.PENDING)
    if action == "post_remove" and pk_set:
        if reverse:
            pending = pending.filter(member=instance, task_id__in=pk_set)
        else:
            pending = pending.filter(task=instance, member_id__in=pk_set)
    elif action == "post_clear":
        pending = pending.filter(member=instance) if reverse else pending.filter(task=instance)
    else:
        return
    pending.update(status=PartDuplicateStatus.CANCELLED, decided_at=timezone.now())


@receiver(m2m_changed, sender=Task.reviewers.through)
def drop_part_reviews_of_removed_reviewers(
    sender, instance, action, reverse, pk_set, **kwargs
):
    rows = AssigneeReviewer.objects
    if action == "post_remove" and pk_set:
        if reverse:  # instance is a ProjectMember; pk_set holds task ids
            rows.filter(reviewer=instance, task_id__in=pk_set).delete()
        else:
            rows.filter(task=instance, reviewer_id__in=pk_set).delete()
    elif action == "post_clear":
        if reverse:
            rows.filter(reviewer=instance).delete()
        else:
            rows.filter(task=instance).delete()
