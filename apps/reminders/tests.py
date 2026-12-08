"""Tests for a Lead's reminders: to assignees not done and to reviewers,
in-app and by email, and the record of both."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from apps.communications.models import EmailKind, EmailLog, EmailStatus
from apps.core.enums import ProjectStatus, TaskStatus
from apps.notifications.models import Notification
from apps.projects.models import ProjectMember
from apps.projects.services import create_project_with_owner
from apps.reminders.models import (
    Reminder,
    ReminderAudience,
    ReminderEmailStatus,
    ReminderKind,
    ReminderRecipient,
)
from apps.reminders.services import (
    reminder_history,
    remindable_assignees,
    remindable_reviewers,
    send_reminders,
)
from apps.reminders.tasks import send_reminder_email_task
from apps.tasks.models import KanbanBoard, Task, TaskLog


@pytest.fixture(autouse=True)
def _site_url(settings):
    settings.SITE_URL = "https://iconnects.test"
    settings.REMINDER_COOLDOWN_MINUTES = 60


def _user(email, name):
    return get_user_model().objects.create_user(
        email=email, password="password123", name=name, email_confirmed_at=timezone.now()
    )


def _member(project, *users, name=None):
    member = ProjectMember.objects.create(project=project, name=name)
    member.users.add(*users)
    return member


@pytest.fixture
def setup(db):
    """A project led by Lena, with a task assigned to Bob, Cara and Dan, and
    Rita and Ray as its reviewers. Bob is done (not reviewed), Cara is done
    and reviewed, Dan has not started."""
    lead_user = _user("lena@test.com", "Lena Lead")
    project = create_project_with_owner(
        user=lead_user,
        form_data={"name": "Coral reefs", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    lead = ProjectMember.objects.get(project=project, users=lead_user)
    column = KanbanBoard.objects.create(project=project, name="Todo", container_order=0)
    users = {n: _user(f"{n}@test.com", n.title()) for n in ("bob", "cara", "dan", "rita", "ray")}
    members = {n: _member(project, u) for n, u in users.items()}
    task = Task.objects.create(
        project=project,
        created_by=lead,
        container=column,
        container_task_order=0,
        name="Survey site B",
        requires_review=True,
    )
    task.assigned_members.add(members["bob"], members["cara"], members["dan"])
    task.reviewers.add(members["rita"], members["ray"])
    now = timezone.now()
    logs = {
        "bob": TaskLog.objects.create(
            task=task, assigned_to=members["bob"], status=TaskStatus.COMPLETED, completed_at=now
        ),
        "cara": TaskLog.objects.create(
            task=task,
            assigned_to=members["cara"],
            status=TaskStatus.COMPLETED,
            completed_at=now,
            reviewed_by=members["rita"],
            reviewed_at=now,
        ),
        "dan": TaskLog.objects.create(task=task, assigned_to=members["dan"]),
    }
    return {
        "lead_user": lead_user,
        "lead": lead,
        "project": project,
        "task": task,
        "users": users,
        "members": members,
        "logs": logs,
    }


def _remind(setup, kind, member_ids=None, note=""):
    return send_reminders(
        setup["task"],
        kind=kind,
        sent_by=setup["lead"],
        sent_by_user=setup["lead_user"],
        member_ids=member_ids,
        note=note,
    )


# ---------------------------------------------------------------------------
# Who can be reminded
# ---------------------------------------------------------------------------


def test_assignees_not_done_are_remindable(setup):
    members = [m for m, _ in remindable_assignees(setup["task"])]
    assert members == [setup["members"]["dan"]]


def test_an_assignee_with_no_entry_yet_is_remindable(setup):
    eve = _member(setup["project"], _user("eve@test.com", "Eve"))
    setup["task"].assigned_members.add(eve)
    found = dict(remindable_assignees(setup["task"]))
    assert found[eve] == []
    assert found[setup["members"]["dan"]] == [setup["logs"]["dan"]]


def test_every_reviewer_is_remindable_while_a_part_waits(setup):
    found = remindable_reviewers(setup["task"])
    assert [m for m, _ in found] == [setup["members"]["rita"], setup["members"]["ray"]]
    assert all(parts == [setup["logs"]["bob"]] for _, parts in found)


def test_no_reviewer_is_remindable_once_every_part_done_is_reviewed(setup):
    log = setup["logs"]["bob"]
    log.reviewed_at = timezone.now()
    log.save()
    assert remindable_reviewers(setup["task"]) == []


def test_a_reviewer_is_not_reminded_of_their_own_part(setup):
    # Bob also reviews; his part is the only one waiting.
    setup["task"].reviewers.add(setup["members"]["bob"])
    reviewers = [m for m, _ in remindable_reviewers(setup["task"])]
    assert setup["members"]["bob"] not in reviewers
    assert setup["members"]["rita"] in reviewers


def test_nobody_is_remindable_on_a_completed_task(setup):
    task = setup["task"]
    task.status = TaskStatus.COMPLETED
    task.save()
    assert remindable_assignees(task) == []
    assert remindable_reviewers(task) == []


def test_the_lead_is_never_reminded_themselves(setup):
    task = setup["task"]
    task.assigned_members.add(setup["lead"])
    found = [m for m, _ in remindable_assignees(task, exclude_user=setup["lead_user"])]
    assert setup["lead"] not in found


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def test_reminding_all_assignees_records_in_app_and_email(
    setup, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        outcome = _remind(setup, ReminderKind.PART_NOT_DONE, note="Photos by Friday")

    assert outcome.reminded == [setup["members"]["dan"]]
    reminder = outcome.reminder
    assert reminder.audience == ReminderAudience.ALL
    assert reminder.kind == ReminderKind.PART_NOT_DONE
    assert reminder.sent_by == setup["lead"]
    assert reminder.note == "Photos by Friday"

    (recipient,) = reminder.recipients.all()
    assert recipient.user == setup["users"]["dan"]
    assert list(recipient.parts.all()) == [setup["logs"]["dan"]]
    # In-app: a notification of the recipient's own, linking to the task.
    notification = recipient.notification
    assert list(notification.recipients.all()) == [setup["users"]["dan"]]
    assert notification.headline == "Reminder: your part of Survey site B"
    assert "Photos by Friday" in notification.details
    assert notification.url == reverse(
        "tasks:detail", kwargs={"project_pk": setup["project"].pk, "pk": setup["task"].pk}
    )
    # Email: sent, logged, and linked.
    assert recipient.email_status == ReminderEmailStatus.SENT
    assert recipient.emailed_at is not None
    (message,) = mail.outbox
    assert message.to == ["dan@test.com"]
    assert message.subject == 'i-CONNECTS: a reminder to finish your part of "Survey site B"'
    assert "Photos by Friday" in message.body
    assert "Lena Lead" in message.body
    log = recipient.email_log
    assert log.kind == EmailKind.PART_REMINDER
    assert log.project == setup["project"]
    assert log.triggered_by == setup["lead_user"]
    assert log.recipient == setup["users"]["dan"]


def test_reminding_reviewers_lists_the_parts_waiting(
    setup, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        outcome = _remind(setup, ReminderKind.PART_NOT_REVIEWED)

    assert outcome.reminded == [setup["members"]["rita"], setup["members"]["ray"]]
    assert sorted(m.to[0] for m in mail.outbox) == ["ray@test.com", "rita@test.com"]
    message = mail.outbox[0]
    assert message.subject == 'i-CONNECTS: parts waiting for your review on "Survey site B"'
    assert "Waiting for review: Bob" in message.body
    assert "Cara" not in message.body  # already reviewed
    assert set(
        EmailLog.objects.filter(kind=EmailKind.REVIEW_REMINDER).values_list(
            "to_email", flat=True
        )
    ) == {"ray@test.com", "rita@test.com"}
    for recipient in outcome.reminder.recipients.all():
        assert list(recipient.parts.all()) == [setup["logs"]["bob"]]
        assert recipient.notification.headline == (
            "Reminder: parts waiting for your review on Survey site B"
        )


def test_reminding_one_reviewer_is_individual(setup, django_capture_on_commit_callbacks):
    rita = setup["members"]["rita"]
    with django_capture_on_commit_callbacks(execute=True):
        outcome = _remind(setup, ReminderKind.PART_NOT_REVIEWED, member_ids=[rita.pk])
    assert outcome.reminded == [rita]
    assert outcome.reminder.audience == ReminderAudience.INDIVIDUAL
    assert [m.to for m in mail.outbox] == [["rita@test.com"]]


def test_ids_that_cannot_be_reminded_are_ignored(setup):
    # Bob is done; Cara is not a reviewer.
    outcome = _remind(
        setup,
        ReminderKind.PART_NOT_DONE,
        member_ids=[setup["members"]["bob"].pk, setup["members"]["cara"].pk],
    )
    assert outcome.reminder is None
    assert outcome.reminded == []
    assert not Reminder.objects.exists()


def test_a_team_reaches_each_of_its_users(setup, django_capture_on_commit_callbacks):
    one, two = _user("t1@test.com", "T One"), _user("t2@test.com", "T Two")
    team = _member(setup["project"], one, two, name="Field team")
    setup["task"].assigned_members.add(team)
    with django_capture_on_commit_callbacks(execute=True):
        outcome = _remind(setup, ReminderKind.PART_NOT_DONE, member_ids=[team.pk])
    recipients = outcome.reminder.recipients.order_by("user_id")
    assert [r.user for r in recipients] == [one, two]
    # Each with a notification of their own.
    assert recipients[0].notification_id != recipients[1].notification_id
    assert sorted(m.to[0] for m in mail.outbox) == ["t1@test.com", "t2@test.com"]


def test_a_member_reminded_recently_is_skipped(setup):
    dan = setup["members"]["dan"]
    first = _remind(setup, ReminderKind.PART_NOT_DONE)
    assert first.reminded == [dan]
    second = _remind(setup, ReminderKind.PART_NOT_DONE)
    assert second.reminder is None
    assert second.cooling_down == [dan]
    assert Reminder.objects.count() == 1


def test_the_cooldown_is_per_kind_and_ends(setup):
    _remind(setup, ReminderKind.PART_NOT_DONE)
    # Reviewers are another reminder altogether.
    assert _remind(setup, ReminderKind.PART_NOT_REVIEWED).reminder is not None
    # An hour on, Dan can be reminded again.
    Reminder.objects.filter(kind=ReminderKind.PART_NOT_DONE).update(
        created_at=timezone.now() - timedelta(minutes=61)
    )
    assert _remind(setup, ReminderKind.PART_NOT_DONE).reminded == [setup["members"]["dan"]]


def test_a_broken_broker_does_not_undo_the_reminder(
    setup, django_capture_on_commit_callbacks
):
    with mock.patch(
        "apps.reminders.tasks.send_reminder_email_task.delay",
        side_effect=OSError("broker down"),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            outcome = _remind(setup, ReminderKind.PART_NOT_DONE)
    (recipient,) = outcome.reminder.recipients.all()
    assert recipient.email_status == ReminderEmailStatus.QUEUED
    assert recipient.notification is not None


# ---------------------------------------------------------------------------
# The email, at send time
# ---------------------------------------------------------------------------


def _queued(setup, kind, member):
    """A recorded reminder whose email has not gone yet."""
    outcome = _remind(setup, kind, member_ids=[member.pk])
    return outcome.reminder.recipients.get()


def test_no_email_when_the_recipient_turned_reminders_off(setup):
    dan = setup["users"]["dan"]
    dan.email_reminders = False
    dan.save()
    recipient = _queued(setup, ReminderKind.PART_NOT_DONE, setup["members"]["dan"])
    send_reminder_email_task(recipient.pk)
    recipient.refresh_from_db()
    assert recipient.email_status == ReminderEmailStatus.SKIPPED_PREFERENCE
    assert mail.outbox == []
    # The in-app reminder stands.
    assert Notification.objects.for_user(dan).filter(pk=recipient.notification_id).exists()


def test_no_email_when_the_part_was_done_before_it_went(setup):
    recipient = _queued(setup, ReminderKind.PART_NOT_DONE, setup["members"]["dan"])
    log = setup["logs"]["dan"]
    log.status = TaskStatus.COMPLETED
    log.save()
    send_reminder_email_task(recipient.pk)
    recipient.refresh_from_db()
    assert recipient.email_status == ReminderEmailStatus.SKIPPED_RESOLVED
    assert mail.outbox == []


def test_no_review_email_once_everything_is_reviewed(setup):
    recipient = _queued(setup, ReminderKind.PART_NOT_REVIEWED, setup["members"]["rita"])
    log = setup["logs"]["bob"]
    log.reviewed_at = timezone.now()
    log.save()
    send_reminder_email_task(recipient.pk)
    recipient.refresh_from_db()
    assert recipient.email_status == ReminderEmailStatus.SKIPPED_RESOLVED


def test_no_email_once_the_task_is_completed(setup):
    recipient = _queued(setup, ReminderKind.PART_NOT_DONE, setup["members"]["dan"])
    Task.objects.filter(pk=setup["task"].pk).update(status=TaskStatus.COMPLETED)
    send_reminder_email_task(recipient.pk)
    recipient.refresh_from_db()
    assert recipient.email_status == ReminderEmailStatus.SKIPPED_RESOLVED


def test_an_inactive_account_is_not_emailed(setup):
    recipient = _queued(setup, ReminderKind.PART_NOT_DONE, setup["members"]["dan"])
    get_user_model().objects.filter(pk=setup["users"]["dan"].pk).update(is_active=False)
    send_reminder_email_task(recipient.pk)
    recipient.refresh_from_db()
    assert recipient.email_status == ReminderEmailStatus.NO_ADDRESS


def test_a_failed_send_is_recorded(setup):
    recipient = _queued(setup, ReminderKind.PART_NOT_DONE, setup["members"]["dan"])
    with mock.patch(
        "django.core.mail.EmailMessage.send", side_effect=OSError("SMTP down")
    ):
        send_reminder_email_task(recipient.pk)
    recipient.refresh_from_db()
    assert recipient.email_status == ReminderEmailStatus.FAILED
    assert recipient.email_log.status == EmailStatus.FAILED


def test_a_second_delivery_sends_once(setup):
    recipient = _queued(setup, ReminderKind.PART_NOT_DONE, setup["members"]["dan"])
    send_reminder_email_task(recipient.pk)
    send_reminder_email_task(recipient.pk)
    assert len(mail.outbox) == 1


def test_the_email_gives_the_members_own_deadline(setup):
    from apps.tasks.models import AssigneeDeadline

    task = setup["task"]
    task.timezone = "America/Denver"
    task.deadline = timezone.now() + timedelta(days=10)
    task.save()
    own = timezone.now().replace(year=2030, month=3, day=14, hour=18, minute=0)
    AssigneeDeadline.objects.create(
        task=task, member=setup["members"]["dan"], deadline=own
    )
    recipient = _queued(setup, ReminderKind.PART_NOT_DONE, setup["members"]["dan"])
    send_reminder_email_task(recipient.pk)
    assert "your due date: Mar 14, 2030" in mail.outbox[0].body


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------


def test_history_counts_reminders_and_names_the_latest(setup):
    dan = setup["members"]["dan"]
    _remind(setup, ReminderKind.PART_NOT_DONE)
    Reminder.objects.update(created_at=timezone.now() - timedelta(days=2))
    latest = _remind(setup, ReminderKind.PART_NOT_DONE).reminder
    history = reminder_history(setup["task"], ReminderKind.PART_NOT_DONE)
    assert history[dan.pk].count == 2
    assert history[dan.pk].last_at == latest.created_at
    assert history[dan.pk].last_by == setup["lead"]
    assert reminder_history(setup["task"], ReminderKind.PART_NOT_REVIEWED) == {}


# ---------------------------------------------------------------------------
# The Lead's action
# ---------------------------------------------------------------------------


def _post(client, task, **data):
    return client.post(
        reverse("tasks:remind", kwargs={"pk": task.pk}),
        {"pane_mode": "1", **data},
        HTTP_HX_REQUEST="true",
    )


def test_only_a_lead_can_send_reminders(setup, client):
    client.force_login(setup["users"]["bob"])
    response = _post(
        client, setup["task"], audience="assignees", members=[setup["members"]["dan"].pk]
    )
    assert response.status_code == 403
    assert not Reminder.objects.exists()


def test_the_lead_reminds_everyone_not_done(setup, client, django_capture_on_commit_callbacks):
    client.force_login(setup["lead_user"])
    with django_capture_on_commit_callbacks(execute=True):
        response = _post(
            client,
            setup["task"],
            audience="assignees",
            scope="all",
            members=[setup["members"]["dan"].pk],
            note="Nearly there",
        )
    assert response.status_code == 200
    reminder = Reminder.objects.get()
    assert reminder.audience == ReminderAudience.ALL
    assert reminder.sent_by_user == setup["lead_user"]
    content = response.content.decode()
    # The row shows it was sent; no separate line of text says so.
    assert "Reminder sent to" not in content
    assert "data-reminder-notice" not in content
    assert "data-member-reminders" in content
    assert len(mail.outbox) == 1


def test_unticking_someone_makes_it_individual(setup, client):
    eve = _member(setup["project"], _user("eve@test.com", "Eve"))
    setup["task"].assigned_members.add(eve)
    client.force_login(setup["lead_user"])
    _post(client, setup["task"], audience="assignees", scope="all", members=[eve.pk])
    reminder = Reminder.objects.get()
    assert reminder.audience == ReminderAudience.INDIVIDUAL
    assert [r.member for r in reminder.recipients.all()] == [eve]


def test_the_lead_reminds_one_reviewer(setup, client):
    client.force_login(setup["lead_user"])
    rita = setup["members"]["rita"]
    response = _post(
        client, setup["task"], audience="reviewers", scope="individual", members=[rita.pk]
    )
    assert response.status_code == 200
    reminder = Reminder.objects.get()
    assert reminder.kind == ReminderKind.PART_NOT_REVIEWED
    assert reminder.audience == ReminderAudience.INDIVIDUAL
    assert [r.member for r in reminder.recipients.all()] == [rita]


def test_a_repeat_within_the_cooldown_sends_nothing(setup, client):
    client.force_login(setup["lead_user"])
    dan = setup["members"]["dan"]
    _post(client, setup["task"], audience="assignees", members=[dan.pk])
    response = _post(client, setup["task"], audience="assignees", members=[dan.pk])
    assert response.status_code == 200
    # The dialog marks them as reminded too recently.
    assert "data-reminder-cooling" in response.content.decode()
    assert Reminder.objects.count() == 1


def test_a_full_page_post_says_what_it_did(setup, client):
    client.force_login(setup["lead_user"])
    response = client.post(
        reverse("tasks:remind", kwargs={"pk": setup["task"].pk}),
        {"audience": "assignees", "members": [setup["members"]["dan"].pk]},
        follow=True,
    )
    assert "Reminder sent to Dan." in [str(m) for m in response.context["messages"]]


@pytest.mark.parametrize(
    "data, message",
    [
        ({"audience": "everyone", "members": ["1"]}, "Choose whom to remind."),
        ({"audience": "assignees"}, "Choose at least one person to remind."),
        ({"audience": "assignees", "members": ["x"]}, "Choose at least one person to remind."),
    ],
)
def test_bad_requests_are_refused(setup, client, data, message):
    client.force_login(setup["lead_user"])
    response = _post(client, setup["task"], **data)
    assert response.status_code == 400
    assert response.content.decode() == message


def test_a_long_note_is_refused(setup, client):
    client.force_login(setup["lead_user"])
    response = _post(
        client,
        setup["task"],
        audience="assignees",
        members=[setup["members"]["dan"].pk],
        note="x" * 1001,
    )
    assert response.status_code == 400
    assert not Reminder.objects.exists()


def test_no_reminders_on_a_completed_task(setup, client):
    Task.objects.filter(pk=setup["task"].pk).update(status=TaskStatus.COMPLETED)
    client.force_login(setup["lead_user"])
    response = _post(
        client, setup["task"], audience="assignees", members=[setup["members"]["dan"].pk]
    )
    assert response.status_code == 409  # a closed task takes no changes
    assert not Reminder.objects.exists()


# ---------------------------------------------------------------------------
# The status block
# ---------------------------------------------------------------------------


def _status_block(client, task):
    return client.get(
        reverse("tasks:status_block", kwargs={"pk": task.pk}) + "?pane=1"
    ).content.decode()


def test_the_lead_sees_the_remind_actions_with_counts(setup, client):
    client.force_login(setup["lead_user"])
    content = _status_block(client, setup["task"])
    assert 'aria-label="Remind everyone not done (1)"' in content
    assert 'aria-label="Remind reviewers (2)"' in content
    assert f'data-remind-member="{setup["members"]["dan"].pk}"' in content
    assert f'data-remind-reviewer="{setup["members"]["rita"].pk}"' in content
    assert "data-remind-modal" in content


def test_no_remind_actions_on_a_completed_task(setup, client):
    Task.objects.filter(pk=setup["task"].pk).update(status=TaskStatus.COMPLETED)
    client.force_login(setup["lead_user"])
    content = _status_block(client, setup["task"])
    assert "data-remind-all" not in content
    assert "data-remind-modal" not in content


def test_a_member_sees_no_remind_actions(setup, client):
    client.force_login(setup["users"]["bob"])
    content = _status_block(client, setup["task"])
    assert "data-remind-all" not in content
    assert "data-remind-member" not in content


def test_a_recipient_sees_their_own_reminders_and_no_one_elses(setup, client):
    _remind(setup, ReminderKind.PART_NOT_DONE)
    _remind(setup, ReminderKind.PART_NOT_REVIEWED)

    client.force_login(setup["users"]["dan"])
    content = _status_block(client, setup["task"])
    assert f'data-member-reminders="{setup["members"]["dan"].pk}"' in content
    assert "Reminded" in content and "by Lena Lead" in content
    # Not the reviewers' reminders.
    assert content.count("data-reminder-history") == 1

    client.force_login(setup["users"]["bob"])
    content = _status_block(client, setup["task"])
    assert "data-reminder-history" not in content

    client.force_login(setup["users"]["rita"])
    content = _status_block(client, setup["task"])
    assert content.count("data-reminder-history") == 1


def test_the_lead_sees_everyones_reminders(setup, client):
    _remind(setup, ReminderKind.PART_NOT_DONE)
    _remind(setup, ReminderKind.PART_NOT_REVIEWED)
    client.force_login(setup["lead_user"])
    content = _status_block(client, setup["task"])
    # Dan's row, and both reviewers.
    assert content.count("data-reminder-history") >= 3
    assert "data-reminder-cooling" in content


# ---------------------------------------------------------------------------
# The preference
# ---------------------------------------------------------------------------


def test_reminder_emails_are_on_by_default(db):
    assert _user("new@test.com", "New").email_reminders is True


def test_the_profile_offers_the_reminder_preference(setup, client):
    client.force_login(setup["users"]["dan"])
    response = client.get(reverse("accounts:profile"))
    assert "Email me when a Lead sends me a reminder" in response.content.decode()


# ---------------------------------------------------------------------------
# The project's reminders page
# ---------------------------------------------------------------------------


def _page(client, project, query=""):
    return client.get(reverse("reminders:project", kwargs={"project_pk": project.pk}) + query)


def test_the_reminders_page_is_for_leads_only(setup, client):
    client.force_login(setup["users"]["dan"])
    assert _page(client, setup["project"]).status_code == 403


def test_the_reminders_page_lists_each_send_and_both_channels(
    setup, client, django_capture_on_commit_callbacks
):
    dan = setup["users"]["dan"]
    ray = setup["users"]["ray"]
    ray.email_reminders = False
    ray.save()
    with django_capture_on_commit_callbacks(execute=True):
        _remind(setup, ReminderKind.PART_NOT_DONE, note="By Friday please")
        _remind(setup, ReminderKind.PART_NOT_REVIEWED)
    client.force_login(setup["lead_user"])
    response = _page(client, setup["project"])
    assert response.status_code == 200
    content = response.content.decode()
    assert content.count("data-reminder=") == 2
    assert "By Friday please" in content
    assert 'data-reminder-email="sent"' in content
    assert 'data-reminder-email="skipped_preference"' in content
    log = EmailLog.objects.get(to_email=dan.email)
    assert reverse(
        "communications:email_detail", kwargs={"project_pk": setup["project"].pk, "pk": log.pk}
    ) in content

    filtered = _page(client, setup["project"], "?kind=part_not_reviewed").content.decode()
    assert filtered.count("data-reminder=") == 1
    assert "By Friday please" not in filtered


def test_the_contributors_page_links_to_reminders(setup, client):
    client.force_login(setup["lead_user"])
    response = client.get(reverse("projects:members", kwargs={"pk": setup["project"].pk}))
    assert reverse("reminders:project", kwargs={"project_pk": setup["project"].pk}) in (
        response.content.decode()
    )
