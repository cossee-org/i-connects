"""URL configuration for the reminders app."""

from __future__ import annotations

from django.urls import path

from . import views

app_name = "reminders"

urlpatterns = [
    path(
        "projects/<int:project_pk>/reminders/",
        views.ProjectReminderListView.as_view(),
        name="project",
    ),
]
