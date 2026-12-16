"""Tasks app views: kanban board, task CRUD, milestones, and HTMX endpoints.

All views require authentication; project-scoped views additionally require
project membership (or PROJECT_MANAGER privilege) via ``ProjectContextMixin``
/ ``TaskMemberAccessMixin``.
"""

from __future__ import annotations

import io
import json
from datetime import datetime, time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.db.models import Count, Exists, F, Max, Min, OuterRef, Prefetch, ProtectedError, Q, Subquery
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import pluralize
from django.urls import resolve, reverse, Resolver404
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import slugify
from urllib.parse import urlparse
from django.views.generic import (
    CreateView,
    DeleteView,
    FormView,
    ListView,
    TemplateView,
    UpdateView,
    View,
)

from apps.audit.services import AuditAction, log_action
from apps.comments.forms import CommentForm
from apps.comments.views import comment_box_context
from apps.core.enums import (
    CompletedAs,
    ContributionType,
    TaskStatus,
    credit_role_choices,
)
from apps.projects.models import Project, ProjectMember
from apps.reminders.models import MAX_NOTE_LENGTH as REMINDER_NOTE_LIMIT
from apps.reminders.models import ReminderKind
from apps.reminders.services import (
    recently_reminded,
    reminder_history,
    remindable_assignees,
    remindable_reviewers,
    send_reminders,
)
from apps.tasks.calendar import (
    VIEWS as CALENDAR_VIEWS,
    build_day_tasks,
    build_month_grid,
    build_week_grid,
    build_year_grid,
    parse_view_date,
    shift_date,
)
from apps.tasks.forms import (
    AssigneeDateForm,
    AssigneeDatesForm,
    AttachmentsForm,
    DuplicateDueForm,
    KanbanBoardForm,
    MilestoneForm,
    TaskAssignForm,
    TaskForm,
    TaskMilestoneForm,
)
from apps.tasks.ics import build_ics, build_task_ics
from apps.tasks.timezones import (
    DEFAULT_DUE_TIME,
    DEFAULT_START_TIME,
    canonical,
    picker_value,
    short_zone_label,
)
from apps.tasks.import_csv import import_rows, parse_csv
from apps.tasks.import_form import TaskImportForm
from apps.tasks.mixins import (
    ProjectContextMixin,
    ProjectManagerRequiredMixin,
    TaskMemberAccessMixin,
)
from apps.tasks.models import MAX_ATTACHMENTS, ActivityEvent, AssigneeDeadline, KanbanBoard, Milestone, Task, TaskActivity, TaskProgress, TaskAttachment, TaskLog, TaskQuerySet, current_parts_of, is_own_part, parts_of, resolve_part_reviewers, MAX_COPIES_PER_REQUEST, PartDuplicate, PartDuplicateStatus
from apps.tasks.duplicates import (
    DuplicateRefused,
    cancel_request as cancel_duplicate_request,
    copies_left,
    decide_request as decide_duplicate_request,
    duplicate_part,
    pending_request as pending_duplicate_request,
    remove_part_copy,
    request_duplicate,
)
from apps.tasks.services import (
    UNSET,
    AttachmentsLocked,
    PartReviewersInvalid,
    apply_task_date_change,
    attachments_editable,
    rezone_following_members,
    approve_completion,
    clear_member_dates,
    clear_review,
    close_task,
    mark_own_done,
    mark_reviewed,
    set_verdict_comment,
    set_attachments,
    move_task,
    notify_new_assignees,
    notify_new_reviewers,
    pending_members,
    reopen_own,
    reopen_task,
    review_closed,
    review_locked,
    set_member_contribution_type,
    set_member_dates,
    set_part_reviewers,
    set_pending_dates,
    unverify_part,
    verify_part,
    verify_parts,
    VerifyScope,
)


# ---------------------------------------------------------------------------
# All tasks (cross-project)
# ---------------------------------------------------------------------------


