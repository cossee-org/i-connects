"""Duplicating an assignee's part: more than one contribution for one task.

A member who did a task's work more than once -- another round of data
collection, a second analysis -- can be credited for each time. A Lead
duplicates their part (:func:`duplicate_part`), or the assignee asks for it
(:func:`request_duplicate`) and a Lead decides (:func:`decide_request`).

Each duplicate is a part of its own (``TaskLog.copy_no`` 2 and up): it is
marked done, reviewed where the task asks for review, and verified, on its
own, and each verified duplicate writes one more ``ContributionRecord``
under that part's contribution type -- the task's, or one of its own.

Every duplication is kept on record as a ``PartDuplicate`` row and in the
audit log, and shows in the task's activity feed. A Lead can remove a
duplicate that is not verified (:func:`remove_part_copy`); its number is
never used again, so the record keeps saying which part was which.

Only on projects tracking contributions as CRediT, where a part is worth
something, and only while the task is open, as for every change to it.
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from apps.audit.services import AuditAction, log_action
from apps.core.enums import (
    CompletedAs,
    ContributionType,
    MemberPrivileges,
    TaskStatus,
)
from apps.projects.models import ProjectMember
from apps.tasks.models import (
    MAX_COPIES_PER_REQUEST,
    MAX_PARTS_PER_MEMBER,
    ActivityEvent,
    AssigneeContributionType,
    AssigneeDeadline,
    AssigneeReviewer,
    PartDuplicate,
    PartDuplicateOrigin,
    PartDuplicateStatus,
    Task,
    TaskActivity,
    TaskLog,
)

#: The longest reason, or note, a request or a decision takes.
MAX_REASON = 1000


class DuplicateRefused(ValueError):
    """A duplication, request or removal that cannot be made; the message
    says why, in words fit to show the person who asked."""


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def duplication_refusal(task: Task, member: ProjectMember | None) -> str:
    """Why ``member``'s part of ``task`` cannot be duplicated now, or ""."""
    if not task.project.tracks_credit:
        return "Parts can be duplicated only on a project tracking CRediT contributions."
    if task.status == TaskStatus.COMPLETED:
        return "This task is closed. A Lead has to re-open it first."
    if member is None or not task.assigned_members.filter(pk=member.pk).exists():
        return "Only an assignee's part can be duplicated."
    return ""


def part_count(task: Task, member: ProjectMember) -> int:
    """How many parts ``member`` holds on ``task``: their original and each
    duplicate still standing."""
    copies = set(
        task.task_logs.filter(assigned_to=member).values_list("copy_no", flat=True)
    )
    return len(copies | {1})


def copies_left(task: Task, member: ProjectMember) -> int:
    """How many more duplicates ``member`` can be given on ``task``."""
    return max(0, MAX_PARTS_PER_MEMBER - part_count(task, member))


def _next_copy_no(task: Task, member: ProjectMember) -> int:
    """The next unused part number for ``member`` on ``task``: past every
    part they hold and every one ever made and since removed."""
    highest = (
        task.task_logs.filter(assigned_to=member).aggregate(n=Max("copy_no"))["n"] or 1
    )
    for row in PartDuplicate.objects.filter(task=task, member=member):
        for n in row.copy_nos or []:
            highest = max(highest, int(n))
    return highest + 1


def _clean_type(value) -> str:
    """A valid contribution type, or "" for the task's."""
    value = (value or "").strip()
    if value and value not in ContributionType.values:
        raise DuplicateRefused("Choose a valid contribution type.")
    return value


def _clean_copies(copies) -> int:
    try:
        copies = int(copies)
    except (TypeError, ValueError):
        raise DuplicateRefused("Say how many duplicates.")
    if not 1 <= copies <= MAX_COPIES_PER_REQUEST:
        raise DuplicateRefused(
            f"Ask for between 1 and {MAX_COPIES_PER_REQUEST} duplicates at a time."
        )
    return copies


def _clean_text(text) -> str:
    text = (text or "").strip()
    if len(text) > MAX_REASON:
        raise DuplicateRefused(f"Keep it to {MAX_REASON} characters or fewer.")
    return text


def _type_label(value: str) -> str:
    return dict(ContributionType.choices).get(value, "")


def part_label(copy_no: int) -> str:
    """How a part is named to people: "Duplicate 2", or "Original"."""
    return f"Duplicate {copy_no}" if copy_no > 1 else "Original"


# ---------------------------------------------------------------------------
# A Lead duplicates, or removes a duplicate
# ---------------------------------------------------------------------------


