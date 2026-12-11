"""Tasks app: KanbanBoard, Milestone, Task and TaskLog (audit trail)."""

from __future__ import annotations

from dataclasses import dataclass

from django.db import models
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.utils import timezone

from apps.core.enums import (
    AutoAssignNew,
    CompletedAs,
    ContributionType,
    MemberPrivileges,
    TaskStatus,
)
from apps.tasks.timezones import default_zone_name, get_zone, validate_timezone


def default_task_timezone() -> str:
    """A task's zone when none is chosen: the server's ``TIME_ZONE``. The
    task form preselects the Lead's system timezone instead."""
    return default_zone_name()


class KanbanBoard(models.Model):
    """A Kanban column (container) for a project's tasks."""

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    name = models.CharField(max_length=255, default="To Do")
    container_order = models.IntegerField()
    project = models.ForeignKey(
        "projects.Project",
        on_delete=models.CASCADE,
        related_name="containers",
    )

    class Meta:
        ordering = ["container_order"]
        indexes = [models.Index(fields=["project"])]

    def __str__(self) -> str:
        return f"{self.name} (project {self.project_id})"


class Milestone(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    project = models.ForeignKey(
        "projects.Project",
        on_delete=models.CASCADE,
        related_name="milestones",
    )
    name = models.CharField(max_length=255)
    description = models.TextField(null=True, blank=True)
    tags = models.JSONField(null=True, blank=True)
    start_date = models.DateTimeField(null=True, blank=True)
    end_date = models.DateTimeField(null=True, blank=True)

    # Prisma models Milestone parent/child as a many-to-many self relation.
    parents = models.ManyToManyField(
        "self",
        symmetrical=False,
        blank=True,
        related_name="children",
    )

    class Meta:
        ordering = ["start_date", "id"]
        indexes = [models.Index(fields=["project"])]

    def __str__(self) -> str:
        return self.name


def current_parts_of(logs) -> dict[tuple[int, int], "TaskLog"]:
    """Each part's current entry, keyed by ``(member id, copy_no)``.

    ``logs`` must come newest-first (``TaskLog``'s own ordering, which a
    prefetch keeps), so the first entry seen for a part is its current one.
    The one statement of what "current" means: every reader of the parts
    goes through here (or, in SQL, :func:`newer_log_exists`).
    """
    current: dict[tuple[int, int], TaskLog] = {}
    for log in logs:
        current.setdefault((log.assigned_to_id, log.copy_no), log)
    return current


def parts_of(members, current) -> list[tuple]:
    """``[(member, copy_no, log)]``: every part of ``members``, in their
    order, each member's original (copy 1) first and then each duplicate by
    number. ``current`` is :func:`current_parts_of`'s map; ``log`` is None
    for an original with no entry seeded yet. A member always has copy 1."""
    copies: dict[int, set[int]] = {}
    for member_id, copy_no in current:
        copies.setdefault(member_id, set()).add(copy_no)
    return [
        (member, copy_no, current.get((member.pk, copy_no)))
        for member in members
        for copy_no in sorted(copies.get(member.pk, set()) | {1})
    ]


def newer_log_exists():
    """``Exists`` of a newer entry for the same part as the outer TaskLog --
    the SQL form of :func:`current_parts_of`: a TaskLog is its part's current
    entry when no newer one exists for the same task, member and copy."""
    return Exists(
        TaskLog.objects.filter(
            task=OuterRef("task"),
            assigned_to=OuterRef("assigned_to"),
            copy_no=OuterRef("copy_no"),
        ).filter(
            Q(created_at__gt=OuterRef("created_at"))
            | Q(created_at=OuterRef("created_at"), pk__gt=OuterRef("pk"))
        )
    )


class TaskQuerySet(models.QuerySet):
    """Deadline states as queries, matching ``Task.is_overdue`` / ``is_extended``.

    A task past its deadline and still open is *extended* when every assignee
    who has not marked their part done holds an individual deadline that is
    still to come (see :class:`AssigneeDeadline`); otherwise it is *overdue*.
    """

    def past_due(self, now=None):
        """Open tasks whose task-level deadline has passed (overdue or extended)."""
        now = now or timezone.now()
        return self.filter(deadline__lt=now).exclude(status=TaskStatus.COMPLETED)

    @staticmethod
    def _deadline_states(now):
        """``(has_pending, has_uncovered)``: whether the task has a part not
        done, and whether one of those has no deadline of its own still to
        come -- its own, or for a duplicate its original's
        (``Task.part_date``)."""
        through = Task.assigned_members.through
        pending = pending_assignments().filter(task_id=OuterRef("pk"))
        # Each part not done, held to its effective own deadline.
        open_parts = (
            TaskLog.objects.filter(
                task_id=OuterRef("pk"), assigned_to__assigned_tasks=OuterRef("pk")
            )
            .filter(~newer_log_exists())
            .exclude(status=TaskStatus.COMPLETED)
            .annotate(part_deadline=part_deadline_expression())
        )
        uncovered_part = open_parts.filter(
            Q(part_deadline__isnull=True) | Q(part_deadline__lt=now)
        )
        # A member with no entry yet: their original, by its own deadline.
        unseeded = through.objects.filter(task_id=OuterRef("pk")).filter(
            ~Exists(
                TaskLog.objects.filter(
                    task_id=OuterRef("task_id"),
                    assigned_to_id=OuterRef("projectmember_id"),
                )
            ),
            ~Exists(
                AssigneeDeadline.objects.filter(
                    task_id=OuterRef("task_id"),
                    member_id=OuterRef("projectmember_id"),
                    copy_no=1,
                    deadline__gte=now,
                )
            ),
        )
        return Exists(pending), Exists(uncovered_part) | Exists(unseeded)

    def overdue(self, now=None):
        now = now or timezone.now()
        has_pending, has_uncovered = self._deadline_states(now)
        return self.past_due(now).filter(~has_pending | has_uncovered)

    def extended(self, now=None):
        now = now or timezone.now()
        has_pending, has_uncovered = self._deadline_states(now)
        return self.past_due(now).filter(has_pending & ~has_uncovered)

    def with_waiting_on(self, user):
        """Annotate ``has_to_review`` and ``has_to_verify``: whether a
        submission on each task is waiting on ``user``.

        Both read the task's current assignees' current parts (each one's
        newest TaskLog — ``services.current_logs``) marked done:

        - ``has_to_review``: ``user`` reviews the task (which is what makes
          a task require review: ``Task.needs_review``) and a done part is
          not yet reviewed. On a completed task only a part marked after it
          was completed still takes a review (``services.review_closed``).
        - ``has_to_verify``: ``user`` is a Lead of the task's project and a
          done part is not yet verified, and reviewed too where the task
          requires review.

        The All tasks page and the dashboard read their To review / To
        verify marks off these, so the two agree.
        """
        to_review, to_verify = self._parts_waiting_on(user)
        return self.annotate(
            has_to_review=Exists(to_review), has_to_verify=Exists(to_verify)
        )

    def _parts_waiting_on(self, user):
        """The TaskLogs behind :meth:`with_waiting_on`, as ``(to_review,
        to_verify)``: the task's parts (``OuterRef("pk")``) waiting on
        ``user``'s review, and on their verification."""
        from apps.projects.models import ProjectMember

        done_parts = TaskLog.objects.filter(
            task=OuterRef("pk"),
            assigned_to__assigned_tasks=OuterRef("pk"),
            status=TaskStatus.COMPLETED,
        ).filter(~newer_log_exists())
        # A part a Lead assigned reviewers to waits only on them; one with no
        # assigned reviewers waits on every reviewer (``AssigneeReviewer``,
        # ``Task.may_review_part``).
        # A duplicate with none of its own follows its original's.
        own_rows = AssigneeReviewer.objects.filter(
            task=OuterRef("task"), member=OuterRef("assigned_to"),
            copy_no=OuterRef("copy_no"),
        )
        original_rows = AssigneeReviewer.objects.filter(
            task=OuterRef("task"), member=OuterRef("assigned_to"), copy_no=1
        )
        to_review = done_parts.filter(
            reviewed_at__isnull=True,
            # A verified part is frozen: it takes no review.
            verified_at__isnull=True,
            task__reviewers__users=user,
        ).exclude(
            # Nobody reviews their own part (``Task.may_review_part``).
            assigned_to__users=user,
        ).filter(
            Exists(own_rows.filter(reviewer__users=user))
            | (
                ~Exists(own_rows)
                & (
                    ~Exists(original_rows)
                    | Exists(original_rows.filter(reviewer__users=user))
                )
            )
        ).filter(
            ~Q(task__status=TaskStatus.COMPLETED)
            | Q(
                task__closed_at__isnull=False,
                completed_at__isnull=False,
                completed_at__gt=F("task__closed_at"),
            )
        )
        task_has_reviewers = ProjectMember.objects.filter(
            reviewed_tasks=OuterRef("task")
        )
        to_verify = done_parts.filter(
            verified_at__isnull=True,
            task__project__privileges__user=user,
            task__project__privileges__privilege=MemberPrivileges.PROJECT_MANAGER,
        ).filter(Q(reviewed_at__isnull=False) | ~Exists(task_has_reviewers))
        return to_review, to_verify

    def with_action_at(self, user):
        """Annotate ``action_at``: when the task last came to need ``user`` --
        the latest moment one of the things waiting on them arrived:

        - to do: they were put on it (their newest part, ``created_at``);
        - to review: a part waiting on their review was marked done;
        - to verify: a part waiting on their verification was marked done,
          or reviewed where the task takes review;
        - to close: the last part was verified.

        Never earlier than the task's own creation. Reads the ``has_to_do``,
        ``has_to_review``, ``has_to_verify`` and ``has_to_close`` annotations
        (:meth:`with_waiting_on`, :meth:`with_to_close`, :attr:`TO_DO`), so
        only what is waiting on the user now counts. The dashboard's
        "Newest first" and its "new" marks read this.
        """
        from django.db.models import Case, DateTimeField, When
        from django.db.models.functions import Coalesce, Greatest

        from apps.projects.models import ProjectMember

        def latest(logs, at):
            return Subquery(
                logs.annotate(_at=at).order_by("-_at").values("_at")[:1],
                output_field=DateTimeField(),
            )

        to_review, to_verify = self._parts_waiting_on(user)
        done_at = Coalesce(F("completed_at"), F("created_at"))
        own_part = TaskLog.objects.filter(
            task=OuterRef("pk"),
            assigned_to__in=ProjectMember.objects.filter(users=user),
        )
        moments = {
            "has_to_do": latest(own_part, F("created_at")),
            "has_to_review": latest(to_review, done_at),
            "has_to_verify": latest(
                to_verify,
                Greatest(done_at, Coalesce(F("reviewed_at"), F("created_at"))),
            ),
            "has_to_close": latest(
                TaskLog.objects.filter(task=OuterRef("pk"), verified_at__isnull=False),
                F("verified_at"),
            ),
        }
        # Greatest is NULL on SQLite if any argument is: every term falls
        # back to the task's creation.
        return self.annotate(
            action_at=Greatest(
                F("created_at"),
                *(
                    Case(
                        When(**{flag: True}, then=Coalesce(moment, F("created_at"))),
                        default=F("created_at"),
                        output_field=DateTimeField(),
                    )
                    for flag, moment in moments.items()
                ),
            )
        )

    def with_to_close(self, user):
        """Annotate ``has_to_close``: the task is open, ``user`` is a Lead of
        its project, and every step is taken on every part -- the In
        progress 100% of :attr:`Task.progress`, "waiting for a Lead to close
        the task".

        That is: the task has at least one assignee, and each assignee's
        current part (their newest TaskLog) is marked done and verified. A
        verified part is frozen, so it waits on no review (``Task.progress``).
        Counted in SQL rather than off ``Task.progress`` so a list can
        filter and count on it. The dashboard reads its To Close mark off
        this.
        """
        from django.db.models import BooleanField, Case, Value, When

        from apps.projects.models import ProjectMember, ProjectPrivilege

        # An assignee's current parts (their newest log per copy). Two
        # levels down from the task: task -> assignee -> their logs.
        current_part = TaskLog.objects.filter(
            task=OuterRef(OuterRef("pk")), assigned_to=OuterRef("pk")
        ).filter(~newer_log_exists())
        # A finished part is done and verified. Verifying freezes a part, so
        # a verified part waits on no review even on a task under review
        # (``Task.progress``). An assignee is unfinished with no entry yet,
        # or with any part, original or duplicate, not finished.
        unfinished_part = current_part.exclude(
            status=TaskStatus.COMPLETED, verified_at__isnull=False
        )
        assignees = ProjectMember.objects.filter(assigned_tasks=OuterRef("pk"))
        unfinished_assignees = assignees.filter(
            ~Exists(current_part) | Exists(unfinished_part)
        )
        is_lead = ProjectPrivilege.objects.filter(
            project=OuterRef("project"),
            user=user,
            privilege=MemberPrivileges.PROJECT_MANAGER,
        )
        return self.annotate(
            has_to_close=Case(
                When(
                    Q(status=TaskStatus.NOT_COMPLETED)
                    & Exists(is_lead)
                    & Exists(assignees)
                    & ~Exists(unfinished_assignees),
                    then=Value(True),
                ),
                default=Value(False),
                output_field=BooleanField(),
            )
        )

    #: The user's own part waits on them: assigned, and their part not yet
    #: marked done. NULL-safe: with no TaskLog yet for the user,
    #: user_log_status is NULL, and ``~Q(user_log_status=COMPLETED)`` alone
    #: would drop the task (NOT (NULL = x) is not true in SQL). Reads the
    #: ``is_assigned`` / ``user_log_status`` annotations; :meth:`on_my_list`
    #: turns it into ``has_to_do``, and the dashboard reads it the same way.
    TO_DO = Q(is_assigned=True) & (
        Q(user_log_status__isnull=True) | ~Q(user_log_status=TaskStatus.COMPLETED)
    )

    def on_my_list(self, user):
        """The tasks the Tasks page's All tab holds for ``user``: those
        assigned to them, those with a submission waiting on their review or
        verification (:meth:`with_waiting_on`), and those waiting on them to
        close (:meth:`with_to_close`). Annotates ``user_log_status`` (the
        user's own part's newest status), ``is_assigned`` and ``has_to_do``
        (:attr:`TO_DO`) besides, so every task carries the four marks its
        card and the page's tabs read. Every status: narrow with
        ``status=``."""
        from django.db.models import BooleanField, Case, Value, When

        from apps.projects.models import ProjectMember

        user_member_qs = ProjectMember.objects.filter(users=user)
        latest_log_status = own_part_status(user_member_qs)
        return (
            self.with_waiting_on(user)
            .with_to_close(user)
            .annotate(
                user_log_status=latest_log_status,
                is_assigned=Exists(user_member_qs.filter(assigned_tasks=OuterRef("pk"))),
            )
            .annotate(
                has_to_do=Case(
                    When(self.TO_DO, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                ),
            )
            .filter(
                Q(is_assigned=True)
                | Q(has_to_review=True)
                | Q(has_to_verify=True)
                | Q(has_to_close=True)
            )
        )

    #: Each tab of the Tasks page but All, as a condition on
    #: :meth:`on_my_list`'s annotations. Every task on the list is under at
    #: least one of the first four or else under Waiting: one
    #: assigned to the user whose part they have marked done, with nothing
    #: else waiting on them -- so every task the page holds has a tab.
    MY_LIST_TABS = {
        "todo": Q(has_to_do=True),
        "review": Q(has_to_review=True),
        "verify": Q(has_to_verify=True),
        "close": Q(has_to_close=True),
        "waiting": Q(
            has_to_do=False, has_to_review=False, has_to_verify=False, has_to_close=False
        ),
    }

    def my_list_counts(self, user):
        """How many open tasks (no Lead has closed them) ``user`` has on the
        Tasks page, in one query: ``total`` (the All tab) and one count per
        tab in :attr:`MY_LIST_TABS`. Whatever the page's search and filters,
        so the sidebar, the page's header and its tabs give the same
        totals."""
        from django.db.models import Count

        return self.on_my_list(user).filter(status=TaskStatus.NOT_COMPLETED).aggregate(
            total=Count("pk"),
            **{
                tab: Count("pk", filter=condition)
                for tab, condition in self.MY_LIST_TABS.items()
            },
        )

    def with_my_deadline(self, user):
        """Annotate ``my_deadline``: what ``user`` is due on next on each
        task -- the earliest effective deadline among their parts not yet
        done (each part's own, a duplicate's original's, or the task's;
        ``Task.part_date``), or once every part is done their original's
        own deadline, else the task's -- and ``my_deadline_tz``, the zone
        that governs it."""
        from django.db.models import Case, Value, When
        from django.db.models.functions import Coalesce, NullIf

        open_parts = (
            TaskLog.objects.filter(
                task_id=OuterRef("pk"),
                assigned_to__users=user,
                assigned_to__assigned_tasks=OuterRef("pk"),
            )
            .filter(~newer_log_exists())
            .exclude(status=TaskStatus.COMPLETED)
            .annotate(
                part_deadline=part_deadline_expression(with_task=True),
                part_tz=part_deadline_expression(zone=True),
            )
            .order_by(F("part_deadline").asc(nulls_last=True))
        )
        personal = AssigneeDeadline.objects.filter(
            task_id=OuterRef("pk"), member__users=user, copy_no=1,
            deadline__isnull=False,
        ).order_by("deadline")
        return self.annotate(
            my_deadline=Coalesce(
                Subquery(open_parts.values("part_deadline")[:1]),
                Subquery(personal.values("deadline")[:1]),
                F("deadline"),
            ),
            my_deadline_tz=Case(
                When(
                    Exists(open_parts),
                    then=Coalesce(
                        NullIf(Subquery(open_parts.values("part_tz")[:1]), Value("")),
                        F("timezone"),
                    ),
                ),
                default=Coalesce(
                    NullIf(Subquery(personal.values("deadline_timezone")[:1]), Value("")),
                    F("timezone"),
                ),
            ),
        )

    def overdue_for(self, user, now=None):
        """Open tasks past ``user``'s own deadline on them. Annotates
        ``my_deadline`` (see :meth:`with_my_deadline`)."""
        now = now or timezone.now()
        return (
            self.with_my_deadline(user)
            .filter(my_deadline__lt=now)
            .exclude(status=TaskStatus.COMPLETED)
        )


def part_deadline_expression(*, with_task: bool = False, zone: bool = False):
    """For a TaskLog queryset: the effective own deadline of the log's part
    -- the part's own (``AssigneeDeadline`` for its ``copy_no``), else its
    original's own -- and with ``with_task`` the task's after that. With
    ``zone``, instead the zone name governing it ("" where the task's
    governs). The SQL form of ``Task.part_date``."""
    from django.db.models import Case, Value, When
    from django.db.models.functions import Coalesce

    def own(copy_no):
        return AssigneeDeadline.objects.filter(
            task_id=OuterRef("task_id"),
            member_id=OuterRef("assigned_to_id"),
            copy_no=copy_no,
            deadline__isnull=False,
        )

    own_part, original = own(OuterRef("copy_no")), own(1)
    if zone:
        return Case(
            When(Exists(own_part), then=Subquery(own_part.values("deadline_timezone")[:1])),
            When(Exists(original), then=Subquery(original.values("deadline_timezone")[:1])),
            default=Value(""),
        )
    values = [
        Subquery(own_part.values("deadline")[:1]),
        Subquery(original.values("deadline")[:1]),
    ]
    if with_task:
        values.append(F("task__deadline"))
    return Coalesce(*values)


def pending_assignments():
    """Assignment rows (``Task.assigned_members.through``) whose member has not
    marked their part done: they have no TaskLog yet, or one of their parts
    -- the original or a duplicate -- has a current TaskLog not COMPLETED."""
    through = Task.assigned_members.through
    current_part = TaskLog.objects.filter(
        task_id=OuterRef("task_id"), assigned_to_id=OuterRef("projectmember_id")
    ).filter(~newer_log_exists())
    return through.objects.filter(
        ~Exists(current_part)
        | Exists(current_part.exclude(status=TaskStatus.COMPLETED))
    )


def own_part_status(member_qs):
    """A ``Subquery`` of the outer task's own-part status for the memberships
    in ``member_qs`` (a user's): NOT_COMPLETED while any of their current
    parts on the task -- original or duplicate -- is not marked done, else
    COMPLETED, and NULL with no entry at all. ``"NOT_COMPLETED"`` sorts after
    ``"COMPLETED"``, so the descending order puts an unfinished part first."""
    return Subquery(
        TaskLog.objects.filter(
            task=OuterRef("pk"),
            assigned_to__in=member_qs,
            assigned_to__assigned_tasks=OuterRef("pk"),
        )
        .filter(~newer_log_exists())
        .order_by("-status")
        .values("status")[:1]
    )


@dataclass(frozen=True)
class TaskProgress:
    """A task's state and how far along it is — see :attr:`Task.progress`.

    ``percent`` is the share of steps taken: parts marked done, parts
    reviewed where ``counts_review``, and parts verified. It is 0 while
    nobody is assigned. ``parts`` counts every assignee's original and each
    duplicate (``TaskLog.copy_no``); ``done``, ``reviewed`` and ``verified``
    count parts, not people.
    """

    OPEN = "open"
    IN_PROGRESS = "in_progress"
    CLOSED = "closed"

    state: str
    percent: int
    assignees: int
    parts: int
    done: int
    reviewed: int
    verified: int
    counts_review: bool

    @property
    def is_open(self) -> bool:
        return self.state == self.OPEN

    @property
    def is_in_progress(self) -> bool:
        return self.state == self.IN_PROGRESS

    @property
    def is_closed(self) -> bool:
        return self.state == self.CLOSED


class Task(models.Model):
    objects = TaskQuerySet.as_manager()

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    created_by = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.CASCADE,
        related_name="created_tasks",
    )

    # Task metadata
    deadline = models.DateTimeField(null=True, blank=True)
    start_date = models.DateTimeField(null=True, blank=True)
    timezone = models.CharField(
        max_length=64,
        default=default_task_timezone,
        validators=[validate_timezone],
        help_text=(
            "IANA timezone governing the task's start and due dates: the "
            "Lead's clock time is read in it, and the dates are shown in it. "
            "An assignee's own dates may carry a zone of their own "
            "(``AssigneeDeadline.start_timezone`` / ``deadline_timezone``)."
        ),
    )
    name = models.CharField(max_length=255)
    description = models.TextField(null=True, blank=True)
    tags = models.JSONField(null=True, blank=True)

    # Kanban coding
    container_task_order = models.IntegerField()
    container = models.ForeignKey(
        KanbanBoard,
        on_delete=models.CASCADE,
        related_name="tasks",
    )

    # Task relations
    project = models.ForeignKey(
        "projects.Project",
        on_delete=models.CASCADE,
        related_name="tasks",
    )
    milestone = models.ForeignKey(
        Milestone,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tasks",
    )
    form_version = models.ForeignKey(
        "forms_builder.FormVersion",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="tasks",
    )
    element = models.ForeignKey(
        "projects.Element",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tasks",
    )

    status = models.CharField(
        max_length=32,
        choices=TaskStatus.choices,
        default=TaskStatus.NOT_COMPLETED,
    )

    assigned_members = models.ManyToManyField(
        "projects.ProjectMember",
        blank=True,
        related_name="assigned_tasks",
    )
    reviewers = models.ManyToManyField(
        "projects.ProjectMember",
        blank=True,
        related_name="reviewed_tasks",
    )
    watchers = models.ManyToManyField(
        "projects.ProjectMember",
        blank=True,
        related_name="watched_tasks",
    )
    roles = models.ManyToManyField(
        "roles.Role",
        blank=True,
        related_name="tasks",
    )

    assign_by_role = models.BooleanField(default=False)

    closed_by = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="closed_tasks",
        help_text=(
            "Who marked this task completed — the Lead who closed it, or the "
            "reviewer whose sign-off was the last one outstanding. Kept as "
            "written even after they leave the task, and cleared when the "
            "task is reopened. Nulled only if their membership row is deleted "
            "outright, which the page reports as a former member."
        ),
    )
    closed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the task was marked completed. Cleared on reopening, so it "
            "always describes the completion the task currently stands on."
        ),
    )

    requires_review = models.BooleanField(
        default=False,
        help_text=(
            "When set, each assignee's submission has to be signed off by one "
            "of the task's reviewers before the task counts as done. The form "
            "keeps this in step with ``reviewers``, which is what the review "
            "rules actually read — see ``needs_review``."
        ),
    )

    auto_assign_new = models.CharField(
        max_length=16,
        choices=AutoAssignNew.choices,
        default=AutoAssignNew.NONE,
    )
    anonymous = models.BooleanField(default=False)

    contribution_type = models.CharField(
        max_length=32,
        choices=ContributionType.choices,
        default=ContributionType.OTHER,
        help_text=(
            "CRediT-aligned contribution type an assignee's credit is "
            "recorded under when a Lead verifies their part — unless a Lead "
            "gave that assignee a type of their own "
            "(``AssigneeContributionType``)."
        ),
    )

    github_url = models.URLField(
        max_length=500,
        blank=True,
        default="",
        help_text="Optional link to a GitHub issue or pull request for this task.",
    )

    is_priority = models.BooleanField(
        default=False,
        help_text="Flags this task as high priority (shown with a colored indicator).",
    )

    class Meta:
        ordering = ["container_task_order", "id"]
        indexes = [
            models.Index(fields=["project"]),
            models.Index(fields=["container"]),
            models.Index(fields=["milestone"]),
            models.Index(fields=["status"]),
            models.Index(fields=["is_priority"]),
        ]

    def __str__(self) -> str:
        return self.name

    # -- Completion helpers --------------------------------------------------
    def current_parts(self) -> dict[tuple[int, int], "TaskLog"]:
        """Each part's current TaskLog, keyed by ``(member id, copy_no)`` --
        see :func:`current_parts_of`. Reads the prefetched ``task_logs``
        when a view has them."""
        return current_parts_of(self.task_logs.all())

    def parts(self) -> list[tuple]:
        """``[(member, copy_no, log)]`` for every part of every current
        assignee: each one's original, then each duplicate (see
        :func:`parts_of`)."""
        return parts_of(list(self.assigned_members.all()), self.current_parts())

    def _parts_by_member(self) -> dict[int, list]:
        """Each current assignee's parts' current logs (None for an original
        not yet seeded), keyed by member id."""
        result: dict[int, list] = {}
        for member, _copy_no, log in self.parts():
            result.setdefault(member.pk, []).append(log)
        return result

    @property
    def is_past_due(self) -> bool:
        """Still open past the task-level deadline — overdue or extended."""
        return (
            self.deadline is not None
            and self.status != TaskStatus.COMPLETED
            and self.deadline < timezone.now()
        )

    def _deadline_state(self) -> str | None:
        """``"overdue"``, ``"extended"`` or None — see :class:`TaskQuerySet`.

        Only a task already past its deadline costs any queries, and those
        read the prefetched ``task_logs`` / ``assignee_deadlines`` when a
        view has them. Not cached: a view may complete or reopen the task on
        the same instance it then renders.
        """
        if not self.is_past_due:
            return None
        now = timezone.now()
        entries = self.date_entries()
        # Every part not done, each held to its own effective deadline: an
        # own one, its original's, or the task's (which has passed).
        pending = [
            (member, copy_no)
            for member, copy_no, log in self.parts()
            if log is None or log.status != TaskStatus.COMPLETED
        ]
        extended = bool(pending) and all(
            (d := self.part_date(member, "deadline", copy_no, entries=entries)[0])
            is not None
            and d >= now
            for member, copy_no in pending
        )
        return "extended" if extended else "overdue"

    @property
    def is_overdue(self) -> bool:
        """Still open past its deadline, and not carried by extensions.

        A finished task is never late. A task past its deadline whose every
        assignee still working holds an individual deadline yet to come is
        *extended* instead (:attr:`is_extended`). The same rule as
        ``Task.objects.overdue()``, which the dashboard counts, the board's
        Overdue filter and the project overview use; the browsing views flag
        it with ``_components/overdue_badge.html``.
        """
        return self._deadline_state() == "overdue"

    @property
    def is_extended(self) -> bool:
        """Past the task deadline, but every assignee not yet done has an
        individual deadline still to come — see :attr:`is_overdue`."""
        return self._deadline_state() == "extended"

    def personal_deadlines(self) -> dict:
        """Each member's individual deadline on their original part, keyed
        by member id (members with only an individual start date are left
        out). A duplicate's own dates are in :meth:`part_date`."""
        return {
            d.member_id: d.deadline
            for d in self.assignee_deadlines.all()
            if d.deadline is not None and d.copy_no == 1
        }

    def personal_start_dates(self) -> dict:
        """Each member's individual start date on their original part,
        keyed by member id."""
        return {
            d.member_id: d.start_date
            for d in self.assignee_deadlines.all()
            if d.start_date is not None and d.copy_no == 1
        }

    def date_entries(self) -> dict:
        """Every part's own dates (``AssigneeDeadline``), keyed by
        ``(member id, copy_no)``. Reads ``assignee_deadlines.all()``, so a
        prefetch serves it; pass the result to :meth:`part_date` to resolve
        many parts off one read."""
        return {(d.member_id, d.copy_no): d for d in self.assignee_deadlines.all()}

    def part_date(self, member, field: str, copy_no: int = 1, *, entries=None):
        """``(value, zone name, source)`` of ``field`` ("start_date" or
        "deadline") for ``member``'s part ``copy_no``: the part's own date
        (source ``"own"``), else for a duplicate its original's own date
        (``"original"``), else the task's (``"task"``). Each own date comes
        with its own zone; the task's with the task's zone."""
        entries = self.date_entries() if entries is None else entries
        member_id = getattr(member, "pk", member)
        if member_id is not None:
            for n, source in ((copy_no, "own"), (1, "original"))[: 1 if copy_no == 1 else 2]:
                entry = entries.get((member_id, n))
                if entry is not None and getattr(entry, field) is not None:
                    return getattr(entry, field), entry.zone_name(field), source
        return getattr(self, field), self.timezone, "task"

    @property
    def tz(self):
        """The ``ZoneInfo`` governing the task's own dates."""
        return get_zone(self.timezone)

    def _own_entry(self, member, copy_no: int = 1):
        if member is None or member.pk is None:
            return None
        return self.date_entries().get((member.pk, copy_no))

    def start_zone_for(self, member, copy_no: int = 1):
        """The zone governing the start date of ``member``'s part
        ``copy_no`` (see :meth:`part_date`)."""
        return get_zone(self.part_date(member, "start_date", copy_no)[1])

    def deadline_zone_for(self, member, copy_no: int = 1):
        """The zone governing the deadline of ``member``'s part ``copy_no``
        (see :meth:`part_date`)."""
        return get_zone(self.part_date(member, "deadline", copy_no)[1])

    def start_date_for(self, member, copy_no: int = 1):
        """The effective start date of ``member``'s part ``copy_no``: its
        own, else (a duplicate) its original's own, else the task's. None
        when none exists."""
        return self.part_date(member, "start_date", copy_no)[0]

    def deadline_for(self, member, copy_no: int = 1):
        """The effective deadline of ``member``'s part ``copy_no``: its own,
        else (a duplicate) its original's own, else the task's. None when
        none exists."""
        return self.part_date(member, "deadline", copy_no)[0]

    def next_deadline_for(self, member):
        """``(deadline, zone name, copy_no, source)``: the earliest effective
        deadline among ``member``'s parts not yet done -- what they are due
        on next -- or their original's once every part is done. The
        deadline is None when neither they nor the task has one; ``source``
        is as :meth:`part_date` gives it ("task" when it is the task's)."""
        entries = self.date_entries()
        current = self.current_parts()
        copies = sorted(
            {n for (mid, n) in current if mid == member.pk} | {1}
        )
        open_parts = [
            n for n in copies
            if (log := current.get((member.pk, n))) is None
            or log.status != TaskStatus.COMPLETED
        ]
        best = None
        for n in open_parts or [1]:
            value, zone, source = self.part_date(member, "deadline", n, entries=entries)
            if best is None or (
                value is not None and (best[0] is None or value < best[0])
            ):
                best = (value, zone, n, source)
        return best

    def personal_contribution_types(self) -> dict:
        """Each part's own contribution type on this task, keyed by
        ``(member id, copy_no)`` — only parts a Lead gave one
        (``AssigneeContributionType``)."""
        return {
            (o.member_id, o.copy_no): o.contribution_type
            for o in self.assignee_contribution_types.all()
        }

    def contribution_type_for(self, member, copy_no: int = 1) -> str:
        """The effective contribution type of ``member``'s part ``copy_no``:
        the part's own, if a Lead set one, else the task's. This is what the
        part's credit is recorded under. A duplicate does not borrow the
        original's own type: each part has its own, or follows the task."""
        if member is not None and member.pk is not None:
            own = self.personal_contribution_types().get((member.pk, copy_no))
            if own:
                return own
        return self.contribution_type

    @property
    def assignee_count(self) -> int:
        return self.assigned_members.count()

    @property
    def assignees_done_count(self) -> int:
        """Number of assignees every one of whose parts (the original and
        each duplicate) has its current TaskLog COMPLETED."""
        return sum(
            1
            for logs in self._parts_by_member().values()
            if all(
                log is not None and log.status == TaskStatus.COMPLETED
                for log in logs
            )
        )

    @property
    def all_assignees_done(self) -> bool:
        """True when every assignee's current TaskLog is COMPLETED.

        Vacuously true when the task has no assignees.
        """
        return self.assignees_done_count >= self.assignee_count

    @property
    def assignees_reviewed_count(self) -> int:
        """Number of assignees every one of whose parts carries a review."""
        return sum(
            1
            for logs in self._parts_by_member().values()
            if all(log is not None and log.is_reviewed for log in logs)
        )

    @property
    def progress(self) -> "TaskProgress":
        """How far along the task is, for its Open / In progress / Closed icon.

        The percentage counts the steps the parts have taken out of the steps
        they have to take: every assignee's part is marked done, on a task
        under review (:attr:`needs_review`) reviewed, and verified by a Lead,
        so each part is two steps, or three. Only a part still marked done
        counts its review and verification, as undoing the mark clears them.
        A verified part counts its review step as taken even with no review:
        verifying freezes the part, so it takes no review after
        (``views._task_status_context``) and nothing is left to wait on.
        A task the Lead has closed is
        Closed whatever the figure; an open one is In progress once any step
        is taken, and Open before that or while nobody is assigned.

        Reads the prefetched ``assigned_members``, ``task_logs`` and
        ``reviewers`` when a view has them. Not cached, for the reason
        ``_deadline_state`` gives.
        """
        assignees = list(self.assigned_members.all())
        parts = parts_of(assignees, self.current_parts())
        counts_review = self.needs_review
        done = reviewed = verified = review_steps = 0
        for _member, _copy_no, log in parts:
            if log is None or log.status != TaskStatus.COMPLETED:
                continue
            done += 1
            if log.is_reviewed:
                reviewed += 1
            if log.is_verified:
                verified += 1
            if log.is_reviewed or log.is_verified:
                review_steps += 1
        # Each part counts, a duplicate as much as an original.
        total = len(parts) * (3 if counts_review else 2)
        taken = done + (review_steps if counts_review else 0) + verified
        # Floored, so 100% means every step is taken, but never down to 0%
        # once one is.
        percent = max(1, taken * 100 // total) if taken else 0
        if self.status == TaskStatus.COMPLETED:
            state = TaskProgress.CLOSED
        elif taken:
            state = TaskProgress.IN_PROGRESS
        else:
            state = TaskProgress.OPEN
        return TaskProgress(
            state=state,
            percent=percent,
            assignees=len(assignees),
            parts=len(parts),
            done=done,
            reviewed=reviewed,
            verified=verified,
            counts_review=counts_review,
        )

    # -- Review helpers -----------------------------------------------------
    @property
    def needs_review(self) -> bool:
        """True when submissions on this task have to be signed off.

        Read off the reviewer set, because that is the fact of the matter:
        naming a reviewer is what puts a task under review, and taking the
        last one off lifts it again. A task can therefore never end up
        requiring a sign-off with nobody able to give it — which would be a
        task nobody could finish.

        ``requires_review`` is how the form says the same thing: ticking it
        reveals the reviewers field and asks for at least one, unticking it
        clears them. The flag is the intent; the reviewers are the rule.
        """
        return self.reviewers.exists()

    def is_reviewer(self, member) -> bool:
        """True when ``member`` is currently a reviewer on this task.

        Asked of the live ``reviewers`` set on every render rather than
        cached anywhere, so adding or removing a reviewer takes effect
        immediately — including for a member who is also an assignee.
        """
        if member is None or member.pk is None:
            return False
        return self.reviewers.filter(pk=member.pk).exists()

    def part_reviewers_by_part(self) -> dict[tuple[int, int], set[int]]:
        """``{(assignee id, copy_no): {reviewer id, ...}}`` for every part a
        Lead assigned reviewers to of its own (``AssigneeReviewer``). Read
        it through :func:`resolve_part_reviewers`, which lets a duplicate
        with none of its own follow its original's.

        Reads ``assignee_reviewers.all()``, so a prefetch serves it.
        """
        result: dict[tuple[int, int], set[int]] = {}
        for row in self.assignee_reviewers.all():
            result.setdefault((row.member_id, row.copy_no), set()).add(row.reviewer_id)
        return result

    def part_reviewers_by_member(self) -> dict[int, set[int]]:
        """``{assignee id: {reviewer id, ...}}`` for every original part a
        Lead assigned reviewers to. A part missing from the map is open to
        all the task's reviewers. Duplicates: :meth:`part_reviewers_by_part`.
        """
        return {
            member_id: ids
            for (member_id, copy_no), ids in self.part_reviewers_by_part().items()
            if copy_no == 1
        }

    def part_reviewer_ids(self, assignee, copy_no: int = 1) -> set[int]:
        """The reviewers a Lead assigned to ``assignee``'s part ``copy_no``,
        as ``ProjectMember`` ids: its own, else (a duplicate) its
        original's. Empty when none were: the part is then open to every
        one of the task's reviewers."""
        if assignee is None:
            return set()
        assignee_id = getattr(assignee, "pk", assignee)
        return resolve_part_reviewers(
            self.part_reviewers_by_part(), assignee_id, copy_no
        )[0]

    def may_review_part(
        self, member, assignee, *, copy_no: int = 1, is_lead: bool = False
    ) -> bool:
        """True when ``member`` may review ``assignee``'s part ``copy_no`` of
        this task.

        Nobody reviews on a task that asks for no review, and nobody reviews
        their own part -- not even a Lead: a submission is reviewed by
        someone other than the person who made it. Otherwise a Lead
        (``is_lead``) reviews any part; a reviewer reviews a part a Lead
        assigned them to, and any part a Lead assigned nobody to. A reviewer
        the Lead did not assign to a part cannot review it.

        The single statement of the rule: the review endpoint and the
        status block ask it here, and ``TaskQuerySet.with_waiting_on`` and
        ``apps.reminders.services.remindable_reviewers`` say the same.
        """
        if not self.needs_review:
            return False
        if is_own_part(member, assignee):
            return False
        if is_lead:
            return True
        if not self.is_reviewer(member):
            return False
        assigned = self.part_reviewer_ids(assignee, copy_no)
        return not assigned or member.pk in assigned



def resolve_part_reviewers(by_part, member_id, copy_no=1):
    """``(reviewer ids, source)`` for ``member_id``'s part ``copy_no``, from
    :meth:`Task.part_reviewers_by_part`'s map: the part's own (source
    ``"own"``), else for a duplicate its original's (``"original"``), else
    none -- open to every reviewer (``"task"``)."""
    own = by_part.get((member_id, copy_no))
    if own:
        return set(own), "own"
    if copy_no != 1 and by_part.get((member_id, 1)):
        return set(by_part[(member_id, 1)]), "original"
    return set(), "task"


def is_own_part(member, assignee) -> bool:
    """True when ``assignee``'s part is ``member``'s own: the same
    membership, or a team membership one of ``member``'s people is in (a
    team's part is each of its people's own). Either may be a
    ``ProjectMember`` or its id; None is never anyone's."""
    member_id = getattr(member, "pk", member)
    assignee_id = getattr(assignee, "pk", assignee)
    if member_id is None or assignee_id is None:
        return False
    if member_id == assignee_id:
        return True
    from django.contrib.auth import get_user_model

    return (
        get_user_model()
        .objects.filter(project_memberships=member_id)
        .filter(project_memberships=assignee_id)
        .exists()
    )

class TaskLog(models.Model):
    """Audit trail of task assignment and completion events."""

    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(
        max_length=32,
        choices=TaskStatus.choices,
        default=TaskStatus.NOT_COMPLETED,
    )
    metadata = models.JSONField(null=True, blank=True)
    completed_as = models.CharField(
        max_length=16,
        choices=CompletedAs.choices,
        default=CompletedAs.INDIVIDUAL,
    )
    assigned_to = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.CASCADE,
        related_name="task_logs_assigned",
    )
    copy_no = models.PositiveSmallIntegerField(
        default=1,
        help_text=(
            "Which of the assignee's parts this entry belongs to: 1 for the "
            "part they were assigned, 2 and up for each duplicate a Lead "
            "added (``PartDuplicate``). Each part has its own Done, review "
            "and verification, and earns its own credit. A member's current "
            "entry for a part is their newest with that number."
        ),
    )
    completed_by = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="task_logs_completed",
    )
    task = models.ForeignKey(
        Task,
        on_delete=models.CASCADE,
        related_name="task_logs",
    )
    approved = models.BooleanField(null=True, blank=True)
    completed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When this entry was marked COMPLETED. Distinct from created_at, "
            "which is when the entry was seeded on assignment. Null on entries "
            "that are not complete, and on ones completed before this field "
            "existed."
        ),
    )
    reviewed_by = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="task_logs_reviewed",
        help_text=(
            "The reviewer who signed this submission off. Kept as written "
            "even if they later stop being a reviewer on the task, so the "
            "record still names who reviewed it; nulled only if their "
            "membership row is deleted outright."
        ),
    )
    reviewed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When a reviewer signed this submission off. Null means not "
            "reviewed: the pair is cleared when the reviewer undoes their "
            "review, and when the assignee reverts their own done mark."
        ),
    )
    verified_by = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="task_logs_verified",
        help_text=(
            "The Lead who verified this member's contribution, which is what "
            "credits them for it. Nulled only if the Lead's membership row is "
            "deleted outright; the credit they wrote stands."
        ),
    )
    verified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When a Lead verified this contribution. Null means not verified: "
            "the pair is cleared when the Lead withdraws the verification, and "
            "when the assignee reverts their own done mark."
        ),
    )
    attachment_note = models.TextField(
        max_length=1000,
        blank=True,
        default="",
        help_text=(
            "The assignee's one note on their attachments, covering every link "
            "they gave (``attachments``). Shown only to the assignee, the "
            "task's reviewers and the project's Leads."
        ),
    )
    attachments_updated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the assignee last set or changed their attachments (the note "
            "and the ``attachments`` links). Kept when they undo their "
            "done mark, as the attachments are, so they are still there "
            "if they mark it done again."
        ),
    )
    # Comments left with a verdict: the reviewer's with their review, the
    # Lead's with their verification. Each belongs to its verdict and goes
    # when it is withdrawn (or when the done mark under it is undone). Shown
    # only to the assignee, the task's reviewers and the project's Leads.
    review_comment = models.TextField(max_length=2000, blank=True, default="")
    review_comment_updated_at = models.DateTimeField(null=True, blank=True)
    verify_comment = models.TextField(max_length=2000, blank=True, default="")
    verify_comment_updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["task"]),
            models.Index(fields=["assigned_to"]),
            models.Index(fields=["completed_by"]),
            models.Index(fields=["reviewed_by"]),
            models.Index(fields=["verified_by"]),
            models.Index(fields=["task", "assigned_to", "copy_no"]),
        ]

    def __str__(self) -> str:
        return f"TaskLog #{self.pk} (task {self.task_id})"

    @property
    def is_duplicate(self) -> bool:
        """True for a duplicate part (copy 2 and up) rather than the original."""
        return self.copy_no > 1

    @property
    def is_reviewed(self) -> bool:
        """True when a reviewer has signed this submission off.

        ``reviewed_at`` is the flag: it is the field the review flow sets and
        clears together with ``reviewed_by``. Distinct from ``approved``,
        which is the Lead's ledger-writing verdict on the full detail page.
        """
        return self.reviewed_at is not None

    @property
    def is_verified(self) -> bool:
        """True when a Lead has verified this contribution.

        ``verified_at`` is the flag, set and cleared together with
        ``verified_by``, as ``reviewed_at`` is for reviews.
        """
        return self.verified_at is not None

    @property
    def is_reviewable(self) -> bool:
        """True when there is a submission here for a reviewer to act on."""
        return self.status == TaskStatus.COMPLETED