class MyTaskListView(LoginRequiredMixin, ListView):
    """Tasks touching the current user, across all of their projects: those
    assigned to the user, and those with a submission waiting on the user's
    review or verification, and those waiting on the user to close them,
    merged into a single list. The page's tabs (``?type=``) narrow that
    down, one per status a task can be in for the user, so every task on
    the list is under one:

    - To Do: assigned to the user, their part not yet marked done.
    - To Review: the user reviews the task and an assignee's part is marked
      done and not yet reviewed.
    - To Verify: a task in a project the user leads with a part marked done
      and not yet verified -- and reviewed, where the task requires review.
    - To Close: a task in a project the user leads with every step taken on
      every part, waiting only on being closed.
    - Waiting: none of these -- a task assigned to the user whose
      part they have marked done, now waiting on others.

    A task waiting on the user for more than one thing is under each such
    tab.

    The "Status" filter reads whether a Lead has closed the task: by
    default only tasks no Lead has closed ("Open") are shown; it can switch
    to closed tasks only ("Closed") or "All". Excludes tasks the user merely
    created, and tasks they review or lead with nothing waiting on them. The
    one place tasks can be filtered and browsed across projects; paginated
    so a heavy task load never gets fetched at once.
    """

    model = Task
    template_name = "tasks/my_list.html"
    context_object_name = "tasks"
    paginate_by = 20

    def get_template_names(self):
        if self.request.headers.get("HX-Request"):
            return ["tasks/partials/my_list_results.html"]
        return [self.template_name]

    _SORT_MAP = {
        "newest": "-created_at",
        "oldest": "created_at",
        # The user's own deadline: their individual one where a Lead set
        # it, else the task's (``TaskQuerySet.with_my_deadline``).
        "deadline_asc": "my_deadline",
        "deadline_desc": "-my_deadline",
        "name_asc": "name",
        "name_desc": "-name",
    }

    #: The page's tabs, in order: ``?type=`` value -> label. "" is All.
    TABS = (
        ("", "All"),
        ("todo", "To Do"),
        ("review", "To Review"),
        ("verify", "To Verify"),
        ("close", "To Close"),
        ("waiting", "Waiting"),
    )
    _TYPES = ("todo", "review", "verify", "close", "waiting")
    #: Old ``?type=`` values still in links and bookmarks -> today's tab.
    _TYPE_ALIASES = {"assigned": "todo", "none": "waiting"}
    #: Each tab in the results summary: "N results for <words> tasks".
    _TYPE_SUMMARY = {
        "todo": "to-do",
        "review": "to-review",
        "verify": "to-verify",
        "close": "to-close",
        "waiting": "waiting",
    }
    _STATUSES = ("not_completed", "completed", "all")

    def _current_status(self):
        status = self.request.GET.get("status", "")
        return status if status in self._STATUSES else "not_completed"

    def _current_type(self):
        task_type = self.request.GET.get("type", "")
        task_type = self._TYPE_ALIASES.get(task_type, task_type)
        return task_type if task_type in self._TYPES else ""

    def _base_queryset(self):
        # The All tab's tasks (TaskQuerySet.on_my_list), each carrying the
        # has_to_do / has_to_review / has_to_verify / has_to_close marks its
        # card's pills and the tabs read.
        return Task.objects.with_my_deadline(self.request.user).on_my_list(
            self.request.user
        )

    def _apply_status_filter(self, qs, status_filter):
        """Restrict by whether a Lead has marked the task complete (closed
        it: ``services.close_task``), which is what ``Task.status`` records.
        "not_completed" (the default, "Open") shows only tasks no Lead has
        closed; "completed" ("Closed") only the ones a Lead has;
        "all" applies no filter. A part's own done mark plays no part here:
        the To Do tab handles that (``_apply_type_filter``), so a closed
        task waiting on a review or verification shows under Complete."""
        if status_filter == "all":
            return qs
        if status_filter == "completed":
            return qs.filter(status=TaskStatus.COMPLETED)
        return qs.filter(status=TaskStatus.NOT_COMPLETED)

    def _apply_type_filter(self, qs, task_type):
        """Narrow to a tab (TaskQuerySet.MY_LIST_TABS); All, "", is every
        task. To Do holds only parts the user has still to mark done,
        whatever the status."""
        condition = TaskQuerySet.MY_LIST_TABS.get(task_type)
        return qs.filter(condition) if condition is not None else qs

    def _apply_common_filters(self, qs):
        """Search/project/priority filters (not sort, not the type
        filter)."""
        project_id = self.request.GET.get("project", "")
        if project_id:
            qs = qs.filter(project_id=project_id)

        if self.request.GET.get("priority", "") == "high":
            qs = qs.filter(is_priority=True)

        q = self.request.GET.get("q", "").strip()
        if q:
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(description__icontains=q)
                | Q(project__name__icontains=q)
                | Q(assigned_members__name__icontains=q)
                | Q(assigned_members__users__given_name__icontains=q)
                | Q(assigned_members__users__family_name__icontains=q)
                | Q(assigned_members__users__name__icontains=q)
                | Q(assigned_members__users__email__icontains=q)
            )
        return qs.distinct()

    def get_queryset(self):
        qs = (
            self._base_queryset()
            .select_related("project", "container")
            .prefetch_related("assigned_members")
        )
        qs = self._apply_common_filters(qs)
        qs = self._apply_type_filter(qs, self._current_type())
        qs = self._apply_status_filter(qs, self._current_status())

        sort = self.request.GET.get("sort", "newest")
        if sort in ("deadline_asc", "deadline_desc"):
            qs = qs.filter(my_deadline__isnull=False)
        order = self._SORT_MAP.get(sort, "-created_at")
        return qs.order_by(order, "id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        current_q = self.request.GET.get("q", "").strip()
        current_sort = self.request.GET.get("sort", "newest")
        current_project = self.request.GET.get("project", "")
        current_priority = self.request.GET.get("priority", "")
        current_status = self._current_status()
        current_type = self._current_type()

        context["current_q"] = current_q
        context["current_sort"] = current_sort
        context["current_project"] = current_project
        context["current_priority"] = current_priority
        context["current_status"] = current_status
        context["current_type"] = current_type

        context["my_projects"] = (
            Project.objects.filter(privileges__user=user)
            .distinct()
            .order_by("name")
        )

        params = self.request.GET.copy()
        params.pop("page", None)
        context["filter_params"] = params.urlencode()

        # The header's and the tabs' numbers are the user's open-task
        # totals, whatever the search and filters (the results summary gives
        # the filtered count) -- the same numbers as the sidebar's badge.
        counts = Task.objects.my_list_counts(user)
        context["total_task_count"] = counts["total"]
        context["task_tabs"] = [
            {
                "value": value,
                "label": label,
                "count": counts[value] if value else counts["total"],
            }
            for value, label in self.TABS
        ]
        # Clearing the filters keeps the user on their tab.
        context["clear_filters_query"] = f"?type={current_type}" if current_type else ""
        context["now"] = timezone.now()

        # The tab is where the user is, not a filter they set: it alone
        # brings up no results summary.
        has_filters = bool(
            current_q or current_project or current_priority
            or current_status != "not_completed"
        )
        if has_filters:
            parts = []
            if current_priority == "high":
                parts.append("high-priority")
            if current_type:
                parts.append(self._TYPE_SUMMARY[current_type])
            desc = (" ".join(parts) + " tasks") if parts else "tasks"
            if current_status == "all":
                desc += " (including closed)"
            elif current_status == "completed":
                desc += " (closed only)"
            if current_project:
                project_obj = next(
                    (p for p in context["my_projects"] if str(p.pk) == current_project),
                    None,
                )
                if project_obj:
                    desc += f" in {project_obj.name}"
            if current_q:
                desc += f' matching "{current_q}"'

            total = context["paginator"].count
            n = f"{total} result{'s' if total != 1 else ''}"
            context["results_summary"] = f"{n} for {desc}"

        return context


# ---------------------------------------------------------------------------
# Kanban board
# ---------------------------------------------------------------------------


def _fmt_short(d) -> str:
    return f"{d.strftime('%b')} {d.day}"


# --- Board filter: ?filter= narrows every board view -----------------------

#: The board's Filter menu, in order: value -> label. "" shows every task.
BOARD_FILTERS = (
    ("", "All"),
    ("overdue", "Overdue"),
    ("extended", "Extended"),
    ("high_priority", "High Priority"),
    # The task's own status, which a Lead sets: Open, or Closed.
    ("not_completed", "Open"),
    ("completed", "Closed"),
)


def _board_filter(request) -> str:
    """The board's filter (``?filter=``), or "" for every task.

    The board's Filter menu sets it, and the Project Overview's Overdue
    number links to ``?filter=overdue``. Kanban, List, Table and Calendar
    all honour it; board.html adds it to each view's HTMX requests while
    it is on. Anything unknown means every task.
    """
    value = request.GET.get("filter", "")
    return value if value in dict(BOARD_FILTERS) else ""


def _apply_board_filter(tasks, value: str):
    """Narrow ``tasks`` to the board filter ``value``. Overdue and Extended
    are ``Task.is_overdue`` / ``Task.is_extended`` as queries: still open
    past the task deadline, and Extended when every assignee not yet done
    has an individual deadline still to come."""
    if value == "overdue":
        return tasks.overdue()
    if value == "extended":
        return tasks.extended()
    if value == "high_priority":
        return tasks.filter(is_priority=True)
    if value == "completed":
        return tasks.filter(status=TaskStatus.COMPLETED)
    if value == "not_completed":
        return tasks.exclude(status=TaskStatus.COMPLETED)
    return tasks


def _board_mine(request) -> bool:
    """True while the board's "Show only my tasks" box is ticked
    (``?mine=1``). Kanban, List, Table and Calendar all honour it, with the
    Filter menu's choice on top; board.html adds it to each view's HTMX
    requests while it is on."""
    return request.user.is_authenticated and request.GET.get("mine") == "1"


def _apply_my_tasks(tasks, user):
    """Narrow ``tasks`` to the viewer's own: those they are assigned to or
    review. Subqueries rather than joins, so a task the viewer is on twice
    is listed once and the Table's assignee and reviewer counts stay
    right."""
    members = ProjectMember.objects.filter(users=user)
    return tasks.filter(
        Exists(members.filter(assigned_tasks=OuterRef("pk")))
        | Exists(members.filter(reviewed_tasks=OuterRef("pk")))
    )


def _apply_board_scope(tasks, request):
    """Narrow ``tasks`` to what the board shows: the Filter menu's choice
    and, while it is ticked, "Show only my tasks"."""
    tasks = _apply_board_filter(tasks, _board_filter(request))
    if _board_mine(request):
        tasks = _apply_my_tasks(tasks, request.user)
    return tasks


def _kanban_columns(request, project):
    """The board's columns, each with its tasks prefetched (narrowed by the
    board filter and "Show only my tasks", so a column's count matches its
    cards)."""
    tasks = _apply_board_scope(
        Task.objects.prefetch_related("assigned_members", "reviewers", "assignee_deadlines", "task_logs"),
        request,
    )
    return (
        KanbanBoard.objects.filter(project=project)
        .prefetch_related(Prefetch("tasks", queryset=tasks))
        .order_by("container_order")
    )


def _calendar_context(request, project) -> dict:
    view = request.GET.get("view", "month")
    if view not in CALENDAR_VIEWS:
        view = "month"
    anchor = parse_view_date(request.GET.get("date"))
    tasks = (
        Task.objects.filter(project=project)
        .filter(Q(deadline__isnull=False) | Q(start_date__isnull=False))
        .prefetch_related("assigned_members", "reviewers", "assignee_deadlines", "task_logs")
    )
    tasks = _apply_board_scope(tasks, request)

    context = {
        "calendar_view": view,
        "calendar_date": anchor.isoformat(),
        "calendar_prev_date": shift_date(view, anchor, -1).isoformat(),
        "calendar_next_date": shift_date(view, anchor, 1).isoformat(),
        "calendar_today_date": timezone.localdate().isoformat(),
    }

    if view == "year":
        months = build_year_grid(anchor.year, tasks)
        context["calendar_year_months"] = months
        context["calendar_label"] = str(anchor.year)
    elif view == "week":
        week = build_week_grid(anchor, tasks)
        context["calendar_week"] = week
        start, end = week["days"][0].date, week["days"][-1].date
        if start.month == end.month:
            context["calendar_label"] = f"{_fmt_short(start)}–{end.day}, {end.year}"
        else:
            context["calendar_label"] = f"{_fmt_short(start)} – {_fmt_short(end)}, {end.year}"
    elif view == "day":
        day_tasks = build_day_tasks(anchor, tasks)
        context["calendar_day_tasks"] = day_tasks
        context["calendar_day_date"] = anchor
        context["calendar_label"] = f"{anchor.strftime('%A, %B')} {anchor.day}, {anchor.year}"
    else:
        weeks = build_month_grid(anchor.year, anchor.month, tasks)
        context["calendar_weeks"] = weeks
        context["calendar_label"] = anchor.strftime("%B %Y")

    return context


# --- List view: search / filter / sort -------------------------------------

LIST_SORT_CHOICES = (
    ("manual", "Board order"),
    ("name_asc", "Name A–Z"),
    ("name_desc", "Name Z–A"),
    ("deadline_asc", "Due date: soonest"),
    ("deadline_desc", "Due date: latest"),
    ("start_asc", "Start date: soonest"),
    ("newest", "Newest first"),
    ("oldest", "Oldest first"),
)

LIST_DONE_CHOICES = (
    ("", "Any status"),
    ("not_complete", "Open"),
    ("complete", "Closed"),
)

LIST_PRIORITY_CHOICES = (
    ("", "Any priority"),
    ("high", "High priority"),
)


def _list_order_by(sort: str):
    """Ordering for a List view sort key.

    Tasks with no date sort last on the date keys either way, so switching
    between soonest/latest never buries the dated tasks under the undated
    ones.
    """
    if sort == "deadline_asc":
        return (F("deadline").asc(nulls_last=True), "id")
    if sort == "deadline_desc":
        return (F("deadline").desc(nulls_last=True), "id")
    if sort == "start_asc":
        return (F("start_date").asc(nulls_last=True), "id")
    return {
        "name_asc": ("name", "id"),
        "name_desc": ("-name", "id"),
        "newest": ("-created_at", "id"),
        "oldest": ("created_at", "id"),
    }.get(sort, ("container_task_order", "id"))


def _list_view_context(request, project, columns) -> dict:
    """Search / filter / sort state for the task List view.

    Groups the matching tasks by column so the template can render one
    section per column, and echoes the control values back so the full board
    page and the HTMX partial stay in step. ``columns`` is the same queryset
    the Kanban view renders, so no extra column query is needed.
    """
    q = request.GET.get("q", "").strip()
    column_filter = request.GET.get("col", "")
    done = request.GET.get("done", "")
    priority = request.GET.get("priority", "")
    assignee = request.GET.get("assignee", "")
    sort = request.GET.get("sort", "")
    board_filter = _board_filter(request)

    if sort not in dict(LIST_SORT_CHOICES):
        sort = "manual"
    if done not in dict(LIST_DONE_CHOICES):
        done = ""
    if priority not in dict(LIST_PRIORITY_CHOICES):
        priority = ""

    members = (
        ProjectMember.objects.filter(project=project, deleted=False)
        .annotate(sort_name=Min("users__given_name"))
        .order_by("sort_name", "id")
    )

    column_pks = {str(column.pk) for column in columns}
    if column_filter not in column_pks:
        column_filter = ""
    member_pks = {str(member.pk) for member in members}
    if assignee not in member_pks and assignee != "none":
        assignee = ""

    tasks = Task.objects.filter(project=project).prefetch_related(
        # The last two let a past-due task tell Overdue from Extended
        # (``Task.is_overdue``) without a query of its own.
        "assigned_members", "reviewers", "assignee_deadlines", "task_logs"
    )

    if q:
        tasks = tasks.filter(
            Q(name__icontains=q)
            | Q(description__icontains=q)
            | Q(assigned_members__name__icontains=q)
            | Q(assigned_members__users__given_name__icontains=q)
            | Q(assigned_members__users__family_name__icontains=q)
            | Q(assigned_members__users__name__icontains=q)
        )
    if column_filter:
        tasks = tasks.filter(container_id=column_filter)
    if done == "complete":
        tasks = tasks.filter(status=TaskStatus.COMPLETED)
    elif done == "not_complete":
        tasks = tasks.exclude(status=TaskStatus.COMPLETED)
    if priority == "high":
        tasks = tasks.filter(is_priority=True)
    if assignee == "none":
        tasks = tasks.filter(assigned_members__isnull=True)
    elif assignee:
        tasks = tasks.filter(assigned_members__pk=assignee)
    tasks = _apply_board_scope(tasks, request)

    tasks = tasks.distinct().order_by(*_list_order_by(sort))

    by_column: dict[int, list] = {}
    for task in tasks:
        by_column.setdefault(task.container_id, []).append(task)

    is_filtered = bool(
        q or column_filter or done or priority or assignee or board_filter
        or _board_mine(request)
    )
    groups = []
    for column in columns:
        column_tasks = by_column.get(column.pk, [])
        # An unfiltered list keeps empty columns so a Lead can drop a task
        # into one; while filtering they would just be dead sections.
        if not column_tasks and is_filtered:
            continue
        groups.append({"column": column, "tasks": column_tasks})

    return {
        "list_groups": groups,
        "list_match_count": sum(len(group["tasks"]) for group in groups),
        "list_is_filtered": is_filtered,
        # Dropping a row rewrites container_task_order, which only lines up
        # with what is on screen while the list shows every task in board
        # order.
        "list_reorderable": sort == "manual" and not is_filtered,
        "list_q": q,
        "list_col": column_filter,
        "list_done": done,
        "list_priority": priority,
        "list_assignee": assignee,
        "list_sort": sort,
        "list_sort_choices": LIST_SORT_CHOICES,
        "list_done_choices": LIST_DONE_CHOICES,
        "list_priority_choices": LIST_PRIORITY_CHOICES,
        "list_members": members,
    }


# --- Table view: one flat, sortable table of every task -------------------

# Header key -> ordering. Each header toggles between its key and "-key";
# dated columns keep undated tasks last in both directions, as the List does.
_BOARD_ORDER = ("container__container_order", "container_task_order", "id")

TABLE_SORT_FIELDS = {
    "name": (("name", "id"), ("-name", "id")),
    # Board order: by column, then position in it. The default sort; the
    # Table has no Column header of its own.
    "column": (
        _BOARD_ORDER,
        ("-container__container_order", "container_task_order", "id"),
    ),
    # How many assignees / reviewers a task has (annotated in
    # _table_view_context), board order breaking ties.
    "assignees": (("n_assignees", *_BOARD_ORDER), ("-n_assignees", *_BOARD_ORDER)),
    "reviewers": (("n_reviewers", *_BOARD_ORDER), ("-n_reviewers", *_BOARD_ORDER)),
    "start": (
        (F("start_date").asc(nulls_last=True), "id"),
        (F("start_date").desc(nulls_last=True), "id"),
    ),
    "due": (
        (F("deadline").asc(nulls_last=True), "id"),
        (F("deadline").desc(nulls_last=True), "id"),
    ),
    "priority": (("-is_priority", "name", "id"), ("is_priority", "name", "id")),
    # Status sorts in Python, by state and progress — see _sort_by_progress.
    # This ordering only settles the ties' starting order.
    "status": (("name", "id"), ("name", "id")),
}

# Status order, Open to Closed: the order a task moves through.
_STATE_RANK = {
    TaskProgress.OPEN: 0,
    TaskProgress.IN_PROGRESS: 1,
    TaskProgress.CLOSED: 2,
}


def _sort_by_progress(tasks, *, descending: bool) -> list:
    """The Table's Status sort: Open, then In progress from the least to
    the furthest along, then Closed — or the reverse — name breaking ties.

    ``Task.progress`` is worked out from the prefetched assignees, logs and
    reviewers, so it cannot be ordered on in the database; the Table lists
    one project's tasks, which sorts here without trouble.
    """
    sign = -1 if descending else 1

    def key(task):
        progress = task.progress
        return (sign * _STATE_RANK[progress.state], sign * progress.percent, task.name.lower(), task.id)

    return sorted(tasks, key=key)


def _table_view_context(request, project) -> dict:
    """Every task in the project as one flat table, sorted by ``?table_sort=``.

    The value is a header key, optionally prefixed with ``-`` for descending;
    anything else falls back to board order (by column, then position in it).
    """
    raw = request.GET.get("table_sort", "")
    key = raw.lstrip("-")
    if key not in TABLE_SORT_FIELDS:
        raw, key = "column", "column"
    descending = raw.startswith("-")
    ordering = TABLE_SORT_FIELDS[key][1 if descending else 0]

    tasks = (
        Task.objects.filter(project=project)
        .select_related("container")
        .prefetch_related("assigned_members", "reviewers", "assignee_deadlines", "task_logs")
        .annotate(
            n_assignees=Count("assigned_members", distinct=True),
            n_reviewers=Count("reviewers", distinct=True),
        )
        .order_by(*ordering)
    )
    tasks = _apply_board_scope(tasks, request)
    if key == "status":
        tasks = _sort_by_progress(tasks, descending=descending)
    return {
        "table_tasks": tasks,
        "table_sort_key": key,
        "table_sort_desc": descending,
    }


class BoardView(LoginRequiredMixin, ProjectContextMixin, TemplateView):
    """Main kanban board for a project."""

    template_name = "tasks/board.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        columns = _kanban_columns(self.request, self.project)
        context["columns"] = columns
        context["board_filter"] = _board_filter(self.request)
        context["board_filters"] = BOARD_FILTERS
        context["board_mine"] = _board_mine(self.request)
        context.update(_list_view_context(self.request, self.project, columns))
        context.update(_calendar_context(self.request, self.project))
        context.update(_table_view_context(self.request, self.project))
        return context


class BoardListPartialView(LoginRequiredMixin, ProjectContextMixin, TemplateView):
    """HTMX partial that renders the list view section with fresh data.

    ``?results=1`` renders the grouped rows alone, which is what the
    search / filter / sort controls swap; they sit outside that target so
    typing in the search box never loses focus.
    """

    template_name = "tasks/task_list_view.html"

    def get_template_names(self):
        if self.request.GET.get("results") == "1":
            return ["tasks/partials/list_results.html"]
        return [self.template_name]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        columns = (
            KanbanBoard.objects.filter(project=self.project)
            .order_by("container_order")
        )
        context["columns"] = columns
        context.update(_list_view_context(self.request, self.project, columns))
        return context


class BoardKanbanPartialView(LoginRequiredMixin, ProjectContextMixin, TemplateView):
    """HTMX partial that renders the kanban board section with fresh data."""

    template_name = "tasks/task_board_partial.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["columns"] = _kanban_columns(self.request, self.project)
        return context


class BoardCalendarPartialView(LoginRequiredMixin, ProjectContextMixin, TemplateView):
    """HTMX partial that renders the calendar view section for a given month.

    Only tasks with ``deadline`` and/or ``start_date`` set are included —
    tasks missing both calendar fields never reach the template.
    """

    template_name = "tasks/task_calendar_view.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(_calendar_context(self.request, self.project))
        return context


class BoardTablePartialView(LoginRequiredMixin, ProjectContextMixin, TemplateView):
    """HTMX partial that renders the table view, sorted by ``?table_sort=``."""

    template_name = "tasks/task_table_view.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(_table_view_context(self.request, self.project))
        return context


# ---------------------------------------------------------------------------
# Task CRUD
# ---------------------------------------------------------------------------


_COMPLETED_MESSAGE = (
    "This task is closed. A Lead has to re-open it before it can be changed."
)


def _completion_locked(task) -> bool:
    """True while the task stands completed, freezing what the task *is*.

    Editing it, deleting it, changing its assignees and moving it to another
    milestone all stop there. A completed task is a record of work that has
    been judged finished — and, on a project tracking contributions, work its
    contributors have already been credited for under the task's type. Letting
    that be rewritten in place would rewrite the record behind the credit.

    A lock rather than a wall: completion is reversible, and Re-open Task
    is the action a completed task still offers its Lead.

    Everything else stops there too: the marks, reviews and verifications
    on its parts, their attachments, dates, types and reviewers, reminders,
    and where it sits on the board. Nobody changes a closed task, a Lead
    included; a Lead re-opens it first. The one thing left open is
    commenting (``apps.comments.services.can_comment``).
    """
    return task.status == TaskStatus.COMPLETED


class CompletedTaskLockMixin:
    """Refuse a change to a task that stands completed.

    Compose it *after* whichever mixin resolves the task, so the task is in
    hand by the time this runs: ``TaskMemberAccessMixin`` sets ``self.task``
    before calling on, and a generic editing view is asked for its own object.
    """

    def dispatch(self, request, *args, **kwargs):  # type: ignore[override]
        task = getattr(self, "task", None)
        if task is None and hasattr(self, "get_object"):
            task = self.get_object()
        if task is not None and _completion_locked(task):
            return self._completion_locked_response(request, task)
        return super().dispatch(request, *args, **kwargs)

    def _completion_locked_response(self, request, task):
        if request.headers.get("HX-Request"):
            return HttpResponse(_COMPLETED_MESSAGE, status=409)
        messages.error(request, _COMPLETED_MESSAGE)
        return redirect(
            "tasks:detail", project_pk=task.project_id, pk=task.pk
        )


class TaskCreateView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, ProjectContextMixin, CreateView
):
    template_name = "tasks/task_form.html"
    form_class = TaskForm
    model = Task

    def get_template_names(self):
        # HTMX requests (kanban modal) get the bare partial; direct page
        # visits get the full base-layout wrapper.
        if self.request.headers.get("HX-Request"):
            return ["tasks/task_form.html"]
        return ["tasks/task_form_page.html"]

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["project"] = self.project
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        container_id = self.request.GET.get("container")
        if container_id:
            initial["container"] = container_id
        else:
            first = KanbanBoard.objects.filter(project=self.project).order_by("container_order").first()
            if first:
                initial["container"] = first.pk

        # A date range picked on the calendar view (?start_date=&deadline=,
        # both YYYY-MM-DD) pre-fills the new task's span; the user still
        # fills in the rest and saves — nothing is created automatically.
        # Clock times with no zone attached: they are read in whichever zone
        # the Lead saves the task in (their system timezone by default). The
        # times are the form's defaults: 9:00 AM to start, 5:00 PM to be due.
        start_date_param = parse_date(self.request.GET.get("start_date") or "")
        if start_date_param:
            initial["start_date"] = datetime.combine(start_date_param, DEFAULT_START_TIME)
        deadline_param = parse_date(self.request.GET.get("deadline") or "")
        if deadline_param:
            initial["deadline"] = datetime.combine(deadline_param, DEFAULT_DUE_TIME)
        return initial

    def form_valid(self, form):
        task: Task = form.save(commit=False)
        task.project = self.project
        task.created_by = self.project_member or _fallback_member(
            self.request.user, self.project
        )
        # container_task_order — place at the top of the column so a newly
        # created task surfaces first (Task ordering is ascending).
        min_order = Task.objects.filter(container=task.container).aggregate(
            m=Min("container_task_order")
        )["m"]
        task.container_task_order = 0 if min_order is None else min_order - 1
        task.save()
        form.save_m2m()
        # Seed a TaskLog per assignee (mirrors the Blitz createTask behaviour).
        _seed_assignee_logs(task)
        notify_new_assignees(
            [(task, _assignee_ids(task))], assigned_by=self.request.user
        )
        notify_new_reviewers(
            task, _reviewer_ids(task), assigned_by=self.request.user
        )
        log_action(
            AuditAction.TASK_CREATED,
            actor=self.request.user,
            entity=task,
            project=task.project,
            metadata={"name": task.name},
        )
        if self.request.htmx if hasattr(self.request, "htmx") else self.request.headers.get(
            "HX-Request"
        ):
            # Swap the new card onto the board.
            response = render(
                self.request,
                "tasks/task_card.html",
                {"task": task, "project": self.project},
            )
            response["HX-Trigger"] = json.dumps({"task-created": {"id": task.id}})
            if self.request.POST.get("autosave") == "1":
                # Saved because its editor was closed by accident: the board
                # reloads on task-created, and this says why the task is there.
                messages.success(
                    self.request,
                    f"Task '{task.name}' was saved when its editor closed.",
                )
                # Not swapped in now (HtmxMessagesMiddleware): the reload
                # would take it away before it could be read.
                response.keep_messages_for_next_page = True
            return response
        messages.success(self.request, f"Task '{task.name}' created.")
        next_url = self.request.POST.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={self.request.get_host()},
            require_https=self.request.is_secure(),
        ):
            return redirect(next_url)
        return redirect(self._detail_url(task))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["form_action"] = reverse(
            "tasks:create", kwargs={"project_pk": self.project.pk}
        )
        context["form_title"] = "Create a new task"
        next_url = self.request.GET.get("next") or self.request.POST.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={self.request.get_host()},
            require_https=self.request.is_secure(),
        ):
            context["next_url"] = next_url
        return context

    def _detail_url(self, task: Task) -> str:
        return reverse(
            "tasks:detail",
            kwargs={"project_pk": self.project.pk, "pk": task.pk},
        )


class TaskDetailPaneView(LoginRequiredMixin, ProjectContextMixin, TemplateView):
    """HTMX side-pane partial — board peek view, no base layout."""

    template_name = "tasks/task_detail_pane.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        task = get_object_or_404(
            Task.objects.select_related("container", "milestone", "created_by")
            # The pane still lists no reviewers of its own; it reports review
            # state per assignee from task_logs. ``reviewers`` is here because
            # it decides who sees the review buttons, and the chained
            # ``task_logs__reviewed_by`` / ``__completed_by`` keep the matrix
            # from firing a query per row to name who reviewed and who marked.
            .prefetch_related(
                "assigned_members",
                "reviewers",
                "task_logs__reviewed_by",
                "assignee_deadlines",
                "assignee_contribution_types",
                "task_logs__completed_by",
                "comments__author",
                "comments__mentions__user",
            ),
            project=self.project,
            pk=kwargs["pk"],
        )
        from apps.projects.models import SeenItem

        SeenItem.mark(self.request.user, SeenItem.Kind.TASK, task.pk)
        context["task"] = task
        context["comment_form"] = CommentForm()
        context.update(comment_box_context(task, self.request.user))
        context["status_block"] = _task_status_context(
            task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
            viewer=self.request.user,
        )
        from_pane = "board"
        referer = self.request.META.get("HTTP_REFERER", "")
        if referer:
            parsed = urlparse(referer)
            try:
                match = resolve(parsed.path)
                view_name = f"{match.namespace}:{match.url_name}" if match.namespace else match.url_name
                if view_name == "projects:detail" and match.kwargs.get("pk") == self.project.pk:
                    from_pane = "project"
            except Resolver404:
                pass
        detail_url = reverse("tasks:detail", kwargs={"project_pk": self.project.pk, "pk": kwargs["pk"]})
        context["full_page_url"] = f"{detail_url}?from_pane={from_pane}"
        return context


class TaskDetailView(LoginRequiredMixin, ProjectContextMixin, TemplateView):
    template_name = "tasks/task_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        task = get_object_or_404(
            Task.objects.select_related("container", "milestone", "created_by")
            .prefetch_related("assigned_members", "reviewers", "task_logs__comments__author", "task_logs__reviewed_by", "assignee_deadlines", "assignee_contribution_types", "task_logs__completed_by", "comments__author", "comments__mentions__user", "activities__actor", "activities__member")
            .filter(project=self.project),
            pk=kwargs["pk"],
        )
        # Opened: no longer "new" on the user's Dashboard.
        from apps.projects.models import SeenItem

        SeenItem.mark(self.request.user, SeenItem.Kind.TASK, task.pk)
        context["task"] = task
        context["task_activities"] = task.activities.select_related("actor", "member")
        context["comment_form"] = CommentForm()
        context.update(comment_box_context(task, self.request.user))
        context["assign_form"] = TaskAssignForm(
            project=self.project,
            initial={"assigned_members": task.assigned_members.all()},
        )
        context["milestone_form"] = TaskMilestoneForm(
            project=self.project, initial={"milestone": task.milestone}
        )
        context["status_block"] = _task_status_context(
            task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
            viewer=self.request.user,
        )
        origin = self._resolve_origin()
        context["back_url"] = origin["url"]
        context["back_label"] = origin["label"]
        context["delete_redirect_url"] = origin["url"]
        return context

    def _resolve_origin(self) -> dict:
        """Identify the page the task was opened from.

        Returns ``{"url": ..., "label": ...}`` for either the originating
        Project view or Kanban board. Falls back to the Kanban board when
        the Referer is missing, off-host, or points elsewhere.

        When ``?from_pane=board`` or ``?from_pane=project`` is present the
        task was opened from the side pane, so append ``?open_task=<pk>`` to
        the return URL so the originating page can re-open the pane.
        """
        task_pk = self.kwargs["pk"]
        board_url = reverse("tasks:board", kwargs={"project_pk": self.project.pk})
        project_url = reverse("projects:detail", kwargs={"pk": self.project.pk})

        from_pane = self.request.GET.get("from_pane")
        if from_pane == "board":
            return {"url": f"{board_url}?open_task={task_pk}", "label": "All tasks"}
        if from_pane == "project":
            return {"url": f"{project_url}?open_task={task_pk}", "label": "Project Overview"}

        board = {"url": board_url, "label": "All tasks"}
        project = {"url": project_url, "label": "Project Overview"}
        referer = self.request.META.get("HTTP_REFERER", "")
        if not referer:
            return board
        parsed = urlparse(referer)
        if parsed.netloc and parsed.netloc != self.request.get_host():
            return board
        try:
            match = resolve(parsed.path)
        except Resolver404:
            return board
        view_name = f"{match.namespace}:{match.url_name}" if match.namespace else match.url_name
        if view_name == "projects:detail" and match.kwargs.get("pk") == self.project.pk:
            return project
        return board


