"""A task's Open / In progress / Closed state and its progress figure."""

from __future__ import annotations

from datetime import datetime, timezone as dt_timezone

import pytest
from django.urls import reverse

from apps.core.enums import TaskStatus
from apps.projects.models import ProjectMember
from apps.tasks.models import Task, TaskProgress
from apps.tasks.services import close_task, mark_own_done, mark_reviewed, reopen_own, verify_part
from apps.tasks.tests import (
    _browsing_views,
    _current_log,
    _make_project_with_board,
    _primary_member,
    _two_assignee_task,
)


def _fresh(task):
    return Task.objects.prefetch_related("assigned_members", "reviewers", "task_logs").get(pk=task.pk)


@pytest.mark.django_db
def test_a_task_nobody_is_assigned_to_is_open_at_zero(user):
    project, col1, _col2 = _make_project_with_board(user)
    task = Task.objects.create(
        project=project, created_by=_primary_member(project, user), container=col1,
        container_task_order=0, name="Unassigned",
    )
    progress = _fresh(task).progress
    assert progress.state == TaskProgress.OPEN
    assert (progress.percent, progress.assignees) == (0, 0)


@pytest.mark.django_db
def test_progress_counts_parts_done_and_verified(user, other_user):
    """Without reviewers each part is two steps, done and verified."""
    _project, task, lead, contrib = _two_assignee_task(user, other_user)
    assert _fresh(task).progress.state == TaskProgress.OPEN

    mark_own_done(task=task, member=contrib)
    progress = _fresh(task).progress
    assert progress.state == TaskProgress.IN_PROGRESS
    assert (progress.percent, progress.done, progress.counts_review) == (25, 1, False)

    mark_own_done(task=task, member=lead)
    assert _fresh(task).progress.percent == 50

    verify_part(task_log=_current_log(task, contrib), lead=lead)
    progress = _fresh(task).progress
    assert (progress.percent, progress.verified) == (75, 1)

    verify_part(task_log=_current_log(task, lead), lead=lead)
    progress = _fresh(task).progress
    # Every step taken but the task not closed: still in progress, at 100%.
    assert (progress.state, progress.percent) == (TaskProgress.IN_PROGRESS, 100)


@pytest.mark.django_db
def test_progress_counts_reviews_on_a_task_under_review(user, other_user):
    """With reviewers each part is three steps: done, reviewed, verified."""
    _project, task, lead, contrib = _two_assignee_task(user, other_user)
    task.reviewers.add(lead, contrib)

    mark_own_done(task=task, member=contrib)
    assert _fresh(task).progress.percent == 16  # 1 of 6, floored

    mark_reviewed(task_log=_current_log(task, contrib), reviewer=lead)
    progress = _fresh(task).progress
    assert (progress.percent, progress.done, progress.reviewed, progress.counts_review) == (33, 1, 1, True)

    verify_part(task_log=_current_log(task, contrib), lead=lead)
    assert _fresh(task).progress.percent == 50

    mark_own_done(task=task, member=lead)
    mark_reviewed(task_log=_current_log(task, lead), reviewer=contrib)
    verify_part(task_log=_current_log(task, lead), lead=lead)
    assert _fresh(task).progress.percent == 100


@pytest.mark.django_db
def test_progress_floors_so_100_means_every_step_taken(user, other_user, pm_user):
    """Four of six steps is 66%, not 67%; and a closed task is Closed
    whatever its figure."""
    project, task, lead, contrib = _two_assignee_task(user, other_user)
    third = ProjectMember.objects.create(project=project)
    third.users.add(pm_user)
    task.assigned_members.add(third)
    for member in (contrib, lead, third):
        mark_own_done(task=task, member=member)
    verify_part(task_log=_current_log(task, contrib), lead=lead)
    assert _fresh(task).progress.percent == 66

    close_task(task=task, closed_by=lead)
    progress = _fresh(task).progress
    assert (progress.state, progress.percent) == (TaskProgress.CLOSED, 66)


@pytest.mark.django_db
def test_undoing_done_takes_the_verification_out_of_the_figure(user, other_user):
    """A part's verification counts only while it stays marked done."""
    _project, task, lead, contrib = _two_assignee_task(user, other_user)
    mark_own_done(task=task, member=contrib)
    verify_part(task_log=_current_log(task, contrib), lead=lead)
    assert _fresh(task).progress.percent == 50

    reopen_own(task=task, member=contrib)
    progress = _fresh(task).progress
    assert (progress.state, progress.percent, progress.verified) == (TaskProgress.OPEN, 0, 0)