# The most links an assignee can give as attachments for one part.
MAX_ATTACHMENTS = 10


class TaskAttachment(models.Model):
    """One link in the attachments an assignee gave for their part.

    Belongs to the assignee's TaskLog (their submission), in the order they
    gave it; the one note covering all of them is ``TaskLog.attachment_note``.
    The links are replaced whole each time they save their attachments
    (``services.set_attachments``). Shown only to the assignee, the task's
    reviewers and the project's Leads.
    """

    task_log = models.ForeignKey(
        TaskLog,
        on_delete=models.CASCADE,
        related_name="attachments",
    )
    url = models.URLField(
        max_length=500,
        help_text="A link to the work (a document, a folder, a pull request).",
    )
    position = models.PositiveSmallIntegerField(
        help_text="Where the assignee put this link in their list, from 0."
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "id"]
        indexes = [models.Index(fields=["task_log"])]

    def __str__(self) -> str:
        return f"Attachments #{self.pk} for TaskLog {self.task_log_id}"


class AssigneeDeadline(models.Model):
    """Individual dates a Lead set for one assignee's part on a task: its
    own start date, its own deadline, or both.

    ``copy_no`` says which part: 1 for the member's original, 2 and up for
    a duplicate (``TaskLog.copy_no``). A duplicate's date follows its
    original's own date until a Lead gives the duplicate one of its own,
    and the task's when the original has none either
    (``Task.part_date``); each date resolves on its own.

    The task's own ``start_date`` and ``deadline`` still hold for the task and
    for every other assignee; each date set here replaces the task's for
    ``member`` alone, and may be earlier or later. A date left empty follows
    the task's. The row exists only while at least one of the two is set
    (``services.set_member_dates`` deletes it otherwise). It belongs to the
    assignment: taking the member off the task deletes it
    (``apps.tasks.signals``).
    """

    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="assignee_deadlines"
    )
    member = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.CASCADE,
        related_name="individual_deadlines",
    )
    copy_no = models.PositiveSmallIntegerField(
        default=1,
        help_text="Which of the member's parts: 1 for the original, 2 and up for a duplicate.",
    )
    start_date = models.DateTimeField(null=True, blank=True)
    deadline = models.DateTimeField(null=True, blank=True)
    # Each own date carries its own zone, so a member can start on one
    # clock and be due on another. Empty follows the task's zone; a zone is
    # only kept while its date is (``services.set_member_dates``). A date
    # the member follows from the task stays in the task's zone.
    start_timezone = models.CharField(
        max_length=64,
        blank=True,
        default="",
        validators=[validate_timezone],
        help_text=(
            "IANA timezone governing this member's own start date. Empty "
            "follows the task's zone."
        ),
    )
    deadline_timezone = models.CharField(
        max_length=64,
        blank=True,
        default="",
        validators=[validate_timezone],
        help_text=(
            "IANA timezone governing this member's own deadline. Empty "
            "follows the task's zone."
        ),
    )
    # Why each own date was given, shown beside it in the completion
    # table's details row. Like a zone, a reason goes with its date.
    start_reason = models.CharField(max_length=500, blank=True, default="")
    deadline_reason = models.CharField(max_length=500, blank=True, default="")
    set_by = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="The Lead who last set these dates.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["task", "member", "copy_no"],
                name="unique_assignee_part_deadline",
            )
        ]
        indexes = [models.Index(fields=["member", "deadline"])]

    def __str__(self) -> str:
        return (
            f"Individual dates for member {self.member_id} part {self.copy_no} "
            f"on task {self.task_id}"
        )

    ZONE_FIELDS = {"start_date": "start_timezone", "deadline": "deadline_timezone"}
    REASON_FIELDS = {"start_date": "start_reason", "deadline": "deadline_reason"}

    def zone_name(self, date_field: str) -> str:
        """The zone name governing this member's own ``date_field``
        ("start_date" or "deadline"): its own zone, else the task's."""
        return getattr(self, self.ZONE_FIELDS[date_field]) or self.task.timezone

    @property
    def start_tz(self):
        """The ``ZoneInfo`` governing this member's own start date."""
        return get_zone(self.zone_name("start_date"))

    @property
    def deadline_tz(self):
        """The ``ZoneInfo`` governing this member's own deadline."""
        return get_zone(self.zone_name("deadline"))