class TaskUpdateView(
    LoginRequiredMixin,
    ProjectManagerRequiredMixin,
    ProjectContextMixin,
    CompletedTaskLockMixin,
    UpdateView,
):
    """Edit a task. Refused while the task stands completed — see
    :class:`CompletedTaskLockMixin`.

    Credit can be written while a task is open (a Lead verifies parts as they
    come in), so a change of contribution type is carried onto that credit.
    """

    template_name = "tasks/task_form.html"
    form_class = TaskForm
    model = Task

    def get_template_names(self):
        if self.request.headers.get("HX-Request"):
            return ["tasks/task_form.html"]
        return ["tasks/task_form_page.html"]

    def get_queryset(self):
        return Task.objects.filter(project=self.project)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["project"] = self.project
        return kwargs

    def form_valid(self, form):
        old_type = form.initial.get("contribution_type")
        # Read before saving: only members this edit adds hear about it.
        previous_ids = _assignee_ids(self.object)
        previous_reviewer_ids = _reviewer_ids(self.object)
        task = form.save()
        actor = self.project_member or _fallback_member(self.request.user, self.project)
        # A new timezone: members whose own dates follow the task's zone keep
        # their clock times in it, as the task's dates do.
        if form.zone_changed():
            rezone_following_members(
                task=task,
                old_zone=form.original_zone_name,
                new_zone=task.timezone,
                actor=actor,
            )
        # A moved start or due date asks what happens to members' own dates
        # of that kind (TaskForm.individual_*): shift, keep or remove them.
        for date_field, choice in form.changed_individual_dates():
            apply_task_date_change(
                task=task,
                field=date_field,
                old_value=form.original_dates[date_field],
                new_value=getattr(task, date_field),
                choice=choice,
                actor=actor,
                old_zone=form.original_zone_name,
            )
        if "contribution_type" in form.changed_data and old_type:
            from apps.contributions.services import sync_contribution_type

            sync_contribution_type(task, old_type=old_type)
        # Seed Activity & comments entries for any newly-assigned members,
        # mirroring the Assignees ("Change assignees") flow.
        _seed_assignee_logs(task)
        notify_new_assignees(
            [(task, _assignee_ids(task) - previous_ids)],
            assigned_by=self.request.user,
        )
        notify_new_reviewers(
            task,
            _reviewer_ids(task) - previous_reviewer_ids,
            assigned_by=self.request.user,
        )
        log_action(
            AuditAction.TASK_UPDATED,
            actor=self.request.user,
            entity=task,
            project=task.project,
            metadata={
                "name": task.name,
                **(
                    {"timezone": task.timezone, "previous_timezone": form.original_zone_name}
                    if form.zone_changed()
                    else {}
                ),
            },
        )
        if self.request.headers.get("HX-Request"):
            response = render(
                self.request,
                "tasks/partials/task_summary.html",
                {"task": task, "project": self.project},
            )
            # ``assignees-changed`` refreshes the task detail timeline if the
            # edit happened from there; ``task-updated`` refreshes board/project.
            response["HX-Trigger"] = json.dumps(
                {"task-updated": {"id": task.id}, "assignees-changed": True}
            )
            return response
        messages.success(self.request, f"Task '{task.name}' updated.")
        next_url = self.request.POST.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={self.request.get_host()},
            require_https=self.request.is_secure(),
        ):
            return redirect(next_url)
        return redirect(
            "tasks:detail",
            project_pk=self.project.pk,
            pk=task.pk,
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["form_action"] = reverse(
            "tasks:update",
            kwargs={"project_pk": self.project.pk, "pk": self.object.pk},
        )
        context["form_title"] = "Edit task"
        next_url = self.request.GET.get("next") or self.request.POST.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={self.request.get_host()},
            require_https=self.request.is_secure(),
        ):
            context["next_url"] = next_url
        return context


class TimezoneListView(LoginRequiredMixin, View):
    """The timezone picker's entries, as JSON: every zone with its city,
    country, offset right now and the words it is searched by, plus the old
    zone names browsers may report (``timezones.timezone_choices``,
    ``timezones.ALIASES``). Fetched once per page by the picker
    (``_components/timezone_select.html``) rather than written into every
    form, and cached for an hour since the offsets move only with daylight
    saving."""

    def get(self, request, *args, **kwargs):
        from apps.tasks.timezones import ALIASES, timezone_choices

        fields = ("value", "label", "offset", "display", "detail", "search")
        response = JsonResponse(
            {
                "options": [
                    {key: option[key] for key in fields} for option in timezone_choices()
                ],
                "aliases": ALIASES,
            }
        )
        response["Cache-Control"] = "private, max-age=3600"
        return response


class TaskImportView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, ProjectContextMixin, FormView
):
    """Bulk-create tasks from a CSV upload. Project Lead only."""

    template_name = "tasks/task_import.html"
    form_class = TaskImportForm

    def form_valid(self, form):
        upload = form.cleaned_data["csv_file"]
        wrapped = io.TextIOWrapper(upload, encoding="utf-8", newline="")
        rows, parse_errors = parse_csv(wrapped)

        if parse_errors:
            for err in parse_errors:
                form.add_error(None, err)
            return self.form_invalid(form)

        created, row_errors = import_rows(
            self.project, rows, user=self.request.user,
            timezone=form.cleaned_data.get("timezone") or None,
        )

        if created == 0 and row_errors and row_errors[0].startswith("import failed"):
            # A hard rollback — surface it as a form error and re-render.
            for err in row_errors:
                form.add_error(None, err)
            return self.form_invalid(form)

        messages.success(self.request, f"{created} tasks imported.")
        for warning in row_errors:
            messages.warning(self.request, warning)
        return redirect("tasks:board", project_pk=self.project.pk)


class TaskDeleteView(
    LoginRequiredMixin,
    ProjectManagerRequiredMixin,
    ProjectContextMixin,
    CompletedTaskLockMixin,
    DeleteView,
):
    """Delete a task. Refused while the task stands completed — see
    :class:`CompletedTaskLockMixin`."""

    template_name = "tasks/task_confirm_delete.html"
    model = Task

    def get_queryset(self):
        return Task.objects.filter(project=self.project)

    def get_success_url(self):
        next_url = self.request.POST.get("next") or self.request.GET.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={self.request.get_host()},
            require_https=self.request.is_secure(),
        ):
            return next_url
        return reverse("tasks:board", kwargs={"project_pk": self.project.pk})

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["has_contributions"] = _task_has_contributions(self.object)
        return context

    def form_valid(self, form):
        task = self.get_object()
        # A reopened task can still carry credit a Lead entered by hand, which
        # the task's own cascade would take with it. Deleting the work is not
        # the same as withdrawing the credit for it, so say so rather than
        # doing both at once.
        if _task_has_contributions(task):
            return self._blocked_response(
                "This task has recorded contributions and can't be deleted."
            )
        task_pk = task.pk
        task_name = task.name
        project = task.project
        actor = self.request.user
        try:
            response = super().form_valid(form)
        except ProtectedError:
            # Defensive: catch any other protected relation we don't pre-check.
            return self._blocked_response(
                "This task is referenced by protected records and can't be deleted."
            )
        log_action(
            AuditAction.TASK_DELETED,
            actor=actor,
            entity_type="task",
            entity_id=task_pk,
            project=project,
            metadata={"name": task_name},
        )
        if self.request.headers.get("HX-Request"):
            return HttpResponse(status=204)
        return response

    def _blocked_response(self, message: str):
        if self.request.headers.get("HX-Request"):
            return HttpResponse(message, status=409)
        messages.error(self.request, message)
        return redirect(
            "tasks:detail", project_pk=self.project.pk, pk=self.object.pk
        )


# ---------------------------------------------------------------------------
# HTMX task actions: move, complete, reopen, assign, approve
# ---------------------------------------------------------------------------


class TaskMoveView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, TaskMemberAccessMixin, View
):
    """HTMX endpoint: drag-drop task into a new column / position.

    Open to a closed task too: where a card sits on the board is how the
    Leads arrange their work, not a change to the task, so a closed task
    can still be moved (into a Done column, say) without re-opening it.
    """

    def post(self, request, *args, **kwargs):
        try:
            container_id = int(request.POST.get("container_id", ""))
            order = int(request.POST.get("order", "0"))
        except (TypeError, ValueError):
            return HttpResponseBadRequest("container_id and order are required")
        try:
            move_task(self.task, container_id=container_id, order=order)
        except KanbanBoard.DoesNotExist:
            raise Http404("Destination column not found for this project.")
        return HttpResponse(status=204)


class TaskChangeColumnView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, TaskMemberAccessMixin, View
):
    """Keyboard-accessible alternative to SortableJS drag-drop.

    Accepts a form POST with ``container_id`` and appends the task to the
    end of the target column. This closes the a11y gap flagged during the
    WCAG pass: users who can't use a mouse can reach the task detail page
    (which is just a link) and move the task via the same endpoint the
    drag-drop uses, without needing pointer coordination.
    """

    def post(self, request, *args, **kwargs):
        try:
            container_id = int(request.POST.get("container_id", ""))
        except (TypeError, ValueError):
            return HttpResponseBadRequest("container_id is required")

        # Place at the end of the destination column.
        try:
            dest = KanbanBoard.objects.get(
                pk=container_id, project=self.task.project
            )
        except KanbanBoard.DoesNotExist:
            raise Http404("Destination column not found for this project.")

        end_of_col = (
            Task.objects.filter(container=dest).aggregate(m=Max("container_task_order"))["m"] or -1
        ) + 1
        move_task(self.task, container_id=dest.pk, order=end_of_col)
        messages.success(request, f"Moved to '{dest.name}'.")
        return redirect(
            "tasks:detail", project_pk=self.task.project_id, pk=self.task.pk
        )


_LOCKED_MESSAGE = (
    "This task is closed. A Lead has to re-open it before setting or "
    "clearing another member's done mark."
)

_REVIEW_CLOSED_MESSAGE = (
    "This part was marked done before the task was closed, so it can no "
    "longer be reviewed. A Lead has to re-open the task first."
)

_REVIEW_LOCKED_MESSAGE = (
    "This part was reviewed before the task was closed, so its review is "
    "locked. A Lead has to re-open the task before it can be withdrawn."
)

_OWN_PART_MESSAGE = (
    "You can't review your own part. Someone else has to review it: one of "
    "the task's other reviewers, or a Lead."
)


_VERIFIED_PART_MESSAGE = (
    "This part is verified, so it can't change: no review, attachments or "
    "settings. A Lead has to withdraw the verification first, or its "
    "assignee can untick Done, which undoes the review and verification."
)

_OWN_VERIFIED_PART_MESSAGE = (
    "Your part is verified, so it can't change. Untick your Done mark to "
    "withdraw it: that undoes its review and verification with it."
)


_OWN_REVIEW_WITHDRAW_MESSAGE = (
    "You can't withdraw the review of your own part. Untick your Done mark "
    "instead: that undoes the part's review and verification with it."
)


def _epoch_ms(value):
    """``value`` in epoch milliseconds, as the date dialogs take it; None
    for no date."""
    return int(value.timestamp() * 1000) if value is not None else None


def _posted_copy(request) -> int | None:
    """Which of a member's parts a request acts on: ``copy`` in the post or
    the query string -- 1 (the default) for the part they were assigned, 2
    and up for a duplicate (``TaskLog.copy_no``). None when it is not a
    positive whole number."""
    raw = request.POST.get("copy") or request.GET.get("copy") or "1"
    try:
        copy_no = int(raw)
    except (TypeError, ValueError):
        return None
    return copy_no if 1 <= copy_no <= 32767 else None


def _part_refusal(task, member, copy_no):
    """A 400 when ``copy_no`` names no part of ``member``'s on ``task``. The
    original (1) always exists; a duplicate exists while its entry does."""
    if copy_no is None:
        return HttpResponseBadRequest("Name a valid part.")
    if copy_no == 1:
        return None
    if not task.task_logs.filter(assigned_to=member, copy_no=copy_no).exists():
        return HttpResponseBadRequest("That part does not exist on this task.")
    return None


def _verified_part_refusal(task, member, copy_no: int = 1):
    """A 403 when ``member``'s current part ``copy_no`` of ``task`` is
    verified, which freezes it: no review, attachments or Lead settings for
    it until the verification is withdrawn or the assignee unticks Done.
    None otherwise."""
    log = (
        task.task_logs.filter(assigned_to=member, copy_no=copy_no)
        .order_by("-created_at", "-pk")
        .first()
    )
    if log is not None and log.is_verified:
        return HttpResponseForbidden(_VERIFIED_PART_MESSAGE)
    return None


def _is_viewers_part(request, project_member, log) -> bool:
    """True when ``log`` is the requesting user's own part: their
    membership's, or a team's they are in (``is_own_part``)."""
    return is_own_part(project_member, log.assigned_to_id) or (
        log.assigned_to_id is not None
        and log.assigned_to.users.filter(pk=request.user.pk).exists()
    )


def review_refusal(*, assignee, part_reviewers) -> str:
    """Why the viewer cannot review ``assignee``'s part, as the completion
    table shows it when they click its Reviewed box and the review endpoint
    says it when it refuses them.

    ``part_reviewers`` are the reviewers a Lead assigned to the part (empty:
    the part is open to every one of the task's reviewers).
    """
    whose = f"{assignee.display_name}'s part"
    if part_reviewers:
        names = _names(part_reviewers)
        they = "they" if len(part_reviewers) > 1 else "that reviewer"
        return (
            f"You can't review {whose}. A Lead assigned it to {names}, and only "
            f"{they} or a Lead can review it."
        )
    return (
        f"You can't review {whose}. Only the task's reviewers and Leads can "
        "review it."
    )


def _marks_locked(task) -> bool:
    """True while the task stands closed, freezing everything on it.

    Every mark, review and verification -- each assignee's own included --
    and every other per-part setting stops there, for everyone, Leads
    included: the views refuse them (``CompletedTaskLockMixin``) and the
    status block draws their boxes locked. A Lead re-opens the task first
    (Re-open Task). Commenting is the one thing left open.
    """
    return task.status == TaskStatus.COMPLETED


def _comment_state(
    *, task, log, member, is_viewer, sees, project_member, is_project_manager,
    locked_review, needs_review, can_review, can_verify, closed=False,
    own_part=False, part_frozen=False,
) -> dict:
    """One row's verdict comments, and what the comments dialog
    (task_comments_modal.html) is handed for the link under each tick:

    - ``review_add`` / ``verify_add``: Add comment, for whoever may comment
      on a review or verification that has none yet — it opens the dialog
      ready to write one;
    - ``review_view`` / ``verify_view``: View comment, for the assignee, the
      task's reviewers and Leads, once there is one — it opens the dialog to
      read it, with Edit comment for whoever may change it.

    A review's comment is the reviewer's who gave it, or a Lead's; a
    verification's is a Lead's. Both are fixed while the task is closed
    (``closed``), like everything else on it. Ticking Reviewed or Verified asks nothing: it marks straight away.
    """
    from django.urls import reverse

    whose = "your" if is_viewer else f"{member.display_name}'s"
    state = {
        "review_comment": "", "verify_comment": "",
        "review_add": None, "verify_add": None,
        "review_view": None, "verify_view": None,
    }
    if log is None:
        return state
    comment_url = reverse("tasks:log_comment", kwargs={"pk": task.pk, "log_pk": log.pk})
    can_comment_review = bool(
        log.is_reviewed
        and not closed
        # Nobody changes the review of their own part, its comment included,
        # nor the review of a verified part, which is frozen.
        and not own_part
        and not part_frozen
        and needs_review
        and not locked_review
        and (
            is_project_manager
            or (project_member is not None and log.reviewed_by_id == project_member.pk)
        )
    )
    can_comment_verify = bool(log.is_verified and is_project_manager and not closed)

    def name_of(m):
        return m.display_name if m is not None else "a former member"

    for kind, can, noun, on in (
        ("review", can_comment_review, "Review", f"{whose} part"),
        ("verify", can_comment_verify, "Verification", f"{whose} contribution"),
    ):
        comment = getattr(log, f"{kind}_comment")
        common = {
            "confirm": "Save comment",
            "url": comment_url,
            "vals": {"kind": kind, "pane_mode": "1"},
        }
        if comment and sees:
            when = getattr(log, f"{kind}_comment_updated_at")
            author = log.reviewed_by if kind == "review" else log.verified_by
            state[f"{kind}_comment"] = comment
            state[f"{kind}_view"] = {
                "mode": "view",
                "title": f"{noun} comment on {on}",
                "author": name_of(author),
                "when": f"{when:%b %-d, %Y}" if when else "",
                "comment": comment,
                "canEdit": can,
                **common,
            }
        elif not comment and can:
            state[f"{kind}_add"] = {
                "mode": "edit",
                "title": f"Comment on the {noun.lower()} of {on}",
                **common,
            }
    return state


