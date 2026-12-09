"""Service helpers for the contributions ledger.

A Lead verifying a member's part is the ledger event:
:func:`record_member_contribution` writes that member's credit and
:func:`withdraw_member_contributions` takes it back when the verification,
or the done mark under it, is withdrawn. Whether the task is open or closed
plays no part. The read side (``get_user_contributions``,
``get_project_contributions``, and the matrix builders) is kept separate so
the ledger could later be extracted or replaced.

A task's assigned reviewers are credited as well, with Validation:
:func:`sync_reviewer_contribution` keeps one reviewer's record on a task in
step with their reviews and the verifications under them. Each kind of
credit is kept apart by ``ContributionRecord.source``, so writing or
withdrawing one never touches the other.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, timedelta
from typing import Optional

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.audit.services import AuditAction, log_action
from apps.core.enums import (
    CREDIT_ROLES,
    ContributionType,
    TaskStatus,
    sort_contribution_types,
)
from apps.projects.models import ContributionTracking, Project, ProjectMember
from apps.tasks.models import Task, TaskLog

from .models import ContributionRecord, ContributionSource

User = get_user_model()


def eligible_contributions(task: Task) -> list[tuple[ProjectMember, TaskLog]]:
    """``(assignee, task_log)`` for everyone who has earned credit on ``task``.

    An assignee qualifies once their current TaskLog is marked COMPLETED and
    a Lead has verified it. Verification is the Lead's own check on the
    work, so a review is not asked for on top: a Lead may verify a part the
    reviewers have not reached.

    Read off the task's *live* assignee set, so a member taken off the task
    stops qualifying here (credit already written for them stands).
    """
    current: dict[int, TaskLog] = {}
    for log in task.task_logs.all():  # newest-first; first seen is current
        current.setdefault(log.assigned_to_id, log)

    eligible: list[tuple[ProjectMember, TaskLog]] = []
    for member in task.assigned_members.all():
        log = current.get(member.pk)
        if log is None or log.status != TaskStatus.COMPLETED:
            continue
        if not log.is_verified:
            continue
        eligible.append((member, log))
    return eligible


@transaction.atomic
def record_member_contribution(
    task_log: TaskLog,
    *,
    verifier_user: Optional[User] = None,
) -> list[ContributionRecord]:
    """Write the credit one verified part earned, one row per user behind it.

    Called from ``tasks.services.verify_part`` once a Lead has verified the
    part. Only projects tracking contributions as CRediT keep a ledger, so
    this is a no-op elsewhere.

    ``verifier_user`` is the Lead who verified it, stored as ``verified_by``;
    the verification time is stored as ``closed_at``, the moment the credit
    became final.

    The credit is filed under the member's effective type
    (``Task.contribution_type_for``): their own, when a Lead gave them one,
    else the task's.

    Idempotent: the ``(task, user)`` unique constraint plus ``get_or_create``
    means verifying twice writes no second row, and a record a Lead entered
    by hand for the same person is left as it is.
    """
    task = task_log.task
    if not task.project.tracks_credit:
        return []
    when = task_log.verified_at or timezone.now()
    contribution_type = task.contribution_type_for(task_log.assigned_to)
    created: list[ContributionRecord] = []
    for user in task_log.assigned_to.users.all():
        obj, was_created = ContributionRecord.objects.get_or_create(
            task=task,
            user=user,
            source=ContributionSource.ASSIGNEE,
            defaults=dict(
                task_log=task_log,
                project=task.project,
                contribution_type=contribution_type,
                verified_by=verifier_user,
                closed_at=when,
            ),
        )
        if was_created:
            created.append(obj)
    return created


@transaction.atomic
def withdraw_member_contributions(task: Task, member: ProjectMember) -> int:
    """Take back the credit one assignee earned on ``task``.

    Called when a Lead withdraws the verification, or the assignee's done
    mark under it is undone. Hand-entered records stay: they were never
    derived from the marks, so a mark changing says nothing about them.
    Neither do reviewers' records resting on this part: those follow the
    review (:func:`sync_reviewer_contribution`), not the assignee's credit.
    """
    deleted, _by_model = ContributionRecord.objects.filter(
        task=task,
        task_log__assigned_to=member,
        added_by_hand=False,
        source=ContributionSource.ASSIGNEE,
    ).delete()
    return deleted


def _review_credit_parts(task: Task, reviewer: ProjectMember) -> list[TaskLog]:
    """Parts of ``task`` that earn ``reviewer`` Validation credit, oldest
    verification first.

    A part qualifies while it is the assignee's current entry, marked done,
    reviewed by ``reviewer`` and verified by a Lead. Whether the assignee is
    still on the task plays no part, as it plays none in their own credit.
    """
    current: dict[int, TaskLog] = {}
    logs = (
        TaskLog.objects.filter(task=task)
        .select_related("verified_by")
        .prefetch_related("assigned_to__users", "verified_by__users")
        .order_by("-created_at", "-id")
    )
    for log in logs:  # newest-first; first seen is current
        current.setdefault(log.assigned_to_id, log)
    parts = [
        log
        for log in current.values()
        if log.reviewed_by_id == reviewer.pk
        and log.status == TaskStatus.COMPLETED
        and log.is_verified
    ]
    parts.sort(key=lambda log: (log.verified_at, log.pk))
    return parts


@transaction.atomic
def sync_reviewer_contribution(task: Task, reviewer: ProjectMember | None) -> None:
    """Bring ``reviewer``'s Validation credit on ``task`` in line with the marks.

    An assigned reviewer earns one Validation record per task, one row per
    user behind them, once at least one part they marked reviewed has been
    verified by a Lead. Reviewing several parts of the task still earns the
    one record. A part a user reviewed of their own (they are behind its
    assignee too) earns them nothing: a review is a check on someone else's
    work.

    Called after every change to a review or a verification, for the
    reviewer on that part. It is a recomputation, so it is idempotent:

    - no qualifying part left — the automatic record goes;
    - a qualifying part and no record — one is written, but only while
      ``reviewer`` is still one of the task's reviewers (a Lead's review
      earns nothing unless they were named a reviewer);
    - a record whose part no longer qualifies while another does — it moves
      onto that one, keeping the credit.

    As with assignees, a reviewer taken off the task keeps the credit they
    already hold. Only projects tracking contributions as CRediT keep a
    ledger, so this is a no-op elsewhere.
    """
    if reviewer is None or not task.project.tracks_credit:
        return
    parts = _review_credit_parts(task, reviewer)
    is_reviewer = task.reviewers.filter(pk=reviewer.pk).exists()
    for user in reviewer.users.all():
        own = [
            log
            for log in parts
            if user.pk not in {u.pk for u in log.assigned_to.users.all()}
        ]
        existing = ContributionRecord.objects.filter(
            task=task,
            user=user,
            source=ContributionSource.REVIEWER,
            added_by_hand=False,
        ).first()
        if not own:
            if existing is not None:
                existing.delete()
            continue
        anchor = own[0]
        verifier_user = (
            anchor.verified_by.users.first() if anchor.verified_by_id else None
        )
        if existing is None:
            if is_reviewer:
                ContributionRecord.objects.get_or_create(
                    task=task,
                    user=user,
                    source=ContributionSource.REVIEWER,
                    defaults=dict(
                        task_log=anchor,
                        project=task.project,
                        contribution_type=ContributionType.VALIDATION,
                        verified_by=verifier_user,
                        closed_at=anchor.verified_at,
                    ),
                )
        elif existing.task_log_id not in {log.pk for log in own}:
            existing.task_log = anchor
            existing.verified_by = verifier_user
            existing.closed_at = anchor.verified_at
            existing.save(
                update_fields=["task_log", "verified_by", "closed_at", "updated_at"]
            )


@transaction.atomic
def backfill_reviewer_contributions(*, dry_run: bool = False) -> int:
    """Credit every assigned reviewer whose reviewed part is already verified.

    For reviews and verifications made before reviewers were credited. Runs
    :func:`sync_reviewer_contribution` for each reviewer on each task of a
    project tracking CRediT, so it is safe to run more than once. Returns
    how many records it wrote; ``dry_run`` rolls them back.
    """
    before = ContributionRecord.objects.filter(
        source=ContributionSource.REVIEWER
    ).count()
    tasks = (
        Task.objects.filter(
            project__contribution_tracking=ContributionTracking.CREDIT,
            reviewers__isnull=False,
        )
        .distinct()
        .select_related("project")
        .prefetch_related("reviewers")
    )
    for task in tasks:
        for reviewer in task.reviewers.all():
            sync_reviewer_contribution(task, reviewer)
    written = (
        ContributionRecord.objects.filter(source=ContributionSource.REVIEWER).count()
        - before
    )
    if dry_run:
        transaction.set_rollback(True)
    return written


def sync_contribution_type(task: Task, *, old_type: str) -> int:
    """Carry a change of the task's contribution type onto its credit.

    Credit can be written while a task is still open and editable, so a Lead
    changing the type afterwards would otherwise leave verified records filed
    under the old one. Only records still under ``old_type`` move: one a Lead
    corrected by hand to another role keeps that correction, and
    hand-entered records keep their own. Neither does the credit of a member
    a Lead gave a type of their own: the task's type is not theirs. A
    reviewer's credit is Validation whatever the task's type, so it stays.
    """
    if old_type == task.contribution_type:
        return 0
    own_type_members = task.assignee_contribution_types.values("member_id")
    return (
        ContributionRecord.objects.filter(
            task=task,
            added_by_hand=False,
            contribution_type=old_type,
            source=ContributionSource.ASSIGNEE,
        )
        .exclude(task_log__assigned_to__in=own_type_members)
        .update(contribution_type=task.contribution_type)
    )


def sync_member_contribution_type(
    task: Task, member: ProjectMember, *, old_type: str, new_type: str
) -> int:
    """Carry a change of one member's effective type onto their credit.

    A Lead giving a member a type of their own, changing it, or putting them
    back on the task's, after their part was already verified would
    otherwise leave that credit under the old type. As with
    :func:`sync_contribution_type`, only the automatic records still under
    ``old_type`` move; hand-entered and hand-corrected ones stay.
    """
    if old_type == new_type:
        return 0
    return ContributionRecord.objects.filter(
        task=task,
        task_log__assigned_to=member,
        added_by_hand=False,
        contribution_type=old_type,
        source=ContributionSource.ASSIGNEE,
    ).update(contribution_type=new_type)


def get_user_contributions(
    user: User,
    *,
    project: Optional[Project] = None,
):
    """Return a user's contributions, optionally scoped to one project."""
    qs = ContributionRecord.objects.filter(user=user).select_related(
        "task", "project", "verified_by"
    )
    if project is not None:
        qs = qs.filter(project=project)
    return qs


