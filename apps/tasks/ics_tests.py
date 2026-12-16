"""Tests for the ICS (iCalendar) milestone export."""

from __future__ import annotations

from datetime import datetime

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.core.enums import ProjectStatus
from apps.projects.services import create_project_with_owner
from apps.tasks.ics import build_ics
from apps.tasks.models import Milestone


def _make_project(owner, *, name="P"):
    return create_project_with_owner(
        user=owner,
        form_data={"name": name, "status": ProjectStatus.ACTIVE, "is_public": True},
    )


@pytest.mark.django_db
def test_build_ics_with_single_milestone_produces_vcalendar(user):
    project = _make_project(user)
    start = timezone.make_aware(datetime(2026, 4, 15, 9, 0, 0))
    end = timezone.make_aware(datetime(2026, 4, 16, 17, 0, 0))
    milestone = Milestone.objects.create(
        project=project, name="Kickoff", start_date=start, end_date=end
    )

    ics_text = build_ics([milestone], calendar_name="Demo")

    assert "BEGIN:VCALENDAR" in ics_text
    assert "END:VCALENDAR" in ics_text
    assert ics_text.count("BEGIN:VEVENT") == 1
    assert ics_text.count("END:VEVENT") == 1
    # DTSTART line exists and carries an iCal UTC date-time.
    dtstart_lines = [
        ln for ln in ics_text.split("\r\n") if ln.startswith("DTSTART:")
    ]
    assert len(dtstart_lines) == 1
    assert "20260415" in dtstart_lines[0]
    assert dtstart_lines[0].endswith("Z")


@pytest.mark.django_db
def test_build_ics_escapes_special_characters(user):
    project = _make_project(user)
    start = timezone.make_aware(datetime(2026, 4, 15, 9, 0, 0))
    milestone = Milestone.objects.create(
        project=project,
        name="Hello, world; test\\",
        start_date=start,
    )

    ics_text = build_ics([milestone], calendar_name="Demo")

    summary_line = next(
        ln for ln in ics_text.split("\r\n") if ln.startswith("SUMMARY:")
    )
    assert summary_line == "SUMMARY:Hello\\, world\\; test\\\\"


@pytest.mark.django_db
def test_build_ics_skips_milestones_without_dates(user):
    project = _make_project(user)
    with_date = Milestone.objects.create(
        project=project,
        name="Has date",
        start_date=timezone.make_aware(datetime(2026, 4, 15, 9, 0, 0)),
    )
    Milestone.objects.create(project=project, name="No date")

    ics_text = build_ics(
        [with_date, Milestone.objects.get(name="No date")],
        calendar_name="Demo",
    )

    assert ics_text.count("BEGIN:VEVENT") == 1
    assert "Has date" in ics_text
    assert "No date" not in ics_text


@pytest.mark.django_db
def test_milestone_calendar_endpoint_returns_ics(client, user):
    project = _make_project(user)
    Milestone.objects.create(
        project=project,
        name="Kickoff",
        start_date=timezone.make_aware(datetime(2026, 4, 15, 9, 0, 0)),
    )
    client.force_login(user)

    response = client.get(
        reverse("tasks:milestone_calendar", kwargs={"project_pk": project.pk})
    )

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/calendar")
    assert b"BEGIN:VCALENDAR" in response.content


@pytest.mark.django_db
def test_milestone_calendar_requires_project_membership(client, user, other_user):
    project = _make_project(user)
    Milestone.objects.create(
        project=project,
        name="Kickoff",
        start_date=timezone.make_aware(datetime(2026, 4, 15, 9, 0, 0)),
    )
    client.force_login(other_user)

    response = client.get(
        reverse("tasks:milestone_calendar", kwargs={"project_pk": project.pk})
    )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# One task as an .ics file
# ---------------------------------------------------------------------------

from datetime import timezone as dt_timezone  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from apps.tasks.deadline_tests import _setup  # noqa: E402
from apps.tasks.ics import _fold, build_task_ics, task_event_title  # noqa: E402
from apps.tasks.models import AssigneeDeadline  # noqa: E402

DENVER = ZoneInfo("America/Denver")


def _events(ics_text: str) -> list[dict]:
    """Each VEVENT as a dict of its properties, unfolded first."""
    lines = ics_text.replace("\r\n ", "").split("\r\n")
    events, current = [], None
    for line in lines:
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT":
            events.append(current)
            current = None
        elif current is not None and ":" in line:
            key, value = line.split(":", 1)
            current[key] = value
    return events


def _file_url(project, task):
    return reverse("tasks:calendar_file", kwargs={"project_pk": project.pk, "pk": task.pk})


@pytest.mark.django_db
def test_task_with_both_dates_is_one_event_spanning_them(pm_user, user):
    _project, task, _lead, _ = _setup(pm_user, user)
    task.timezone = "America/Denver"
    task.start_date = datetime(2027, 1, 4, 9, 0, tzinfo=DENVER)
    task.deadline = datetime(2027, 1, 15, 17, 0, tzinfo=DENVER)
    task.save()

    [event] = _events(build_task_ics(task, url="https://example.org/t/1"))

    assert event["SUMMARY"] == "i-CONNECTS: Write chapter"
    assert event["UID"] == f"task-{task.pk}@iconnects"
    assert event["DTSTART"] == "20270104T160000Z"
    assert event["DTEND"] == "20270116T000000Z"
    # Paragraphs separated by a blank line, each date in the task's own zone.
    assert event["DESCRIPTION"] == "\\n\\n".join([
        'Schedule for task "Write chapter" in project "Deadlines".',
        "Starts on Jan 4\\, 2027 9:00 AM MST (America/Denver)",
        "Ends on Jan 15\\, 2027 5:00 PM MST (America/Denver)",
        "Access the task in i-CONNECTS https://example.org/t/1",
    ])
    assert event["URL"] == "https://example.org/t/1"


