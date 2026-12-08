"""Tests for reviewers a Lead assigns to one assignee's part.

A Lead can assign one or more of a task's reviewers to an assignee's part
(``AssigneeReviewer``). Only those reviewers — and Leads — may review that
part then; a part with none assigned stays open to every reviewer. Covers
the rule, the review endpoint, the To review queue, reminders, the
review-assignment email, the bookkeeping when people come off the task, and
the Lead's endpoint and status block.
"""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditAction, AuditLog
from apps.core.enums import MemberPrivileges, ProjectStatus, TaskStatus
from apps.notifications.models import Notification
from apps.projects.models import ProjectMember, ProjectPrivilege
from apps.projects.services import create_project_with_owner
from apps.reminders.services import remindable_reviewers
from apps.tasks.models import AssigneeReviewer, KanbanBoard, Task, TaskLog
from apps.tasks.services import (
    PartReviewersInvalid,
    mark_own_done,
    mark_reviewed,
    set_part_reviewers,
)
from apps.tasks.tasks import _parts_reviewed_by


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _user(email, name):
    return get_user_model().objects.create_user(
        email=email, password="password123", name=name,
        email_confirmed_at=timezone.now(),
    )


@pytest.fixture
def setup(db):
    """A project led by Lena, with a task assigned to Bob and Cara and
    reviewed by Rita and Ray. Bob and Cara have both marked their parts
    done."""
    lead_user = _user("lena@test.com", "Lena Lead")
    project = create_project_with_owner(
        user=lead_user,
        form_data={"name": "Coral reefs", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    lead = ProjectMember.objects.get(project=project, users=lead_user)
    column = KanbanBoard.objects.create(project=project, name="Todo", container_order=0)
    users = {n: _user(f"{n}@test.com", n.title()) for n in ("bob", "cara", "rita", "ray")}
    members = {}
    for name, u in users.items():
        member = ProjectMember.objects.create(project=project)
        member.users.add(u)
        ProjectPrivilege.objects.create(
            project=project, user=u, privilege=MemberPrivileges.CONTRIBUTOR
        )
        members[name] = member
    task = Task.objects.create(
        project=project, created_by=lead, container=column,
        container_task_order=0, name="Survey site B", requires_review=True,
    )
    task.assigned_members.add(members["bob"], members["cara"])
    task.reviewers.add(members["rita"], members["ray"])
    logs = {
        name: mark_own_done(task=task, member=members[name]) for name in ("bob", "cara")
    }
    return {
        "lead_user": lead_user, "lead": lead, "project": project, "task": task,
        "users": users, "members": members, "logs": logs,
    }


def _assign(setup, part, *reviewers):
    m = setup["members"]
    return set_part_reviewers(
        task=setup["task"], member=m[part],
        reviewers=[m[r] for r in reviewers], lead=setup["lead"],
        assigned_by=setup["lead_user"],
    )


def _review(client, setup, part, **data):
    log = setup["logs"][part]
    return client.post(
        reverse("tasks:review_log", kwargs={"pk": setup["task"].pk, "log_pk": log.pk}),
        {"reviewed": "1", "pane_mode": "1", **data},
        HTTP_HX_REQUEST="true",
    )


def _set(client, setup, **data):
    return client.post(
        reverse("tasks:member_reviewers", kwargs={"pk": setup["task"].pk}),
        {"pane_mode": "1", **data},
        HTTP_HX_REQUEST="true",
    )


def _status_block(client, setup):
    return client.get(
        reverse("tasks:status_block", kwargs={"pk": setup["task"].pk}) + "?pane=1",
        HTTP_HX_REQUEST="true",
    )


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_part_with_no_assigned_reviewer_is_open_to_every_reviewer(setup):
    task, m = setup["task"], setup["members"]
    assert task.may_review_part(m["rita"], m["bob"])
    assert task.may_review_part(m["ray"], m["bob"])


@pytest.mark.django_db
def test_only_the_assigned_reviewers_may_review_a_part(setup):
    task, m = setup["task"], setup["members"]
    _assign(setup, "bob", "rita")

    assert task.may_review_part(m["rita"], m["bob"])
    assert not task.may_review_part(m["ray"], m["bob"])
    # Cara's part has none assigned, so it is still open to both.
    assert task.may_review_part(m["ray"], m["cara"])


@pytest.mark.django_db
def test_a_part_can_have_several_reviewers(setup):
    task, m = setup["task"], setup["members"]
    _assign(setup, "bob", "rita", "ray")

    assert task.part_reviewer_ids(m["bob"]) == {m["rita"].pk, m["ray"].pk}
    assert task.may_review_part(m["rita"], m["bob"])
    assert task.may_review_part(m["ray"], m["bob"])


@pytest.mark.django_db
def test_a_lead_reviews_any_part(setup):
    task, m = setup["task"], setup["members"]
    _assign(setup, "bob", "rita")
    assert task.may_review_part(setup["lead"], m["bob"], is_lead=True)


@pytest.mark.django_db
def test_a_non_reviewer_and_a_task_without_review_review_nothing(setup):
    task, m = setup["task"], setup["members"]
    assert not task.may_review_part(m["cara"], m["bob"])
    task.reviewers.clear()
    assert not task.may_review_part(setup["lead"], m["bob"], is_lead=True)


@pytest.mark.django_db
def test_reviewers_must_be_on_the_task(setup):
    m = setup["members"]
    with pytest.raises(PartReviewersInvalid):
        set_part_reviewers(
            task=setup["task"], member=m["bob"], reviewers=[m["cara"]], lead=setup["lead"]
        )
    assert not AssigneeReviewer.objects.exists()


@pytest.mark.django_db
def test_setting_replaces_and_clearing_reopens(setup):
    task, m = setup["task"], setup["members"]
    _assign(setup, "bob", "rita")
    _assign(setup, "bob", "ray")
    assert task.part_reviewer_ids(m["bob"]) == {m["ray"].pk}

    _assign(setup, "bob")
    assert task.part_reviewer_ids(m["bob"]) == set()
    assert task.may_review_part(m["rita"], m["bob"])


# ---------------------------------------------------------------------------
# Audit and notifications
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_assigning_writes_an_audit_row_and_tells_the_new_reviewers(
    setup, django_capture_on_commit_callbacks
):
    users = setup["users"]
    with django_capture_on_commit_callbacks(execute=True):
        _assign(setup, "bob", "rita")

    row = AuditLog.objects.get(action=AuditAction.TASK_PART_REVIEWERS_SET)
    assert row.metadata["added_member_ids"] == [setup["members"]["rita"].pk]
    assert Notification.objects.for_user(users["rita"]).filter(
        message__startswith="Assigned to review Bob's part"
    ).exists()
    assert not Notification.objects.for_user(users["ray"]).filter(
        message__startswith="Assigned to review"
    ).exists()


@pytest.mark.django_db
def test_an_unchanged_set_writes_nothing(setup):
    _assign(setup, "bob", "rita")
    _assign(setup, "bob", "rita")
    assert AuditLog.objects.filter(action=AuditAction.TASK_PART_REVIEWERS_SET).count() == 1


@pytest.mark.django_db
def test_the_review_email_names_only_the_parts_the_reviewer_reviews(setup):
    _assign(setup, "bob", "rita")
    task, users = setup["task"], setup["users"]
    assert _parts_reviewed_by(task, users["rita"]) == ["Bob", "Cara"]
    assert _parts_reviewed_by(task, users["ray"]) == ["Cara"]


# ---------------------------------------------------------------------------
# What comes off with people leaving the task
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_unassigning_the_assignee_drops_their_part_reviewers(setup):
    _assign(setup, "bob", "rita")
    setup["task"].assigned_members.remove(setup["members"]["bob"])
    assert not AssigneeReviewer.objects.exists()


@pytest.mark.django_db
def test_removing_a_reviewer_from_the_task_drops_their_parts(setup):
    task, m = setup["task"], setup["members"]
    _assign(setup, "bob", "rita", "ray")
    task.reviewers.remove(m["rita"])
    assert task.part_reviewer_ids(m["bob"]) == {m["ray"].pk}

    # The last one gone: the part is open to every reviewer again.
    task.reviewers.remove(m["ray"])
    task.reviewers.add(m["rita"])
    assert task.part_reviewer_ids(m["bob"]) == set()
    assert task.may_review_part(m["rita"], m["bob"])


@pytest.mark.django_db
def test_clearing_the_reviewers_clears_every_part(setup):
    _assign(setup, "bob", "rita")
    _assign(setup, "cara", "ray")
    setup["task"].reviewers.clear()
    assert not AssigneeReviewer.objects.exists()


@pytest.mark.django_db
def test_setting_reviewers_through_set_drops_the_removed(setup):
    """The task form saves reviewers with ``set()``; one it drops loses
    their parts too."""
    task, m = setup["task"], setup["members"]
    _assign(setup, "bob", "rita")
    task.reviewers.set([m["ray"]])
    assert not AssigneeReviewer.objects.exists()


# ---------------------------------------------------------------------------
# The review endpoint
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_an_unassigned_reviewer_cannot_review_the_part(client, setup):
    _assign(setup, "bob", "rita")
    client.force_login(setup["users"]["ray"])

    response = _review(client, setup, "bob")

    assert response.status_code == 403
    setup["logs"]["bob"].refresh_from_db()
    assert not setup["logs"]["bob"].is_reviewed


@pytest.mark.django_db
def test_the_assigned_reviewer_can_review_the_part(client, setup):
    _assign(setup, "bob", "rita")
    client.force_login(setup["users"]["rita"])

    assert _review(client, setup, "bob").status_code == 200
    setup["logs"]["bob"].refresh_from_db()
    assert setup["logs"]["bob"].reviewed_by == setup["members"]["rita"]


@pytest.mark.django_db
def test_any_reviewer_reviews_a_part_with_none_assigned(client, setup):
    _assign(setup, "bob", "rita")
    client.force_login(setup["users"]["ray"])
    assert _review(client, setup, "cara").status_code == 200


@pytest.mark.django_db
def test_a_lead_reviews_a_part_assigned_to_others(client, setup):
    _assign(setup, "bob", "rita")
    client.force_login(setup["lead_user"])
    assert _review(client, setup, "bob").status_code == 200


@pytest.mark.django_db
def test_a_reviewer_can_withdraw_a_review_given_before_being_unassigned(client, setup):
    m = setup["members"]
    mark_reviewed(task_log=setup["logs"]["bob"], reviewer=m["ray"])
    _assign(setup, "bob", "rita")
    client.force_login(setup["users"]["ray"])

    response = _review(client, setup, "bob", reviewed="0")

    assert response.status_code == 200
    setup["logs"]["bob"].refresh_from_db()
    assert not setup["logs"]["bob"].is_reviewed


# ---------------------------------------------------------------------------
# The To review queue and reminders
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_to_review_lists_a_part_only_for_its_reviewers(setup):
    task, users = setup["task"], setup["users"]
    # Cara's part reviewed, so only Bob's is waiting.
    mark_reviewed(task_log=setup["logs"]["cara"], reviewer=setup["members"]["rita"])
    _assign(setup, "bob", "rita")

    def waiting(user):
        return Task.objects.filter(pk=task.pk).with_waiting_on(user).get().has_to_review

    assert waiting(users["rita"])
    assert not waiting(users["ray"])


@pytest.mark.django_db
def test_to_review_lists_an_unassigned_part_for_every_reviewer(setup):
    task, users = setup["task"], setup["users"]
    for name in ("rita", "ray"):
        assert Task.objects.filter(pk=task.pk).with_waiting_on(users[name]).get().has_to_review


@pytest.mark.django_db
def test_reminders_go_only_to_the_parts_reviewers(setup):
    m = setup["members"]
    _assign(setup, "bob", "rita")
    _assign(setup, "cara", "rita")

    reminded = {member.pk: parts for member, parts in remindable_reviewers(setup["task"])}

    assert set(reminded) == {m["rita"].pk}
    assert {log.assigned_to_id for log in reminded[m["rita"].pk]} == {m["bob"].pk, m["cara"].pk}


@pytest.mark.django_db
def test_reminders_name_each_reviewer_their_own_parts(setup):
    m = setup["members"]
    _assign(setup, "bob", "rita")

    reminded = {member.pk: parts for member, parts in remindable_reviewers(setup["task"])}

    assert {log.assigned_to_id for log in reminded[m["rita"].pk]} == {m["bob"].pk, m["cara"].pk}
    assert {log.assigned_to_id for log in reminded[m["ray"].pk]} == {m["cara"].pk}


# ---------------------------------------------------------------------------
# The Lead's endpoint
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_lead_assigns_reviewers_to_a_part(client, setup):
    m = setup["members"]
    client.force_login(setup["lead_user"])

    response = _set(
        client, setup, member=m["bob"].pk, reviewers=[m["rita"].pk, m["ray"].pk]
    )

    assert response.status_code == 200
    assert setup["task"].part_reviewer_ids(m["bob"]) == {m["rita"].pk, m["ray"].pk}


@pytest.mark.django_db
def test_a_lead_clears_a_parts_reviewers(client, setup):
    m = setup["members"]
    _assign(setup, "bob", "rita")
    client.force_login(setup["lead_user"])

    assert _set(client, setup, member=m["bob"].pk, action="clear").status_code == 200
    assert setup["task"].part_reviewer_ids(m["bob"]) == set()


@pytest.mark.django_db
def test_only_a_lead_assigns_part_reviewers(client, setup):
    m = setup["members"]
    client.force_login(setup["users"]["rita"])
    response = _set(client, setup, member=m["bob"].pk, reviewers=[m["rita"].pk])
    assert response.status_code == 403
    assert not AssigneeReviewer.objects.exists()


@pytest.mark.django_db
def test_the_endpoint_refuses_reviewers_not_on_the_task(client, setup):
    m = setup["members"]
    client.force_login(setup["lead_user"])
    response = _set(client, setup, member=m["bob"].pk, reviewers=[m["cara"].pk])
    assert response.status_code == 400
    assert not AssigneeReviewer.objects.exists()


@pytest.mark.django_db
def test_the_endpoint_refuses_a_member_not_assigned(client, setup):
    m = setup["members"]
    client.force_login(setup["lead_user"])
    response = _set(client, setup, member=m["rita"].pk, reviewers=[m["ray"].pk])
    assert response.status_code == 400


@pytest.mark.django_db
def test_the_endpoint_refuses_a_task_without_review(client, setup):
    m = setup["members"]
    setup["task"].reviewers.clear()
    client.force_login(setup["lead_user"])
    response = _set(client, setup, member=m["bob"].pk, reviewers=[m["rita"].pk])
    assert response.status_code == 400


@pytest.mark.django_db
def test_the_endpoint_is_closed_on_a_closed_task(client, setup):
    """Nothing on a closed task changes, its parts' reviewers included."""
    m = setup["members"]
    Task.objects.filter(pk=setup["task"].pk).update(
        status=TaskStatus.COMPLETED, closed_at=timezone.now()
    )
    client.force_login(setup["lead_user"])
    response = _set(client, setup, member=m["bob"].pk, reviewers=[m["rita"].pk])
    assert response.status_code == 409
    assert not setup["task"].part_reviewer_ids(m["bob"])


# ---------------------------------------------------------------------------
# The status block
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_lead_sees_assign_reviewers_and_the_dialog(client, setup):
    client.force_login(setup["lead_user"])
    html = _status_block(client, setup).content.decode()
    assert f'data-set-part-reviewers="{setup["members"]["bob"].pk}"' in html
    assert "data-member-reviewers-modal" in html
    assert 'data-part-reviewers="any"' in html


@pytest.mark.django_db
def test_a_reviewer_sees_who_reviews_but_cannot_change_it(client, setup):
    _assign(setup, "bob", "rita")
    client.force_login(setup["users"]["ray"])
    html = _status_block(client, setup).content.decode()
    assert "data-set-part-reviewers" not in html
    assert "data-member-reviewers-modal" not in html
    assert 'data-part-reviewers="assigned"' in html
    assert "data-part-reviewers-line" in html


@pytest.mark.django_db
def test_an_unassigned_reviewer_gets_no_live_review_tick(client, setup):
    _assign(setup, "bob", "rita")
    client.force_login(setup["users"]["ray"])
    html = _status_block(client, setup).content.decode()
    bob_url = reverse(
        "tasks:review_log",
        kwargs={"pk": setup["task"].pk, "log_pk": setup["logs"]["bob"].pk},
    )
    cara_url = reverse(
        "tasks:review_log",
        kwargs={"pk": setup["task"].pk, "log_pk": setup["logs"]["cara"].pk},
    )
    assert bob_url not in html
    assert cara_url in html


@pytest.mark.django_db
def test_the_assigned_reviewer_gets_the_live_review_tick(client, setup):
    _assign(setup, "bob", "rita")
    client.force_login(setup["users"]["rita"])
    html = _status_block(client, setup).content.decode()
    bob_url = reverse(
        "tasks:review_log",
        kwargs={"pk": setup["task"].pk, "log_pk": setup["logs"]["bob"].pk},
    )
    assert bob_url in html


@pytest.mark.django_db
def test_the_task_page_carries_the_dialog(client, setup):
    """The task page passes the status block its context key by key, so the
    dialog has to be handed through there too."""
    client.force_login(setup["lead_user"])
    response = client.get(
        reverse(
            "tasks:detail",
            kwargs={"project_pk": setup["project"].pk, "pk": setup["task"].pk},
        )
    )
    html = response.content.decode()
    assert "data-set-part-reviewers" in html
    assert "data-member-reviewers-modal" in html


# ---------------------------------------------------------------------------
# Saying why a review is not allowed
# ---------------------------------------------------------------------------


def _blocked_box(html, setup, part):
    """The Reviewed box of ``part``'s row, as rendered."""
    row = html[html.index(f'data-assignee-row="{setup["members"][part].pk}"'):]
    cell = row[row.index("data-review-cell"):]
    return cell[: cell.index(">", cell.index("<input")) + 1]


@pytest.mark.django_db
def test_an_unassigned_reviewer_is_told_who_reviews_the_part(client, setup):
    _assign(setup, "bob", "rita")
    client.force_login(setup["users"]["ray"])
    html = _status_block(client, setup).content.decode()

    box = _blocked_box(html, setup, "bob")
    assert "data-review-not-allowed" in box
    assert "disabled" not in box.replace("aria-disabled", "")
    assert (
        "You can&#x27;t review Bob&#x27;s part. A Lead assigned it to Rita, and "
        "only that reviewer or a Lead can review it."
    ) in box
    # The notice the click fills in is on the page.
    assert "data-review-notice" in html
    # Cara's part is theirs to review: a live box, no message.
    assert "data-review-not-allowed" not in _blocked_box(html, setup, "cara")


@pytest.mark.django_db
def test_the_message_names_every_assigned_reviewer(client, setup):
    m = setup["members"]
    sam = _user("sam@test.com", "Sam")
    member = ProjectMember.objects.create(project=setup["project"])
    member.users.add(sam)
    setup["task"].reviewers.add(member)
    set_part_reviewers(
        task=setup["task"], member=m["bob"], reviewers=[m["rita"], m["ray"]],
        lead=setup["lead"],
    )
    client.force_login(sam)
    box = _blocked_box(_status_block(client, setup).content.decode(), setup, "bob")
    assert "assigned it to Ray and Rita, and only they or a Lead" in box


@pytest.mark.django_db
def test_a_member_who_is_no_reviewer_is_told_why(client, setup):
    client.force_login(setup["users"]["cara"])
    box = _blocked_box(_status_block(client, setup).content.decode(), setup, "bob")
    assert "data-review-not-allowed" in box
    assert "Only the task&#x27;s reviewers and Leads can review it." in box


@pytest.mark.django_db
def test_no_message_where_there_is_nothing_to_review(client, setup):
    """A part already reviewed, or not done, gets the plain read-only box."""
    _assign(setup, "bob", "rita")
    mark_reviewed(task_log=setup["logs"]["bob"], reviewer=setup["members"]["rita"])
    client.force_login(setup["users"]["ray"])
    html = _status_block(client, setup).content.decode()
    assert "data-review-not-allowed" not in _blocked_box(html, setup, "bob")


@pytest.mark.django_db
def test_the_refusal_names_the_assigned_reviewers(client, setup):
    _assign(setup, "bob", "rita")
    client.force_login(setup["users"]["ray"])
    response = _review(client, setup, "bob")
    assert response.status_code == 403
    assert response.content.decode() == (
        "You can't review Bob's part. A Lead assigned it to Rita, and only "
        "that reviewer or a Lead can review it."
    )


@pytest.mark.django_db
def test_a_live_box_shows_a_refusal_it_gets(client, setup):
    """A page loaded before a Lead assigned the part elsewhere still has a
    live box; the refusal it then gets is shown, not dropped."""
    client.force_login(setup["users"]["ray"])
    box = _blocked_box(_status_block(client, setup).content.decode(), setup, "bob")
    assert "hx-post" in box
    assert "@htmx:response-error.camel" in box
    assert "review-not-allowed" in box