def _withdraw_prompts(
    *,
    member,
    is_viewer: bool,
    project_member,
    done: bool,
    reviewed: bool,
    reviewed_by,
    verified: bool,
    verified_by,
    tracks_credit: bool,
    type_label: str,
    has_attachments: bool,
    review_comment: bool = False,
    verify_comment: bool = False,
) -> dict:
    """What the confirmation before unticking Done, Reviewed or Verified says,
    for one row (task_withdraw_confirm_modal.html): a title, the button's
    label, and one sentence for each thing the untick would undo — only what
    applies to this part.

    Undoing a done mark clears its review and verification and the credit
    the verification wrote (``services.reopen_own``); withdrawing a review
    leaves the mark and any verification (``services.clear_review``);
    withdrawing a verification removes its credit and leaves the rest
    (``services.unverify_part``). A comment goes with the verdict it was
    left on.
    """
    def name_of(m):
        if m is None:
            return "a former member"
        if project_member is not None and m.pk == project_member.pk:
            return "you"
        return m.display_name

    whose = "your" if is_viewer else f"{member.display_name}'s"
    them = "you" if is_viewer else member.display_name
    credited = (
        f"the credit it gave {them} as {type_label} comes off Contribution "
        "Tracking until the part is verified again"
    )

    done_lines = []
    if reviewed:
        done_lines.append(
            f"The review by {name_of(reviewed_by)} is cleared"
            + (", along with its comment." if review_comment else ".")
        )
    if verified:
        done_lines.append(
            f"The verification by {name_of(verified_by)} is cleared"
            + (", along with its comment" if verify_comment else "")
            + (f", and {credited}." if tracks_credit else ".")
        )
    if has_attachments:
        done_lines.append(
            "Your attachments stay, and you can change them again."
            if is_viewer
            else "Their attachments stay."
        )
    done_lines.append(
        "You can mark it done again at any time."
        if is_viewer
        else "It can be marked done again at any time."
    )

    if reviewed_by is not None and project_member is not None and reviewed_by.pk == project_member.pk:
        review_title = f"Withdraw your review of {whose} part?"
    else:
        review_title = f"Withdraw {name_of(reviewed_by)}'s review of {whose} part?"
    review_lines = []
    if review_comment:
        review_lines.append("The review's comment goes with it.")
    review_lines.append(
        "The Done mark and any verification stay, and the part can be "
        "reviewed again."
    )

    verify_lines = [
        (credited[0].upper() + credited[1:] + ".")
        if tracks_credit
        else "This project doesn't track CRediT, so only the sign-off is removed."
    ]
    if verify_comment:
        verify_lines.append("The verification's comment goes with it.")
    verify_lines.append(
        "The Done mark and any review stay, and the part can be verified again."
    )

    return {
        "done": {
            "title": f"Mark {whose} part not done?",
            "confirm": "Mark not done",
            "lines": done_lines,
        } if done else None,
        "review": {
            "title": review_title.replace("you's", "your"),
            "confirm": "Withdraw review",
            "lines": review_lines,
        } if reviewed else None,
        "verify": {
            "title": f"Withdraw the verification of {whose} contribution?",
            "confirm": "Withdraw verification",
            "lines": verify_lines,
        } if verified else None,
    }


def _stage_sort_key(parts, stage, *, waiting=None):
    """How the Completion table sorts a person at one stage (``done``,
    ``reviewed`` or ``verified``): once every part is there, by the latest of
    them (epoch seconds, 0 for an older record with no time on it); after
    every timestamp, those partly there; then those waiting on it (a part
    done, for review and verification); then the rest."""
    if all(p[stage] for p in parts):
        times = [p[f"{stage}_at"] for p in parts if p[f"{stage}_at"]]
        return int(max(times).timestamp()) if times else 0
    if any(p[stage] for p in parts):
        return 50000000000
    if waiting is None:
        return 100000000000
    return 100000000000 if any(p[waiting] for p in parts) else 200000000000


def _member_groups(assignee_states):
    """The Completion table's people: each member once, with their parts
    (the original first, then each duplicate) and how many are done,
    reviewed and verified. A member with duplicates shows as one row that
    sums their parts and opens to them; a member with one part shows that
    part as before."""
    groups = {}
    for s in assignee_states:
        group = groups.get(s["member"].pk)
        if group is None:
            group = groups[s["member"].pk] = {
                "member": s["member"],
                "key": str(s["member"].pk),
                "original": s,
                "parts": [],
            }
        group["parts"].append(s)
    for group in groups.values():
        parts = group["parts"]
        group.update(
            part_count=len(parts),
            has_parts=len(parts) > 1,
            done_count=sum(1 for p in parts if p["done"]),
            reviewed_count=sum(1 for p in parts if p["reviewed"]),
            verified_count=sum(1 for p in parts if p["verified"]),
            sort_done=_stage_sort_key(parts, "done"),
            sort_reviewed=_stage_sort_key(parts, "reviewed", waiting="done"),
            sort_verified=_stage_sort_key(parts, "verified", waiting="done"),
        )
        # What the person is due on next: the earliest deadline among their
        # parts not done (each its own, its original's or the task's), shown
        # on their summary row when it is not the task's; Overdue when any
        # part of theirs is late.
        open_parts = [
            p for p in parts if not p["done"] and p["deadline"] is not None
        ]
        nxt = min(open_parts, key=lambda p: p["deadline"]) if open_parts else None
        group.update(
            next_due=nxt,
            next_due_differs=bool(nxt and nxt["deadline_source"] != "task"),
            overdue=any(p["overdue"] for p in parts),
        )
    return list(groups.values())