def get_project_contributions(project: Project):
    """All contributions for a project, newest first."""
    return (
        ContributionRecord.objects.filter(project=project)
        .select_related("task", "user", "verified_by")
    )


def get_user_contribution_counts_by_type(
    user: User, *, project: Optional[Project] = None
) -> dict[str, int]:
    """A user's contribution counts by type, optionally scoped to one project."""
    qs = ContributionRecord.objects.filter(user=user)
    if project is not None:
        qs = qs.filter(project=project)
    counts: dict[str, int] = defaultdict(int)
    for ctype in qs.values_list("contribution_type", flat=True):
        counts[ctype] += 1
    # Return a plain dict keyed by the enum value.
    return dict(counts)


def get_contribution_tiles(
    user: User, *, project: Optional[Project] = None
) -> list[tuple[str, int]]:
    """``(label, count)`` for every contribution type, in the app's order.

    The whole taxonomy, zeros included: the card is read to see the shape
    of someone's credit, and which roles they have *not* earned is part of
    that shape. Feeds ``_components/contribution_card.html`` on both the
    researcher profile and the Contributions module, so the two show the
    same card rather than two views of the same numbers.

    The legacy ``WRITING`` type is no longer a role anyone can be credited
    with, so it is left off unless this user actually holds credit under
    it — a zero there is not part of anyone's shape.
    """
    counts = get_user_contribution_counts_by_type(user, project=project)
    labels = dict(ContributionType.choices)
    values = [
        v
        for v in sort_contribution_types(labels)
        if v != ContributionType.WRITING or counts.get(v, 0)
    ]
    return [(labels[v], counts.get(v, 0)) for v in values]