class AssigneeContributionType(models.Model):
    """A contribution type a Lead set for one assignee's part on a task.

    The task's own ``contribution_type`` still holds for the task and for
    every other part; the type set here replaces it for ``member``'s part
    ``copy_no`` alone -- their original (1) or one duplicate (2 and up) --
    so that part's credit is recorded under it when it is verified
    (``Task.contribution_type_for``). Each part has its own: a duplicate
    does not borrow the original's. The row exists only while the part has
    a type of its own: putting it back on the task's deletes it
    (``services.set_member_contribution_type``). It belongs to the
    assignment: taking the member off the task deletes every one of theirs
    (``apps.tasks.signals``), and removing a duplicate deletes its own.
    """

    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="assignee_contribution_types"
    )
    member = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.CASCADE,
        related_name="individual_contribution_types",
    )
    copy_no = models.PositiveSmallIntegerField(
        default=1,
        help_text="Which of the member's parts: 1 for the original, 2 and up for a duplicate.",
    )
    contribution_type = models.CharField(
        max_length=32,
        choices=ContributionType.choices,
    )
    set_by = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="The Lead who last set this type.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["task", "member", "copy_no"],
                name="unique_assignee_part_contribution_type",
            )
        ]

    def __str__(self) -> str:
        return (
            f"Contribution type {self.contribution_type} for member "
            f"{self.member_id} part {self.copy_no} on task {self.task_id}"
        )


