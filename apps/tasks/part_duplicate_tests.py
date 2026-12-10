"""Tests for duplicating an assignee's part (``apps.tasks.duplicates``).

Someone who did a task's work more than once can be credited for each time:
a Lead duplicates their part, or the assignee asks and a Lead decides. Each
duplicate is a part of its own (``TaskLog.copy_no``), marked done, reviewed
and verified on its own, earning one more contribution under its own type.
Covers the ledger, per-part types, removal, requests, the queries that read
parts, the endpoints and the status block.
"""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditAction, AuditLog
from apps.comments.models import Comment
from apps.contributions.models import ContributionRecord, ContributionSource
from apps.contributions.services import sync_contribution_type
from apps.core.enums import ContributionType, MemberPrivileges, ProjectStatus, TaskStatus
from apps.notifications.models import Notification
from apps.projects.models import ContributionTracking, ProjectMember, ProjectPrivilege
from apps.projects.services import create_project_with_owner
from apps.reminders.services import remindable_assignees
from apps.tasks.duplicates import (
    DuplicateRefused,
    cancel_request,
    decide_request,
    duplicate_part,
    remove_part_copy,
    request_duplicate,
)
from apps.tasks.models import (
    ActivityEvent,
    AssigneeContributionType,
    KanbanBoard,
    PartDuplicate,
    PartDuplicateOrigin,
    PartDuplicateStatus,
    Task,
    TaskActivity,
    TaskLog,
)
from apps.tasks.services import (
    close_task,
    mark_own_done,
    mark_reviewed,
    pending_members,
    reopen_own,
    set_member_contribution_type,
    unverify_part,
    verifiable_parts,
    verify_part,
    verify_parts,
    VerifyScope,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _new_user(email):
    return get_user_model().objects.create_user(
        email=email, password="password123", name=email.split("@")[0],
        email_confirmed_at=timezone.now(),
    )


def _setup(lead_user, *others, tracking=ContributionTracking.CREDIT,
           ctype=ContributionType.INVESTIGATION):
    """A project led by ``lead_user`` with one task of type ``ctype``,
    assigned to a member for each of ``others``. Returns
    (project, task, lead_member, [members])."""
    project = create_project_with_owner(
        user=lead_user,
        form_data={
            "name": "Dupes",
            "status": ProjectStatus.ACTIVE,
            "is_public": True,
            "contribution_tracking": tracking,
        },
    )
    lead = ProjectMember.objects.filter(project=project, users=lead_user).first()
    column = KanbanBoard.objects.filter(project=project).first() or KanbanBoard.objects.create(
        project=project, name="Todo", container_order=0
    )
    task = Task.objects.create(
        project=project, created_by=lead, container=column,
        container_task_order=0, name="Collect samples", contribution_type=ctype,
    )
    members = []
    for user in others:
        member = ProjectMember.objects.create(project=project)
        member.users.add(user)
        ProjectPrivilege.objects.create(
            project=project, user=user, privilege=MemberPrivileges.CONTRIBUTOR
        )
        task.assigned_members.add(member)
        TaskLog.objects.create(task=task, assigned_to=member)
        members.append(member)
    return project, task, lead, members


def _done_and_verified(task, member, lead, copy_no=1):
    log = mark_own_done(task=task, member=member, copy_no=copy_no)
    return verify_part(task_log=log, lead=lead)


def _credit(user, **filters):
    return ContributionRecord.objects.filter(
        user=user, source=ContributionSource.ASSIGNEE, **filters
    )


def _block(client, task):
    return client.get(
        reverse("tasks:status_block", kwargs={"pk": task.pk}) + "?pane=1",
        HTTP_HX_REQUEST="true",
    ).content.decode()


# ---------------------------------------------------------------------------
# The ledger: one contribution per verified part
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_each_verified_duplicate_is_one_more_contribution(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    record = duplicate_part(task=task, member=alice, lead=lead, copies=2)
    assert record.copy_nos == [2, 3]
    assert record.origin == PartDuplicateOrigin.LEAD
    assert record.status == PartDuplicateStatus.APPROVED

    for copy_no in (1, 2, 3):
        _done_and_verified(task, alice, lead, copy_no)

    credit = _credit(user)
    assert sorted(credit.values_list("copy_no", flat=True)) == [1, 2, 3]
    assert set(credit.values_list("contribution_type", flat=True)) == {
        ContributionType.INVESTIGATION
    }


@pytest.mark.django_db
def test_a_duplicate_must_be_done_and_verified_on_its_own(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    _done_and_verified(task, alice, lead, 1)

    # The original's credit stands; the duplicate earns nothing yet.
    assert list(_credit(user).values_list("copy_no", flat=True)) == [1]
    copy_log = task.task_logs.get(assigned_to=alice, copy_no=2)
    assert copy_log.status == TaskStatus.NOT_COMPLETED
    assert not copy_log.is_verified


@pytest.mark.django_db
def test_withdrawing_one_part_leaves_the_others_credit(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead, copies=2)
    logs = {n: _done_and_verified(task, alice, lead, n) for n in (1, 2, 3)}

    unverify_part(task_log=logs[2], actor=lead)
    assert sorted(_credit(user).values_list("copy_no", flat=True)) == [1, 3]

    reopen_own(task=task, member=alice, copy_no=3)
    assert list(_credit(user).values_list("copy_no", flat=True)) == [1]
    # Undoing one part's mark leaves the others' marks alone.
    assert task.task_logs.get(assigned_to=alice, copy_no=1).status == TaskStatus.COMPLETED


@pytest.mark.django_db
def test_a_reviewer_still_earns_one_validation_per_task(pm_user, user, other_user):
    _p, task, lead, [alice, rita] = _setup(pm_user, user, other_user)
    task.reviewers.add(rita)
    duplicate_part(task=task, member=alice, lead=lead)
    for copy_no in (1, 2):
        log = mark_own_done(task=task, member=alice, copy_no=copy_no)
        mark_reviewed(task_log=log, reviewer=rita)
        verify_part(task_log=log, lead=lead)

    validation = ContributionRecord.objects.filter(
        user=other_user, source=ContributionSource.REVIEWER
    )
    assert validation.count() == 1
    assert validation.get().copy_no == 1


# ---------------------------------------------------------------------------
# A type for each part
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_duplicate_takes_the_type_it_was_made_with(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(
        task=task, member=alice, lead=lead,
        contribution_type=ContributionType.FORMAL_ANALYSIS,
    )
    _done_and_verified(task, alice, lead, 1)
    _done_and_verified(task, alice, lead, 2)

    assert _credit(user, copy_no=1).get().contribution_type == ContributionType.INVESTIGATION
    assert _credit(user, copy_no=2).get().contribution_type == ContributionType.FORMAL_ANALYSIS
    assert task.contribution_type_for(alice, 2) == ContributionType.FORMAL_ANALYSIS
    assert task.contribution_type_for(alice, 1) == ContributionType.INVESTIGATION


@pytest.mark.django_db
def test_changing_one_parts_type_moves_only_its_credit(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    _done_and_verified(task, alice, lead, 1)
    _done_and_verified(task, alice, lead, 2)

    set_member_contribution_type(
        task=task, member=alice, lead=lead,
        contribution_type=ContributionType.VISUALIZATION, copy_no=2,
    )

    assert _credit(user, copy_no=1).get().contribution_type == ContributionType.INVESTIGATION
    assert _credit(user, copy_no=2).get().contribution_type == ContributionType.VISUALIZATION
    entry = AssigneeContributionType.objects.get(task=task, member=alice)
    assert entry.copy_no == 2


@pytest.mark.django_db
def test_a_task_type_change_moves_parts_that_follow_it(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    # Duplicate 2 follows the task; duplicate 3 has a type of its own that
    # happens to equal the task's, so it stays put.
    duplicate_part(task=task, member=alice, lead=lead)
    duplicate_part(
        task=task, member=alice, lead=lead,
        contribution_type=ContributionType.INVESTIGATION,
    )
    for copy_no in (1, 2, 3):
        _done_and_verified(task, alice, lead, copy_no)

    task.contribution_type = ContributionType.SOFTWARE
    task.save()
    moved = sync_contribution_type(task, old_type=ContributionType.INVESTIGATION)

    assert moved == 2
    types = dict(_credit(user).values_list("copy_no", "contribution_type"))
    assert types == {
        1: ContributionType.SOFTWARE,
        2: ContributionType.SOFTWARE,
        3: ContributionType.INVESTIGATION,
    }


@pytest.mark.django_db
def test_the_type_endpoint_sets_a_duplicates_own_type(client, pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    client.force_login(pm_user)

    response = client.post(
        reverse("tasks:member_type", kwargs={"pk": task.pk}),
        {"member": alice.pk, "copy": "2", "pane_mode": "1",
         "contribution_type": ContributionType.METHODOLOGY},
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    assert task.contribution_type_for(alice, 2) == ContributionType.METHODOLOGY
    assert task.contribution_type_for(alice, 1) == ContributionType.INVESTIGATION
    # A part that does not exist is refused.
    response = client.post(
        reverse("tasks:member_type", kwargs={"pk": task.pk}),
        {"member": alice.pk, "copy": "9", "contribution_type": ContributionType.METHODOLOGY},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Rules for duplicating and removing
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_duplicating_is_refused_off_credit_projects_and_on_closed_tasks(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user, tracking=ContributionTracking.NONE)
    with pytest.raises(DuplicateRefused):
        duplicate_part(task=task, member=alice, lead=lead)

    _p, task, lead, [alice] = _setup(pm_user, _new_user("b@x.test"))
    close_task(task=task, closed_by=lead)
    with pytest.raises(DuplicateRefused):
        duplicate_part(task=task, member=alice, lead=lead)


@pytest.mark.django_db
def test_copies_are_bounded(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    with pytest.raises(DuplicateRefused):
        duplicate_part(task=task, member=alice, lead=lead, copies=0)
    with pytest.raises(DuplicateRefused):
        duplicate_part(task=task, member=alice, lead=lead, copies=6)


@pytest.mark.django_db
def test_removing_a_verified_duplicate_is_refused(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    _done_and_verified(task, alice, lead, 2)

    with pytest.raises(DuplicateRefused):
        remove_part_copy(task=task, member=alice, copy_no=2, lead=lead)
    with pytest.raises(DuplicateRefused):
        remove_part_copy(task=task, member=alice, copy_no=1, lead=lead)


@pytest.mark.django_db
def test_removing_a_duplicate_keeps_the_record_and_its_number(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    record = duplicate_part(
        task=task, member=alice, lead=lead,
        contribution_type=ContributionType.SOFTWARE,
    )
    log = mark_own_done(task=task, member=alice, copy_no=2)
    comment = Comment.objects.create(
        content="Second batch", task=task, task_log=log, author=alice
    )

    remove_part_copy(task=task, member=alice, copy_no=2, lead=lead)

    assert not task.task_logs.filter(assigned_to=alice, copy_no=2).exists()
    assert not AssigneeContributionType.objects.filter(task=task, copy_no=2).exists()
    record.refresh_from_db()
    assert record.removed_copy_nos == [2]
    assert record.live_copy_nos == []
    # The comment moved to the original part rather than going.
    comment.refresh_from_db()
    assert comment.task_log.copy_no == 1
    assert AuditLog.objects.filter(action=AuditAction.TASK_PART_DUPLICATE_REMOVED).exists()
    assert TaskActivity.objects.filter(
        task=task, event=ActivityEvent.PART_DUPLICATE_REMOVED
    ).exists()

    # The next duplicate does not reuse the removed number.
    assert duplicate_part(task=task, member=alice, lead=lead).copy_nos == [3]


# ---------------------------------------------------------------------------
# The assignee asks; a Lead decides
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_request_then_approve_makes_the_duplicates(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    record = request_duplicate(
        task=task, member=alice, requested_by=alice, copies=2,
        reason="A second field season", proposed_type=ContributionType.DATA_CURATION,
    )
    assert record.is_pending
    # The Lead is told, with the reason.
    note = Notification.objects.filter(recipients=pm_user).latest("id")
    assert "A second field season" in note.message

    decide_request(record=record, lead=lead, approve=True)

    # And the assignee hears it was done.
    note = Notification.objects.filter(recipients=user).latest("id")
    assert "Duplicate 2, Duplicate 3" in note.message
    record.refresh_from_db()
    assert record.status == PartDuplicateStatus.APPROVED
    assert record.copy_nos == [2, 3]
    assert record.contribution_type == ContributionType.DATA_CURATION
    assert record.decided_by == lead
    assert task.contribution_type_for(alice, 3) == ContributionType.DATA_CURATION


@pytest.mark.django_db
def test_a_lead_can_change_the_request_when_approving(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    record = request_duplicate(
        task=task, member=alice, requested_by=alice, copies=3,
        reason="Three more", proposed_type=ContributionType.DATA_CURATION,
    )
    decide_request(
        record=record, lead=lead, approve=True, copies=1, contribution_type="",
        note="One is what the protocol covers",
    )
    record.refresh_from_db()
    assert record.copy_nos == [2]
    assert record.proposed_type == ContributionType.DATA_CURATION
    assert record.contribution_type == ""
    assert record.decision_note == "One is what the protocol covers"
    assert task.contribution_type_for(alice, 2) == ContributionType.INVESTIGATION


@pytest.mark.django_db
def test_decline_and_cancel(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    record = request_duplicate(task=task, member=alice, requested_by=alice, reason="Again")
    # One request at a time.
    with pytest.raises(DuplicateRefused):
        request_duplicate(task=task, member=alice, requested_by=alice, reason="More")

    decide_request(record=record, lead=lead, approve=False, note="Not this time")
    record.refresh_from_db()
    assert record.status == PartDuplicateStatus.DECLINED
    assert not task.task_logs.filter(copy_no__gt=1).exists()
    with pytest.raises(DuplicateRefused):
        decide_request(record=record, lead=lead, approve=True)

    record = request_duplicate(task=task, member=alice, requested_by=alice, reason="Again")
    cancel_request(record=record, actor=alice)
    record.refresh_from_db()
    assert record.status == PartDuplicateStatus.CANCELLED


@pytest.mark.django_db
def test_a_request_needs_a_reason(pm_user, user):
    _p, task, _lead, [alice] = _setup(pm_user, user)
    with pytest.raises(DuplicateRefused):
        request_duplicate(task=task, member=alice, requested_by=alice, reason="  ")


@pytest.mark.django_db
def test_taking_the_member_off_cancels_their_request(pm_user, user):
    _p, task, _lead, [alice] = _setup(pm_user, user)
    record = request_duplicate(task=task, member=alice, requested_by=alice, reason="Again")
    task.assigned_members.remove(alice)
    record.refresh_from_db()
    assert record.status == PartDuplicateStatus.CANCELLED


# ---------------------------------------------------------------------------
# What reads the parts
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_progress_and_pending_count_every_part(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    _done_and_verified(task, alice, lead, 1)

    task = Task.objects.get(pk=task.pk)
    progress = task.progress
    assert progress.parts == 2
    assert progress.done == 1
    assert progress.percent == 50
    assert pending_members(task) == [alice]
    assert not task.all_assignees_done
    assert [m for m, _parts in remindable_assignees(task)] == [alice]


@pytest.mark.django_db
def test_the_task_waits_to_close_until_every_part_is_verified(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    _done_and_verified(task, alice, lead, 1)

    def to_close():
        return Task.objects.filter(pk=task.pk).with_to_close(pm_user).get().has_to_close

    assert not to_close()
    _done_and_verified(task, alice, lead, 2)
    assert to_close()


@pytest.mark.django_db
def test_my_list_keeps_a_task_to_do_while_a_duplicate_is_open(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    mark_own_done(task=task, member=alice, copy_no=1)

    row = Task.objects.on_my_list(user).get(pk=task.pk)
    assert row.has_to_do
    mark_own_done(task=task, member=alice, copy_no=2)
    row = Task.objects.on_my_list(user).get(pk=task.pk)
    assert not row.has_to_do


@pytest.mark.django_db
def test_to_verify_and_batch_verify_cover_duplicates(pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    mark_own_done(task=task, member=alice, copy_no=1)
    verify_part(task_log=task.task_logs.get(assigned_to=alice, copy_no=1), lead=lead)
    mark_own_done(task=task, member=alice, copy_no=2)

    row = Task.objects.with_waiting_on(pm_user).get(pk=task.pk)
    assert row.has_to_verify
    assert [log.copy_no for log in verifiable_parts(task, VerifyScope.DONE)] == [2]
    verify_parts(task=task, lead=lead, scope=VerifyScope.DONE)
    assert _credit(user).count() == 2


# ---------------------------------------------------------------------------
# Endpoints and the status block
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_lead_duplicates_from_the_endpoint(client, pm_user, user):
    _p, task, _lead, [alice] = _setup(pm_user, user)
    client.force_login(pm_user)
    response = client.post(
        reverse("tasks:part_duplicate", kwargs={"pk": task.pk, "member_pk": alice.pk}),
        {"copies": "2", "contribution_type": ContributionType.SOFTWARE,
         "note": "Two more rounds", "pane_mode": "1"},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert 'data-assignee-row="%d-2"' % alice.pk in content
    assert 'data-assignee-row="%d-3"' % alice.pk in content
    assert "Duplicate 2" in content
    assert AuditLog.objects.filter(action=AuditAction.TASK_PART_DUPLICATED).exists()
    record = PartDuplicate.objects.get(task=task)
    assert record.reason == "Two more rounds"


@pytest.mark.django_db
def test_only_a_lead_duplicates_or_removes(client, pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    client.force_login(user)
    response = client.post(
        reverse("tasks:part_duplicate", kwargs={"pk": task.pk, "member_pk": alice.pk}),
        {"copies": "1"}, HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 403
    response = client.post(
        reverse("tasks:part_remove",
                kwargs={"pk": task.pk, "member_pk": alice.pk, "copy_no": 2}),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_assignee_marks_their_duplicate_done_and_undoes_it(client, pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    client.force_login(user)

    response = client.post(
        reverse("tasks:complete", kwargs={"pk": task.pk}) + "?copy=2",
        {"pane_mode": "1"}, HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    assert task.task_logs.get(assigned_to=alice, copy_no=2).status == TaskStatus.COMPLETED
    assert task.task_logs.get(assigned_to=alice, copy_no=1).status == TaskStatus.NOT_COMPLETED

    client.post(
        reverse("tasks:undo", kwargs={"pk": task.pk}),
        {"pane_mode": "1", "copy": "2"}, HTTP_HX_REQUEST="true",
    )
    assert task.task_logs.get(assigned_to=alice, copy_no=2).status == TaskStatus.NOT_COMPLETED

    # A part that does not exist is refused.
    response = client.post(
        reverse("tasks:complete", kwargs={"pk": task.pk}) + "?copy=7",
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_lead_marks_a_duplicate_done_for_the_assignee(client, pm_user, user):
    _p, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    client.force_login(pm_user)
    response = client.post(
        reverse("tasks:member_done", kwargs={"pk": task.pk, "member_pk": alice.pk}) + "?copy=2",
        {"pane_mode": "1"}, HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    log = task.task_logs.get(assigned_to=alice, copy_no=2)
    assert log.status == TaskStatus.COMPLETED
    assert log.completed_by == lead


@pytest.mark.django_db
def test_assignee_requests_and_lead_approves_from_the_endpoints(client, pm_user, user):
    _p, task, _lead, [alice] = _setup(pm_user, user)
    client.force_login(user)
    content = _block(client, task)
    assert "data-request-duplicate-link" in content
    assert "data-duplicate-request-modal" in content

    response = client.post(
        reverse("tasks:duplicate_request", kwargs={"pk": task.pk}),
        {"copies": "1", "reason": "Second cohort", "pane_mode": "1",
         "contribution_type": ContributionType.FORMAL_ANALYSIS},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    assert "data-my-duplicate-request" in response.content.decode()
    record = PartDuplicate.objects.get(task=task)

    client.force_login(pm_user)
    content = _block(client, task)
    assert 'data-duplicate-request-banner="%d"' % record.pk in content
    assert "Second cohort" in content
    assert "data-duplicate-decide-modal" in content

    response = client.post(
        reverse("tasks:duplicate_decide", kwargs={"pk": task.pk, "request_pk": record.pk}),
        {"decision": "approve", "copies": "1",
         "contribution_type": ContributionType.FORMAL_ANALYSIS, "pane_mode": "1"},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    assert task.contribution_type_for(alice, 2) == ContributionType.FORMAL_ANALYSIS
    assert 'data-assignee-row="%d-2"' % alice.pk in response.content.decode()


@pytest.mark.django_db
def test_a_member_cannot_decide_a_request(client, pm_user, user):
    _p, task, _lead, [alice] = _setup(pm_user, user)
    record = request_duplicate(task=task, member=alice, requested_by=alice, reason="Again")
    client.force_login(user)
    response = client.post(
        reverse("tasks:duplicate_decide", kwargs={"pk": task.pk, "request_pk": record.pk}),
        {"decision": "approve"}, HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_status_block_offers_duplication_only_on_credit_projects(client, pm_user, user):
    _p, task, _lead, [alice] = _setup(pm_user, user, tracking=ContributionTracking.NONE)
    client.force_login(pm_user)
    content = _block(client, task)
    assert "data-duplicate-part" not in content
    assert "data-part-duplicate-modal" not in content

    _p, task, _lead, [alice] = _setup(pm_user, _new_user("c@x.test"))
    content = _block(client, task)
    assert 'data-duplicate-part="%d"' % alice.pk in content
    assert "data-part-duplicate-modal" in content
    # With none yet, the Lead gets just the way to add one, as on the other
    # fields: no "None" beside Duplicate part, no "None sent" beside Send
    # reminder.
    assert "data-no-duplicates" not in content
    assert "None sent" not in content

    # Once the task is closed nobody can add one, so the Lead is told there
    # are none.
    close_task(task=task, closed_by=_lead)
    content = _block(client, task)
    assert "data-duplicate-part=" not in content
    assert "data-no-duplicates" in content


@pytest.mark.django_db
def test_a_person_with_duplicates_is_one_row_that_opens_to_their_parts(
    client, pm_user, user
):
    """A member with duplicates shows once, under their name, summing their
    parts; each part is listed under them (shown on Expand), still with its
    own ticks and details. A member with one part keeps their one row."""
    bob_user = _new_user("bob@example.com")
    _p, task, lead, [alice, bob] = _setup(pm_user, user, bob_user)
    duplicate_part(task=task, member=alice, lead=lead, copies=2)
    mark_own_done(task=task, member=alice, copy_no=2)
    client.force_login(pm_user)
    content = _block(client, task)

    # One person row for Alice, with her count at each stage.
    assert content.count('data-assignee-person="%d"' % alice.pk) == 1
    alice_row = content[content.index('data-assignee-person="%d"' % alice.pk):]
    alice_row = alice_row[: alice_row.index("</tbody>")]
    assert 'data-part-count="3"' in alice_row
    assert 'data-done-tally="1"' in alice_row
    assert "1 of 3" in alice_row
    assert 'data-parts-toggle="%d"' % alice.pk in alice_row
    # Her parts follow, each a table body of its own, hidden until opened.
    for key in ("%d" % alice.pk, "%d-2" % alice.pk, "%d-3" % alice.pk):
        assert 'data-assignee-part="%s"' % key in content
        assert 'data-assignee-row="%s"' % key in content
        assert 'data-member-details="%s"' % key in content
    assert content.count('data-part-of="%d"' % alice.pk) == 3
    assert "x-show=\"openDetails['g%d']\"" % alice.pk in content
    assert "data-part-original" in content

    # Bob, with one part, is the one row he always was.
    assert 'data-assignee-summary="%d"' % bob.pk not in content
    assert 'data-part-of="%d"' % bob.pk not in content
    assert 'data-assignee-row="%d"' % bob.pk in content


@pytest.mark.django_db
def test_the_csv_names_each_parts_credit(client, pm_user, user):
    project, task, lead, [alice] = _setup(pm_user, user)
    duplicate_part(task=task, member=alice, lead=lead)
    _done_and_verified(task, alice, lead, 1)
    _done_and_verified(task, alice, lead, 2)

    client.force_login(pm_user)
    lines = client.get(f"/projects/{project.pk}/contributions.csv").getvalue().decode().splitlines()
    assert lines[0].endswith(",credited_as,part,notes")
    parts = sorted(line.split(",")[-2] for line in lines[1:])
    assert parts == ["1", "2"]

    every = client.get(
        reverse("projects:contribution_tracking", kwargs={"pk": project.pk}) + "?view=every"
    ).content.decode()
    assert "Duplicate 2" in every