def _task_status_context(task, *, project_member, is_project_manager, viewer=None):
    """Context for the completion status block (per-assignee done state).

    Each assignee state carries the three verdicts the pane's completion
    matrix shows side by side: ``done`` is the member's own mark on their
    current TaskLog, ``reviewed`` is a reviewer's sign-off on that same
    submission, and ``verified`` is a Lead's check that credits it, each
    named and dated.

    Everything here is derived from the task's *current* assignee and
    reviewer sets, so the matrix follows membership changes on its own: a
    member added to the task gets a row on the next render, one removed loses
    theirs (their TaskLog survives for the audit trail), and a reviewer added
    or removed gains or loses the review buttons with no stored permission to
    migrate.

    ``viewer`` is the signed-in user, whom the Lead's reminder actions never
    count: a Lead is not sent their own reminder.
    """
    # Every part's current entry: each assignee's original and each
    # duplicate (``TaskLog.copy_no``), keyed by (member id, copy_no).
    current = current_parts_of(task.task_logs.all())
    # Every current entry's attachment links, in one query rather than one per
    # row; who gets to see them is decided per row below.
    links_by_log: dict[int, list[str]] = {}
    for log_id, url in TaskAttachment.objects.filter(
        task_log_id__in=[log.pk for log in current.values()]
    ).order_by("task_log_id", "position", "id").values_list("task_log_id", "url"):
        links_by_log.setdefault(log_id, []).append(url)
    assignees = list(task.assigned_members.all())
    # The parts that are the viewer's own -- their membership's, and any
    # team's they are in (``is_own_part``): nobody reviews their own part,
    # a Lead included. One query for the whole table.
    own_part_ids = (
        set(
            ProjectMember.users.through.objects.filter(
                projectmember_id__in=[a.id for a in assignees],
                user_id__in=project_member.users.values("pk"),
            ).values_list("projectmember_id", flat=True)
        ) | {project_member.pk}
        if project_member is not None
        else set()
    )
    # A Lead can review as well as the task's named reviewers, and a Lead can
    # also set or clear anyone's done mark — the two per-member actions they
    # borrow from assignees and reviewers.
    # A task that asks for no review has no Reviewed column at all, so nobody
    # reviews on it — not even a Lead, who would otherwise still see the
    # buttons the endpoint would still honour.
    needs_review = task.needs_review
    viewer_reviews = bool(
        needs_review and (is_project_manager or task.is_reviewer(project_member))
    )
    # Who sees the attachments assignees add to their parts: the task's Leads
    # and its current reviewers, on every row, and each assignee on their own.
    # Read from the live reviewer set, so a reviewer taken off the task stops
    # seeing it on the next render. Independent of needs_review: a reviewer
    # on a task that asks for no review is still someone the Lead named to
    # look at the work.
    viewer_sees_all_attachments = bool(
        is_project_manager or task.is_reviewer(project_member)
    )
    # The reviewers a Lead assigned to each part (``AssigneeReviewer``): a
    # part with any may be reviewed only by them (and Leads); one with none
    # by every reviewer. ``viewer_reviews`` above says whether the viewer
    # reviews on the task at all; each row's ``can_review`` narrows it to
    # the parts they may review.
    part_reviewers = task.part_reviewers_by_part() if needs_review else {}
    task_reviewers = list(task.reviewers.all()) if needs_review else []
    reviewer_by_id = {r.pk: r for r in task_reviewers}
    # A closed task takes no changes from anyone, a Lead included: every
    # action below is off while it stands closed (``_marks_locked``).
    locked = _marks_locked(task)
    can_set_part_reviewers = bool(is_project_manager and needs_review and not locked)
    # Each part's own dates, keyed by (member id, copy_no): a duplicate's
    # date follows its original's own until it has its own
    # (``Task.part_date``).
    date_entries = task.date_entries()
    # Each member's own contribution type, on CRediT projects only: the type
    # means nothing anywhere else. A Lead changes it while the task is open.
    tracks_credit = task.project.tracks_credit
    # Each part's own type, keyed by (member id, copy_no): a duplicate has
    # its own, or follows the task's.
    own_types = (
        {(o.member_id, o.copy_no): o for o in task.assignee_contribution_types.all()}
        if tracks_credit
        else {}
    )
    type_labels = dict(ContributionType.choices)
    can_set_type = bool(is_project_manager and tracks_credit and not locked)
    now = timezone.now()
    # A Lead sets members' own dates while the task is open; a completed
    # task has no dates left to keep.
    can_set_dates = is_project_manager and task.status != TaskStatus.COMPLETED

    def picker(value, zone):
        """A date as the Lead's date picker (datetime-local) takes it, in
        ``zone``."""
        return picker_value(value, zone)

    # One row per part: each assignee's original, then each duplicate a Lead
    # added (``PartDuplicate``), each with its own Done, review and
    # verification, its own dates, reviewers and type -- a duplicate
    # following its original's dates and reviewers until it has its own.
    parts = parts_of(assignees, current)
    member_done: dict[int, bool] = {}
    for member, _copy_no, log in parts:
        member_done[member.pk] = member_done.get(member.pk, True) and bool(
            log is not None and log.status == TaskStatus.COMPLETED
        )
    copies_by_member: dict[int, int] = {}
    for member, _copy_no, _log in parts:
        copies_by_member[member.pk] = copies_by_member.get(member.pk, 0) + 1
    # The record of duplicated parts (``PartDuplicate``): which row made each
    # duplicate, and the requests still waiting on a Lead. Seen by Leads and,
    # for their own part, the assignee.
    duplicate_rows = (
        list(task.part_duplicates.select_related("requested_by", "decided_by"))
        if tracks_credit
        else []
    )
    made_by: dict[tuple[int, int], PartDuplicate] = {}
    pending_by_member: dict[int, PartDuplicate] = {}
    assignee_ids = {m.pk for m in assignees}
    for row in duplicate_rows:
        if row.status == PartDuplicateStatus.APPROVED:
            for n in row.copy_nos or []:
                made_by[(row.member_id, int(n))] = row
        elif row.status == PartDuplicateStatus.PENDING and row.member_id in assignee_ids:
            pending_by_member[row.member_id] = row
    assignee_states = []
    for member, copy_no, log in parts:
        is_duplicate = copy_no > 1
        done = log is not None and log.status == TaskStatus.COMPLETED
        is_viewer = bool(project_member and member.id == project_member.id)
        # Attachments are shown on a part marked done, and only to its audience;
        # everyone else gets empty strings, so the markup has nothing of it
        # to give away — not even that there is any.
        sees_attachments = bool(log is not None and (viewer_sees_all_attachments or is_viewer))
        shown_attachments = sees_attachments and done
        # The part's attachments as the attachments dialog takes them (JSON): its
        # links in order and its one note.
        own_attachments = {
            "links": links_by_log.get(log.pk, []) if log is not None else [],
            "note": log.attachment_note if log is not None else "",
        }
        shown = own_attachments if shown_attachments else {"links": [], "note": ""}
        individual = date_entries.get((member.id, copy_no))
        own_type = own_types.get((member.id, copy_no))
        effective_type = (
            own_type.contribution_type if own_type else task.contribution_type
        )
        own_start = individual.start_date if individual else None
        own_deadline = individual.deadline if individual else None
        # What holds for the part, the zone governing it, and where it comes
        # from: the part's own ("own"), a duplicate's original's
        # ("original"), or the task's ("task").
        effective_start, start_zone, start_source = task.part_date(
            member, "start_date", copy_no, entries=date_entries
        )
        effective_deadline, deadline_zone, deadline_source = task.part_date(
            member, "deadline", copy_no, entries=date_entries
        )
        reviewed = log is not None and log.is_reviewed
        verified = log is not None and log.is_verified
        # A review given before the task was completed stays as it was, and
        # so does the done mark it rests on.
        locked_review = review_locked(task, log)
        # A part marked before the task was completed and left unreviewed
        # takes no review now; one marked after it does. Nor does a verified
        # part: a verified part is frozen (see part_frozen below).
        closed_review = review_closed(task, log) or (verified and not reviewed)
        # A verified part is frozen: its review, attachments and the Lead's
        # settings for it (reviewers, dates, type, the Done mark a Lead
        # sets) stay as they are. Its assignee can still untick Done, which
        # takes the review and verification away; a Lead can withdraw the
        # verification, which unfreezes it.
        part_frozen = verified
        # Who reviews this part: the reviewers a Lead assigned to it, or
        # every reviewer when none were. The viewer reviews it as a Lead,
        # or as a reviewer the part is open to (``Task.may_review_part``).
        assigned_reviewer_ids, reviewers_source = resolve_part_reviewers(
            part_reviewers, member.id, copy_no
        )
        assigned_reviewers = [
            reviewer_by_id[pk]
            for pk in sorted(
                assigned_reviewer_ids,
                key=lambda pk: reviewer_by_id[pk].display_name.lower()
                if pk in reviewer_by_id else "",
            )
            if pk in reviewer_by_id
        ]
        viewer_reviews_part = bool(
            viewer_reviews
            and not part_frozen
            # Nobody reviews their own part, a Lead included.
            and member.id not in own_part_ids
            and (
                is_project_manager
                or not assigned_reviewer_ids
                or (project_member is not None and project_member.pk in assigned_reviewer_ids)
            )
        )
        # Why the viewer cannot review a part waiting on a review, said when
        # they click its Reviewed box: someone else's part to review, or not
        # a reviewer on the task at all. Empty when they can review it, or
        # when there is nothing to review (not done, reviewed, or closed to
        # review on a completed task — which has a notice of its own).
        review_blocked = ""
        if (
            needs_review
            and not viewer_reviews_part
            and log is not None
            and log.status == TaskStatus.COMPLETED
            and not log.is_reviewed
            and not closed_review
            and not locked
        ):
            review_blocked = (
                _OWN_PART_MESSAGE
                if member.id in own_part_ids
                else review_refusal(
                    assignee=member, part_reviewers=assigned_reviewers
                )
            )
        # The person the name stands for: the same user display_name reads
        # (the first by name), whose public profile the name links to. None
        # for a membership with no user.
        profile_user = member.users.order_by("given_name", "family_name").first()
        assignee_states.append(
            {
                "member": member,
                # Which of the member's parts this row is: 1 for the part
                # they were assigned, 2 and up for a duplicate. ``key`` tells
                # the rows apart in the markup (ids, open details).
                "copy_no": copy_no,
                "is_duplicate": is_duplicate,
                "key": f"{member.pk}-{copy_no}" if is_duplicate else str(member.pk),
                "part_label": f"Duplicate {copy_no}" if is_duplicate else "",
                # How many parts the member has, duplicates included.
                "part_count": copies_by_member[member.pk],
                # Whether every part of the member's is marked done.
                "member_done": member_done[member.pk],
                # A Lead removes a duplicate while it is not verified (its
                # credit would otherwise go unexplained) and the task is open.
                "can_remove_copy": bool(
                    is_duplicate
                    and is_project_manager
                    and not locked
                    and not (log is not None and log.is_verified)
                ),
                # A Lead duplicates a member's part from their original's
                # row, on a CRediT project while the task is open.
                "can_duplicate": bool(
                    not is_duplicate
                    and is_project_manager
                    and tracks_credit
                    and not locked
                    and member.pk not in pending_by_member
                ),
                # What the confirmation before Remove duplicate says.
                "remove_prompt": (
                    {
                        "title": f"Remove {member.display_name}'s Duplicate {copy_no}?",
                        "confirm": "Remove duplicate",
                        "lines": [
                            "The part goes from the task, with its Done mark, "
                            "review, attachments and contribution type.",
                            "Comments left on it move to the member's original part.",
                            "Its number is not used again, and the removal stays "
                            "on record in the task's activity and the audit log.",
                        ],
                    }
                    if is_duplicate
                    else None
                ),
                # The PartDuplicate row that made this duplicate, for its
                # audience (Leads, and the assignee): who added it, when, and
                # why. None on an original.
                "duplicate_record": (
                    made_by.get((member.pk, copy_no))
                    if is_duplicate and (is_project_manager or is_viewer)
                    else None
                ),
                # The member's request to duplicate their part, waiting on a
                # Lead: shown to Leads, who decide it, and to the assignee.
                "pending_duplicate": (
                    pending_by_member.get(member.pk)
                    if not is_duplicate and (is_project_manager or is_viewer)
                    else None
                ),
                "profile_url": (
                    reverse("public_profile", kwargs={"pk": profile_user.pk})
                    if profile_user is not None else ""
                ),
                "review_locked": locked_review,
                "review_closed": closed_review,
                # Whether *this viewer* may act on *this row's* review. Open
                # on a completed task only for a part marked after it, and
                # to a reviewer only on a part they may review.
                "can_review": viewer_reviews_part and not closed_review and not locked,
                # Why not, when the viewer cannot (see review_blocked above).
                "review_blocked": review_blocked,
                # Why the review of the viewer's own part can't be withdrawn
                # from its box: shown when they click it.
                "unreview_blocked": (
                    _OWN_REVIEW_WITHDRAW_MESSAGE
                    if (
                        needs_review
                        and not locked
                        and not part_frozen
                        and member.id in own_part_ids
                        and log is not None
                        and log.is_reviewed
                    )
                    else ""
                ),
                # Why a verified part's boxes and settings do nothing, for
                # the viewers who would otherwise act on it: its assignee, the
                # task's reviewers and Leads. Empty for everyone else.
                "verified_blocked": (
                    (
                        _OWN_VERIFIED_PART_MESSAGE
                        if member.id in own_part_ids
                        else _VERIFIED_PART_MESSAGE
                    )
                    if (
                        part_frozen
                        and not locked
                        and (
                            is_project_manager
                            or member.id in own_part_ids
                            or (needs_review and task.is_reviewer(project_member))
                        )
                    )
                    else ""
                ),
                # The reviewers a Lead assigned to this part (empty: any
                # reviewer may review it), and whether the viewer may change
                # them (a Lead, on a task under review).
                "part_reviewers": assigned_reviewers,
                "part_reviewer_ids": [r.pk for r in assigned_reviewers],
                # Whose they are: the part's own ("own"), its original's,
                # which a duplicate follows until it has its own
                # ("original"), or nobody's -- any reviewer ("task").
                "reviewers_source": reviewers_source,
                "part_reviewer_names": ", ".join(
                    r.display_name for r in assigned_reviewers
                ),
                "can_set_part_reviewers": can_set_part_reviewers and not part_frozen,
                # Undoing is narrower than making: a reviewer may withdraw
                # their own verdict and no one else's, while a Lead can clear
                # any of them. A review whose reviewer's membership row was
                # deleted has no owner left to withdraw it, so it too is the
                # Lead's alone.
                "can_unreview": (
                    not locked_review
                    and not locked
                    and not part_frozen
                    # Not on one's own part, a Lead included: the review is
                    # someone else's verdict on it. Unticking one's own Done
                    # undoes it, with the verification (TaskUndoOwnView).
                    and member.id not in own_part_ids
                    # A task that asks for no review offers no review action,
                    # withdrawal included. A verdict already given stays on
                    # show — see show_review below — it just has no buttons
                    # beside it any more.
                    and needs_review
                    and (
                        is_project_manager
                        or (
                            viewer_reviews
                            and log is not None
                            and project_member is not None
                            and log.reviewed_by_id == project_member.pk
                        )
                    )
                ),
                # A Lead sets or clears someone's mark while the task is open.
                "can_mark_done": is_project_manager and not locked and not part_frozen,
                # Verifying is the Lead's alone, on a part marked done; and
                # withdrawing it, while the task is open.
                "can_verify": is_project_manager and done and not verified and not locked,
                "can_unverify": is_project_manager and verified and not locked,
                # The viewer's own row: they tick their own part done (and
                # untick it) from it while the task is open.
                "is_viewer": is_viewer,
                # The assignee's attachments for their part, for the viewers
                # allowed to see them (see viewer_sees_all_attachments above).
                # {links, note}: empty for everyone else, so nothing of it
                # reaches their page.
                "attachments": shown,
                "attachment_count": len(shown["links"]),
                "attachments_updated_at": (
                    log.attachments_updated_at if shown_attachments else None
                ),
                "has_attachments": bool(shown["links"] or shown["note"]),
                # Whether the row offers View attachment: a part marked done
                # with attachments this viewer may see — or Add attachment on
                # the viewer's own done part (switched off once it is signed
                # off).
                "shows_attachments_link": bool(
                    done and (shown["links"] or shown["note"] or is_viewer)
                ),
                # The assignee's own: what pre-fills their attachments dialog,
                # kept from an earlier mark they have since undone.
                "own_attachments": own_attachments if is_viewer else {"links": [], "note": ""},
                # What pre-fills the dialog when a Lead marks this part done
                # for its assignee: what it kept from an earlier mark, so
                # saving does not wipe it. Leads see every part's attachments.
                "mark_attachments": (
                    own_attachments
                    if is_project_manager and not is_viewer and not done
                    else {"links": [], "note": ""}
                ),
                # How many items the dialog lets them add.
                "attachment_limit": MAX_ATTACHMENTS,
                # Whether the viewer may change it: their own part (original
                # or duplicate), done, and not yet reviewed or verified
                # (services.attachments_editable).
                "can_edit_attachments": (
                    is_viewer and not locked and attachments_editable(log)
                ),
                # The entry the review buttons act on. None until the member
                # has one seeded, in which case there is nothing to review.
                "log": log,
                "done": done,
                # Null on entries completed before completed_at existed, so the
                # cell shows the check with no date rather than a wrong one.
                "done_at": log.completed_at if log is not None else None,
                # Who set the mark. Null on entries that recorded no one, and
                # on one whose setter's membership row was deleted outright.
                "done_by": log.completed_by if log is not None else None,
                # A mark the assignee set themselves needs no name beside it —
                # the row already carries theirs. Only a mark set *for* them,
                # by a Lead, has something to add.
                "done_by_self": bool(
                    log is not None and log.completed_by_id == member.id
                ),
                "reviewed": reviewed,
                # Null on a review whose reviewer's membership row was deleted
                # outright; the cell then reports the review without a name.
                "reviewed_by": log.reviewed_by if log is not None else None,
                "reviewed_at": log.reviewed_at if log is not None else None,
                # Marked done and still waiting on a reviewer.
                "awaiting_review": done and not reviewed and not part_frozen,
                "verified": verified,
                # Null on a verification whose Lead's membership row was
                # deleted outright; the cell then reports it without a name.
                "verified_by": log.verified_by if log is not None else None,
                "verified_at": log.verified_at if log is not None else None,
                # Marked done and still waiting on a Lead's verification.
                "awaiting_verification": done and not verified,
                # The member's own deadline, when a Lead set one: it replaces
                # the task's for them alone (``AssigneeDeadline``).
                # The member's own dates, when a Lead set them
                # (``AssigneeDeadline``): each replaces the task's for them
                # alone. ``start_date`` / ``deadline`` are what holds for
                # them, own or the task's.
                "individual": individual,
                "own_start": own_start,
                "own_deadline": own_deadline,
                "start_date": effective_start,
                "deadline": effective_deadline,
                # Where each comes from: "own", "original" (a duplicate
                # following its original's own) or "task".
                "start_source": start_source,
                "deadline_source": deadline_source,
                # For a duplicate's date dialogs: the date each follows
                # while it has none of its own (its original's, else the
                # task's), in epoch milliseconds.
                "follow_start_ms": _epoch_ms(
                    task.part_date(member, "start_date", 1, entries=date_entries)[0]
                ) if is_duplicate else None,
                "follow_deadline_ms": _epoch_ms(
                    task.part_date(member, "deadline", 1, entries=date_entries)[0]
                ) if is_duplicate else None,
                # The zone each of those is shown in: the member's own for
                # an own date, the task's for one they follow.
                "start_tz": start_zone,
                "deadline_tz": deadline_zone,
                # The zone saved with each own date ("" follows the task's),
                # or None when they have no own date of that kind — the
                # dialog then starts on the Lead's system timezone.
                # Why each own date was given ("" when no reason).
                "start_reason": individual.start_reason if own_start else "",
                "deadline_reason": individual.deadline_reason if own_deadline else "",
                "own_start_timezone": individual.start_timezone if own_start else None,
                "own_deadline_timezone": (
                    individual.deadline_timezone if own_deadline else None
                ),
                # Each own date's zone, as "Tokyo (UTC+9)", for the details
                # row.
                "start_zone_label": short_zone_label(start_zone, effective_start),
                "deadline_zone_label": short_zone_label(deadline_zone, effective_deadline),
                # A date not the task's shows under the part's name: its own,
                # or the original's a duplicate follows.
                "start_differs": (
                    start_source != "task"
                    and effective_start is not None
                    and effective_start != task.start_date
                ),
                "deadline_differs": (
                    deadline_source != "task"
                    and effective_deadline is not None
                    and effective_deadline != task.deadline
                ),
                "dates_differ": bool(
                    (own_start is not None and own_start != task.start_date)
                    or (own_deadline is not None and own_deadline != task.deadline)
                    or (
                        own_start is not None
                        and individual.start_timezone
                        and canonical(individual.start_timezone) != canonical(task.timezone)
                    )
                    or (
                        own_deadline is not None
                        and individual.deadline_timezone
                        and canonical(individual.deadline_timezone)
                        != canonical(task.timezone)
                    )
                ),
                "type_differs": bool(
                    own_type and own_type.contribution_type != task.contribution_type
                ),
                # Late on their own deadline: open task, part not done.
                "overdue": bool(
                    effective_deadline is not None
                    and effective_deadline < now
                    and not done
                    and task.status != TaskStatus.COMPLETED
                ),
                # Can a Lead act on the part's dates? On each part's row.
                "can_set_dates": can_set_dates and not part_frozen,
                # Pre-fill the Lead's dialog with the member's own dates
                # only: a date left empty there follows the task's.
                "own_start_input": picker(own_start, start_zone),
                "own_deadline_input": picker(own_deadline, deadline_zone),
                # The type their credit is filed under: their own, when a
                # Lead set one (``AssigneeContributionType``), else the
                # task's. ``own_type`` is the entry, None when they follow
                # the task's.
                "tracks_credit": tracks_credit,
                "own_type": own_type,
                "contribution_type": effective_type,
                "contribution_type_label": type_labels.get(
                    effective_type, effective_type
                ),
                "can_set_type": can_set_type and not part_frozen,
                # The comments left with the review and the verification,
                # for the viewers who may see them (the assignee, the task's
                # reviewers, Leads); empty for everyone else.
                **_comment_state(
                    task=task,
                    log=log,
                    member=member,
                    is_viewer=is_viewer,
                    sees=bool(log is not None and (viewer_sees_all_attachments or is_viewer)),
                    project_member=project_member,
                    is_project_manager=is_project_manager,
                    locked_review=locked_review,
                    needs_review=needs_review,
                    can_review=viewer_reviews_part and not closed_review and not locked,
                    can_verify=is_project_manager and done and not verified and not locked,
                    closed=locked,
                    own_part=member.id in own_part_ids,
                    part_frozen=part_frozen,
                ),
                # What the confirmation before each untick says.
                "withdraw": _withdraw_prompts(
                    member=member,
                    is_viewer=is_viewer,
                    project_member=project_member,
                    done=done,
                    reviewed=reviewed,
                    reviewed_by=log.reviewed_by if log is not None else None,
                    verified=verified,
                    verified_by=log.verified_by if log is not None else None,
                    tracks_credit=tracks_credit,
                    type_label=type_labels.get(effective_type, effective_type),
                    has_attachments=bool(own_attachments["links"] or own_attachments["note"]),
                    review_comment=bool(log is not None and log.review_comment),
                    verify_comment=bool(log is not None and log.verify_comment),
                ),
            }
        )
    # The viewer's own original part: what the action bar's Mark my part
    # done and the attachments dialog act on. Their duplicates are marked
    # from their own rows.
    my_state = next(
        (
            s for s in assignee_states
            if project_member and s["member"].id == project_member.id
            and not s["is_duplicate"]
        ),
        None,
    )
    # One state per member (their original's), for what is about people
    # rather than parts: reminders and the Lead's dates for those not done.
    member_states = [s for s in assignee_states if not s["is_duplicate"]]
    member_groups = _member_groups(assignee_states)
    # The viewer asks for their part to be duplicated ("Request to
    # duplicate") on a CRediT project while the task is open, one request at
    # a time and while they have room for more parts.
    can_request_duplicate = bool(
        my_state is not None
        and tracks_credit
        and not locked
        and my_state["pending_duplicate"] is None
        and copies_left(task, my_state["member"]) > 0
    )
    reminders = _reminder_context(
        task,
        assignee_states=assignee_states,
        project_member=project_member,
        is_project_manager=is_project_manager,
        viewer=viewer,
    )
    # What the Lead's two batch verifications would verify, counted so each
    # item in the Actions menu can say how many and drop out at none.
    verify_done_count = sum(
        1 for s in assignee_states if s["done"] and not s["verified"]
    )
    verify_reviewed_count = sum(
        1 for s in assignee_states if s["done"] and s["reviewed"] and not s["verified"]
    )
    # The Lead's "Extend due date" (for everyone not done) covers these
    # members: any with a part, original or duplicate, not done.
    pending_dates_count = sum(1 for s in member_states if not s["member_done"])
    show_review = needs_review or any(s["reviewed"] for s in assignee_states)
    # Whether the Lead's Actions menu, in the Completion heading, has anything
    # in it. Each item is listed only while it has someone to act on, so with
    # nothing left anywhere the button is left out rather than opening empty.
    has_completion_actions = bool(
        is_project_manager
        and not locked
        and (
            verify_done_count
            or (show_review and verify_reviewed_count)
            or (can_set_dates and pending_dates_count)
            or (
                reminders["can_remind"]
                and (
                    reminders["remind_assignee_count"]
                    or (needs_review and reminders["remind_reviewer_count"])
                )
            )
        )
    )
    return {
        **reminders,
        "task": task,
        "project": task.project,
        "is_project_manager": is_project_manager,
        "assignee_states": assignee_states,
        "member_states": member_states,
        "member_groups": member_groups,
        # Duplicating parts (``apps.tasks.duplicates``): the requests waiting
        # on a Lead, the viewer's own, and the choices the dialogs offer.
        "duplicate_requests": (
            [s["pending_duplicate"] for s in member_states if s["pending_duplicate"]]
            if is_project_manager
            else []
        ),
        "my_duplicate_request": my_state["pending_duplicate"] if my_state else None,
        "can_request_duplicate": can_request_duplicate,
        "can_duplicate": bool(is_project_manager and tracks_credit and not locked),
        "duplicate_type_choices": credit_role_choices() if tracks_credit else [],
        "max_copies_per_request": MAX_COPIES_PER_REQUEST,
        "done_count": sum(1 for s in assignee_states if s["done"]),
        "reviewed_count": sum(1 for s in assignee_states if s["reviewed"]),
        "verified_count": sum(1 for s in assignee_states if s["verified"]),
        "verify_done_count": verify_done_count,
        "verify_reviewed_count": verify_reviewed_count,
        "has_completion_actions": has_completion_actions,
        "assignee_count": len(assignee_states),
        "pending_dates_count": pending_dates_count,
        "can_set_dates": can_set_dates,
        # The Lead's per-member contribution type dialog, on CRediT projects.
        "can_set_type": can_set_type,
        "own_type_count": len(own_types),
        "contribution_type_choices": (
            _member_type_choices(task, own_types.values()) if can_set_type else []
        ),
        "is_assignee": my_state is not None,
        "my_done": bool(my_state and my_state["done"]),
        # The viewer's own row, for the mark-done dialog's pre-fill.
        "my_state": my_state,
        # Whether the viewer reviews on this task at all. The per-row
        # ``can_review`` above is what actually gates the buttons.
        "viewer_reviews": viewer_reviews,
        # The Lead's per-part reviewers dialog, and the task's reviewers it
        # offers to choose from.
        "can_set_part_reviewers": can_set_part_reviewers,
        "part_reviewer_choices": task_reviewers if can_set_part_reviewers else [],
        # A closed task freezes everything on it: every mark, review and
        # verification, for everyone, Leads included, until a Lead re-opens it.
        "marks_locked": locked,
        # Whether review is expected of this task at all — see
        # ``Task.needs_review``. Gates who may review.
        "needs_review": needs_review,
        # Whether to draw the Reviewed column. Wider than needs_review by one
        # case: a verdict already given still shows after the last reviewer
        # comes off the task, because taking someone off the list does not
        # unsay what they signed. There are no buttons in it then — nobody
        # reviews on a task with no reviewers — just the standing record.
        "show_review": show_review,
        # Named in the pane under the matrix, so it is clear who the Reviewed
        # column is waiting on. Read live, like everything else here: a
        # reviewer added or removed shows up on the next render.
        "reviewers": list(task.reviewers.all()),
        # The Next step box above the task (task_next_step.html).
        "next_step": _next_step(
            task,
            assignee_states=assignee_states,
            my_state=my_state,
            is_project_manager=is_project_manager,
            needs_review=needs_review,
            reviewers=task_reviewers,
            project_member=project_member,
        ),
    }


def _name_list(names):
    """``names`` in a sentence, the count kept short: "A", "A and B",
    "A, B and 2 others"."""
    names = list(names)
    if len(names) <= 2:
        return " and ".join(names)
    rest = len(names) - 2
    return f"{names[0]}, {names[1]} and {rest} other{pluralize(rest)}"


def _parts_step(verb, states):
    """A step on other members' parts, the count first: "Verify the part
    marked done by A." / "Verify 5 parts marked done: A, B and 3 others."
    """
    names = _name_list(s["member"].display_name for s in states)
    if len(states) == 1:
        return f"{verb} the part marked done by {names}."
    return f"{verb} {len(states)} parts marked done: {names}."


def _reviewers_phrase(reviewers):
    """Who a part waits on for review: "A", "A or B", "A, B or C", and past
    three "A, B or one of 4 other reviewers" -- every reviewer counted."""
    names = [r.display_name for r in reviewers]
    if not names:
        return "a reviewer"
    if len(names) <= 3:
        return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} or {names[-1]}"
    rest = len(names) - 2
    return f"{names[0]}, {names[1]} or one of {rest} other reviewers"