class AssigneeReviewer(models.Model):
    """One reviewer a Lead assigned to one assignee's part of a task.

    ``copy_no`` says which part: 1 for the original, 2 and up for a
    duplicate. A duplicate with no rows of its own follows its original's
    (``Task.part_reviewer_ids``).

    A part with any of these rows may be reviewed only by the reviewers they
    name (and by Leads, who review any part); a part with none is open to
    every one of the task's reviewers, as before. The reviewers named here
    are always drawn from the task's own ``reviewers``, which stay the
    task's single list of reviewers and what puts it under review at all
    (``Task.needs_review``).

    The rows belong to the assignment on both sides: taking the assignee off
    the task, or the reviewer off its reviewers, deletes them
    (``apps.tasks.signals``). A part whose last assigned reviewer goes falls
    back to being open to every reviewer. A review already given stands
    whatever happens here: these rows decide who may review next, not who
    did.
    """

    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="assignee_reviewers"
    )
    member = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.CASCADE,
        related_name="part_reviewer_rows",
        help_text="The assignee whose part this reviewer reviews.",
    )
    copy_no = models.PositiveSmallIntegerField(
        default=1,
        help_text="Which of the member's parts: 1 for the original, 2 and up for a duplicate.",
    )
    reviewer = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.CASCADE,
        related_name="assigned_part_reviews",
        help_text="The reviewer assigned to the part. One of the task's reviewers.",
    )
    set_by = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="The Lead who assigned this reviewer to the part.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["task", "member", "copy_no", "reviewer"],
                name="unique_assignee_part_reviewer",
            )
        ]
        indexes = [models.Index(fields=["reviewer"])]

    def __str__(self) -> str:
        return (
            f"Reviewer {self.reviewer_id} for member {self.member_id}'s part "
            f"on task {self.task_id}"
        )