def get_user_credit_projects(user: User) -> list[Project]:
    """Projects where this user could hold credit — theirs, tracking CRediT.

    The filter's option list. Offering every project they belong to would
    list ones that can never show a row; offering only the ones they have
    already earned in would hide the answer to "have I been credited on
    this project at all?".
    """
    return list(
        Project.objects.filter(
            project_members__users=user,
            project_members__deleted=False,
            contribution_tracking=ContributionTracking.CREDIT,
        )
        .distinct()
        .order_by("name")
    )


def get_user_contributions_matrix(
    user: User,
    *,
    project: Optional[Project] = None,
    all_types: bool = False,
) -> dict:
    """Build a projects × CRediT-role matrix of one user's own credit.

    The same shape as :func:`get_project_contributions_matrix`, with
    ``rows`` keyed on ``"project"`` rather than ``"user"``. Columns are the
    roles this user has been credited with, or the whole taxonomy when
    ``all_types`` is set.
    """
    labels = dict(ContributionType.choices)
    qs = ContributionRecord.objects.filter(user=user)
    if project is not None:
        qs = qs.filter(project=project)
    records = list(
        qs.select_related("project").only(
            "project_id", "contribution_type", "project__name"
        )
    )

    used_types = {rec.contribution_type for rec in records}
    if all_types:
        type_values = sort_contribution_types(set(CREDIT_ROLES) | used_types)
    else:
        type_values = sort_contribution_types(used_types)
    type_choices = [(v, labels.get(v, v)) for v in type_values]

    projects_by_id: dict[int, Project] = {}
    per_project: dict[int, dict[str, int]] = {}
    column_totals: dict[str, int] = {v: 0 for v in type_values}
    grand_total = 0

    for rec in records:
        projects_by_id.setdefault(rec.project_id, rec.project)
        counts = per_project.setdefault(
            rec.project_id, {v: 0 for v in type_values}
        )
        counts[rec.contribution_type] += 1
        column_totals[rec.contribution_type] += 1
        grand_total += 1

    rows = [
        {
            "project": projects_by_id[pid],
            "counts": counts,
            "total": sum(counts.values()),
        }
        for pid, counts in per_project.items()
    ]
    rows.sort(key=lambda r: (-r["total"], r["project"].name.lower()))

    column_totals["grand_total"] = grand_total
    return {"types": type_choices, "rows": rows, "totals": column_totals}


