from django.contrib import admin

from .models import (
    AssigneeContributionType,
    AssigneeReviewer,
    KanbanBoard,
    Milestone,
    PartDuplicate,
    Task,
    TaskLog,
)


@admin.register(KanbanBoard)
class KanbanBoardAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "project", "container_order", "created_at")
    search_fields = ("name", "project__name")


@admin.register(Milestone)
class MilestoneAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "project", "start_date", "end_date", "created_at")
    search_fields = ("name", "description", "project__name")


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "project", "container", "status", "is_priority", "deadline", "timezone", "created_at")
    search_fields = ("name", "description", "project__name")
    list_filter = ("status", "is_priority", "auto_assign_new", "anonymous")


@admin.register(TaskLog)
class TaskLogAdmin(admin.ModelAdmin):
    list_display = ("id", "task", "assigned_to", "completed_by", "status", "completed_as", "created_at")
    search_fields = ("task__name",)
    list_filter = ("status", "completed_as", "approved")


@admin.register(AssigneeContributionType)
class AssigneeContributionTypeAdmin(admin.ModelAdmin):
    list_display = ("id", "task", "member", "copy_no", "contribution_type", "set_by", "updated_at")
    search_fields = ("task__name",)
    list_filter = ("contribution_type",)


@admin.register(AssigneeReviewer)
class AssigneeReviewerAdmin(admin.ModelAdmin):
    list_display = ("id", "task", "member", "copy_no", "reviewer", "set_by", "created_at")
    search_fields = ("task__name",)


@admin.register(PartDuplicate)
class PartDuplicateAdmin(admin.ModelAdmin):
    """The record of every duplicated part: read it here, change it through
    the task's Completion section so the parts and the audit log follow."""

    list_display = (
        "id", "task", "member", "origin", "status", "copies", "copy_nos",
        "removed_copy_nos", "contribution_type", "requested_by", "decided_by",
        "created_at",
    )
    list_filter = ("status", "origin")
    search_fields = ("task__name", "reason")
    readonly_fields = [f.name for f in PartDuplicate._meta.fields]

    def has_add_permission(self, request):
        return False
