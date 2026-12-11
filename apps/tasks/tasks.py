"""Celery tasks for the tasks app."""

from __future__ import annotations

import logging

from celery import shared_task
from django.contrib.auth import get_user_model
from django.urls import reverse

from apps.communications.models import EmailKind
from apps.core.emails import absolute_url, send_email

logger = logging.getLogger(__name__)


@shared_task(name="tasks.send_task_assigned_email")
def send_task_assigned_email_task(
    user_id: int, task_ids: list[int], assigned_by_id: int | None = None
) -> None:
    """Email ``user_id`` the tasks in ``task_ids`` they were just assigned.

    One email however many tasks, so a CSV import that hands someone ten
    tasks sends one message listing them all. Queued by
    :func:`apps.tasks.services.notify_new_assignees`.

    Everything is read again at send time: the recipient's
    ``email_task_assigned`` preference, and whether they are still assigned —
    a task unassigned (or deleted) before the worker got to it drops out of
    the email, and an email left with no tasks is not sent.
    """
    from .models import Task

    User = get_user_model()
    user = User.objects.filter(pk=user_id).first()
    if user is None:
        logger.warning("send_task_assigned_email_task: user %s not found", user_id)
        return
    if not (user.is_active and user.email and user.email_task_assigned):
        return

    tasks = list(
        Task.objects.filter(pk__in=task_ids, assigned_members__users=user)
        .select_related("project")
        .distinct()
        .order_by("id")
    )
    if not tasks:
        return

    entries = [
        {
            "task": task,
            "url": absolute_url(
                reverse(
                    "tasks:detail",
                    kwargs={"project_pk": task.project_id, "pk": task.pk},
                )
            ),
        }
        for task in tasks
    ]
    assigned_by = (
        User.objects.filter(pk=assigned_by_id).first() if assigned_by_id else None
    )
    # One email can list several tasks; they share a project in practice (an
    # assignment or an import happens inside one), and the log row carries it.
    projects = {task.project for task in tasks}
    project = projects.pop() if len(projects) == 1 else None
    context = {
        "user": user,
        "assigned_by": assigned_by,
        "entries": entries,
        "project": project,
    }
    send_email(
        "task_assigned",
        context,
        [user.email],
        kind=EmailKind.TASK_ASSIGNED,
        project=project,
        triggered_by=assigned_by,
    )


def _parts_reviewed_by(task, user) -> list[str]:
    """The names of the assignees whose parts ``user`` reviews on ``task``:
    those a Lead assigned no reviewer to, and those assigned to one of the
    reviewer memberships ``user`` stands behind."""
    from .models import resolve_part_reviewers

    own_member_ids = set(task.reviewers.filter(users=user).values_list("pk", flat=True))
    by_part = task.part_reviewers_by_part()
    names = []
    # A person is listed once, when any of their parts -- the original or a
    # duplicate, which may have reviewers of its own -- is open to ``user``.
    for member, copy_no, _log in task.parts():
        assigned = resolve_part_reviewers(by_part, member.pk, copy_no)[0]
        name = member.name or member.display_name
        if (not assigned or assigned & own_member_ids) and name not in names:
            names.append(name)
    return names


@shared_task(name="tasks.send_review_assigned_email")
def send_review_assigned_email_task(
    user_id: int, task_id: int, assigned_by_id: int | None = None
) -> None:
    """Email ``user_id`` that they were named a reviewer on ``task_id``.

    Queued by :func:`apps.tasks.services.notify_new_reviewers`.

    Everything is read again at send time: the recipient's
    ``email_review_assigned`` preference, and whether they are still a
    reviewer — a reviewer taken off (or a task deleted) before the worker got
    to it is not emailed.
    """
    from .models import Task

    User = get_user_model()
    user = User.objects.filter(pk=user_id).first()
    if user is None:
        logger.warning("send_review_assigned_email_task: user %s not found", user_id)
        return
    if not (user.is_active and user.email and user.email_review_assigned):
        return

    task = (
        Task.objects.filter(pk=task_id, reviewers__users=user)
        .select_related("project")
        .first()
    )
    if task is None:
        return

    assigned_by = (
        User.objects.filter(pk=assigned_by_id).first() if assigned_by_id else None
    )
    context = {
        "user": user,
        "assigned_by": assigned_by,
        "task": task,
        "project": task.project,
        # Whose work they will review: every assignee, less the parts a
        # Lead assigned to other reviewers only (``AssigneeReviewer``). A
        # team goes by its own name.
        "assignees": _parts_reviewed_by(task, user),
        "url": absolute_url(
            reverse(
                "tasks:detail",
                kwargs={"project_pk": task.project_id, "pk": task.pk},
            )
        ),
    }
    send_email(
        "review_assigned",
        context,
        [user.email],
        kind=EmailKind.REVIEW_ASSIGNED,
        project=task.project,
        triggered_by=assigned_by,
    )