#: The calendar's shading steps: 0 is an empty day, 4 the busiest.
CALENDAR_LEVELS = 4

#: Row labels for the calendar, in its order — weeks start on Sunday.
CALENDAR_WEEKDAYS = [
    ("Sun", "Sunday"),
    ("Mon", "Monday"),
    ("Tue", "Tuesday"),
    ("Wed", "Wednesday"),
    ("Thu", "Thursday"),
    ("Fri", "Friday"),
    ("Sat", "Saturday"),
]


def calendar_level(count: int, busiest: int) -> int:
    """Shade a day 0–4 by its share of the busiest day in view.

    Zero is its own step, so a day with any credit never reads as empty;
    the rest split the busiest day's count into quarters, rounding up.
    """
    if count <= 0 or busiest <= 0:
        return 0
    return min(CALENDAR_LEVELS, math.ceil(count * CALENDAR_LEVELS / busiest))


def get_user_contribution_years(
    user: User, *, project: Optional[Project] = None
) -> list[int]:
    """The years this user holds credit in, newest first."""
    qs = ContributionRecord.objects.filter(user=user)
    if project is not None:
        qs = qs.filter(project=project)
    return sorted(
        {timezone.localtime(at).year for at in qs.values_list("closed_at", flat=True)},
        reverse=True,
    )