def _next_step(
    task, *, assignee_states, my_state, is_project_manager, needs_review, reviewers,
    project_member,
):
    """What the task page's Next step box says to the viewer.

    ``{"heading", "steps", "waiting", "summary"}``: ``steps`` lists what is
    waiting on the viewer now, in the order a part moves -- their own part
    to do, parts to review, parts to verify, the task to close. With none,
    ``waiting`` is True and the one step says what the task is waiting on
    instead. ``summary``, for a Lead on an open task, is where every part
    stands ("20 of 30 parts done · 10 waiting for review"), so the whole
    picture is in front of them beside Close Task; empty for everyone else.
    """
    done = [s for s in assignee_states if s["done"]]
    total = len(assignee_states)
    progress = f"{len(done)} of {total} part{pluralize(total)} marked done."

    if task.status == TaskStatus.COMPLETED:
        # Nothing on a closed task changes, for anyone: only comments stay open.
        if is_project_manager:
            text = (
                "This task is closed, so nothing on it can change. Re-open it "
                "to change it or its marks. Comments stay open."
            )
        else:
            text = (
                "This task is closed, so nothing on it can change. A Lead has "
                "to re-open it first. Comments stay open."
            )
        return {"heading": "Task closed", "steps": [text], "waiting": True, "summary": ""}

    summary = ""
    if is_project_manager and total:
        awaiting_review = sum(
            1 for s in assignee_states if needs_review and s["awaiting_review"]
        )
        awaiting_verification = sum(
            1 for s in assignee_states
            if s["awaiting_verification"] and (s["reviewed"] or not needs_review)
        )
        pieces = [f"{len(done)} of {total} part{pluralize(total)} done"]
        if awaiting_review:
            pieces.append(f"{awaiting_review} waiting for review")
        if awaiting_verification:
            pieces.append(f"{awaiting_verification} waiting for verification")
        summary = " · ".join(pieces)

    steps = []
    if my_state and not my_state["done"]:
        steps.append(
            "Your part is overdue. Finish it and tick Done in Completion below."
            if my_state["overdue"]
            else "Finish your part, then tick Done in Completion below."
        )
    # To review: only for a reviewer assigned to the task -- and, on a part
    # a Lead gave its own reviewers, one of those -- as on the Dashboard and
    # the Tasks page (TaskQuerySet.with_waiting_on). A Lead may review any
    # part, but is not asked to unless they are assigned.
    assigned_reviewer = bool(project_member and task.is_reviewer(project_member))
    to_review = [
        s for s in assignee_states
        if needs_review
        and assigned_reviewer
        and s["awaiting_review"]
        and s["can_review"]
        and (not s["part_reviewer_ids"] or project_member.pk in s["part_reviewer_ids"])
    ]
    if to_review:
        steps.append(_parts_step("Review", to_review))
    if is_project_manager:
        to_verify = [
            s for s in assignee_states
            if s["awaiting_verification"] and (s["reviewed"] or not needs_review)
        ]
        if to_verify:
            steps.append(_parts_step("Verify", to_verify))
        # A verified part is frozen, so it waits on no review.
        finished = total and all(s["done"] and s["verified"] for s in assignee_states)
        if finished:
            steps.append("Every part is done and verified. Close the task.")
    if steps:
        return {
            "heading": "Next step" if len(steps) == 1 else "Next steps",
            "steps": steps,
            "waiting": False,
            "summary": summary,
        }

    # Nothing waits on the viewer: say what the task waits on. A Lead has
    # the counts in the summary line, so their sentence leaves them out.
    if not total:
        text = (
            "No one is assigned yet. Edit the task to assign people."
            if is_project_manager
            else "No one is assigned to this task yet."
        )
    elif my_state and needs_review and not my_state["reviewed"]:
        # Nobody reviews their own part, so the viewer is not one of those
        # it waits on, even when they review the task.
        others = [
            r for r in (my_state.get("part_reviewers") or reviewers)
            if not is_own_part(r, project_member)
        ]
        if others:
            text = (
                "Your part is marked done. Waiting for review by "
                f"{_reviewers_phrase(others)}."
            )
        elif is_project_manager:
            text = (
                "Your part is marked done. You can't review your own part: "
                "add another reviewer to the task, or ask another Lead to "
                "review it."
            )
        else:
            text = (
                "Your part is marked done. You can't review your own part, "
                "so it waits for a Lead to review it or add another reviewer."
            )
    elif my_state and not my_state["verified"]:
        text = "Your part is marked done. Waiting for a Lead to verify it."
    elif my_state and len(done) < total:
        text = (
            "Your part is verified. Waiting on the others."
            if summary
            else f"Your part is verified. Waiting on the others: {progress}"
        )
    elif my_state:
        text = "Your part is verified. Waiting for a Lead to close the task."
    elif len(done) < total:
        text = (
            "Nothing is waiting on you. Waiting on the assignees."
            if summary
            else f"Nothing is waiting on you. Waiting on the assignees: {progress}"
        )
    elif needs_review and any(s["awaiting_review"] for s in assignee_states):
        text = "Nothing is waiting on you. Waiting for the reviewers."
    else:
        text = "Nothing is waiting on you. Waiting for a Lead to verify and close the task."
    return {"heading": "Waiting", "steps": [text], "waiting": True, "summary": summary}


def _reminder_context(
    task, *, assignee_states, project_member, is_project_manager, viewer
):
    """The status block's reminders: what the Lead can remind, and who was
    reminded when.

    Adds to each assignee state ``remindable`` (a Lead may remind them now)
    and ``reminders`` (a ``ReminderSummary`` of their reminders to finish
    their part, or None). Returns ``can_remind``, the two counts the Lead's
    "Remind …" buttons show, and ``reviewer_states`` — the task's reviewers,
    each with ``remindable``, ``reminders``, ``is_viewer`` and the names of
    the parts waiting for them.

    The history is the Lead's to see, and each person's own: a row's
    ``reminders`` is None for any other viewer.
    """
    can_remind = bool(is_project_manager and task.status != TaskStatus.COMPLETED)
    exclude = viewer if getattr(viewer, "is_authenticated", False) else None
    assignee_ids = (
        {m.pk for m, _ in remindable_assignees(task, exclude_user=exclude)}
        if can_remind
        else set()
    )
    reviewer_parts = (
        dict(
            (m.pk, parts)
            for m, parts in remindable_reviewers(task, exclude_user=exclude)
        )
        if can_remind
        else {}
    )
    viewer_member_id = project_member.pk if project_member is not None else None
    # Who a reminder now would skip, as reminded too recently (Lead only).
    cooling = {
        kind: (recently_reminded(task, kind) if can_remind else set())
        for kind in (ReminderKind.PART_NOT_DONE, ReminderKind.PART_NOT_REVIEWED)
    }

    def visible(member_id):
        return is_project_manager or member_id == viewer_member_id

    part_history = reminder_history(task, ReminderKind.PART_NOT_DONE)
    for state in assignee_states:
        member_id = state["member"].pk
        state["remindable"] = member_id in assignee_ids
        state["remind_cooling"] = member_id in cooling[ReminderKind.PART_NOT_DONE]
        state["reminders"] = part_history.get(member_id) if visible(member_id) else None

    review_history = reminder_history(task, ReminderKind.PART_NOT_REVIEWED)
    reviewer_states = []
    for reviewer in task.reviewers.all():
        parts = reviewer_parts.get(reviewer.pk, [])
        reviewer_states.append(
            {
                "member": reviewer,
                "is_viewer": reviewer.pk == viewer_member_id,
                "remindable": reviewer.pk in reviewer_parts,
                "remind_cooling": (
                    reviewer.pk in cooling[ReminderKind.PART_NOT_REVIEWED]
                ),
                "waiting_for": [
                    log.assigned_to.name or log.assigned_to.display_name
                    for log in parts
                ],
                "reminders": (
                    review_history.get(reviewer.pk) if visible(reviewer.pk) else None
                ),
            }
        )
    return {
        "can_remind": can_remind,
        "remind_assignee_count": len(assignee_ids),
        "remind_reviewer_count": len(reviewer_parts),
        "reviewer_states": reviewer_states,
        "reminder_cooldown_minutes": settings.REMINDER_COOLDOWN_MINUTES,
        "reminder_note_limit": REMINDER_NOTE_LIMIT,
    }


def _respond_status_block(
    request, task, *, project_member, is_project_manager, notice=""
):
    """Render the status block for HTMX, or redirect to the task for full GETs.

    ``notice`` is a sentence saying what the action came to, shown as a
    message on a full-page post only. In the swap the block itself shows the
    outcome (a reminder's "Reminded … by …" on each row it reached).
    """
    if request.headers.get("HX-Request"):
        # Every caller reaches here having just mutated something, and not all
        # of it lands on this instance: the review rule closes and reopens the
        # task through ``task_log.task``, which is a separate object from the
        # one the view loaded. Re-read before rendering, or the swap shows the
        # state from before the click and the chip lags a click behind.
        task.refresh_from_db()
        pane_mode = request.POST.get("pane_mode") == "1"
        ctx = _task_status_context(
            task,
            project_member=project_member,
            is_project_manager=is_project_manager,
            viewer=request.user,
        )
        ctx["pane_mode"] = pane_mode
        # The due hint swapped out of band speaks to the viewer's own deadline.
        ctx["project_member"] = project_member
        # The side pane sends surface=pane with every request made inside it
        # (an inherited hx-vals on its root), so pieces that are laid out
        # differently there come back in the pane's shape.
        ctx["surface"] = request.POST.get("surface", "")
        # The full task page also sends page=task: its Next step box comes
        # back out of band with the block (task_next_step.html).
        ctx["task_page"] = request.POST.get("page") == "task"
        # A swap response: the chip and the two action-bar buttons sit outside
        # the block on every surface that renders it, so they come back out of
        # band with it. First renders leave this off — the markup around the
        # block already carries them.
        ctx["oob"] = True
        return render(request, "tasks/partials/task_status_block.html", ctx)
    if notice:
        messages.info(request, notice)
    return redirect("tasks:detail", project_pk=task.project_id, pk=task.pk)


class TaskStatusBlockView(LoginRequiredMixin, TaskMemberAccessMixin, View):
    """GET endpoint that re-renders the status block partial (e.g. after edits)."""

    def get(self, request, *args, **kwargs):
        pane_mode = request.GET.get("pane") == "1"
        ctx = _task_status_context(
            self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
            viewer=request.user,
        )
        ctx["pane_mode"] = pane_mode
        ctx["surface"] = request.GET.get("surface", "")  # see _respond_status_block
        ctx["task_page"] = request.GET.get("page") == "task"
        ctx["oob"] = True  # a swap response — see _respond_status_block
        return render(request, "tasks/partials/task_status_block.html", ctx)


class TaskCompleteView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """An assignee marks *their own* part of an INDIVIDUAL-mode task done.

    Refused while the task is closed (``CompletedTaskLockMixin``), like
    every change to it.
    """

    def post(self, request, *args, **kwargs):
        if self.project_member is None:
            return HttpResponseBadRequest("No project membership.")
        if not self.task.assigned_members.filter(pk=self.project_member.pk).exists():
            return HttpResponseForbidden("Only an assignee can mark their part done.")
        copy_no = _posted_copy(request)
        if refusal := _part_refusal(self.task, self.project_member, copy_no):
            return refusal
        # The mark-done dialog sends the attachments fields; a post without them
        # (an older page, a script) marks done and leaves the attachments alone.
        attachments = None
        if AttachmentsForm.present(request.POST):
            form = AttachmentsForm(request.POST)
            if not form.is_valid():
                return HttpResponseBadRequest(form.error_text())
            attachments = form.attachments
        mark_own_done(
            task=self.task, member=self.project_member, attachments=attachments,
            copy_no=copy_no,
        )
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskAttachmentsView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """An assignee sets, changes or clears the attachments on their done part.

    Only on their own part, once it is marked done and until it is reviewed
    or verified (``services.attachments_editable``); after that the assignee
    unticks Done to change it. The post is the whole list
    (``AttachmentsForm``), which replaces what was there; an empty one
    clears it. Like marking, it is refused while the task is closed.

    The attachments are shown to the task's reviewers and Leads — see
    ``_task_status_context`` — and to the assignee themselves.
    """

    def post(self, request, *args, **kwargs):
        if self.project_member is None:
            return HttpResponseBadRequest("No project membership.")
        if not self.task.assigned_members.filter(pk=self.project_member.pk).exists():
            return HttpResponseForbidden("Only the assignee can add attachments for their part.")
        copy_no = _posted_copy(request)
        if refusal := _part_refusal(self.task, self.project_member, copy_no):
            return refusal
        form = AttachmentsForm(request.POST)
        if not form.is_valid():
            return HttpResponseBadRequest(form.error_text())
        log = self.task.task_logs.filter(
            assigned_to=self.project_member, copy_no=copy_no
        ).order_by("-created_at", "-id").first()
        try:
            set_attachments(task_log=log, attachments=form.attachments, actor=self.project_member)
        except AttachmentsLocked as exc:
            return HttpResponseBadRequest(str(exc))
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskUndoOwnView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """An assignee undoes their own INDIVIDUAL-mode completion.

    The review and the verification standing on the mark go with it, along
    with the credit the verification wrote. Refused while the task is
    closed, like :class:`TaskCompleteView`.
    """

    def post(self, request, *args, **kwargs):
        if self.project_member is None:
            return HttpResponseBadRequest("No project membership.")
        if not self.task.assigned_members.filter(pk=self.project_member.pk).exists():
            return HttpResponseForbidden("Only an assignee can undo their mark.")
        copy_no = _posted_copy(request)
        if refusal := _part_refusal(self.task, self.project_member, copy_no):
            return refusal
        reopen_own(task=self.task, member=self.project_member, copy_no=copy_no)
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskCloseView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, TaskMemberAccessMixin, View
):
    """A Project Lead closes the task (finalises Task.status = COMPLETED)."""

    def post(self, request, *args, **kwargs):
        closer = self.project_member or _fallback_member(request.user, self.project)
        close_task(task=self.task, closed_by=closer)
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskReopenView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, TaskMemberAccessMixin, View
):
    """A Project Lead reopens a closed task, clearing all completion state."""

    def post(self, request, *args, **kwargs):
        reopen_task(task=self.task)
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


def _task_activity_context(task, *, is_project_manager):
    """Context for rendering the Activity timeline partial."""
    return {
        "task": task,
        "task_activities": task.activities.select_related("actor", "member"),
        "is_project_manager": is_project_manager,
    }


def _assignee_ids(task) -> set[int]:
    """The ``ProjectMember`` ids currently assigned to ``task``, from the DB."""
    return set(task.assigned_members.values_list("pk", flat=True))


def _reviewer_ids(task) -> set[int]:
    """The ``ProjectMember`` ids currently reviewing ``task``, from the DB."""
    return set(task.reviewers.values_list("pk", flat=True))


def _seed_assignee_logs(task, actor=None) -> bool:
    """Seed a TaskLog (Activity & comments entry) for each assigned member
    that doesn't have one yet.

    Idempotent — keying off existing logs means it can run on create, on
    edit, and on assignee changes without producing duplicates. Returns
    ``True`` when at least one log was created.
    """
    logged_member_ids = set(task.task_logs.values_list("assigned_to_id", flat=True))
    new_members = [
        member
        for member in task.assigned_members.all()
        if member.pk not in logged_member_ids
    ]
    if new_members:
        TaskLog.objects.bulk_create([
            TaskLog(
                task=task,
                assigned_to=member,
                completed_as=(CompletedAs.TEAM if member.name else CompletedAs.INDIVIDUAL),
            )
            for member in new_members
        ])
    return bool(new_members)


class TaskAssignView(
    LoginRequiredMixin,
    ProjectManagerRequiredMixin,
    TaskMemberAccessMixin,
    CompletedTaskLockMixin,
    View,
):
    """Change a task's assignees. Refused while the task stands completed."""

    def post(self, request, *args, **kwargs):
        form = TaskAssignForm(request.POST, project=self.project)
        if not form.is_valid():
            return HttpResponseBadRequest("Invalid assignment data.")
        members = form.cleaned_data.get("assigned_members") or []
        previous_ids = _assignee_ids(self.task)
        self.task.assigned_members.set(members)
        notify_new_assignees(
            [(self.task, _assignee_ids(self.task) - previous_ids)],
            assigned_by=request.user,
        )
        # Ensure every assigned member has an Activity & comments entry. Keying
        # off existing logs makes this idempotent and also backfills members
        # assigned without a log.
        _seed_assignee_logs(self.task, actor=self.project_member)
        # Fallback for when htmx isn't running (e.g. the script failed to
        # load): a native form submit reloads the task page, which renders
        # the full timeline server-side — so seeded threads still appear.
        if not request.headers.get("HX-Request"):
            return redirect(
                "tasks:detail", project_pk=self.project.pk, pk=self.task.pk
            )
        response = render(
            request,
            "tasks/partials/task_assignees.html",
            {"task": self.task, "project": self.project},
        )
        # Tell the page to refresh the Activity & comments timeline so any
        # newly-seeded entries appear without a full reload.
        response["HX-Trigger"] = "assignees-changed"
        return response

    def get(self, request, *args, **kwargs):
        # Direct (non-HTMX) navigation lands here; send users to the task.
        return redirect(
            "tasks:detail", project_pk=self.project.pk, pk=self.task.pk
        )


class TaskActivityView(LoginRequiredMixin, TaskMemberAccessMixin, View):
    """Render the Activity & comments timeline (used for HTMX refreshes)."""

    def get(self, request, *args, **kwargs):
        return render(
            request,
            "tasks/partials/task_log_list.html",
            _task_activity_context(
                self.task, is_project_manager=self.is_project_manager
            ),
        )


class TaskMemberDoneView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """A Lead sets or clears one assignee's done mark from the matrix.

    The assignees' own two actions stay in the pane's top bar; this is the
    Lead borrowing them per row, so they can record a mark for someone who
    finished without clicking, or clear one that was set in error. The entry
    records the Lead as ``completed_by``, so it never reads as the assignee's
    own click.

    Deliberately *not* what Close Task does: closing a task still writes
    no marks on anybody's behalf. This is a separate, explicit, per-person
    action, and like every other mark it closes once the task is completed.

    Keyed by member rather than by TaskLog, unlike its review sibling: a mark
    belongs to a person and ``mark_own_done`` will seed the entry, so this
    still works for an assignee added without one. A review, by contrast, is a
    verdict on a specific submission that must already exist.

    POST ``done=0`` clears the mark; anything else sets it. Setting it goes
    through the attachments dialog, which sends the part's attachments with
    it (``AttachmentsForm``; links and note both optional, so an empty one
    still marks it done). A post without them (an older page, a script)
    marks done and leaves the attachments alone.

    The Lead check is inline rather than ``ProjectManagerRequiredMixin``: that
    mixin declines to resolve a project from a URL carrying ``pk`` plus a
    second key, and would refuse every caller. The sibling log views check the
    same way.
    """

    def post(self, request, *args, **kwargs):
        if not self.is_project_manager:
            return HttpResponseForbidden(
                "Only a Lead can set another member's done mark."
            )
        if _marks_locked(self.task):
            return HttpResponseForbidden(_LOCKED_MESSAGE)
        member = get_object_or_404(
            self.task.assigned_members.all(), pk=kwargs["member_pk"]
        )
        copy_no = _posted_copy(request)
        if refusal := _part_refusal(self.task, member, copy_no):
            return refusal
        # A verified part's Done is its assignee's to take back, not a Lead's.
        if refusal := _verified_part_refusal(self.task, member, copy_no):
            return refusal
        actor = self.project_member or _fallback_member(request.user, self.project)
        if request.POST.get("done") in {"0", "false", "no"}:
            reopen_own(task=self.task, member=member, actor=actor, copy_no=copy_no)
        else:
            attachments = None
            if AttachmentsForm.present(request.POST):
                form = AttachmentsForm(request.POST)
                if not form.is_valid():
                    return HttpResponseBadRequest(form.error_text())
                attachments = form.attachments
            mark_own_done(
                task=self.task, member=member, actor=actor, attachments=attachments,
                copy_no=copy_no,
            )
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


