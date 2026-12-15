"""The "Active tasks and requests" list: everything waiting on one user.

Two pages draw it:

- the Dashboard, across every project the user is in, with a Project
  control that narrows it to one of them; and
- a project's Overview, scoped to that project alone. There the list holds
  the user's tasks in it and, for a Lead, its join requests; invitations
  never appear (only members see that part of the Overview), so neither do
  their Type options, and a Contributor, who answers no requests, gets the
  task options only.

The rows, their statuses and their order are the same on both pages: see
``OpenWork.TYPE_OPTIONS`` and ``OpenWork.SORT_OPTIONS`` for the controls and
``_tasks`` for which tasks wait on the user.
"""

from __future__ import annotations

from django.db.models import BooleanField, Case, Exists, OuterRef, Q, Value, When
from django.utils import timezone

from apps.core.enums import JoinRequestStatus, MemberPrivileges, TaskStatus

from .models import Invitation, JoinRequest, Project, ProjectMember, ProjectPrivilege


class OpenWork:
    """Build the list for ``user`` from the request's ``params`` (its GET).

    ``project`` scopes the list to one project (the Overview); without it
    the list covers every project and offers the Project control (the
    Dashboard). ``context()`` returns what the page's template needs;
    ``incoming_requests_all`` and the request lists stay readable for
    callers that count them.
    """

    # Every row is rendered; the page shows the first ITEM_LIMIT and a
    # "Show all" that reveals the rest in the browser, with no request.
    ITEM_LIMIT = 10

    # "" is no type filter (tasks and requests both); each other type
    # narrows to tasks or to requests and, for the finer ones, to a slice of
    # them. Which map a type appears in decides whether tasks / requests are
    # in the list at all; _TYPE_NOUNS names what is listed, for the empty
    # line, so it says what was actually filtered to.
    _TASK_TYPE_LABELS = {
        "": "tasks",
        "tasks": "tasks",
        "todo": "tasks to do",
        "review": "tasks to review",
        "verify": "tasks to verify",
        "close": "tasks to close",
        "overdue": "overdue tasks",
    }
    _REQUEST_TYPE_LABELS = {
        "": "requests",
        "requests": "requests",
        "join_requests": "join requests",
        "invitations": "invitations",
    }
    _TYPE_NOUNS = {
        **_TASK_TYPE_LABELS,
        **_REQUEST_TYPE_LABELS,
        "": "tasks or requests",
    }
    # What the Type dropdown offers, in order: tasks and their slices, then
    # requests and theirs.
    TYPE_OPTIONS = (
        ("", "All"),
        ("tasks", "Tasks"),
        ("todo", "To Do"),
        ("review", "To Review"),
        ("verify", "To Verify"),
        ("close", "To Close"),
        ("overdue", "Overdue"),
        ("requests", "Requests"),
        ("join_requests", "Join Requests"),
        ("invitations", "Invitations"),
    )
    # The open Type menu in three groups: All alone, then the task options,
    # then the request options. A divider line goes above each group but
    # the first; each group's head (All, Tasks, Requests) is bold, and the
    # finer options under Tasks and Requests are indented.
    TYPE_SEPARATORS_BEFORE = ("tasks", "requests")
    TYPE_GROUP_HEADS = ("", "tasks", "requests")
    TYPE_INDENTED = (
        "todo", "review", "verify", "close", "overdue", "join_requests", "invitations",
    )
    # Newest first / Oldest first run every row by when it came to need the
    # user -- for a task, when they were put on it or a part was marked
    # done, reviewed or verified so that it now waits on them
    # (TaskQuerySet.with_action_at); for a request, when it was sent -- so
    # tasks and requests fall into one order: the newly assigned tasks and
    # the new requests lead under Newest first.
    #
    # "newest" is the default, and first in the menu. Each option is
    # (value, menu label, the name the button's aria-label gives it).
    SORT_OPTIONS = (
        ("newest", "Newest first", "Newest first"),
        ("oldest", "Oldest first", "Oldest first"),
    )

    def __init__(self, user, params, *, project=None):
        self.user = user
        self.params = params
        self.project = project
        self.now = timezone.now()

        privs_map = dict(
            ProjectPrivilege.objects.filter(user=user).values_list("project_id", "privilege")
        )
        self.lead_project_ids = [
            pid for pid, priv in privs_map.items()
            if priv == MemberPrivileges.PROJECT_MANAGER
        ]
        if project is not None:
            self.lead_project_ids = [
                pid for pid in self.lead_project_ids if pid == project.pk
            ]
        self.member_project_ids = list(privs_map)

        # Which types this page offers. On a project's Overview there are
        # no invitations, and no requests at all for a Contributor there.
        if project is None:
            hidden = set()
        elif self.lead_project_ids:
            hidden = {"invitations"}
        else:
            hidden = {"requests", "join_requests", "invitations"}
        self.type_options = tuple(o for o in self.TYPE_OPTIONS if o[0] not in hidden)
        self.offers_requests = "requests" not in hidden

        self.current_type = self._choice("type", [v for v, _l in self.type_options])
        self.current_sort = self._choice("sort", [v for v, _l, _s in self.SORT_OPTIONS], "newest")

        # The Project control: the Dashboard only.
        self.project_options = self._project_options() if project is None else ()
        self.current_project = self._choice("project", [v for v, _l in self.project_options])
        self.project_filter_id = int(self.current_project) if self.current_project else None

        self._build()

    # ------------------------------------------------------------------
    def _choice(self, param, allowed, default=""):
        value = self.params.get(param, default)
        return value if value in allowed else default

    def _project_options(self):
        """The Project menu: All projects, then every project the user is
        in or invited to, by name. A project with nothing waiting is still
        offered, so the menu does not change under the user as work comes
        and goes."""
        invited_ids = Invitation.objects.addressed_to(self.user).values_list(
            "project_id", flat=True
        )
        projects = sorted(
            Project.objects.filter(
                Q(pk__in=self.member_project_ids) | Q(pk__in=invited_ids)
            ).only("pk", "name"),
            key=lambda p: (p.name.casefold(), p.pk),
        )
        if not projects:
            return ()
        return (("", "All projects"),) + tuple((str(p.pk), p.name) for p in projects)

    # ------------------------------------------------------------------
    def _tasks(self):
        """Every open task with something waiting on the user, each
        carrying the status marks its row shows -- a row waiting on more
        than one thing carries each:

        - has_to_do: assigned, and their own part not yet marked done (the
          Tasks page's To Do tab).
        - has_to_review / has_to_verify: a done part waits on their review,
          or, as a Lead, their verification (the All tasks page's marks).
        - has_to_close: they are a Lead and every step is taken on every
          part -- the task waits only on being closed.

        A task with none of these has nothing waiting on the user and is
        not listed: a task they review where no part is done yet, or one
        they have finished their own part of.
        """
        from apps.tasks.models import Task, TaskQuerySet, own_part_status

        user = self.user
        user_member_qs = ProjectMember.objects.filter(users=user)
        tasks = Task.objects.filter(status=TaskStatus.NOT_COMPLETED)
        if self.project is not None:
            tasks = tasks.filter(project=self.project)
        if self.project_filter_id is not None:
            tasks = tasks.filter(project_id=self.project_filter_id)

        # The first filter only narrows the rows the status subqueries run
        # on: every status needs the user assigned, reviewing, or a Lead.
        return (
            tasks.annotate(
                # The user's own parts on each task: NOT_COMPLETED while any
                # of them (the original or a duplicate) is not done.
                user_log_status=own_part_status(user_member_qs),
                is_assigned=Exists(user_member_qs.filter(assigned_tasks=OuterRef("pk"))),
                is_reviewing=Exists(user_member_qs.filter(reviewed_tasks=OuterRef("pk"))),
            )
            .filter(
                Q(is_assigned=True)
                | Q(is_reviewing=True)
                | Q(project_id__in=self.lead_project_ids)
            )
            # my_deadline: the user's individual deadline where a Lead set
            # one, else the task's -- what "overdue" and the date on each
            # row mean for this user.
            .with_my_deadline(user)
            .with_waiting_on(user)
            .with_to_close(user)
            .annotate(
                has_to_do=Case(
                    When(TaskQuerySet.TO_DO, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                ),
            )
            .filter(
                Q(has_to_do=True)
                | Q(has_to_review=True)
                | Q(has_to_verify=True)
                | Q(has_to_close=True)
            )
            # When each task came to need the user: put on it, or a part
            # marked done, reviewed or verified that now waits on their
            # review, verification or close. The Sort runs on it.
            .with_action_at(user)
        )

    def _build(self):
        current_type = self.current_type
        newest = self.current_sort == "newest"
        shows_tasks = current_type in self._TASK_TYPE_LABELS
        shows_requests = self.offers_requests and current_type in self._REQUEST_TYPE_LABELS

        # --- Tasks ---------------------------------------------------------
        type_filters = {
            "todo": Q(has_to_do=True),
            "review": Q(has_to_review=True),
            "verify": Q(has_to_verify=True),
            "close": Q(has_to_close=True),
            "overdue": Q(my_deadline__lt=self.now),
        }
        if shows_tasks:
            tasks = self._tasks()
            if current_type in type_filters:
                tasks = tasks.filter(type_filters[current_type])
            task_order = ("-action_at", "-id") if newest else ("action_at", "id")
            active_tasks = list(
                tasks.select_related("project", "container")
                .prefetch_related("assigned_members")
                .order_by(*task_order)
            )
        else:
            active_tasks = []

        # --- Requests ------------------------------------------------------
        # Join requests to the projects the user leads, and invitations
        # addressed to them (the Dashboard only), merged and tagged by kind
        # -- the same item shape the Requests page's "Incoming" tab uses.
        self.pending_join_requests = list(
            JoinRequest.objects.filter(
                project_id__in=self.lead_project_ids,
                status=JoinRequestStatus.PENDING,
            )
            .select_related("user", "project")
            .order_by("-created_at")
        ) if self.lead_project_ids else []
        self.invitation_requests = list(
            Invitation.objects.addressed_to(self.user)
            .select_related("project")
            .order_by("-created_at")
        ) if self.project is None else []

        incoming = [
            {"kind": "join_request", "obj": jr} for jr in self.pending_join_requests
        ] + [{"kind": "invitation", "obj": inv} for inv in self.invitation_requests]
        incoming.sort(key=lambda item: item["obj"].created_at, reverse=newest)
        # Every request in scope, before the Type and Project controls.
        self.incoming_requests_all = incoming

        if not shows_requests:
            matching_requests = []
        elif current_type == "join_requests":
            matching_requests = [i for i in incoming if i["kind"] == "join_request"]
        elif current_type == "invitations":
            matching_requests = [i for i in incoming if i["kind"] == "invitation"]
        else:
            matching_requests = list(incoming)
        if self.project_filter_id is not None:
            matching_requests = [
                i for i in matching_requests
                if i["obj"].project_id == self.project_filter_id
            ]

        # --- The one list: tasks and requests, interleaved -----------------
        # In the Sort's order. Both sources are already in it, and Python's
        # sort is stable, so rows on the same key keep it.
        def arrived(item):
            """When a row came to need the user: a task's action_at, a
            request's sending."""
            obj = item["obj"]
            return obj.action_at if item["kind"] == "task" else obj.created_at

        self.open_work = sorted(
            [{"kind": "task", "obj": t} for t in active_tasks] + matching_requests,
            key=arrived,
            reverse=newest,
        )
        self.active_tasks_match_count = len(active_tasks)
        self.incoming_request_match_count = len(matching_requests)

    # ------------------------------------------------------------------
    def _empty_line(self):
        if self.project is not None:
            if self.current_type or self.offers_requests:
                noun = self._TYPE_NOUNS[self.current_type]
            else:
                noun = "tasks"
            return f"No {noun} for you in this project right now."
        noun = self._TYPE_NOUNS[self.current_type]
        if self.project_filter_id is not None:
            name = dict(self.project_options)[self.current_project]
            return f"No {noun} in {name} right now."
        return f"No {noun} right now."

    def context(self):
        open_work = self.open_work
        match_count = self.active_tasks_match_count + self.incoming_request_match_count
        type_labels = dict(self.type_options)
        if self.project is None:
            heading = "Active tasks and requests"
        elif self.offers_requests:
            heading = "Your active tasks and requests"
        else:
            heading = "Your active tasks"
        return {
            # What a task row's due date is measured against.
            "now": self.now,
            "current_type": self.current_type,
            "current_sort": self.current_sort,
            "current_project": self.current_project,
            "type_options": self.type_options,
            "type_separators_before": tuple(
                v for v in self.TYPE_SEPARATORS_BEFORE if v in type_labels
            ),
            "type_group_heads": self.TYPE_GROUP_HEADS,
            "type_indented": self.TYPE_INDENTED,
            "sort_options": self.SORT_OPTIONS,
            "project_options": self.project_options,
            # The Project menu: All projects in bold, a divider, then the
            # projects.
            "project_separators_before": tuple(v for v, _l in self.project_options[1:2]),
            "project_group_heads": ("",),
            # The Type and Project buttons show the choice they are on, or
            # just "Type" / "Project".
            "type_button_label": type_labels[self.current_type] if self.current_type else "Type",
            "project_button_label": (
                dict(self.project_options)[self.current_project]
                if self.current_project else "Project"
            ),
            "current_sort_short": next(
                s for v, _l, s in self.SORT_OPTIONS if v == self.current_sort
            ),
            "open_work_label": self._TYPE_NOUNS[self.current_type],
            "open_work_empty_line": self._empty_line(),
            # The list was narrowed: an empty result gets the one muted line,
            # not the "Nothing waiting on you" panel.
            "open_work_filtered": bool(self.current_type or self.current_project),
            "open_work_heading": heading,
            "open_work_in_project": self.project is not None,
            "open_work_limit": self.ITEM_LIMIT,
            "open_work": open_work,
            "open_work_match_count": match_count,
            # More rows than show at first: Show all reveals the rest.
            "has_more_items": match_count > self.ITEM_LIMIT,
            "active_tasks_match_count": self.active_tasks_match_count,
            "incoming_request_match_count": self.incoming_request_match_count,
            # The rows of each kind that made it into the list, in list order.
            "active_tasks": [i["obj"] for i in open_work if i["kind"] == "task"],
            "incoming_requests": [i for i in open_work if i["kind"] != "task"],
        }