@transaction.atomic
def duplicate_part(
    *,
    task: Task,
    member: ProjectMember,
    lead: ProjectMember | None,
    copies: int = 1,
    contribution_type: str | None = None,
    note: str = "",
    request: PartDuplicate | None = None,
    deadline=None,
) -> PartDuplicate:
    """Give ``member`` ``copies`` more parts on ``task``.

    ``deadline``, when given, is every new part's own due date (in the
    task's zone); without one they follow the original's (``Task.part_date``).

    Each new part is seeded with an entry of its own, not done, so it shows
    in the Completion section and waits on its own Done, review and
    verification. ``contribution_type`` gives every new part that type of its
    own (each can be changed afterwards); empty or None leaves them on the
    task's.

    ``request`` is the assignee's pending request this approves, which then
    records the decision; without one, a ``LEAD`` row records the Lead
    doing it directly. Callers check that ``lead`` is a Lead. Raises
    :class:`DuplicateRefused` when the part cannot be duplicated.
    """
    if refusal := duplication_refusal(task, member):
        raise DuplicateRefused(refusal)
    copies = _clean_copies(copies)
    contribution_type = _clean_type(contribution_type)
    note = _clean_text(note)
    if copies > copies_left(task, member):
        raise DuplicateRefused(
            f"A member can hold at most {MAX_PARTS_PER_MEMBER} parts on one task "
            f"({copies_left(task, member)} more for {member.display_name})."
        )
    if request is not None and not request.is_pending:
        raise DuplicateRefused("That request has already been decided.")
    if deadline is not None:
        # A start of the member's own (which the new parts follow) must not
        # fall after it.
        start, start_zone, source = task.part_date(member, "start_date", 1)
        if source != "task" and start is not None and start > deadline:
            from apps.tasks.timezones import format_when

            raise DuplicateRefused(
                f"The due date ({format_when(deadline, task.timezone)}) must be on "
                f"or after {member.display_name}'s start date "
                f"({format_when(start, start_zone)})."
            )

    first = _next_copy_no(task, member)
    copy_nos = list(range(first, first + copies))
    completed_as = CompletedAs.TEAM if member.name else CompletedAs.INDIVIDUAL
    for copy_no in copy_nos:
        TaskLog.objects.create(
            task=task, assigned_to=member, copy_no=copy_no, completed_as=completed_as
        )
        if contribution_type:
            AssigneeContributionType.objects.create(
                task=task,
                member=member,
                copy_no=copy_no,
                contribution_type=contribution_type,
                set_by=lead,
            )
        if deadline is not None:
            AssigneeDeadline.objects.create(
                task=task, member=member, copy_no=copy_no, deadline=deadline,
                set_by=lead,
            )

    now = timezone.now()
    if request is not None:
        record = request
        record.status = PartDuplicateStatus.APPROVED
        record.copies = copies
        record.contribution_type = contribution_type
        record.copy_nos = copy_nos
        record.decided_by = lead
        record.decided_at = now
        record.decision_note = note
        record.save()
    else:
        record = PartDuplicate.objects.create(
            task=task,
            member=member,
            origin=PartDuplicateOrigin.LEAD,
            status=PartDuplicateStatus.APPROVED,
            copies=copies,
            reason=note,
            contribution_type=contribution_type,
            copy_nos=copy_nos,
            requested_by=lead,
            decided_by=lead,
            decided_at=now,
        )

    detail = ", ".join(part_label(n) for n in copy_nos)
    _log(
        AuditAction.TASK_PART_DUPLICATED,
        task=task,
        actor=lead,
        record=record,
        extra={
            "copy_nos": copy_nos,
            "contribution_type": contribution_type,
            "note": note,
            "deadline": deadline.isoformat() if deadline is not None else None,
        },
    )
    TaskActivity.objects.create(
        task=task,
        event=ActivityEvent.PART_DUPLICATED,
        actor=lead,
        member=member,
        detail=detail,
    )
    _notify(
        member.users.values_list("id", flat=True),
        exclude=lead,
        task=task,
        title=f"Your part was duplicated: {task.name}",
        body=(
            f"{_name(lead)} gave you {copies} more part{'s' if copies > 1 else ''} "
            f"({detail})"
            + (f", credited as {_type_label(contribution_type)}" if contribution_type else "")
            + ". Mark each one done when you have done it; each verified part "
            "counts as a contribution."
            + (f"\n\nNote: {note}" if note else "")
        ),
    )
    return record


