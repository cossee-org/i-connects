"""Smoke tests for the forms_builder app."""

from __future__ import annotations

import pytest

from apps.forms_builder import schema_to_form, validators
from apps.forms_builder.models import FormVersion
from apps.forms_builder.services import (
    clone_version,
    create_form_with_initial_version,
)


def test_build_form_class_from_simple_schema():
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string", "title": "Name"}},
        "required": ["name"],
    }
    FormCls = schema_to_form.build_form_class(schema)
    form = FormCls()
    assert "name" in form.fields
    assert form.fields["name"].required is True


def test_validate_data_rejects_invalid():
    """``validate_data`` returns a non-empty error list for bad input.

    (Not a jsonschema.ValidationError -- the helper flattens errors into
    a list of human-readable messages.)
    """
    schema = {
        "type": "object",
        "properties": {"age": {"type": "integer"}},
    }
    errors = validators.validate_data(schema, {"age": "not-a-number"})
    assert errors, "expected validation errors for non-integer input"


@pytest.mark.django_db
def test_create_version_clones_schema(user):
    form = create_form_with_initial_version(
        user=user, name="My form", json_schema={"type": "object", "title": "My form"}
    )
    assert FormVersion.objects.filter(form=form).count() == 1
    source = form.versions.first()
    clone_version(source=source)
    assert FormVersion.objects.filter(form=form).count() == 2


@pytest.mark.django_db
def test_a_closed_tasks_survey_takes_no_new_response(client, user):
    """A survey response is a change to its task, so a closed task refuses
    it until a Lead re-opens the task."""
    from django.urls import reverse

    from apps.core.enums import ProjectStatus, TaskStatus
    from apps.projects.models import ProjectMember
    from apps.projects.services import create_project_with_owner
    from apps.tasks.models import KanbanBoard, Task

    project = create_project_with_owner(
        user=user, form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True}
    )
    form = create_form_with_initial_version(
        user=user,
        name="Survey",
        json_schema={"type": "object", "properties": {"answer": {"type": "string", "title": "Answer"}}},
    )
    task = Task.objects.create(
        project=project,
        created_by=ProjectMember.objects.filter(project=project, users=user).first(),
        container=KanbanBoard.objects.filter(project=project).first(),
        container_task_order=0,
        name="Fill it in",
        form_version=form.versions.first(),
        status=TaskStatus.COMPLETED,
    )
    client.force_login(user)
    url = reverse("forms_builder:task_fill", kwargs={"task_pk": task.pk})

    response = client.post(url, {"answer": "Late"})

    assert response.status_code == 302
    task.refresh_from_db()
    assert "form_data" not in (task.tags or {})

    Task.objects.filter(pk=task.pk).update(status=TaskStatus.NOT_COMPLETED)
    client.post(url, {"answer": "On time"})
    task.refresh_from_db()
    assert task.tags["form_data"] == {"answer": "On time"}