@pytest.mark.django_db
def test_browsing_views_show_each_state_icon(client, user, other_user):
    """Every task carries one state icon in Kanban, List and Calendar: the
    ring of an open task, the pie of one in progress with its figure, the
    check of a closed one."""
    project, task, lead, contrib = _two_assignee_task(user, other_user)
    due = datetime(2026, 3, 12, tzinfo=dt_timezone.utc)
    Task.objects.filter(pk=task.pk).update(deadline=due, name="Halfway")
    mark_own_done(task=task, member=contrib)
    col = task.container
    Task.objects.create(
        project=project, created_by=lead, container=col, container_task_order=1,
        name="Untouched", deadline=due,
    )
    Task.objects.create(
        project=project, created_by=lead, container=col, container_task_order=2,
        name="Finished", deadline=due, status=TaskStatus.COMPLETED,
    )
    client.force_login(user)

    for name, (url, params) in _browsing_views(project).items():
        page = client.get(url, params).content.decode()
        assert page.count('aria-label="Open"') == 1, name
        assert page.count('aria-label="In progress, 25%"') == 1, name
        assert page.count('aria-label="Closed"') == 1, name
        assert 'stroke-dasharray="25 100"' in page, name


@pytest.mark.django_db
def test_table_status_column_names_the_state_and_figure(client, user, other_user):
    project, task, _lead, contrib = _two_assignee_task(user, other_user)
    mark_own_done(task=task, member=contrib)
    client.force_login(user)
    page = client.get(reverse("tasks:board_table", kwargs={"project_pk": project.pk})).content.decode()
    assert 'aria-label="In progress, 25%"' in page
    assert 'In progress <span class="tabular-nums">25%</span>' in page


@pytest.mark.django_db
def test_marking_done_moves_the_pane_chip_to_in_progress(client, user, other_user):
    """The chip comes back out of band with the Completion card, so it shows
    the new figure the moment a part is marked done."""
    project, task, _lead, _contrib = _two_assignee_task(user, other_user)
    client.force_login(user)
    pane = client.get(
        reverse("tasks:detail_pane", kwargs={"project_pk": project.pk, "pk": task.pk})
    ).content.decode()
    assert 'id="task-completion-chip" data-task-state="open"' in pane

    swap = client.post(
        reverse("tasks:complete", kwargs={"pk": task.pk}),
        {"pane_mode": "1"},
        HTTP_HX_REQUEST="true",
    ).content.decode()
    assert 'id="task-completion-chip" hx-swap-oob="true" data-task-state="in_progress"' in swap
    assert 'data-task-progress="25"' in swap


@pytest.mark.django_db
def test_table_status_sort_runs_open_to_closed_by_progress(client, user, other_user):
    """Status sorts Open, then In progress from least to furthest along, then
    Closed; descending reverses it."""
    project, half, lead, contrib = _two_assignee_task(user, other_user)
    mark_own_done(task=half, member=contrib)  # 25%
    col = half.container
    full = Task.objects.create(
        project=project, created_by=lead, container=col, container_task_order=1, name="Full",
    )
    full.assigned_members.add(contrib)
    mark_own_done(task=full, member=contrib)  # 50%
    Task.objects.create(
        project=project, created_by=lead, container=col, container_task_order=2,
        name="Shut", status=TaskStatus.COMPLETED,
    )
    Task.objects.create(
        project=project, created_by=lead, container=col, container_task_order=3, name="Fresh",
    )
    client.force_login(user)
    url = reverse("tasks:board_table", kwargs={"project_pk": project.pk})

    def order(sort):
        page = client.get(url, {"table_sort": sort}).content.decode()
        names = ["Fresh", half.name, "Full", "Shut"]
        return sorted(names, key=lambda n: page.index(f">{n}</button>"))

    assert order("status") == ["Fresh", half.name, "Full", "Shut"]
    assert order("-status") == ["Shut", "Full", half.name, "Fresh"]


@pytest.mark.django_db
def test_tasks_info_popover_explains_each_state(client, user):
    """The (i) beside the Tasks heading carries a legend of the four states,
    drawn with the board's own icons, which stay out of the accessibility
    tree since the text beside them says the state."""
    project, _col1, _col2 = _make_project_with_board(user)
    client.force_login(user)
    page = client.get(reverse("tasks:board", kwargs={"project_pk": project.pk})).content.decode()
    legend = page[page.index("data-task-states-legend"):]
    legend = legend[: legend.index("</ul>")]
    for name in ("Open", "In progress", "In progress 100%", "Closed"):
        assert f'<span class="font-medium text-brand-text">{name}</span>' in legend
    assert 'stroke-dasharray="66 100"' in legend
    assert "aria-label=" not in legend