def get_user_contribution_calendar(
    user: User,
    *,
    project: Optional[Project] = None,
    year: Optional[int] = None,
    all_time: bool = False,
    today: Optional[date] = None,
) -> dict:
    """A GitHub-style calendar of one user's credit, a square per day.

    Each contribution falls on the day it was verified (``closed_at``, in
    the site's time zone). With no ``year`` it covers the past year, ending
    today; with one, that calendar year, up to today. ``all_time`` covers
    every year there is credit in, from the first one's January to today
    (``year`` is then ignored). Columns are weeks,
    Sunday to Saturday, so the first and last weeks are padded with
    ``None`` for days outside the range.

    Returns:

    - ``weeks``: a list of seven-day lists of cells (``None`` or
      ``{"date", "count", "level"}``), oldest week first;
    - ``rows``: the same cells turned on their side — one entry per weekday,
      ``{"label", "name", "cells"}`` — the order a table draws them in;
    - ``months``: ``{"label", "span"}`` per run of week columns, for the
      header — a run under two columns keeps its span but drops its label,
      so neighbouring names never overlap;
    - ``days``: ``{"date", "records"}`` for each day with credit, newest
      first, for the list under the calendar;
    - ``total``, ``busiest``, ``active_days``, ``start``, ``end``, ``year``,
      ``all_time`` and ``years`` (the years there is credit in, for the
      year picker).

    Under ``all_time``, a January column is labelled with its year rather
    than "Jan", so the header says where each year begins.
    """
    today = today or timezone.localdate()
    years = get_user_contribution_years(user, project=project)
    if all_time:
        year = None
    if year is not None and not (1 <= year <= today.year):
        year = None

    if all_time:
        first_year = min([*years, today.year])
        start = min(date(first_year, 1, 1), today - timedelta(days=364))
        end = today
    elif year is None:
        end = today
        start = today - timedelta(days=364)
    else:
        start = date(year, 1, 1)
        end = min(date(year, 12, 31), today)

    qs = get_user_contributions(user, project=project).filter(
        closed_at__date__gte=start - timedelta(days=1),
        closed_at__date__lte=end + timedelta(days=1),
    )
    by_day: dict[date, list[ContributionRecord]] = defaultdict(list)
    for rec in qs.order_by("-closed_at", "-id"):
        day = timezone.localtime(rec.closed_at).date()
        if start <= day <= end:
            by_day[day].append(rec)

    busiest = max((len(recs) for recs in by_day.values()), default=0)

    # Sunday on or before the first day; Saturday on or after the last.
    first = start - timedelta(days=(start.weekday() + 1) % 7)
    last = end + timedelta(days=(5 - end.weekday()) % 7)

    weeks: list[list[Optional[dict]]] = []
    day = first
    while day <= last:
        week = []
        for _ in range(7):
            if start <= day <= end:
                count = len(by_day.get(day, ()))
                week.append(
                    {
                        "date": day,
                        "count": count,
                        "level": calendar_level(count, busiest),
                    }
                )
            else:
                week.append(None)
            day += timedelta(days=1)
        weeks.append(week)

    rows = [
        {"label": short, "name": name, "cells": [week[i] for week in weeks]}
        for i, (short, name) in enumerate(CALENDAR_WEEKDAYS)
    ]

    # A week column belongs to the month its first in-range day falls in;
    # consecutive columns of one month share a header cell.
    months: list[dict] = []
    for week in weeks:
        first_day = next(cell["date"] for cell in week if cell is not None)
        key = (first_day.year, first_day.month)
        if months and months[-1]["key"] == key:
            months[-1]["span"] += 1
        else:
            label = first_day.strftime("%b")
            if all_time and first_day.month == 1:
                label = str(first_day.year)
            months.append({"key": key, "label": label, "span": 1})
    for month in months:
        if month["span"] < 2:
            month["label"] = ""
        del month["key"]

    days = [
        {"date": d, "records": by_day[d]} for d in sorted(by_day, reverse=True)
    ]
    return {
        "weeks": weeks,
        "rows": rows,
        "months": months,
        "days": days,
        "total": sum(len(recs) for recs in by_day.values()),
        "busiest": busiest,
        "active_days": len(by_day),
        "start": start,
        "end": end,
        "year": year,
        "all_time": all_time,
        "years": years,
        "levels": list(range(CALENDAR_LEVELS + 1)),
    }