@pytest.mark.django_db
def test_task_with_one_date_is_a_short_event_at_it(pm_user, user):
    _project, task, _lead, _ = _setup(pm_user, user)
    task.start_date = None
    task.deadline = datetime(2027, 1, 15, 17, 0, tzinfo=DENVER)
    task.save()

    [due] = _events(build_task_ics(task))

    assert due["SUMMARY"] == "i-CONNECTS: Write chapter"
    assert (due["DTSTART"], due["DTEND"]) == ("20270116T000000Z", "20270116T003000Z")
    assert "Starts on" not in due["DESCRIPTION"]
    assert "Access the task" not in due["DESCRIPTION"]

    task.deadline = None
    task.start_date = datetime(2027, 1, 4, 9, 0, tzinfo=DENVER)
    task.save()

    [start] = _events(build_task_ics(task))
    assert start["SUMMARY"] == "i-CONNECTS: Write chapter"
    assert (start["DTSTART"], start["DTEND"]) == ("20270104T160000Z", "20270104T163000Z")
    assert start["UID"] == due["UID"]
    assert "Ends on" not in start["DESCRIPTION"]


@pytest.mark.django_db
def test_start_not_before_deadline_falls_back_to_the_deadline(pm_user, user):
    _project, task, _lead, _ = _setup(pm_user, user)
    task.deadline = datetime(2027, 1, 15, 17, 0, tzinfo=DENVER)
    task.start_date = task.deadline
    task.save()

    [event] = _events(build_task_ics(task))

    assert event["SUMMARY"] == "i-CONNECTS: Write chapter"
    assert event["DTSTART"] == "20270116T000000Z"


@pytest.mark.django_db
def test_task_range_follows_daylight_saving(pm_user, user):
    _project, task, _lead, _ = _setup(pm_user, user)
    task.timezone = "America/Denver"
    task.start_date = datetime(2027, 3, 1, 9, 0, tzinfo=DENVER)  # MST, UTC-7
    task.deadline = datetime(2027, 3, 22, 9, 0, tzinfo=DENVER)  # MDT, UTC-6
    task.save()

    [event] = _events(build_task_ics(task))

    assert event["DTSTART"] == "20270301T160000Z"
    assert event["DTEND"] == "20270322T150000Z"
    assert "MDT" in event["DESCRIPTION"]


@pytest.mark.django_db
def test_member_gets_their_own_dates(pm_user, user, other_user):
    _project, task, _lead, [ari, bo] = _setup(pm_user, user, other_user)
    task.timezone = "America/Denver"
    task.deadline = datetime(2027, 1, 15, 17, 0, tzinfo=DENVER)
    task.save()
    AssigneeDeadline.objects.create(
        task=task,
        member=ari,
        deadline=datetime(2027, 1, 20, 12, 0, tzinfo=dt_timezone.utc),
        deadline_timezone="Asia/Tokyo",
    )

    [ari_due] = _events(build_task_ics(task, ari))
    [bo_due] = _events(build_task_ics(task, bo))

    assert ari_due["DTSTART"] == "20270120T120000Z"
    assert "(Asia/Tokyo)" in ari_due["DESCRIPTION"]
    assert bo_due["DTSTART"] == "20270116T000000Z"


def test_long_task_names_are_cut_short_in_the_title():
    assert task_event_title("Write chapter") == "i-CONNECTS: Write chapter"
    exact = "x" * 48
    assert task_event_title(exact) == "i-CONNECTS: " + exact

    title = task_event_title("Screen every abstract from the 2024 database search " * 2)

    assert len(title) <= 60
    assert title == "i-CONNECTS: Screen every abstract from the 2024 database..."


def test_long_lines_are_folded_at_75_octets():
    line = "SUMMARY:" + "é" * 100

    folded = _fold(line)

    parts = folded.split("\r\n")
    assert all(len(p.encode("utf-8")) <= 75 for p in parts)
    assert all(p.startswith(" ") for p in parts[1:])
    assert folded.replace("\r\n ", "") == line


@pytest.mark.django_db
def test_task_calendar_file_downloads_for_a_member(client, pm_user, user):
    project, task, _lead, _ = _setup(pm_user, user)
    client.force_login(user)

    response = client.get(_file_url(project, task))

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/calendar")
    assert response["Content-Disposition"] == (
        f'attachment; filename="i-CONNECTS-write-chapter-{task.pk}.ics"'
    )
    [due] = _events(response.content.decode())
    assert due["URL"].endswith(
        reverse("tasks:detail", kwargs={"project_pk": project.pk, "pk": task.pk})
    )


@pytest.mark.django_db
def test_task_calendar_file_is_refused_to_non_members(client, pm_user, user, other_user):
    project, task, _lead, _ = _setup(pm_user, user)
    client.force_login(other_user)

    assert client.get(_file_url(project, task)).status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize("view", ["tasks:detail", "tasks:detail_pane"])
def test_more_actions_menu_offers_the_calendar_file_only_when_dated(
    client, pm_user, user, view
):
    project, task, _lead, _ = _setup(pm_user, user)
    client.force_login(user)
    page = reverse(view, kwargs={"project_pk": project.pk, "pk": task.pk})

    html = client.get(page).content.decode()
    menu = html[html.index('aria-label="More actions"'):]
    menu = menu[: menu.index("</details>")]
    assert _file_url(project, task) in menu
    assert "Download .ics file" in menu

    task.deadline = None
    task.save()

    assert _file_url(project, task) not in client.get(page).content.decode()
