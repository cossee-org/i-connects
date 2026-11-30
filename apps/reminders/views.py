"""The project's reminders page — Leads only.

Every reminder sent on the project, newest first: when, by whom, about which
task and what, the note, and each person it reached with what became of the
in-app notification (read or not) and of the email (sent, failed, or not
emailed and why), linking to the email in the project's email log.

A recipient sees their own reminders where they work instead: as the
notification itself, and beside their name in the task's Completion block.
"""

from __future__ import annotations

from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Prefetch
from django.views.generic import ListView

from apps.tasks.mixins import ProjectContextMixin, ProjectManagerRequiredMixin

from .models import Reminder, ReminderKind, ReminderRecipient


class ProjectReminderListView(
    LoginRequiredMixin, ProjectManagerRequiredMixin, ProjectContextMixin, ListView
):
    """``?kind=`` narrows to one kind of reminder; a value that matches none
    is ignored."""

    template_name = "reminders/project_reminders.html"
    context_object_name = "reminders"
    paginate_by = 50

    def get_queryset(self):
        kind = self.request.GET.get("kind")
        self.selected_kind = kind if kind in ReminderKind.values else ""
        queryset = (
            Reminder.objects.filter(project=self.project)
            .select_related("task", "sent_by", "sent_by_user")
            .prefetch_related(
                Prefetch(
                    "recipients",
                    queryset=ReminderRecipient.objects.select_related(
                        "user", "member", "notification", "email_log"
                    ).order_by("id"),
                )
            )
        )
        if self.selected_kind:
            queryset = queryset.filter(kind=self.selected_kind)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["selected_kind"] = self.selected_kind
        context["kind_options"] = [("", "All reminders")] + list(ReminderKind.choices)
        return context