def project_member_users(project: Project) -> list[User]:
    """Every user holding a live membership on ``project``, name-sorted."""
    return list(
        User.objects.filter(
            project_memberships__project=project,
            project_memberships__deleted=False,
        )
        .distinct()
        .order_by("given_name", "family_name", "name", "email")
    )


#: How the matrix is ordered when nothing is asked for: the busiest members
#: first. ``MATRIX_SORT_MEMBER`` and ``MATRIX_SORT_TOTAL`` are the two
#: columns that are not a CRediT role; any role value sorts by that column.
MATRIX_SORT_MEMBER = "member"
MATRIX_SORT_TOTAL = "total"
MATRIX_SORT_DEFAULT = MATRIX_SORT_TOTAL
MATRIX_DIRECTION_DEFAULT = "desc"


def resolve_matrix_sort(sort: str | None, direction: str | None) -> tuple[str, str]:
    """Normalise a requested ordering, falling back to the default.

    Anything unrecognised — a role that is not in the taxonomy, a direction
    that is not asc or desc — lands on the default rather than erroring: a
    sort is a way of looking at the grid, and a stale link asking for a
    column that is no longer there should still show the grid.
    """
    if sort not in {MATRIX_SORT_MEMBER, MATRIX_SORT_TOTAL} and sort not in dict(
        ContributionType.choices
    ):
        sort = MATRIX_SORT_DEFAULT
    if direction not in {"asc", "desc"}:
        # Names read forwards, counts read biggest-first.
        direction = "asc" if sort == MATRIX_SORT_MEMBER else MATRIX_DIRECTION_DEFAULT
    return sort, direction