#: The most parts one member can hold on a task: their original and up to
#: this many less one duplicates.
MAX_PARTS_PER_MEMBER = 20
#: The most duplicates one request, or one Lead action, adds at once.
MAX_COPIES_PER_REQUEST = 5


class PartDuplicateStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    APPROVED = "APPROVED", "Approved"
    DECLINED = "DECLINED", "Declined"
    CANCELLED = "CANCELLED", "Cancelled"


class PartDuplicateOrigin(models.TextChoices):
    #: The assignee asked for it, and a Lead decided.
    REQUESTED = "REQUESTED", "Requested by the assignee"
    #: A Lead duplicated the part directly.
    LEAD = "LEAD", "Duplicated by a Lead"


class PartDuplicate(models.Model):
    """The record of one duplication of an assignee's part on a task.

    Some people do a task's work more than once -- another round of data
    collection, a second analysis -- and that can earn them more than one
    contribution. A duplicate is a second (third, ...) part for the same
    member (``TaskLog.copy_no`` 2 and up): it is marked done, reviewed and
    verified on its own, and each verified duplicate writes one more
    ``ContributionRecord``, under its own contribution type.

    A row is written either way a duplicate comes about:

    - ``REQUESTED``: the assignee asks (``PENDING``), saying why and maybe
      proposing a type; a Lead approves (``APPROVED``) or declines
      (``DECLINED``), or the assignee withdraws it (``CANCELLED``);
    - ``LEAD``: a Lead duplicates the part directly (``APPROVED`` at once).

    ``copy_nos`` names the parts an approval made. They are never reused:
    a Lead removing a duplicate (``removed_copy_nos``) leaves its number
    taken, so the audit trail and this row keep saying which part was which.
    The rows stay for the record when parts are removed or the member comes
    off the task; only deleting the task or the membership takes them.
    """

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="part_duplicates"
    )
    member = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.CASCADE,
        related_name="part_duplicates",
        help_text="The assignee whose part is duplicated.",
    )
    origin = models.CharField(
        max_length=16,
        choices=PartDuplicateOrigin.choices,
        default=PartDuplicateOrigin.REQUESTED,
    )
    status = models.CharField(
        max_length=16,
        choices=PartDuplicateStatus.choices,
        default=PartDuplicateStatus.PENDING,
    )
    copies = models.PositiveSmallIntegerField(
        default=1, help_text="How many duplicates were asked for, or made."
    )
    reason = models.TextField(
        max_length=1000,
        blank=True,
        default="",
        help_text=(
            "Why: the assignee's reason with a request, or the Lead's note "
            "when they duplicated it themselves."
        ),
    )
    proposed_type = models.CharField(
        max_length=32,
        choices=ContributionType.choices,
        blank=True,
        default="",
        help_text=(
            "The contribution type the assignee proposed for the duplicates; "
            "empty for the task's."
        ),
    )
    contribution_type = models.CharField(
        max_length=32,
        choices=ContributionType.choices,
        blank=True,
        default="",
        help_text=(
            "The type the duplicates were made with, once approved; empty "
            "when they follow the task's. Each can be changed afterwards."
        ),
    )
    copy_nos = models.JSONField(
        default=list,
        blank=True,
        help_text="The part numbers (TaskLog.copy_no) an approval made.",
    )
    removed_copy_nos = models.JSONField(
        default=list,
        blank=True,
        help_text="Those of ``copy_nos`` a Lead has since removed.",
    )
    requested_by = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Who asked: the assignee, or the Lead who duplicated it.",
    )
    decided_by = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.TextField(max_length=1000, blank=True, default="")

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["task", "member"]),
            models.Index(fields=["status"]),
        ]
        constraints = [
            # One open request per part-holder per task at a time.
            models.UniqueConstraint(
                fields=["task", "member"],
                condition=Q(status="PENDING"),
                name="one_pending_part_duplicate",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"PartDuplicate #{self.pk} ({self.status}) for member "
            f"{self.member_id} on task {self.task_id}"
        )

    @property
    def is_pending(self) -> bool:
        return self.status == PartDuplicateStatus.PENDING

    @property
    def proposed_type_label(self) -> str:
        return dict(ContributionType.choices).get(self.proposed_type, "")

    @property
    def contribution_type_label(self) -> str:
        return dict(ContributionType.choices).get(self.contribution_type, "")

    @property
    def live_copy_nos(self) -> list[int]:
        """The parts this made that have not been removed."""
        removed = set(self.removed_copy_nos or [])
        return [n for n in (self.copy_nos or []) if n not in removed]


class ActivityEvent(models.TextChoices):
    CREATED = "CREATED", "Created"
    MEMBER_ADDED = "MEMBER_ADDED", "Member added"
    MEMBER_DONE = "MEMBER_DONE", "Member marked done"
    MEMBER_UNDONE = "MEMBER_UNDONE", "Member undid completion"
    PART_DUPLICATED = "PART_DUPLICATED", "Part duplicated"
    PART_DUPLICATE_REMOVED = "PART_DUPLICATE_REMOVED", "Duplicate part removed"
    DUPLICATE_REQUESTED = "DUPLICATE_REQUESTED", "Duplicate requested"
    DUPLICATE_DECLINED = "DUPLICATE_DECLINED", "Duplicate request declined"


class TaskActivity(models.Model):
    """Chronological activity feed for a task."""

    created_at = models.DateTimeField(auto_now_add=True)
    event = models.CharField(max_length=32, choices=ActivityEvent.choices)
    task = models.ForeignKey(
        Task,
        on_delete=models.CASCADE,
        related_name="activities",
    )
    actor = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="task_activities_acted",
    )
    member = models.ForeignKey(
        "projects.ProjectMember",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="task_activities_affected",
    )
    detail = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="What the event concerned, in a few words (e.g. which parts).",
    )

    class Meta:
        ordering = ["created_at"]
        indexes = [models.Index(fields=["task"])]

    def __str__(self) -> str:
        return f"TaskActivity #{self.pk} ({self.event}) for task {self.task_id}"