@transaction.atomic
def remove_part_copy(
    *, task: Task, member: ProjectMember, copy_no: int, lead: ProjectMember | None
) -> None:
    """Take a duplicate part off ``member`` (never their original).

    Refused while the part is verified: its credit would go with it
    unexplained, so a Lead withdraws the verification first. The part's
    entries go, with its attachments and its own type; comments left on it
    move to the member's original part, so no conversation is lost. Its
    number stays taken, and the removal is recorded on the
    ``PartDuplicate`` row that made it and in the audit log.
    """
    from apps.comments.models import Comment
    from apps.contributions.services import (
        sync_reviewer_contribution,
        withdraw_member_contributions,
    )

    if copy_no is None or copy_no <= 1:
        raise DuplicateRefused("A member's original part cannot be removed.")
    if task.status == TaskStatus.COMPLETED:
        raise DuplicateRefused("This task is closed. Re-open it first.")
    logs = list(task.task_logs.filter(assigned_to=member, copy_no=copy_no))
    if not logs:
        raise DuplicateRefused("That part does not exist on this task.")
    current = max(logs, key=lambda log: (log.created_at, log.pk))
    if current.is_verified:
        raise DuplicateRefused(
            "This duplicate is verified. Withdraw the verification first, "
            "which takes back its credit, then remove it."
        )
    snapshot = {
        "done": current.status == TaskStatus.COMPLETED,
        "reviewed": current.is_reviewed,
        "contribution_type": task.contribution_type_for(member, copy_no),
    }
    reviewer = current.reviewed_by

    original = (
        task.task_logs.filter(assigned_to=member, copy_no=1)
        .order_by("-created_at", "-id")
        .first()
    )
    comments = Comment.objects.filter(task_log__in=logs)
    if original is not None:
        comments.update(task_log=original)
    else:
        comments.update(task_log=None, task=task)
    withdraw_member_contributions(task, member, copy_no=copy_no)
    # The part's own settings go with it.
    for model in (AssigneeContributionType, AssigneeDeadline, AssigneeReviewer):
        model.objects.filter(task=task, member=member, copy_no=copy_no).delete()
    TaskLog.objects.filter(pk__in=[log.pk for log in logs]).delete()
    sync_reviewer_contribution(task, reviewer)

    record = next(
        (
            row for row in PartDuplicate.objects.filter(
                task=task, member=member, status=PartDuplicateStatus.APPROVED
            )
            if copy_no in (row.copy_nos or [])
        ),
        None,
    )
    if record is not None:
        record.removed_copy_nos = sorted(set(record.removed_copy_nos or []) | {copy_no})
        record.save(update_fields=["removed_copy_nos", "updated_at"])
    _log(
        AuditAction.TASK_PART_DUPLICATE_REMOVED,
        task=task,
        actor=lead,
        record=record,
        member=member,
        extra={"copy_no": copy_no, **snapshot},
    )
    TaskActivity.objects.create(
        task=task,
        event=ActivityEvent.PART_DUPLICATE_REMOVED,
        actor=lead,
        member=member,
        detail=part_label(copy_no),
    )
    _notify(
        member.users.values_list("id", flat=True),
        exclude=lead,
        task=task,
        title=f"A duplicate part was removed: {task.name}",
        body=f"{_name(lead)} removed your {part_label(copy_no)}.",
    )


# ---------------------------------------------------------------------------
# The assignee asks; a Lead decides
# ---------------------------------------------------------------------------


def pending_request(task: Task, member: ProjectMember) -> PartDuplicate | None:
    """``member``'s open request to duplicate their part of ``task``."""
    return PartDuplicate.objects.filter(
        task=task, member=member, status=PartDuplicateStatus.PENDING
    ).first()


@transaction.atomic
def request_duplicate(
    *,
    task: Task,
    member: ProjectMember,
    requested_by: ProjectMember,
    copies: int = 1,
    reason: str = "",
    proposed_type: str | None = None,
) -> PartDuplicate:
    """The assignee asks a Lead to duplicate their part of ``task``.

    ``reason`` is required: it is what the Lead decides on. ``proposed_type``
    is the type they suggest for the duplicates (empty: the task's); the
    Lead can change it when approving. One open request per part at a time.
    Callers check that ``requested_by`` is behind ``member``. Tells the
    project's Leads.
    """
    if refusal := duplication_refusal(task, member):
        raise DuplicateRefused(refusal)
    copies = _clean_copies(copies)
    reason = _clean_text(reason)
    if not reason:
        raise DuplicateRefused("Say why the part should be duplicated.")
    proposed_type = _clean_type(proposed_type)
    if pending_request(task, member) is not None:
        raise DuplicateRefused(
            "There is already a request waiting on a Lead for this part."
        )
    if copies > copies_left(task, member):
        raise DuplicateRefused(
            f"At most {MAX_PARTS_PER_MEMBER} parts per member on one task "
            f"({copies_left(task, member)} more)."
        )
    record = PartDuplicate.objects.create(
        task=task,
        member=member,
        origin=PartDuplicateOrigin.REQUESTED,
        status=PartDuplicateStatus.PENDING,
        copies=copies,
        reason=reason,
        proposed_type=proposed_type,
        requested_by=requested_by,
    )
    _log(
        AuditAction.TASK_PART_DUPLICATE_REQUESTED,
        task=task,
        actor=requested_by,
        record=record,
        extra={"copies": copies, "reason": reason, "proposed_type": proposed_type},
    )
    TaskActivity.objects.create(
        task=task,
        event=ActivityEvent.DUPLICATE_REQUESTED,
        actor=requested_by,
        member=member,
        detail=f"{copies} more part{'s' if copies > 1 else ''}",
    )
    _notify(
        _lead_user_ids(task),
        exclude=requested_by,
        task=task,
        title=f"Request to duplicate a part: {task.name}",
        body=(
            f"{member.display_name} asked for {copies} more "
            f"part{'s' if copies > 1 else ''} on this task"
            + (f", as {_type_label(proposed_type)}" if proposed_type else "")
            + f". Reason: {reason}\n\nApprove or decline it in the task's "
            "Completion section."
        ),
    )
    return record