def get_project_contributions_matrix(
    project: Project,
    *,
    only_used: bool = False,
    sort: str | None = None,
    direction: str | None = None,
) -> dict:
    """Build a members × CRediT-role matrix for a project.

    Returns a dict with:
        - ``types``:  list of ``(value, label)`` for the columns.
        - ``rows``:   list of ``{"user": User, "counts": {type: int},
                      "total": int}`` in the requested order.
        - ``totals``: ``{type: int}`` column totals, plus ``"grand_total"``.
                      Underscore-free keys so templates can reach them.
        - ``sort`` / ``direction``: the ordering actually applied, so the
          table can mark the column it sorted by.

    By default the grid is the whole picture: every CRediT role across the
    top whether or not this project has used it, and every current member
    down the side whether or not they have earned anything. A zero is worth
    reading — it says which roles the project has yet to cover and who has
    yet to be credited — and a grid whose shape depends on the data is hard
    to compare against another project's.

    ``only_used`` trims it to what has been earned: roles with a non-zero
    column, members with a non-zero row. The page offers it as a filter for
    when the full grid is mostly empty.

    ``sort`` names a column — ``"member"``, ``"total"``, or a contribution
    type — and ``direction`` is ``"asc"`` or ``"desc"``. Members' names
    break every tie, so the order is stable however the counts fall.

    Either way, a role off the taxonomy that the project *has* used (a task
    left as "Other", say) keeps its column, and anyone who earned credit
    before leaving the project keeps their row.
    """
    labels = dict(ContributionType.choices)
    sort, direction = resolve_matrix_sort(sort, direction)

    records = list(
        ContributionRecord.objects.filter(project=project)
        .select_related("user")
        .only(
            "user_id",
            "contribution_type",
            "user__name",
            "user__email",
            "user__given_name",
            "user__family_name",
        )
    )

    used_types = {rec.contribution_type for rec in records}
    # CRediT's own roles, plus anything off the taxonomy this project has
    # used, all in the one order the app lists contribution types in.
    type_values = sort_contribution_types(set(CREDIT_ROLES) | used_types)

    users_by_id: dict[int, User] = {u.pk: u for u in project_member_users(project)}
    per_user: dict[int, dict[str, int]] = {
        uid: {v: 0 for v in type_values} for uid in users_by_id
    }
    column_totals: dict[str, int] = {v: 0 for v in type_values}
    grand_total = 0

    for rec in records:
        users_by_id.setdefault(rec.user_id, rec.user)
        counts = per_user.setdefault(rec.user_id, {v: 0 for v in type_values})
        counts[rec.contribution_type] += 1
        column_totals[rec.contribution_type] += 1
        grand_total += 1

    if only_used:
        type_values = [v for v in type_values if column_totals[v]]

    rows = [
        {
            "user": users_by_id[uid],
            "counts": {v: counts.get(v, 0) for v in type_values},
            "total": sum(counts.values()),
        }
        for uid, counts in per_user.items()
    ]
    if only_used:
        rows = [row for row in rows if row["total"]]
    _sort_matrix_rows(rows, sort=sort, direction=direction)

    totals = {v: column_totals[v] for v in type_values}
    totals["grand_total"] = grand_total
    return {
        "types": [(v, labels.get(v, v)) for v in type_values],
        "rows": rows,
        "totals": totals,
        "sort": sort,
        "direction": direction,
    }


def get_project_contributions_by_member(project: Project) -> list[dict]:
    """Each member's contributions on a project, member by member.

    Returns ``[{"user": User, "records": [ContributionRecord], "total": int}]``
    sorted by member name, each member's records newest first. Like the
    matrix, every current member gets an entry whether or not they have
    earned anything, and anyone who earned credit before leaving the project
    keeps theirs.
    """
    users_by_id: dict[int, User] = {u.pk: u for u in project_member_users(project)}
    per_user: dict[int, list[ContributionRecord]] = {uid: [] for uid in users_by_id}
    for rec in get_project_contributions(project).order_by("-closed_at", "-id"):
        users_by_id.setdefault(rec.user_id, rec.user)
        per_user.setdefault(rec.user_id, []).append(rec)

    groups = [
        {"user": users_by_id[uid], "records": recs, "total": len(recs)}
        for uid, recs in per_user.items()
    ]
    groups.sort(key=lambda g: (user_sort_key(g["user"]), g["user"].pk))
    return groups


def _sort_matrix_rows(rows: list[dict], *, sort: str, direction: str) -> None:
    """Order the matrix rows in place, names breaking every tie.

    Sorted by name first and then by the requested column, which is stable
    in Python — so members who sit level on that column stay in name order
    rather than in whatever order the records happened to arrive.
    """
    rows.sort(key=lambda row: user_sort_key(row["user"]))
    if sort == MATRIX_SORT_MEMBER:
        if direction == "desc":
            rows.reverse()
        return
    if sort == MATRIX_SORT_TOTAL:
        key = lambda row: row["total"]  # noqa: E731
    else:
        key = lambda row: row["counts"].get(sort, 0)  # noqa: E731
    rows.sort(key=key, reverse=direction == "desc")


def user_sort_key(user: User) -> str:
    """Name a user sorts under — the same string they are displayed under."""
    return (user.display_name or "").lower()


def user_display_name(user: User) -> str:
    """A user's full name, falling back to their account name, then email."""
    return user.display_name