MAX_VERDICT_COMMENT = 2000


def _posted_comment(request):
    """The ``comment`` posted with a review or verification, and an error
    response when it is too long."""
    comment = (request.POST.get("comment") or "").strip()
    if len(comment) > MAX_VERDICT_COMMENT:
        return comment, HttpResponseBadRequest(
            f"Keep comments to {MAX_VERDICT_COMMENT} characters or fewer."
        )
    return comment, None


class TaskLogCommentView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """Change the comments left with a review or a verification, while the
    verdict stands.

    POST ``kind=review`` or ``kind=verify`` with ``comment`` (empty clears it).
    A review's comments are the reviewer's who signed it off, or a Lead's; a
    review locked on a closed task keeps its comments as they are. A
    verification's comments are a Lead's.
    """

    def post(self, request, *args, **kwargs):
        log = get_object_or_404(
            TaskLog.objects.filter(task=self.task), pk=kwargs["log_pk"]
        )
        kind = request.POST.get("kind")
        if kind == "review":
            if not log.is_reviewed:
                return HttpResponseBadRequest("That part has not been reviewed.")
            # The review of one's own part is someone else's verdict on it.
            if _is_viewers_part(request, self.project_member, log):
                return HttpResponseForbidden(
                    "You can't change the review of your own part."
                )
            if log.is_verified:
                return HttpResponseForbidden(_VERIFIED_PART_MESSAGE)
            if not self.is_project_manager and not (
                self.project_member is not None
                and log.reviewed_by_id == self.project_member.pk
            ):
                return HttpResponseForbidden(
                    "Only the reviewer who signed this off, or a Lead, can change "
                    "its comments."
                )
            if review_locked(self.task, log):
                return HttpResponseForbidden(_REVIEW_LOCKED_MESSAGE)
        elif kind == "verify":
            if not self.is_project_manager:
                return HttpResponseForbidden(
                    "Only a Lead can change a verification's comments."
                )
            if not log.is_verified:
                return HttpResponseBadRequest("That part has not been verified.")
        else:
            return HttpResponseBadRequest("Choose the review or the verification.")
        comment, error = _posted_comment(request)
        if error:
            return error
        actor = self.project_member or _fallback_member(request.user, self.project)
        set_verdict_comment(task_log=log, kind=kind, comment=comment, actor=actor)
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskLogReviewView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """A task reviewer marks one assignee's submission reviewed, or undoes it.

    Permission is read from the task's live ``reviewers`` set (plus the Lead
    privilege) on every request, so adding or removing a reviewer takes effect
    at once and a member removed from the project loses the action with their
    membership.

    On a completed task, a part marked done after it was completed can be
    reviewed, and that review withdrawn. A part already marked when the task
    was completed stays as it stood until a Lead reopens the task: unreviewed
    it takes no review (``services.review_closed``), reviewed it cannot be
    withdrawn (``services.review_locked``). Neither direction
    opens at all on a task that asks for no review: the Reviewed column is not
    drawn there, so the endpoint behind it should not answer either.
    Withdrawing is also narrower in who may: a reviewer may take back their
    own verdict and no one else's, while a Lead can clear any review on the
    task.

    POST ``reviewed=0`` withdraws the review; anything else records one.
    """

    def post(self, request, *args, **kwargs):
        log = get_object_or_404(
            TaskLog.objects.filter(task=self.task), pk=kwargs["log_pk"]
        )
        if not self.task.needs_review:
            return HttpResponseForbidden(
                "This task doesn't require review. Turn on Require review and "
                "name a reviewer first."
            )
        if not (self.is_project_manager or self.task.is_reviewer(self.project_member)):
            return HttpResponseForbidden(
                "Only a reviewer on this task can review submissions."
            )
        if request.POST.get("reviewed") in {"0", "false", "no"}:
            # Withdrawing stays open to whoever gave the review, even if a
            # Lead has since assigned the part to other reviewers: those
            # decide who reviews next, not whether a verdict can be taken
            # back.
            # Nobody withdraws the review of their own part, a Lead
            # included: they untick their own Done instead, which undoes it.
            if _is_viewers_part(request, self.project_member, log):
                return HttpResponseForbidden(_OWN_REVIEW_WITHDRAW_MESSAGE)
            # A verified part's review stays as it is.
            if log.is_verified:
                return HttpResponseForbidden(_VERIFIED_PART_MESSAGE)
            if not self.is_project_manager and not (
                self.project_member is not None
                and log.reviewed_by_id == self.project_member.pk
            ):
                return HttpResponseForbidden(
                    "Only the reviewer who signed this off, or a Lead, can "
                    "withdraw it."
                )
            if review_locked(self.task, log):
                return HttpResponseForbidden(_REVIEW_LOCKED_MESSAGE)
            clear_review(task_log=log, cleared_by=self.project_member)
        else:
            if not log.is_reviewable:
                return HttpResponseBadRequest(
                    "That assignee has not marked their part done yet."
                )
            if review_closed(self.task, log):
                return HttpResponseForbidden(_REVIEW_CLOSED_MESSAGE)
            # A verified part takes no review.
            if log.is_verified:
                return HttpResponseForbidden(_VERIFIED_PART_MESSAGE)
            # Nobody reviews their own part, a Lead included.
            if _is_viewers_part(request, self.project_member, log):
                return HttpResponseForbidden(_OWN_PART_MESSAGE)
            # A part a Lead assigned reviewers to is theirs to review.
            if not self.task.may_review_part(
                self.project_member, log.assigned_to_id,
                copy_no=log.copy_no, is_lead=self.is_project_manager,
            ):
                return HttpResponseForbidden(
                    review_refusal(
                        assignee=log.assigned_to,
                        part_reviewers=sorted(
                            self.task.reviewers.filter(
                                pk__in=self.task.part_reviewer_ids(
                                    log.assigned_to_id, log.copy_no
                                )
                            ),
                            key=lambda r: r.display_name.lower(),
                        ),
                    )
                )
            # Reviewing someone who has since been taken off the task would
            # write a verdict the matrix no longer has a row for.
            if not self.task.assigned_members.filter(pk=log.assigned_to_id).exists():
                return HttpResponseBadRequest(
                    "That member is no longer assigned to this task."
                )
            comment, error = _posted_comment(request)
            if error:
                return error
            reviewer = self.project_member or _fallback_member(
                request.user, self.project
            )
            mark_reviewed(task_log=log, reviewer=reviewer, comment=comment)

        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskLogVerifyView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """A Lead verifies one member's contribution, or withdraws that.

    Verifying is what credits the member (``services.verify_part``). It is
    refused while the task is closed, and asks for the part to be marked
    done but not reviewed: a Lead may verify a part the reviewers
    have not reached.

    POST ``verified=0`` withdraws the verification; anything else records
    one. The Lead check is inline, as on the sibling log views.
    """

    def post(self, request, *args, **kwargs):
        log = get_object_or_404(
            TaskLog.objects.filter(task=self.task), pk=kwargs["log_pk"]
        )
        if not self.is_project_manager:
            return HttpResponseForbidden(
                "Only a Lead can verify a member's contribution."
            )
        actor = self.project_member or _fallback_member(request.user, self.project)
        if request.POST.get("verified") in {"0", "false", "no"}:
            unverify_part(task_log=log, actor=actor)
        else:
            if log.status != TaskStatus.COMPLETED:
                return HttpResponseBadRequest(
                    "That assignee has not marked their part done yet."
                )
            if not self.task.assigned_members.filter(pk=log.assigned_to_id).exists():
                return HttpResponseBadRequest(
                    "That member is no longer assigned to this task."
                )
            # Only the part's current entry carries its state; an older one
            # is history, and crediting it would skip what came after. Each
            # of a member's parts -- the original and every duplicate -- has
            # its own current entry.
            current = (
                self.task.task_logs.filter(
                    assigned_to_id=log.assigned_to_id, copy_no=log.copy_no
                )
                .order_by("-created_at", "-pk")
                .first()
            )
            if current is None or current.pk != log.pk:
                return HttpResponseBadRequest(
                    "That entry is no longer the member's current one."
                )
            comment, error = _posted_comment(request)
            if error:
                return error
            verify_part(task_log=log, lead=actor, comment=comment)
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskVerifyBatchView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """A Lead verifies several contributions at once.

    POST ``scope=done`` verifies every part marked done; ``scope=reviewed``
    every part marked done and reviewed. Parts already verified are skipped,
    so the action is safe to repeat. See ``services.verify_parts``.
    """

    def post(self, request, *args, **kwargs):
        if not self.is_project_manager:
            return HttpResponseForbidden(
                "Only a Lead can verify members' contributions."
            )
        scope = request.POST.get("scope")
        if scope not in VerifyScope.ALL:
            return HttpResponseBadRequest("Choose which parts to verify.")
        lead = self.project_member or _fallback_member(request.user, self.project)
        verify_parts(task=self.task, lead=lead, scope=scope)
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskRemindView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """A Lead reminds assignees not done, or reviewers, in-app and by email.

    POST ``audience=assignees`` reminds assignees who have not marked their
    part done; ``audience=reviewers`` the task's reviewers, while parts marked
    done wait for a review. ``members`` names who (at least one), and
    ``scope=all`` says the Lead sent it to everyone the reminder could reach,
    which is recorded as such when ``members`` still covers them all.
    ``note`` is an optional message sent with it. See
    ``apps.reminders.services.send_reminders``; nobody is reminded on a
    completed task.
    """

    AUDIENCES = {
        "assignees": ReminderKind.PART_NOT_DONE,
        "reviewers": ReminderKind.PART_NOT_REVIEWED,
    }

    def post(self, request, *args, **kwargs):
        if not self.is_project_manager:
            return HttpResponseForbidden("Only a Lead can send reminders.")
        kind = self.AUDIENCES.get(request.POST.get("audience"))
        if kind is None:
            return HttpResponseBadRequest("Choose whom to remind.")
        if self.task.status == TaskStatus.COMPLETED:
            return HttpResponseBadRequest(
                "This task is completed, so there is no one to remind."
            )
        note = (request.POST.get("note") or "").strip()
        if len(note) > REMINDER_NOTE_LIMIT:
            return HttpResponseBadRequest(
                f"Keep the note to {REMINDER_NOTE_LIMIT} characters or fewer."
            )
        member_ids = set()
        for value in request.POST.getlist("members"):
            try:
                member_ids.add(int(value))
            except (TypeError, ValueError):
                continue
        if not member_ids:
            return HttpResponseBadRequest("Choose at least one person to remind.")

        lead = self.project_member or _fallback_member(request.user, self.project)
        if request.POST.get("scope") == "all":
            # Everyone the reminder could reach, unless the Lead unticked some.
            everyone = {
                m.pk
                for m, _ in (
                    remindable_assignees(self.task, exclude_user=request.user)
                    if kind == ReminderKind.PART_NOT_DONE
                    else remindable_reviewers(self.task, exclude_user=request.user)
                )
            }
            if everyone and everyone <= member_ids:
                member_ids = None
        outcome = send_reminders(
            self.task,
            kind=kind,
            sent_by=lead,
            sent_by_user=request.user,
            member_ids=member_ids,
            note=note,
        )
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
            notice=_reminder_notice(outcome),
        )


def _names(members) -> str:
    """"Bea", "Bea and Sam", "Bea, Sam and Kai"."""
    names = [m.name or m.display_name for m in members]
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _reminder_notice(outcome) -> str:
    """What a reminder came to, in a sentence or two."""
    parts = []
    if outcome.reminded:
        parts.append(f"Reminder sent to {_names(outcome.reminded)}.")
    if outcome.cooling_down:
        minutes = settings.REMINDER_COOLDOWN_MINUTES
        were = "was" if len(outcome.cooling_down) == 1 else "were"
        parts.append(
            f"{_names(outcome.cooling_down)} {were} reminded less than "
            f"{minutes} minutes ago, so not again."
        )
    if not parts:
        parts.append("No reminder sent: there was no one left to remind.")
    return " ".join(parts)


class TaskMemberDatesView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """A Lead sets or removes members' own start dates and deadlines.

    POST ``member=<id>`` with ``start_date`` and/or ``deadline`` (and an
    optional ``reason``) sets that assignee's own dates; a date left empty
    follows the task's, and both empty removes them. ``action=clear`` removes
    them outright. POST ``scope=pending`` with either date gives it to every
    assignee who has not marked their part done; a date left empty is left
    as each member has it. Each date may be earlier or later than the
    task's, which still holds for the task and everyone else.

    POST ``member=<id>`` with ``field=start_date`` or ``field=deadline`` is
    the start date or due date dialog: one ``date`` with its own
    ``timezone`` (``forms.AssigneeDateForm``), leaving the member's other own
    date and its zone as they are. With ``action=clear`` it removes that one
    date.

    Refused on a completed task: there are no dates left to keep.
    """

    def post(self, request, *args, **kwargs):
        if not self.is_project_manager:
            return HttpResponseForbidden(
                "Only a Lead can change a member's dates."
            )
        if self.task.status == TaskStatus.COMPLETED:
            return HttpResponseForbidden(
                "This task is closed. Re-open it before changing anyone's "
                "dates."
            )
        lead = self.project_member or _fallback_member(request.user, self.project)
        scope = "pending" if request.POST.get("scope") == "pending" else "member"
        member = current = None
        if scope == "member":
            member = self.task.assigned_members.filter(
                pk=request.POST.get("member") or 0
            ).first()
            if member is None:
                return HttpResponseBadRequest(
                    "That member is not assigned to this task."
                )
            # Which of their parts: the original (1) or a duplicate.
            copy_no = _posted_copy(request)
            if refusal := _part_refusal(self.task, member, copy_no):
                return refusal
            if refusal := _verified_part_refusal(self.task, member, copy_no):
                return refusal
            field = request.POST.get("field") or ""
            if field and field not in AssigneeDateForm.LABELS:
                return HttpResponseBadRequest("Choose the start date or the deadline.")
            if request.POST.get("action") == "clear":
                if field:
                    # Remove one own date; the other, and its zone, stay.
                    set_member_dates(
                        task=self.task, member=member, lead=lead, copy_no=copy_no,
                        **{field: None},
                    )
                else:
                    clear_member_dates(
                        task=self.task, member=member, actor=lead, copy_no=copy_no
                    )
                return _respond_status_block(
                    request, self.task,
                    project_member=self.project_member,
                    is_project_manager=self.is_project_manager,
                )
            current = self.task.assignee_deadlines.filter(
                member=member, copy_no=copy_no
            ).first()
            if field:
                return self._set_one_date(
                    request, member, current, field, lead, copy_no=copy_no
                )
            if copy_no != 1:
                # A duplicate's dates are set one at a time.
                return HttpResponseBadRequest("Choose the start date or the deadline.")
        pending = ()
        if scope == "pending":
            own = {
                d.member_id: d
                for d in self.task.assignee_deadlines.all()
                if d.copy_no == 1
            }
            pending = [(m, own.get(m.id)) for m in pending_members(self.task)]
        form = AssigneeDatesForm(
            request.POST, task=self.task, scope=scope, current=current,
            pending=pending, member=member,
        )
        if not form.is_valid():
            return HttpResponseBadRequest(
                " ".join(str(e) for errors in form.errors.values() for e in errors)
            )
        start_date = form.cleaned_data["start_date"]
        deadline = form.cleaned_data["deadline"]
        zone = form.cleaned_data["timezone"]
        reason = form.cleaned_data["reason"]
        if scope == "pending":
            if not set_pending_dates(
                task=self.task,
                lead=lead,
                start_date=UNSET if start_date is None else start_date,
                deadline=UNSET if deadline is None else deadline,
                timezone=zone,
                reason=reason or None,
            ):
                return HttpResponseBadRequest(
                    "Every assignee has already marked their part done."
                )
        else:
            set_member_dates(
                task=self.task, member=member, lead=lead,
                start_date=start_date, deadline=deadline, timezone=zone,
                reason=reason,
            )
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


    def _set_one_date(self, request, member, current, field, lead, *, copy_no=1):
        """The Change start date / Change due date dialogs: one own date,
        with a zone of its own (``forms.AssigneeDateForm``), for the
        member's part ``copy_no``. A duplicate's date left at, or emptied
        to, its original's follows it."""
        follows = None
        if copy_no != 1:
            entries = self.task.date_entries()
            follows = {
                name: self.task.part_date(member, name, 1, entries=entries)
                for name in ("start_date", "deadline")
            }
        form = AssigneeDateForm(
            request.POST, task=self.task, field=field, current=current, member=member,
            follows=follows,
        )
        if not form.is_valid():
            return HttpResponseBadRequest(
                " ".join(str(e) for errors in form.errors.values() for e in errors)
            )
        zone_field = AssigneeDeadline.ZONE_FIELDS[field]
        set_member_dates(
            task=self.task, member=member, lead=lead,
            **{
                field: form.cleaned_data["date"],
                zone_field: form.cleaned_data["timezone"],
                AssigneeDeadline.REASON_FIELDS[field]: form.cleaned_data["reason"],
            },
            copy_no=copy_no,
        )
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


def _member_type_choices(task, own_types) -> list[tuple[str, str]]:
    """The types a Lead can give one member: the CRediT roles plus "Other",
    and any type the task or a member already has, so opening the dialog
    never quietly rewrites a legacy one."""
    choices = credit_role_choices(task.contribution_type)
    values = {value for value, _label in choices}
    labels = dict(ContributionType.choices)
    for value in [ContributionType.OTHER, *(o.contribution_type for o in own_types)]:
        if value not in values and value in labels:
            choices.append((value, labels[value]))
            values.add(value)
    return choices