@transaction.atomic
def cancel_request(*, record: PartDuplicate, actor: ProjectMember | None) -> PartDuplicate:
    """The assignee withdraws their pending request. A no-op once decided."""
    if not record.is_pending:
        return record
    record.status = PartDuplicateStatus.CANCELLED
    record.decided_by = actor
    record.decided_at = timezone.now()
    record.save(update_fields=["status", "decided_by", "decided_at", "updated_at"])
    _log(
        AuditAction.TASK_PART_DUPLICATE_REQUEST_CANCELLED,
        task=record.task,
        actor=actor,
        record=record,
    )
    return record


@transaction.atomic
def decide_request(
    *,
    record: PartDuplicate,
    lead: ProjectMember | None,
    approve: bool,
    copies: int | None = None,
    contribution_type: str | None = None,
    note: str = "",
    deadline=None,
) -> PartDuplicate:
    """A Lead approves or declines a pending request. ``deadline``, on
    approval, is the new parts' own due date (see :func:`duplicate_part`).

    Approving makes the duplicates (:func:`duplicate_part`), ``copies`` of
    them (the number asked for, by default) with ``contribution_type`` (the
    type proposed, by default; empty for the task's). Declining records the
    decision and ``note``, and tells the assignee either way.
    """
    if not record.is_pending:
        raise DuplicateRefused("That request has already been decided.")
    task = record.task
    if approve:
        return duplicate_part(
            task=task,
            member=record.member,
            lead=lead,
            copies=record.copies if copies is None else copies,
            contribution_type=(
                record.proposed_type if contribution_type is None else contribution_type
            ),
            note=note,
            request=record,
            deadline=deadline,
        )
    note = _clean_text(note)
    record.status = PartDuplicateStatus.DECLINED
    record.decided_by = lead
    record.decided_at = timezone.now()
    record.decision_note = note
    record.save(
        update_fields=["status", "decided_by", "decided_at", "decision_note", "updated_at"]
    )
    _log(
        AuditAction.TASK_PART_DUPLICATE_DECLINED,
        task=task,
        actor=lead,
        record=record,
        extra={"note": note},
    )
    TaskActivity.objects.create(
        task=task,
        event=ActivityEvent.DUPLICATE_DECLINED,
        actor=lead,
        member=record.member,
    )
    _notify(
        record.member.users.values_list("id", flat=True),
        exclude=lead,
        task=task,
        title=f"Request to duplicate your part declined: {task.name}",
        body=f"{_name(lead)} declined it." + (f"\n\nNote: {note}" if note else ""),
    )
    return record


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _name(member: ProjectMember | None) -> str:
    return member.display_name if member is not None else "A Lead"


def _lead_user_ids(task: Task) -> list[int]:
    from apps.projects.models import ProjectPrivilege

    return list(
        ProjectPrivilege.objects.filter(
            project=task.project, privilege=MemberPrivileges.PROJECT_MANAGER
        ).values_list("user_id", flat=True)
    )


def _log(action, *, task, actor, record, member=None, extra=None) -> None:
    member = member or (record.member if record is not None else None)
    log_action(
        action,
        actor=actor.users.first() if actor is not None else None,
        entity=task,
        project=task.project,
        metadata={
            "task_name": task.name,
            "assignee_member_id": member.pk if member is not None else None,
            "assignee": member.display_name if member is not None else "",
            "part_duplicate_id": record.pk if record is not None else None,
            **(extra or {}),
        },
    )


def _notify(user_ids, *, exclude, task, title, body) -> None:
    try:
        from apps.notifications.services import create_notification
    except Exception:  # pragma: no cover
        return
    ids = set(user_ids)
    if exclude is not None:
        ids.difference_update(exclude.users.values_list("id", flat=True))
    if not ids:
        return
    create_notification(
        users=list(ids),
        title=title,
        body=body,
        project=task.project,
        route="tasks:detail",
        route_kwargs={"project_pk": task.project_id, "pk": task.pk},
    )