# ---------------------------------------------------------------------------
# Corrections — a lead's hand on the ledger
#
# Credit is a claim about who did what, so a wrong claim has to be fixable:
# a role recorded from the wrong task type, someone credited who should not
# have been, someone missed who should have been. Each correction writes an
# audit row naming who made it.
# ---------------------------------------------------------------------------


@transaction.atomic
def update_contribution(
    record: ContributionRecord,
    *,
    contribution_type: str,
    notes: Optional[str] = None,
    actor=None,
) -> ContributionRecord:
    """Correct the role a contribution is recorded under, and its notes.

    ``notes`` of ``None`` leaves the notes as they are.
    """
    changes: dict = {}
    if record.contribution_type != contribution_type:
        changes["from"] = record.contribution_type
        changes["to"] = contribution_type
        record.contribution_type = contribution_type
    if notes is not None and record.notes != notes:
        changes["notes_changed"] = True
        record.notes = notes
    if not changes:
        return record
    record.save(update_fields=["contribution_type", "notes", "updated_at"])
    _log_contribution_action(
        AuditAction.CONTRIBUTION_UPDATED,
        record,
        actor=actor,
        extra=changes,
    )
    return record


@transaction.atomic
def remove_contribution(record: ContributionRecord, *, actor=None) -> None:
    """Withdraw a contribution a lead judges shouldn't stand."""
    _log_contribution_action(AuditAction.CONTRIBUTION_REMOVED, record, actor=actor)
    record.delete()


@transaction.atomic
def add_contribution(
    *,
    user: User,
    contribution_type: str,
    task: Optional[Task] = None,
    project: Optional[Project] = None,
    notes: str = "",
    actor=None,
) -> ContributionRecord:
    """Credit ``user`` by hand, on ``task`` or on no task at all.

    For work the automatic writer missed — someone who did the work without
    being an assignee, whose mark never went in, or whose work was never a
    task (grant writing, supervision). The record carries no submission,
    because there is none behind it: it stands on the lead's say-so, which
    is what ``added_by_hand`` records. ``notes`` is the lead's own account
    of it.

    ``project`` is required when there is no task; with one, it defaults to
    the task's and must match it.

    Idempotent against the one-credit-per-person-per-task rule: crediting
    someone who already holds credit on the task corrects the role (and,
    when notes are given, the notes) of the row they have rather than
    raising. With no task there is no such rule, so each call adds a row.
    A hand-entered record credits the person's own work on the task, so it
    is matched against their assignee credit, never a reviewer's Validation.
    """
    if task is not None:
        if project is None:
            project = task.project
        elif task.project_id != project.pk:
            raise ValueError("The task does not belong to this project.")
    elif project is None:
        raise ValueError("A contribution with no task needs a project.")

    if task is not None:
        record = ContributionRecord.objects.filter(
            task=task, user=user, source=ContributionSource.ASSIGNEE
        ).first()
        if record is not None:
            return update_contribution(
                record,
                contribution_type=contribution_type,
                notes=notes or None,
                actor=actor,
            )

    record = ContributionRecord.objects.create(
        task=task,
        task_log=None,
        user=user,
        project=project,
        contribution_type=contribution_type,
        verified_by=actor if getattr(actor, "pk", None) else None,
        closed_at=timezone.now(),
        added_by_hand=True,
        notes=notes,
    )
    _log_contribution_action(AuditAction.CONTRIBUTION_ADDED, record, actor=actor)
    return record


def _log_contribution_action(action, record, *, actor=None, extra=None) -> None:
    metadata = {
        "task_name": record.task.name if record.task_id else "",
        "user_id": record.user_id,
        "contribution_type": record.contribution_type,
    }
    if record.notes:
        metadata["notes"] = record.notes
    if extra:
        metadata.update(extra)
    log_action(
        action,
        actor=actor if getattr(actor, "pk", None) else None,
        # A record with no task is logged against itself.
        entity=record.task if record.task_id else record,
        project=record.project,
        metadata=metadata,
    )