class TaskMemberContributionTypeView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """A Lead gives one assignee's part its own contribution type, or puts it
    back on the task's.

    POST ``member=<id>`` (and ``copy=<n>`` for a duplicate; 1, the original,
    when left out) with ``contribution_type=<value>`` sets that part's own
    type; an empty ``contribution_type`` or ``action=clear``
    removes it, so the task's type applies to them again. Credit already
    verified for them moves with the change (see
    ``services.set_member_contribution_type``).

    Refused while the task is closed, like every change to it. Only on
    projects tracking contributions as CRediT.
    """

    def post(self, request, *args, **kwargs):
        if not self.is_project_manager:
            return HttpResponseForbidden(
                "Only a Lead can change a member's contribution type."
            )
        if not self.project.tracks_credit:
            return HttpResponseBadRequest(
                "This project does not track contributions as CRediT."
            )
        member = self.task.assigned_members.filter(
            pk=request.POST.get("member") or 0
        ).first()
        if member is None:
            return HttpResponseBadRequest("That member is not assigned to this task.")
        # Which of their parts: the original, or one duplicate, each with a
        # type of its own.
        copy_no = _posted_copy(request)
        if refusal := _part_refusal(self.task, member, copy_no):
            return refusal
        if refusal := _verified_part_refusal(self.task, member, copy_no):
            return refusal
        value = (request.POST.get("contribution_type") or "").strip()
        if request.POST.get("action") == "clear":
            value = ""
        if value:
            current = self.task.assignee_contribution_types.filter(
                member=member, copy_no=copy_no
            ).first()
            allowed = {
                v for v, _label in _member_type_choices(
                    self.task, [current] if current else []
                )
            }
            if value not in allowed:
                return HttpResponseBadRequest("Choose a valid contribution type.")
        lead = self.project_member or _fallback_member(request.user, self.project)
        set_member_contribution_type(
            task=self.task, member=member, lead=lead,
            contribution_type=value or None, copy_no=copy_no,
        )
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskPartDuplicateView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """A Lead duplicates one assignee's part: "Duplicate task for assignee".

    POST ``copies`` (1 to ``MAX_COPIES_PER_REQUEST``), an optional
    ``contribution_type`` the new parts are credited under (empty: the
    task's), an optional ``deadline_0`` / ``deadline_1`` due date for them
    (day and time, in the task's zone; empty: they follow the original's)
    and an optional ``note`` to the assignee. Each new part is marked
    done, reviewed and verified on its own, and earns its own credit
    (``apps.tasks.duplicates.duplicate_part``). Only on CRediT projects, and
    refused while the task is closed.
    """

    def post(self, request, *args, **kwargs):
        if not self.is_project_manager:
            return HttpResponseForbidden("Only a Lead can duplicate a member's part.")
        member = get_object_or_404(
            self.task.assigned_members.all(), pk=kwargs["member_pk"]
        )
        lead = self.project_member or _fallback_member(request.user, self.project)
        due = DuplicateDueForm(request.POST, task=self.task)
        if not due.is_valid():
            return HttpResponseBadRequest("Enter a valid due date, or leave it empty.")
        try:
            duplicate_part(
                task=self.task,
                member=member,
                lead=lead,
                copies=request.POST.get("copies") or 1,
                contribution_type=request.POST.get("contribution_type") or "",
                note=request.POST.get("note") or "",
                deadline=due.cleaned_data["deadline"],
            )
        except DuplicateRefused as exc:
            return HttpResponseBadRequest(str(exc))
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskPartRemoveView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """A Lead removes one of an assignee's duplicate parts.

    Never the original, and not while the duplicate is verified: the Lead
    withdraws the verification first (``duplicates.remove_part_copy``).
    """

    def post(self, request, *args, **kwargs):
        if not self.is_project_manager:
            return HttpResponseForbidden("Only a Lead can remove a duplicate part.")
        member = get_object_or_404(
            self.task.assigned_members.all(), pk=kwargs["member_pk"]
        )
        lead = self.project_member or _fallback_member(request.user, self.project)
        try:
            remove_part_copy(
                task=self.task, member=member, copy_no=kwargs["copy_no"], lead=lead
            )
        except DuplicateRefused as exc:
            return HttpResponseBadRequest(str(exc))
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskDuplicateRequestView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """An assignee asks a Lead to duplicate their part: "Request to duplicate".

    POST ``copies``, a ``reason`` (required) and an optional proposed
    ``contribution_type``; or ``action=cancel`` to withdraw their pending
    request. The request waits in the task's Completion section for a Lead
    (``TaskDuplicateDecideView``).
    """

    def post(self, request, *args, **kwargs):
        member = self.project_member
        if member is None or not self.task.assigned_members.filter(pk=member.pk).exists():
            return HttpResponseForbidden(
                "Only an assignee can ask for their part to be duplicated."
            )
        if request.POST.get("action") == "cancel":
            pending = pending_duplicate_request(self.task, member)
            if pending is not None:
                cancel_duplicate_request(record=pending, actor=member)
        else:
            try:
                request_duplicate(
                    task=self.task,
                    member=member,
                    requested_by=member,
                    copies=request.POST.get("copies") or 1,
                    reason=request.POST.get("reason") or "",
                    proposed_type=request.POST.get("contribution_type") or "",
                )
            except DuplicateRefused as exc:
                return HttpResponseBadRequest(str(exc))
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskDuplicateDecideView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """A Lead approves or declines an assignee's request to duplicate a part.

    POST ``decision=approve`` with ``copies`` and ``contribution_type`` (as
    the assignee asked, or changed), or ``decision=decline``; either with an
    optional ``note`` the assignee is sent.
    """

    def post(self, request, *args, **kwargs):
        if not self.is_project_manager:
            return HttpResponseForbidden("Only a Lead can decide on a request.")
        record = get_object_or_404(
            PartDuplicate.objects.filter(task=self.task), pk=kwargs["request_pk"]
        )
        decision = request.POST.get("decision")
        if decision not in {"approve", "decline"}:
            return HttpResponseBadRequest("Approve or decline the request.")
        lead = self.project_member or _fallback_member(request.user, self.project)
        due = DuplicateDueForm(request.POST, task=self.task)
        if not due.is_valid():
            return HttpResponseBadRequest("Enter a valid due date, or leave it empty.")
        try:
            decide_duplicate_request(
                record=record,
                lead=lead,
                approve=decision == "approve",
                copies=request.POST.get("copies") or None,
                contribution_type=request.POST.get("contribution_type", None),
                note=request.POST.get("note") or "",
                deadline=due.cleaned_data["deadline"] if decision == "approve" else None,
            )
        except DuplicateRefused as exc:
            return HttpResponseBadRequest(str(exc))
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskMemberReviewersView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """A Lead assigns reviewers to one assignee's part, or opens it to every
    reviewer again.

    POST ``member=<id>`` with one ``reviewers=<id>`` per reviewer assigns
    them; no ``reviewers`` or ``action=clear`` removes the assignment, so any
    of the task's reviewers may review the part again. The reviewers must be
    reviewers on the task (``services.set_part_reviewers``).

    Only on a task under review, and refused while it is closed.
    """

    def post(self, request, *args, **kwargs):
        if not self.is_project_manager:
            return HttpResponseForbidden(
                "Only a Lead can assign reviewers to a part."
            )
        if not self.task.needs_review:
            return HttpResponseBadRequest(
                "This task doesn't require review. Turn on Require review and "
                "name a reviewer first."
            )
        member = self.task.assigned_members.filter(
            pk=request.POST.get("member") or 0
        ).first()
        if member is None:
            return HttpResponseBadRequest("That member is not assigned to this task.")
        # Which of their parts: the original (1) or a duplicate.
        copy_no = _posted_copy(request)
        if refusal := _part_refusal(self.task, member, copy_no):
            return refusal
        if refusal := _verified_part_refusal(self.task, member, copy_no):
            return refusal
        ids = []
        if request.POST.get("action") != "clear":
            try:
                ids = {int(v) for v in request.POST.getlist("reviewers") if v}
            except ValueError:
                return HttpResponseBadRequest("Choose reviewers from the task's reviewers.")
        reviewers = list(self.task.reviewers.filter(pk__in=ids))
        if len(reviewers) != len(ids):
            return HttpResponseBadRequest("Choose reviewers from the task's reviewers.")
        lead = self.project_member or _fallback_member(request.user, self.project)
        try:
            set_part_reviewers(
                task=self.task, member=member, reviewers=reviewers,
                lead=lead, assigned_by=request.user, copy_no=copy_no,
            )
        except PartReviewersInvalid as exc:
            return HttpResponseBadRequest(str(exc))
        return _respond_status_block(
            request, self.task,
            project_member=self.project_member,
            is_project_manager=self.is_project_manager,
        )


class TaskLogApproveView(
    LoginRequiredMixin, TaskMemberAccessMixin, CompletedTaskLockMixin, View
):
    """Project-manager only: approve / reject a TaskLog completion entry."""

    def post(self, request, *args, **kwargs):
        log = get_object_or_404(
            TaskLog.objects.filter(task=self.task), pk=kwargs["log_pk"]
        )
        if not self.is_project_manager:
            return HttpResponse(status=403)
        raw = request.POST.get("approved")
        if raw in {"true", "1", "yes"}:
            approved: bool | None = True
        elif raw in {"false", "0", "no"}:
            approved = False
        else:
            approved = None
        approve_completion(task_log=log, approved=approved, verifier_user=request.user)
        return render(
            request,
            "tasks/task_log_item.html",
            {
                "log": log,
                "task": self.task,
                "project": self.project,
                "is_project_manager": self.is_project_manager,
                "comment_form": CommentForm(),
            },
        )


# ---------------------------------------------------------------------------
# Kanban column management
# ---------------------------------------------------------------------------


class BoardColumnListView(LoginRequiredMixin, ProjectContextMixin, TemplateView):
    template_name = "tasks/board_columns.html"

    def get_template_names(self):
        if self.request.headers.get("HX-Request"):
            return ["tasks/partials/board_columns_modal.html"]
        return super().get_template_names()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["columns"] = KanbanBoard.objects.filter(project=self.project)
        context["form"] = KanbanBoardForm()
        return context


class BoardColumnCreateView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, ProjectContextMixin, View
):
    def post(self, request, *args, **kwargs):
        form = KanbanBoardForm(request.POST)
        if not form.is_valid():
            return HttpResponseBadRequest("Invalid column data.")
        max_order = KanbanBoard.objects.filter(project=self.project).aggregate(
            m=Max("container_order")
        )["m"]
        column: KanbanBoard = form.save(commit=False)
        column.project = self.project
        column.container_order = 0 if max_order is None else max_order + 1
        column.save()
        return render(
            request,
            "tasks/partials/kanban_column_header.html",
            {"column": column, "project": self.project, "is_project_manager": True},
        )


class BoardColumnUpdateView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, ProjectContextMixin, View
):
    def get(self, request, *args, **kwargs):
        column = get_object_or_404(
            KanbanBoard, pk=kwargs["pk"], project=self.project
        )
        form = KanbanBoardForm(instance=column)
        return render(
            request,
            "tasks/partials/kanban_column_edit.html",
            {"column": column, "form": form, "project": self.project},
        )

    def post(self, request, *args, **kwargs):
        column = get_object_or_404(
            KanbanBoard, pk=kwargs["pk"], project=self.project
        )
        form = KanbanBoardForm(request.POST, instance=column)
        if not form.is_valid():
            return HttpResponseBadRequest("Invalid column data.")
        form.save()
        return render(
            request,
            "tasks/partials/kanban_column_header.html",
            {"column": column, "project": self.project, "is_project_manager": True},
        )


class BoardColumnReorderView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, ProjectContextMixin, View
):
    """Persist a new ordering for this project's kanban columns."""

    def post(self, request, *args, **kwargs):
        try:
            ids = [int(x) for x in request.POST.getlist("order")]
        except (TypeError, ValueError):
            return HttpResponseBadRequest("Invalid order payload.")
        existing_ids = set(
            KanbanBoard.objects.filter(project=self.project).values_list(
                "id", flat=True
            )
        )
        if set(ids) != existing_ids or len(ids) != len(existing_ids):
            return HttpResponseBadRequest(
                "Order must include every column exactly once."
            )
        with transaction.atomic():
            for idx, col_id in enumerate(ids):
                KanbanBoard.objects.filter(pk=col_id, project=self.project).update(
                    container_order=idx
                )
        return HttpResponse(status=204)


class BoardColumnDeleteView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, ProjectContextMixin, View
):
    def post(self, request, *args, **kwargs):
        column = get_object_or_404(
            KanbanBoard, pk=kwargs["pk"], project=self.project
        )
        if column.tasks.exists():
            return HttpResponseBadRequest(
                "Cannot delete a column that still contains tasks. "
                "Move or delete its tasks first."
            )
        column.delete()
        # Empty 200 (not 204) so htmx swaps and the row is removed.
        return HttpResponse("")


# ---------------------------------------------------------------------------
# Milestones
# ---------------------------------------------------------------------------


class MilestoneListView(LoginRequiredMixin, ProjectContextMixin, ListView):
    template_name = "tasks/milestone_list.html"
    context_object_name = "milestones"

    def get_queryset(self):
        return Milestone.objects.filter(project=self.project).prefetch_related("tasks")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["form"] = MilestoneForm()
        return context


class MilestoneCreateView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, ProjectContextMixin, View
):
    def post(self, request, *args, **kwargs):
        form = MilestoneForm(request.POST)
        if not form.is_valid():
            return render(
                request,
                "tasks/milestone_form.html",
                {"form": form, "project": self.project, "form_title": "New milestone"},
                status=400,
            )
        milestone: Milestone = form.save(commit=False)
        milestone.project = self.project
        milestone.save()
        return render(
            request,
            "tasks/partials/milestone_item.html",
            {"milestone": milestone, "project": self.project, "is_project_manager": True},
        )


class MilestoneUpdateView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, ProjectContextMixin, View
):
    def get(self, request, *args, **kwargs):
        milestone = get_object_or_404(
            Milestone, pk=kwargs["pk"], project=self.project
        )
        form = MilestoneForm(instance=milestone)
        return render(
            request,
            "tasks/milestone_form.html",
            {
                "form": form,
                "project": self.project,
                "milestone": milestone,
                "form_title": f"Edit milestone: {milestone.name}",
                "form_action": reverse(
                    "tasks:milestone_update",
                    kwargs={"project_pk": self.project.pk, "pk": milestone.pk},
                ),
            },
        )

    def post(self, request, *args, **kwargs):
        milestone = get_object_or_404(
            Milestone, pk=kwargs["pk"], project=self.project
        )
        form = MilestoneForm(request.POST, instance=milestone)
        if not form.is_valid():
            return render(
                request,
                "tasks/milestone_form.html",
                {
                    "form": form,
                    "project": self.project,
                    "milestone": milestone,
                    "form_title": f"Edit milestone: {milestone.name}",
                },
                status=400,
            )
        form.save()
        return render(
            request,
            "tasks/partials/milestone_item.html",
            {"milestone": milestone, "project": self.project, "is_project_manager": True},
        )


class MilestoneDeleteView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, ProjectContextMixin, View
):
    def post(self, request, *args, **kwargs):
        milestone = get_object_or_404(
            Milestone, pk=kwargs["pk"], project=self.project
        )
        milestone.delete()
        return HttpResponse(status=204)


class MilestoneCalendarView(LoginRequiredMixin, ProjectContextMixin, View):
    """Serve project milestones as an ICS (iCalendar) feed.

    Researchers can subscribe to this URL from Google Calendar / Apple
    Calendar / Outlook to see milestone deadlines alongside their own
    events. Access is gated by project membership (via ``ProjectContextMixin``).
    """

    def get(self, request, *args, **kwargs):
        milestones = Milestone.objects.filter(project=self.project)
        ics_text = build_ics(
            milestones,
            calendar_name=f"{self.project.name} — milestones",
        )
        response = HttpResponse(
            ics_text, content_type="text/calendar; charset=utf-8"
        )
        filename = f"milestones-{slugify(self.project.name) or self.project.pk}.ics"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


class TaskCalendarFileView(LoginRequiredMixin, ProjectContextMixin, View):
    """Download one task as an .ics file: one event spanning its start
    date and deadline, or a short one at whichever it has. The dates are the viewer's own
    where a Lead gave them some, else the task's (see ``build_task_ics``).
    Open to the project's members, like the task page."""

    def get(self, request, *args, **kwargs):
        task = get_object_or_404(
            Task.objects.select_related("project").prefetch_related("assignee_deadlines"),
            project=self.project,
            pk=kwargs["pk"],
        )
        url = request.build_absolute_uri(
            reverse("tasks:detail", kwargs={"project_pk": self.project.pk, "pk": task.pk})
        )
        ics_text = build_task_ics(task, self.project_member, url=url)
        response = HttpResponse(ics_text, content_type="text/calendar; charset=utf-8")
        filename = f"i-CONNECTS-{slugify(task.name) or 'task'}-{task.pk}.ics"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


class TaskMilestoneAssignView(
    LoginRequiredMixin,
    ProjectManagerRequiredMixin,
    TaskMemberAccessMixin,
    CompletedTaskLockMixin,
    View,
):
    """HTMX endpoint: set / clear ``Task.milestone``.

    Refused while the task stands completed."""

    def post(self, request, *args, **kwargs):
        form = TaskMilestoneForm(request.POST, project=self.project)
        if not form.is_valid():
            return HttpResponseBadRequest("Invalid milestone selection.")
        self.task.milestone = form.cleaned_data.get("milestone")
        self.task.save(update_fields=["milestone", "updated_at"])
        return render(
            request,
            "tasks/partials/task_milestone.html",
            {"task": self.task, "project": self.project},
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _respond_task_card(request, task: Task) -> HttpResponse:
    """Return the task card partial after an HTMX mutation, or redirect."""
    if request.headers.get("HX-Request"):
        return render(
            request,
            "tasks/task_card.html",
            {"task": task, "project": task.project},
        )
    return redirect("tasks:detail", project_pk=task.project_id, pk=task.pk)


def _task_has_contributions(task) -> bool:
    """True when the task has ContributionRecord rows standing against it.

    Deleting the task cascades them away, so the delete view refuses rather
    than destroying credit as a side effect. Imported lazily to avoid a hard
    dependency on the contributions app at module load.
    """
    from apps.contributions.models import ContributionRecord

    return ContributionRecord.objects.filter(task=task).exists()


def _fallback_member(user, project):
    """Return or create a ProjectMember for PMs who don't have an explicit row.

    Only used when a project manager without a membership row creates a task
    (rare, but makes the FK happy). Prefer to rely on the resolved
    ``project_member`` from ``ProjectContextMixin`` when it exists.
    """
    member = (
        ProjectMember.objects.filter(project=project, users=user, deleted=False)
        .order_by("id")
        .first()
    )
    if member is not None:
        return member
    member = ProjectMember.objects.create(project=project, name=None)
    member.users.add(user)
    return member
