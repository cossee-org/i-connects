"""Smoke tests for the projects app."""

from __future__ import annotations

import re

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse

from apps.audit.models import AuditAction, AuditLog
from apps.core.enums import JoinRequestStatus, MemberPrivileges, ProjectStatus, TaskStatus
from apps.projects.models import (
    ContributionTracking,
    Invitation,
    JoinRequest,
    Project,
    ProjectMember,
    ProjectPrivilege,
)
from apps.projects.services import (
    JoinRequestError,
    LastProjectManagerError,
    approve_join_request,
    assert_pm_self_action_allowed,
    cancel_join_request,
    create_invitation,
    create_join_request,
    create_project_with_owner,
    decline_join_request,
    is_last_project_manager,
    resend_invitation,
)


@pytest.mark.django_db
def test_public_list_is_anonymous_accessible(client):
    response = client.get(reverse("projects:list"))
    assert response.status_code == 200


@pytest.mark.django_db
def test_my_list_requires_login(client):
    response = client.get(reverse("projects:my_list"))
    # Anonymous -> redirect to login.
    assert response.status_code in (301, 302)
    assert "/accounts/login" in response["Location"]


@pytest.mark.django_db
def test_my_list_htmx_search_returns_results_partial_only(client, user):
    create_project_with_owner(
        user=user,
        form_data={"name": "Alpha Findable", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    create_project_with_owner(
        user=user,
        form_data={"name": "Beta Other", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    client.force_login(user)

    response = client.get(
        reverse("projects:my_list"), {"q": "Findable"}, HTTP_HX_REQUEST="true"
    )
    content = response.content.decode()

    assert response.status_code == 200
    assert "Alpha Findable" in content
    assert "Beta Other" not in content
    # The partial doesn't re-render the page shell (sidebar, filter form, etc.).
    assert 'id="filter-form-my"' not in content
    assert 'aria-label="Sidebar navigation"' not in content


@pytest.mark.django_db
def test_create_project_makes_creator_a_pm(client_logged_in, user):
    response = client_logged_in.post(
        reverse("projects:create"),
        {
            "name": "Test Project",
            "description": "A project",
            "abstract": "",
            "keywords": "",
            "status": ProjectStatus.PLANNING,
            "is_public": "on",
            "public_summary": "",
        },
    )
    # Redirects to detail on success.
    assert response.status_code in (301, 302)
    project = Project.objects.get(name="Test Project")
    # Membership + PM privilege exist.
    assert ProjectMember.objects.filter(project=project, users=user).exists()
    assert ProjectPrivilege.objects.filter(
        project=project,
        user=user,
        privilege=MemberPrivileges.PROJECT_MANAGER,
    ).exists()
    assert AuditLog.objects.filter(
        action=AuditAction.PROJECT_CREATED, actor=user, project=project
    ).exists()


@pytest.mark.django_db
def test_create_project_can_select_credit_tracking(client_logged_in, user):
    response = client_logged_in.post(
        reverse("projects:create"),
        {
            "name": "CRediT Project",
            "description": "A project",
            "status": ProjectStatus.PLANNING,
            "is_public": "on",
            "contribution_tracking": ContributionTracking.CREDIT,
        },
    )
    assert response.status_code in (301, 302)
    project = Project.objects.get(name="CRediT Project")
    assert project.contribution_tracking == ContributionTracking.CREDIT


@pytest.mark.django_db
def test_create_project_without_tracking_defaults_to_none(client_logged_in, user):
    response = client_logged_in.post(
        reverse("projects:create"),
        {
            "name": "Untracked Project",
            "description": "A project",
            "status": ProjectStatus.PLANNING,
            "is_public": "on",
        },
    )
    assert response.status_code in (301, 302)
    project = Project.objects.get(name="Untracked Project")
    assert project.contribution_tracking == ContributionTracking.NONE


@pytest.mark.django_db
def test_create_project_seeds_default_kanban_columns(user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Seeded", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    columns = list(project.containers.order_by("container_order"))
    assert [c.name for c in columns] == ["To Do", "In Progress", "Done"]
    assert [c.container_order for c in columns] == [0, 1, 2]


@pytest.mark.django_db
def test_only_pm_can_edit_project(client, user, other_user):
    # User A creates a project (PM).
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P1", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    # User B is a contributor, not a PM.
    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )

    client.force_login(other_user)
    response = client.get(
        reverse("projects:update", kwargs={"pk": project.pk})
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_invitation_code_is_unique_urlsafe(user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Inv", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    invitation = create_invitation(
        project=project,
        email="new@test.com",
        privilege=MemberPrivileges.CONTRIBUTOR,
        added_by="alice",
    )
    code = invitation.invitation_code
    assert isinstance(code, str)
    assert len(code) >= 20
    # URL-safe: only these characters.
    allowed = set(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
    )
    assert set(code).issubset(allowed)
    assert AuditLog.objects.filter(
        action=AuditAction.INVITATION_SENT,
        entity_type="invitation",
        entity_id=invitation.pk,
    ).exists()


@pytest.mark.django_db
def test_resend_invitation_regenerates_code_and_resends_email(user):
    from django.core import mail

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Inv Resend", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    invitation = create_invitation(
        project=project,
        email="new@test.com",
        privilege=MemberPrivileges.CONTRIBUTOR,
        added_by="alice",
    )
    original_code = invitation.invitation_code
    mail.outbox.clear()

    resend_invitation(invitation=invitation, resender=user)
    invitation.refresh_from_db()

    assert invitation.invitation_code != original_code
    assert len(mail.outbox) == 1
    assert invitation.invitation_code in mail.outbox[0].body
    assert AuditLog.objects.filter(
        action=AuditAction.INVITATION_RESENT,
        entity_type="invitation",
        entity_id=invitation.pk,
    ).exists()


# ---------------------------------------------------------------------------
# Invitations show the privilege label (Lead / Member), not the stored value
# ---------------------------------------------------------------------------

PRIVILEGE_LABELS = [
    (MemberPrivileges.CONTRIBUTOR, "Member"),
    (MemberPrivileges.PROJECT_MANAGER, "Lead"),
]


def _invite(user, privilege, **kwargs):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Labels", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    return create_invitation(project=project, privilege=privilege, added_by="Alice", **kwargs)


@pytest.mark.django_db
@pytest.mark.parametrize("privilege,label", PRIVILEGE_LABELS)
def test_invitation_email_names_the_privilege_label(user, privilege, label):
    from django.core import mail

    mail.outbox.clear()
    _invite(user, privilege, email="new@test.com")

    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    html = message.alternatives[0][0]
    assert f"on i-CONNECTS as a {label}." in message.body
    assert f"on i-CONNECTS as a {label}." in html
    for body in (message.body, html):
        assert privilege.value not in body


@pytest.mark.django_db
@pytest.mark.parametrize("privilege,label", PRIVILEGE_LABELS)
def test_invitation_accept_page_names_the_privilege_label(client, user, other_user, privilege, label):
    invitation = _invite(user, privilege, invited_user=other_user)
    client.force_login(other_user)

    response = client.get(
        reverse("projects:accept_or_decline", kwargs={"code": invitation.invitation_code})
    )

    assert response.status_code == 200
    content = response.content.decode()
    assert f"\n        {label}\n      </span>" in content
    assert f">\n        {privilege.value}\n" not in content


@pytest.mark.django_db
@pytest.mark.parametrize("privilege,label", PRIVILEGE_LABELS)
def test_my_invitations_list_names_the_privilege_label(client, user, other_user, privilege, label):
    _invite(user, privilege, invited_user=other_user)
    client.force_login(other_user)

    response = client.get(reverse("projects:my_invitations"))

    assert response.status_code == 200
    content = response.content.decode()
    assert f"\n                  {label}\n                </span>" in content
    assert f">\n                  {privilege.value}\n" not in content


@pytest.mark.django_db
def test_resend_invitation_view_requires_project_manager(client, user, other_user):
    project = _make_project(user)
    invitation = create_invitation(
        project=project,
        email="new@test.com",
        privilege=MemberPrivileges.CONTRIBUTOR,
        added_by="alice",
    )
    # A contributor, not a PM, may not resend.
    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    client.force_login(other_user)
    response = client.post(
        reverse(
            "projects:resend_invitation",
            kwargs={"pk": project.pk, "invitation_pk": invitation.pk},
        )
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_resend_invitation_view_redirects_pm_to_invitation_list(client_logged_in, user):
    project = _make_project(user)
    invitation = create_invitation(
        project=project,
        email="new@test.com",
        privilege=MemberPrivileges.CONTRIBUTOR,
        added_by="alice",
    )
    response = client_logged_in.post(
        reverse(
            "projects:resend_invitation",
            kwargs={"pk": project.pk, "invitation_pk": invitation.pk},
        )
    )
    assert response.status_code in (301, 302)
    assert response["Location"] == reverse(
        "projects:project_invitations", kwargs={"pk": project.pk}
    )


# ---------------------------------------------------------------------------
# Only the invitee may open or act on an invitation link
# ---------------------------------------------------------------------------


def _make_user(email, name):
    from django.utils import timezone

    return get_user_model().objects.create_user(
        email=email,
        username=f"{name.lower().replace(' ', '-')}-{email}",
        password="password123",
        name=name,
        email_confirmed_at=timezone.now(),
    )


def _private_invite(owner, **kwargs):
    project = create_project_with_owner(
        user=owner,
        form_data={
            "name": "Secret Seagrass",
            "abstract": "Unpublished eelgrass sites.",
            "status": ProjectStatus.ACTIVE,
            "is_public": False,
        },
    )
    return create_invitation(
        project=project, privilege=MemberPrivileges.PROJECT_MANAGER, added_by="Alice", **kwargs
    )


def _invite_url(invitation):
    return reverse("projects:accept_or_decline", kwargs={"code": invitation.invitation_code})


@pytest.mark.django_db
def test_invitation_link_hidden_from_another_signed_in_user(client, user, other_user):
    invitation = _private_invite(user, invited_user=other_user)
    stranger = _make_user("carol@test.com", "Carol")
    client.force_login(stranger)

    response = client.get(_invite_url(invitation))

    assert response.status_code == 403
    assert "invites/wrong_account.html" in [t.name for t in response.templates]
    content = response.content.decode()
    for secret in ("Secret Seagrass", "Unpublished eelgrass sites.", "Lead", other_user.email):
        assert secret not in content
    assert "Accept invitation" not in content
    assert "carol@test.com" in content  # who is signed in, so they know why


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["accept", "decline"])
def test_another_signed_in_user_cannot_accept_or_decline(client, user, other_user, action):
    invitation = _private_invite(user, invited_user=other_user)
    stranger = _make_user("carol@test.com", "Carol")
    client.force_login(stranger)

    response = client.post(_invite_url(invitation), {"action": action})

    assert response.status_code == 403
    assert Invitation.objects.filter(pk=invitation.pk).exists()
    assert not ProjectMember.objects.filter(project=invitation.project, users=stranger).exists()


@pytest.mark.django_db
def test_invitee_matched_by_email_in_any_case(client, user, other_user):
    invitation = _private_invite(user, email=other_user.email.upper())
    client.force_login(other_user)

    assert client.get(_invite_url(invitation)).status_code == 200
    response = client.post(_invite_url(invitation), {"action": "accept"})

    assert response.status_code == 302
    assert ProjectMember.objects.filter(project=invitation.project, users=other_user).exists()


@pytest.mark.django_db
def test_picked_invitee_keeps_invitation_after_changing_email(client, user, other_user):
    """An invitation to a picked account follows the account, not its address."""
    invitation = _private_invite(user, invited_user=other_user)
    other_user.email = "bob.new@test.com"
    other_user.save(update_fields=["email"])
    client.force_login(other_user)

    response = client.get(_invite_url(invitation))
    assert response.status_code == 200
    assert "Secret Seagrass" in response.content.decode()
    assert Invitation.objects.addressed_to(other_user).filter(pk=invitation.pk).exists()
    client.post(_invite_url(invitation), {"action": "accept"})
    assert ProjectMember.objects.filter(project=invitation.project, users=other_user).exists()


@pytest.mark.django_db
def test_new_holder_of_a_picked_invitees_old_email_is_not_the_invitee(client, user, other_user):
    invitation = _private_invite(user, invited_user=other_user)
    old_email = other_user.email
    other_user.email = "bob.new@test.com"
    other_user.save(update_fields=["email"])
    newcomer = _make_user(old_email, "Not Bob")
    client.force_login(newcomer)

    assert client.get(_invite_url(invitation)).status_code == 403
    assert not Invitation.objects.addressed_to(newcomer).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("known_code", [True, False])
def test_signed_out_visitor_is_sent_to_sign_in_for_any_code(client, user, other_user, known_code):
    if known_code:
        url = _invite_url(_private_invite(user, invited_user=other_user))
    else:
        url = reverse("projects:accept_or_decline", kwargs={"code": "no-such-code"})

    for response in (client.get(url), client.post(url, {"action": "accept"})):
        assert response.status_code == 302
        assert response["Location"].startswith(reverse("accounts:login") + "?next=")


@pytest.mark.django_db
def test_sign_out_and_continue_returns_to_the_invitation(client, user, other_user):
    from urllib.parse import parse_qs, urlparse

    invitation = _private_invite(user, invited_user=other_user)
    client.force_login(_make_user("carol@test.com", "Carol"))
    page = client.get(_invite_url(invitation)).content.decode()
    next_value = re.search(r'name="next" value="([^"]+)"', page).group(1).replace("&amp;", "&")

    response = client.post(reverse("accounts:logout"), {"next": next_value})

    assert "_auth_user_id" not in client.session
    location = urlparse(response["Location"])
    assert location.path == reverse("accounts:login")
    assert parse_qs(location.query)["next"] == [_invite_url(invitation)]


@pytest.mark.django_db
def test_accept_invitation_adds_member(client, user, other_user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Inv2", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    invitation = create_invitation(
        project=project,
        email=other_user.email,
        privilege=MemberPrivileges.CONTRIBUTOR,
        added_by="alice",
    )
    code = invitation.invitation_code

    client.force_login(other_user)
    # GET should render the accept page.
    get_resp = client.get(
        reverse("projects:accept_or_decline", kwargs={"code": code})
    )
    assert get_resp.status_code == 200

    # POST accept.
    post_resp = client.post(
        reverse("projects:accept_or_decline", kwargs={"code": code}),
        {"action": "accept"},
    )
    assert post_resp.status_code in (301, 302)
    assert ProjectMember.objects.filter(project=project, users=other_user).exists()
    # Invitation should be consumed.
    assert not Invitation.objects.filter(pk=invitation.pk).exists()
    assert AuditLog.objects.filter(
        action=AuditAction.INVITATION_ACCEPTED, actor=other_user, project=project
    ).exists()
    assert AuditLog.objects.filter(
        action=AuditAction.MEMBER_ADDED, actor=other_user, project=project
    ).exists()


# ---------------------------------------------------------------------------
# Join requests
# ---------------------------------------------------------------------------


def _make_project(user, *, is_public=True):
    return create_project_with_owner(
        user=user,
        form_data={
            "name": "JR Project",
            "status": ProjectStatus.ACTIVE,
            "is_public": is_public,
        },
    )


@pytest.mark.django_db
def test_create_join_request_records_audit_and_blocks_duplicates(user, other_user):
    project = _make_project(user)
    jr = create_join_request(
        project=project,
        user=other_user,
        requested_privilege=MemberPrivileges.CONTRIBUTOR,
        message="Hi!",
    )
    assert jr.status == JoinRequestStatus.PENDING
    assert AuditLog.objects.filter(
        action=AuditAction.JOIN_REQUEST_CREATED,
        actor=other_user,
        project=project,
        entity_id=jr.pk,
    ).exists()

    with pytest.raises(JoinRequestError):
        create_join_request(
            project=project,
            user=other_user,
            requested_privilege=MemberPrivileges.CONTRIBUTOR,
        )


@pytest.mark.django_db
def test_create_join_request_blocked_for_existing_members(user):
    project = _make_project(user)
    # ``user`` is the PM owner — already a member.
    with pytest.raises(JoinRequestError):
        create_join_request(
            project=project,
            user=user,
            requested_privilege=MemberPrivileges.CONTRIBUTOR,
        )


@pytest.mark.django_db
def test_approve_join_request_adds_member_at_requested_privilege(user, other_user):
    project = _make_project(user)
    jr = create_join_request(
        project=project,
        user=other_user,
        requested_privilege=MemberPrivileges.PROJECT_MANAGER,
    )
    approve_join_request(join_request=jr, approver=user)
    jr.refresh_from_db()
    assert jr.status == JoinRequestStatus.APPROVED
    assert jr.decided_by == user

    assert ProjectMember.objects.filter(project=project, users=other_user).exists()
    assert ProjectPrivilege.objects.filter(
        project=project,
        user=other_user,
        privilege=MemberPrivileges.PROJECT_MANAGER,
    ).exists()
    assert AuditLog.objects.filter(
        action=AuditAction.JOIN_REQUEST_APPROVED,
        actor=user,
        project=project,
    ).exists()
    assert AuditLog.objects.filter(
        action=AuditAction.MEMBER_ADDED, actor=user, project=project
    ).exists()


@pytest.mark.django_db
def test_decline_join_request_marks_declined_no_membership(user, other_user):
    project = _make_project(user)
    jr = create_join_request(
        project=project,
        user=other_user,
        requested_privilege=MemberPrivileges.CONTRIBUTOR,
    )
    decline_join_request(join_request=jr, approver=user, reason="Not now")
    jr.refresh_from_db()
    assert jr.status == JoinRequestStatus.DECLINED
    assert jr.decision_note == "Not now"
    assert not ProjectPrivilege.objects.filter(
        project=project, user=other_user
    ).exists()
    assert AuditLog.objects.filter(
        action=AuditAction.JOIN_REQUEST_DECLINED, project=project
    ).exists()


@pytest.mark.django_db
def test_cancel_join_request_only_requester(user, other_user, pm_user):
    project = _make_project(user)
    jr = create_join_request(
        project=project,
        user=other_user,
        requested_privilege=MemberPrivileges.CONTRIBUTOR,
    )
    with pytest.raises(JoinRequestError):
        cancel_join_request(join_request=jr, user=pm_user)

    cancel_join_request(join_request=jr, user=other_user)
    jr.refresh_from_db()
    assert jr.status == JoinRequestStatus.CANCELLED


@pytest.mark.django_db
def test_request_to_join_view_requires_login(client, user):
    project = _make_project(user)
    response = client.get(
        reverse("projects:request_to_join", kwargs={"pk": project.pk})
    )
    assert response.status_code in (301, 302)
    assert "/accounts/login" in response["Location"]


@pytest.mark.django_db
def test_request_to_join_post_creates_request(client, user, other_user):
    project = _make_project(user)
    client.force_login(other_user)
    response = client.post(
        reverse("projects:request_to_join", kwargs={"pk": project.pk}),
        {
            "requested_privilege": MemberPrivileges.PROJECT_MANAGER,
            "message": "I'd love to lead this.",
        },
    )
    assert response.status_code in (301, 302)
    jr = JoinRequest.objects.get(project=project, user=other_user)
    assert jr.requested_privilege == MemberPrivileges.PROJECT_MANAGER
    assert jr.status == JoinRequestStatus.PENDING


@pytest.mark.django_db
def test_request_to_join_htmx_shows_its_message_at_once(client, user, other_user):
    """Sent from the modal (HTMX), the confirmation shows with the pending
    panel -- swapped out of band into #flash-messages -- rather than on
    whatever page comes next."""
    project = _make_project(user)
    client.force_login(other_user)
    response = client.post(
        reverse("projects:request_to_join", kwargs={"pk": project.pk}),
        {"requested_privilege": MemberPrivileges.CONTRIBUTOR, "message": "Hi"},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert 'id="project-join-request"' in content
    oob = content[content.index('<div id="flash-messages" hx-swap-oob="innerHTML">'):]
    assert "was sent to the project leads" in oob
    assert 'x-data="flash(5000)"' in oob

    # Shown once: the next page does not repeat it.
    page = client.get(reverse("projects:dashboard")).content.decode()
    assert "was sent to the project leads" not in page


@pytest.mark.django_db
def test_request_to_join_redirects_when_already_member(client, user):
    project = _make_project(user)
    client.force_login(user)
    response = client.get(
        reverse("projects:request_to_join", kwargs={"pk": project.pk})
    )
    # PM owner is already a member -> redirected to detail.
    assert response.status_code in (301, 302)
    assert reverse("projects:detail", kwargs={"pk": project.pk}) in response["Location"]


@pytest.mark.django_db
def test_join_request_list_pm_only(client, user, other_user):
    project = _make_project(user)
    client.force_login(other_user)
    response = client.get(
        reverse("projects:join_requests", kwargs={"pk": project.pk})
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_approve_decline_endpoints_pm_only(client, user, other_user):
    project = _make_project(user)
    jr = create_join_request(
        project=project,
        user=other_user,
        requested_privilege=MemberPrivileges.CONTRIBUTOR,
    )
    client.force_login(other_user)
    approve_url = reverse(
        "projects:approve_join_request",
        kwargs={"pk": project.pk, "join_request_pk": jr.pk},
    )
    response = client.post(approve_url)
    assert response.status_code == 403


@pytest.mark.django_db
def test_pm_can_approve_via_view(client, user, other_user):
    project = _make_project(user)
    jr = create_join_request(
        project=project,
        user=other_user,
        requested_privilege=MemberPrivileges.CONTRIBUTOR,
    )
    client.force_login(user)
    approve_url = reverse(
        "projects:approve_join_request",
        kwargs={"pk": project.pk, "join_request_pk": jr.pk},
    )
    response = client.post(approve_url)
    assert response.status_code in (301, 302)
    jr.refresh_from_db()
    assert jr.status == JoinRequestStatus.APPROVED
    assert ProjectPrivilege.objects.filter(
        project=project, user=other_user
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("view", "text"),
    [("approve_join_request", "Join request approved."),
     ("decline_join_request", "Join request declined.")],
)
def test_review_modal_messages_wait_for_its_reload(client, user, other_user, view, text):
    """The review modal reloads the page when Approve/Decline succeeds, so
    their message is left for that page rather than swapped in and lost."""
    project = _make_project(user)
    jr = create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    client.force_login(user)
    response = client.post(
        reverse(f"projects:{view}", kwargs={"pk": project.pk, "join_request_pk": jr.pk}),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    assert "flash-messages" not in response.content.decode()
    page = client.get(reverse("projects:detail", kwargs={"pk": project.pk}))
    assert text in page.content.decode()


@pytest.mark.django_db
def test_invitation_form_accepts_existing_user(client_logged_in, user, other_user):
    project = _make_project(user)
    response = client_logged_in.post(
        reverse("projects:invite", kwargs={"pk": project.pk}),
        {
            "invited_user": other_user.pk,
            "email": "",
            "privilege": MemberPrivileges.CONTRIBUTOR,
        },
    )
    assert response.status_code in (301, 302)
    invitation = Invitation.objects.get(project=project)
    assert invitation.invited_user_id == other_user.pk
    assert invitation.email == other_user.email.lower()


@pytest.mark.django_db
def test_invitation_form_rejects_existing_member(client_logged_in, user, other_user):
    project = _make_project(user)
    # Make other_user already a member.
    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    response = client_logged_in.post(
        reverse("projects:invite", kwargs={"pk": project.pk}),
        {
            "invited_user": other_user.pk,
            "email": "",
            "privilege": MemberPrivileges.CONTRIBUTOR,
        },
    )
    # invited_user queryset excludes existing members -> form refuses the choice.
    assert response.status_code == 200
    assert not Invitation.objects.filter(project=project).exists()


@pytest.mark.django_db
def test_detail_shows_request_to_join_button_for_non_members(client, user, other_user):
    project = _make_project(user)
    client.force_login(other_user)
    response = client.get(reverse("projects:detail", kwargs={"pk": project.pk}))
    assert response.status_code == 200
    content = response.content.decode()
    # The modal the button opens asks which privilege (Lead or Member) to
    # request, so the button itself names none.
    assert "Request to join" in content
    assert "contributor" not in content.lower().split("request to join", 1)[1][:40]


# ---------------------------------------------------------------------------
# Last-PM invariant
# ---------------------------------------------------------------------------


def _add_pm(project, target_user):
    """Helper: make ``target_user`` a PROJECT_MANAGER on ``project``."""
    member = ProjectMember.objects.create(project=project)
    member.users.add(target_user)
    ProjectPrivilege.objects.create(
        project=project,
        user=target_user,
        privilege=MemberPrivileges.PROJECT_MANAGER,
    )
    return member


@pytest.mark.django_db
def test_is_last_project_manager_true_when_solo(user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Solo PM", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    assert is_last_project_manager(project=project, user=user) is True


@pytest.mark.django_db
def test_is_last_project_manager_false_when_another_pm_exists(user, other_user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Two PMs", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    _add_pm(project, other_user)
    assert is_last_project_manager(project=project, user=user) is False


@pytest.mark.django_db
def test_assert_pm_self_action_blocks_solo_self_demote(user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Solo", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    with pytest.raises(LastProjectManagerError):
        assert_pm_self_action_allowed(
            project=project,
            actor=user,
            target_user=user,
            new_privilege=MemberPrivileges.CONTRIBUTOR,
        )


@pytest.mark.django_db
def test_assert_pm_self_action_blocks_solo_self_removal(user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Solo", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    with pytest.raises(LastProjectManagerError):
        assert_pm_self_action_allowed(
            project=project,
            actor=user,
            target_user=user,
            new_privilege=None,
        )


@pytest.mark.django_db
def test_assert_pm_self_action_allows_acting_on_others(user, other_user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Solo", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    _add_pm(project, other_user)
    # Solo PM demoting another PM is fine — actor remains PM.
    assert_pm_self_action_allowed(
        project=project,
        actor=user,
        target_user=other_user,
        new_privilege=MemberPrivileges.CONTRIBUTOR,
    )


@pytest.mark.django_db
def test_assert_pm_self_action_allows_self_when_coexisting_pm(user, other_user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Two", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    _add_pm(project, other_user)
    # Co-PM exists — self-demotion is allowed.
    assert_pm_self_action_allowed(
        project=project,
        actor=user,
        target_user=user,
        new_privilege=MemberPrivileges.CONTRIBUTOR,
    )


@pytest.mark.django_db
def test_last_pm_cannot_self_demote_via_view(client, user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.get(project=project, users=user)
    client.force_login(user)
    response = client.post(
        reverse(
            "projects:update_privilege",
            kwargs={"pk": project.pk, "member_pk": member.pk},
        ),
        {"privilege": MemberPrivileges.CONTRIBUTOR},
    )
    assert response.status_code in (301, 302)
    # Privilege unchanged.
    assert ProjectPrivilege.objects.filter(
        project=project, user=user, privilege=MemberPrivileges.PROJECT_MANAGER
    ).exists()
    assert not ProjectPrivilege.objects.filter(
        project=project, user=user, privilege=MemberPrivileges.CONTRIBUTOR
    ).exists()


@pytest.mark.django_db
def test_last_pm_cannot_self_demote_via_htmx_returns_400(client, user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.get(project=project, users=user)
    client.force_login(user)
    response = client.post(
        reverse(
            "projects:update_privilege",
            kwargs={"pk": project.pk, "member_pk": member.pk},
        ),
        {"privilege": MemberPrivileges.CONTRIBUTOR},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_last_pm_cannot_self_remove_via_view(client, user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.get(project=project, users=user)
    client.force_login(user)
    response = client.post(
        reverse(
            "projects:remove_member",
            kwargs={"pk": project.pk, "member_pk": member.pk},
        )
    )
    assert response.status_code in (301, 302)
    member.refresh_from_db()
    assert member.deleted is False
    assert ProjectPrivilege.objects.filter(
        project=project, user=user, privilege=MemberPrivileges.PROJECT_MANAGER
    ).exists()


@pytest.mark.django_db
def test_pm_can_self_demote_when_another_pm_exists(client, user, other_user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    _add_pm(project, other_user)
    member = ProjectMember.objects.get(project=project, users=user)
    client.force_login(user)
    response = client.post(
        reverse(
            "projects:update_privilege",
            kwargs={"pk": project.pk, "member_pk": member.pk},
        ),
        {"privilege": MemberPrivileges.CONTRIBUTOR},
    )
    assert response.status_code == 200
    assert ProjectPrivilege.objects.filter(
        project=project, user=user, privilege=MemberPrivileges.CONTRIBUTOR
    ).exists()
    assert not ProjectPrivilege.objects.filter(
        project=project, user=user, privilege=MemberPrivileges.PROJECT_MANAGER
    ).exists()


@pytest.mark.django_db
def test_pm_can_self_remove_when_another_pm_exists(client, user, other_user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    _add_pm(project, other_user)
    member = ProjectMember.objects.get(project=project, users=user)
    client.force_login(user)
    response = client.post(
        reverse(
            "projects:remove_member",
            kwargs={"pk": project.pk, "member_pk": member.pk},
        )
    )
    assert response.status_code in (301, 302)
    member.refresh_from_db()
    assert member.deleted is True
    assert not ProjectPrivilege.objects.filter(
        project=project, user=user
    ).exists()


@pytest.mark.django_db
def test_pm_can_demote_another_pm(client, user, other_user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    other_member = _add_pm(project, other_user)
    client.force_login(user)
    response = client.post(
        reverse(
            "projects:update_privilege",
            kwargs={"pk": project.pk, "member_pk": other_member.pk},
        ),
        {"privilege": MemberPrivileges.CONTRIBUTOR},
    )
    assert response.status_code == 200
    assert ProjectPrivilege.objects.filter(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    ).exists()


@pytest.mark.django_db
def test_members_page_disables_self_controls_for_last_pm(client, user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    client.force_login(user)
    response = client.get(reverse("projects:members", kwargs={"pk": project.pk}))
    assert response.status_code == 200
    content = response.content.decode()
    assert "A project must always have at least one Lead." in content


@pytest.mark.django_db
def test_dashboard_projects_card_links_to_projects_module_and_drops_old_sections(client, user):
    create_project_with_owner(
        user=user,
        form_data={"name": "Sole Project", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    client.force_login(user)
    response = client.get(reverse("projects:dashboard"))
    content = response.content.decode()

    assert response.status_code == 200
    assert reverse("projects:my_list") in content
    # The standalone Projects/Open Tasks/Join Requests/Invitations sections
    # are gone -- their content now lives in the unified timeline instead.
    assert 'id="projects-heading"' not in content
    assert 'id="active-tasks-heading"' not in content
    assert 'id="join-requests-heading"' not in content
    assert 'id="invitations-heading"' not in content


# ---------------------------------------------------------------------------
# Dashboard: active-task and request lists
# ---------------------------------------------------------------------------


def _task(project, member, name, **kwargs):
    """Create a task on ``project``, ordered after the ones before it."""
    from apps.tasks.models import KanbanBoard, Task

    column = KanbanBoard.objects.filter(project=project).first()
    return Task.objects.create(
        project=project,
        created_by=member,
        container=column,
        container_task_order=Task.objects.filter(project=project).count(),
        name=name,
        **kwargs,
    )


def _active_task_rows(content):
    """The dashboard's active-task list, sliced out of the rendered page so
    an assertion about a row cannot be satisfied by the surrounding chrome."""
    start = content.index('<ul aria-label="Active tasks and requests"')
    return content[start : content.index("</ul>", start)]


@pytest.mark.django_db
def test_dashboard_list_holds_every_row_and_collapses(client, user):
    """Every row is on the page, newest first, those past the first
    ITEM_LIMIT hidden until "Show all" shows them in the browser -- no
    request, and not a link out to the Tasks page."""
    from datetime import timedelta

    from django.utils import timezone

    from apps.projects.views import DashboardView

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Deadlines", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    now = timezone.now()

    overflow = DashboardView.ITEM_LIMIT + 1
    for i in range(overflow):
        task = _task(project, member, f"Dated task {i}", deadline=now + timedelta(days=i + 1))
        task.assigned_members.add(member)
    undated = _task(project, member, "Undated task")
    undated.assigned_members.add(member)

    client.force_login(user)
    response = client.get(reverse("projects:dashboard"))
    content = response.content.decode()

    assert response.status_code == 200
    assert 'id="dashboard-open-work-heading"' in content
    # Newest first, every row rendered: the last made leads.
    names = [t.name for t in response.context["active_tasks"]]
    assert names == ["Undated task"] + [f"Dated task {i}" for i in reversed(range(overflow))]
    assert "Undated task" in content
    assert response.context["active_tasks_total"] == overflow + 1
    # The list starts collapsed: rows past ITEM_LIMIT are hidden by CSS, and
    # Show all is a button that reveals them, not a link that reloads.
    assert 'class="flex flex-col gap-2 list-none p-0 m-0 is-collapsed"' in content
    assert f"li:nth-child(n+{DashboardView.ITEM_LIMIT + 1})" in content
    assert '<button type="button" id="dashboard-open-work-toggle"' in content
    assert "all=1" not in content
    assert reverse("tasks:my_list") + '"' not in content.split('id="dashboard-open-work-list"')[1]


@pytest.mark.django_db
def test_dashboard_active_task_list_flags_review_work_and_skips_finished_tasks(client, user):
    """A task the user only reviews is listed and marked "To Review" once a
    submission waits on their review; a task the user has already marked
    done is no longer To Do, and closed tasks are not listed."""
    from apps.tasks.models import TaskLog

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Mixed", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()

    reviewing = _task(project, member, "Task to review")
    reviewing.reviewers.add(member)
    submitter = ProjectMember.objects.create(project=project)
    reviewing.assigned_members.add(submitter)
    TaskLog.objects.create(
        task=reviewing, assigned_to=submitter, status=TaskStatus.COMPLETED
    )

    self_marked = _task(project, member, "Task I finished")
    self_marked.assigned_members.add(member)
    TaskLog.objects.create(task=self_marked, assigned_to=member, status=TaskStatus.COMPLETED)

    closed = _task(project, member, "Closed task", status=TaskStatus.COMPLETED)
    closed.assigned_members.add(member)

    client.force_login(user)
    response = client.get(reverse("projects:dashboard"))
    content = response.content.decode()

    assert response.status_code == 200
    assert "Task to review" in content
    assert ">To Review</span>" in content
    # The user's own finished part is no longer To Do -- but they lead the
    # project, so it now waits on their verification instead.
    rows = {t.name: t for t in response.context["active_tasks"]}
    assert not rows["Task I finished"].has_to_do
    assert rows["Task I finished"].has_to_verify
    assert "Closed task" not in content
    assert response.context["active_tasks_total"] == 2


@pytest.mark.django_db
def test_dashboard_task_cards_put_the_due_date_under_the_project(client, user):
    """A dashboard task card is the Tasks page's card: the due date sits on
    its own line under the project name, in the Tasks page's format and red
    once past. Unlike that page, it names neither the description nor who
    the task is assigned to."""
    from datetime import timedelta

    from django.utils import timezone

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Dated", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    now = timezone.now()

    upcoming = _task(
        project, member, "Upcoming task", deadline=now + timedelta(days=3),
        description="Secret description",
    )
    upcoming.assigned_members.add(member)
    late = _task(project, member, "Late task", deadline=now - timedelta(days=3))
    late.assigned_members.add(member)

    client.force_login(user)
    content = client.get(reverse("projects:dashboard")).content.decode()
    rows = _active_task_rows(content)

    card = rows[rows.index("Upcoming task") :]
    card = card[: card.index("</a>")]
    due = (now + timedelta(days=3)).strftime("%b %-d, %Y")
    assert card.index("Upcoming task") < card.index("Dated") < card.index(due)
    late_card = rows[rows.index("Late task") :]
    late_card = late_card[: late_card.index("</a>")]
    assert (now - timedelta(days=3)).strftime("%b %-d, %Y") in late_card
    assert "text-error font-medium" in late_card
    # No description, no assignees -- the navbar prints the reader's own
    # name too, so the check is scoped to the list.
    assert "Secret description" not in rows
    assert user.name not in rows


@pytest.mark.django_db
def test_dashboard_priority_task_card_shows_the_flag_under_the_project(client, user):
    """A high-priority task carries the Tasks page's "High priority" flag,
    with its words, on the line under the project name -- not as a bare
    icon among the status pills."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Urgent", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    task = _task(project, member, "Urgent task", is_priority=True)
    task.assigned_members.add(member)

    client.force_login(user)
    rows = _active_task_rows(client.get(reverse("projects:dashboard")).content.decode())

    assert "<span>High priority</span>" in rows
    assert rows.index("Urgent task") < rows.index("Urgent</p>") < rows.index("High priority")
    # Ahead of the status pills, in the card's left column.
    assert rows.index("High priority") < rows.index(">To Do</span>")
    assert "border-l-error" not in rows


@pytest.mark.django_db
def test_dashboard_active_task_list_shows_an_empty_state(client, user):
    create_project_with_owner(
        user=user,
        form_data={"name": "Quiet", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    client.force_login(user)
    response = client.get(reverse("projects:dashboard"))
    content = response.content.decode()

    assert response.status_code == 200
    # Both halves of the section are empty, so it collapses to one panel
    # rather than stacking a "no tasks" and a "no requests" one.
    assert "Nothing waiting on you" in content
    assert "No tasks right now" not in content
    assert "No requests waiting" not in content
    # Nothing is hidden, so there is no "view the rest" link to render.
    assert "All 0 tasks" not in content


@pytest.mark.django_db
def test_dashboard_request_list_merges_join_requests_and_invitations(client, user, other_user):
    """Join requests on a project the user manages and invitations addressed
    to the user land in one list, each with a link to act on it."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Managed", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    join_request = create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    invited_to = create_project_with_owner(
        user=other_user,
        form_data={"name": "Invited", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    invitation = create_invitation(
        project=invited_to,
        email=user.email,
        privilege=MemberPrivileges.CONTRIBUTOR,
        added_by=other_user,
    )

    client.force_login(user)
    response = client.get(reverse("projects:dashboard"))
    content = response.content.decode()

    assert response.status_code == 200
    assert 'id="dashboard-open-work-heading"' in content
    assert response.context["incoming_request_count"] == 2
    assert other_user.name in content
    assert "Invited" in content
    assert (
        reverse("projects:join_requests", kwargs={"pk": project.pk})
        + f"?request={join_request.pk}"
        in content
    )
    # An invitation opens the project's page, where it sits with the project.
    assert f'href="{reverse("projects:detail", kwargs={"pk": invitation.project_id})}"' in content
    assert (
        reverse("projects:accept_or_decline", kwargs={"code": invitation.invitation_code})
        not in content
    )


@pytest.mark.django_db
def test_dashboard_request_list_ignores_requests_the_user_cannot_act_on(client, user, other_user):
    """A join request on someone else's project, and a resolved one on the
    user's own project, are both absent -- neither is waiting on the user."""
    mine = create_project_with_owner(
        user=user,
        form_data={"name": "Mine", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    theirs = create_project_with_owner(
        user=other_user,
        form_data={"name": "Theirs", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    resolved = create_join_request(
        project=mine, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    resolved.status = JoinRequestStatus.DECLINED
    resolved.save(update_fields=["status"])
    create_join_request(
        project=theirs, user=user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    member = ProjectMember.objects.filter(project=mine, users=user).first()
    _task(mine, member, "Something to do").assigned_members.add(member)

    client.force_login(user)
    response = client.get(reverse("projects:dashboard"))

    assert response.status_code == 200
    assert response.context["incoming_request_count"] == 0
    # The list holds the task alone.
    assert [i["kind"] for i in response.context["open_work"]] == ["task"]
    assert 'id="dashboard-open-work-toggle"' not in response.content.decode()


@pytest.mark.django_db
def test_dashboard_type_filter_shows_one_group_at_a_time(client, user, other_user):
    """"Tasks" drops the request rows and "Requests" drops the task rows,
    and each group's count follows what is left showing."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Filtered", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    _task(project, member, "A task of mine").assigned_members.add(member)
    create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )

    client.force_login(user)
    url = reverse("projects:dashboard")

    both = client.get(url).content.decode()
    assert "A task of mine" in both
    assert other_user.name in both

    tasks_only = client.get(url, {"type": "tasks"})
    content = tasks_only.content.decode()
    assert "A task of mine" in content
    assert other_user.name not in content
    # Not the "no requests" line either -- they were filtered out, not absent.
    assert "No requests waiting" not in content
    assert tasks_only.context["active_tasks_match_count"] == 1
    assert tasks_only.context["incoming_request_match_count"] == 0

    # A task status narrows the tasks and drops the requests the same way.
    to_do = client.get(url, {"type": "todo"})
    assert to_do.context["active_tasks_match_count"] == 1
    assert to_do.context["incoming_request_match_count"] == 0

    requests_only = client.get(url, {"type": "requests"})
    content = requests_only.content.decode()
    assert other_user.name in content
    assert "A task of mine" not in content
    assert "No tasks right now" not in content
    assert requests_only.context["incoming_request_match_count"] == 1
    assert requests_only.context["active_tasks_match_count"] == 0


@pytest.mark.django_db
def test_dashboard_interleaves_tasks_and_requests_by_date(client, user, other_user):
    """Tasks and requests are one list, not two groups. Newest first and
    Oldest first run every row by when it came in, deadlines aside."""
    from datetime import timedelta

    from django.utils import timezone

    from apps.projects.models import JoinRequest

    now = timezone.now()
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Mixed", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    from apps.tasks.models import Task

    for name, deadline, age in (
        ("Overdue task", now - timedelta(days=2), timedelta(days=4)),
        ("Upcoming task", now + timedelta(days=2), timedelta(minutes=30)),
        ("Undated task", None, timedelta(hours=3)),
    ):
        task = _task(project, member, name, deadline=deadline)
        task.assigned_members.add(member)
        Task.objects.filter(pk=task.pk).update(created_at=now - age)
    old_request = create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    JoinRequest.objects.filter(pk=old_request.pk).update(created_at=now - timedelta(days=5))
    newcomer = get_user_model().objects.create_user(
        email="new@test.com", password="password123", name="Newcomer"
    )
    new_request = create_join_request(
        project=project, user=newcomer, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    JoinRequest.objects.filter(pk=new_request.pk).update(created_at=now - timedelta(hours=1))

    client.force_login(user)
    url = reverse("projects:dashboard")

    def order(**params):
        items = client.get(url, params).context["open_work"]
        return [
            i["obj"].name if i["kind"] == "task" else i["obj"].user.name for i in items
        ]

    newest = ["Upcoming task", "Newcomer", "Undated task", "Overdue task", other_user.name]
    # Newest first is the default.
    assert order() == newest
    assert order(sort="newest") == newest
    assert order(sort="oldest") == newest[::-1]
    # Due soon is gone: an old link to it gets Newest first.
    assert order(sort="due") == newest

    # One list in the page, too: a request row sits between task rows.
    content = client.get(url).content.decode()
    assert content.count("<ul aria-label=\"Active tasks and requests\"") == 1
    assert content.index("Upcoming task") < content.index("Newcomer") < content.index("Undated task")


@pytest.mark.django_db
def test_dashboard_show_all_covers_tasks_and_requests_together(client, user, other_user):
    """One Show all for the whole list, counting tasks and requests alike."""
    from apps.projects.views import DashboardView

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Popular", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    tasks = DashboardView.ITEM_LIMIT // 2 + 1
    requests = DashboardView.ITEM_LIMIT // 2 + 1
    for i in range(tasks):
        _task(project, member, f"Task {i}").assigned_members.add(member)
    for i in range(requests):
        asker = get_user_model().objects.create_user(
            email=f"asker{i}@test.com", password="password123", name=f"Asker {i}"
        )
        create_join_request(
            project=project, user=asker, requested_privilege=MemberPrivileges.CONTRIBUTOR
        )

    client.force_login(user)
    url = reverse("projects:dashboard")

    response = client.get(url)
    content = response.content.decode()
    # Every row is on the page; one Show all covers them all.
    assert len(response.context["open_work"]) == tasks + requests
    assert content.count('id="dashboard-open-work-toggle"') == 1
    assert "is-collapsed" in content


@pytest.mark.django_db
def test_dashboard_short_list_has_no_show_all(client, user):
    """A list that fits in ITEM_LIMIT rows has no toggle and nothing hidden."""
    from apps.projects.views import DashboardView

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Short", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    for i in range(DashboardView.ITEM_LIMIT):
        _task(project, member, f"Task {i}").assigned_members.add(member)

    client.force_login(user)
    content = client.get(reverse("projects:dashboard")).content.decode()
    assert 'id="dashboard-open-work-toggle"' not in content
    assert "is-collapsed" not in content


@pytest.mark.django_db
def test_dashboard_sorts_tasks_by_when_they_were_made(client, user):
    """Newest first and Oldest first run tasks by when they were made, not
    by deadline."""
    from datetime import timedelta

    from django.utils import timezone

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Sorted", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    now = timezone.now()
    from apps.tasks.models import Task

    # Made in this order: Undated, Later, Soon.
    for name, deadline, age in (
        ("Undated", None, 3),
        ("Later", now + timedelta(days=9), 2),
        ("Soon", now + timedelta(days=1), 1),
    ):
        task = _task(project, member, name, deadline=deadline)
        task.assigned_members.add(member)
        Task.objects.filter(pk=task.pk).update(created_at=now - timedelta(days=age))

    client.force_login(user)
    url = reverse("projects:dashboard")

    def names(**params):
        response = client.get(url, params)
        return response.context["current_sort"], [t.name for t in response.context["active_tasks"]]

    # Newest first is the default.
    assert names() == ("newest", ["Soon", "Later", "Undated"])
    assert names(sort="oldest") == ("oldest", ["Undated", "Later", "Soon"])
    assert names(sort="due") == ("newest", ["Soon", "Later", "Undated"])


@pytest.mark.django_db
def test_dashboard_sort_runs_requests_by_age_in_both_directions(client, user, other_user):
    """A request has no deadline, so its date is when it arrived."""
    first = create_project_with_owner(
        user=user,
        form_data={"name": "First Asked", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    second = create_project_with_owner(
        user=user,
        form_data={"name": "Second Asked", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    create_join_request(
        project=first, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    create_join_request(
        project=second, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )

    client.force_login(user)
    url = reverse("projects:dashboard")

    # Newest first is the default.
    newest = client.get(url)
    assert [
        item["obj"].project.name for item in newest.context["incoming_requests"]
    ] == ["Second Asked", "First Asked"]

    # Oldest first: the longest-waiting first.
    response = client.get(url, {"sort": "oldest"})
    assert [
        item["obj"].project.name for item in response.context["incoming_requests"]
    ] == ["First Asked", "Second Asked"]


@pytest.mark.django_db
def test_dashboard_sort_menu_offers_newest_and_oldest(client, user):
    """The Sort menu's two options, in order, Newest first the default; the
    button's accessible name gives the one in effect. There is no Due soon."""
    client.force_login(user)
    content = client.get(reverse("projects:dashboard"), {"sort": "oldest"}).content.decode()
    start = content.index('aria-label="Sort: ')
    form = content[start : content.index("</form>", start)]
    assert re.findall(r"pick\('([^']*)'\)[^>]*>([^<]*)<", form) == [
        ("newest", "Newest first"), ("oldest", "Oldest first"),
    ]
    assert form.startswith('aria-label="Sort: Oldest first"')
    assert "Due soon" not in client.get(reverse("projects:dashboard")).content.decode()


@pytest.mark.django_db
def test_dashboard_type_menu_separates_tasks_from_requests(client, user):
    """The Type menu has a divider under All and another between the task
    options and the request options; the Sort menu has none."""
    client.force_login(user)
    content = client.get(reverse("projects:dashboard")).content.decode()
    start = content.index('id="filter-form-open-work"')
    form = content[start : content.index("</form>", start)]
    # The two menus in order, a divider as "|", each option as its value.
    items = [
        "|" if separator else value
        for separator, value in re.findall(
            r"""(role="separator")|pick\('([^']*)'\)""", form
        )
    ]
    sort_start = items.index("newest")
    assert items[:sort_start] == [
        "", "|", "tasks", "todo", "review", "verify", "close", "overdue",
        "|", "requests", "join_requests", "invitations",
    ]
    assert "|" not in items[sort_start:]

    # All, Tasks and Requests head their groups in bold; the finer options
    # under Tasks and Requests are indented.
    def option_class(value):
        at = form.index(f"pick('{value}')")
        return form[at : form.index('">', at)]

    for head in ("", "tasks", "requests"):
        assert "font-semibold" in option_class(head) and "pl-3" in option_class(head)
    for sub in ("todo", "review", "verify", "close", "overdue", "join_requests", "invitations"):
        assert "pl-6" in option_class(sub) and "font-normal" in option_class(sub)


@pytest.mark.django_db
def test_dashboard_ignores_unknown_filter_and_sort_values(client, user):
    """A hand-edited query string falls back to the defaults rather than
    erroring or dropping the list."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Defaults", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    _task(project, member, "Still listed").assigned_members.add(member)

    client.force_login(user)
    response = client.get(
        reverse("projects:dashboard"), {"type": "bogus", "sort": "whatever"}
    )

    assert response.status_code == 200
    assert response.context["current_type"] == ""
    assert response.context["current_sort"] == "newest"
    assert "Still listed" in response.content.decode()


@pytest.mark.django_db
def test_dashboard_overdue_type_keeps_only_tasks_past_their_deadline(client, user):
    from datetime import timedelta

    from django.utils import timezone

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Due", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    now = timezone.now()
    _task(project, member, "Late task", deadline=now - timedelta(days=2)).assigned_members.add(member)
    _task(project, member, "Future task", deadline=now + timedelta(days=2)).assigned_members.add(member)
    _task(project, member, "Undated task").assigned_members.add(member)

    client.force_login(user)
    response = client.get(reverse("projects:dashboard"), {"type": "overdue"})
    content = response.content.decode()

    assert response.status_code == 200
    assert "Late task" in content
    assert "Future task" not in content
    assert "Undated task" not in content
    # The list is narrowed to one row; the Tasks stat tile still counts all.
    assert response.context["active_tasks_match_count"] == 1
    assert response.context["active_tasks_total"] == 3


@pytest.mark.django_db
def test_dashboard_review_type_keeps_only_tasks_waiting_on_review(client, user):
    """"To Review" keeps the tasks with a part waiting on the user's review
    -- the rows that carry the To Review pill. A task they review where no
    part is done yet has nothing waiting on them, so it is not listed at
    all."""
    from apps.tasks.models import TaskLog

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Reviewed", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    submitter = ProjectMember.objects.create(project=project)

    _task(project, member, "Mine to do").assigned_members.add(member)
    waiting = _task(project, member, "Mine to review")
    waiting.reviewers.add(member)
    waiting.assigned_members.add(submitter)
    TaskLog.objects.create(task=waiting, assigned_to=submitter, status=TaskStatus.COMPLETED)
    not_yet = _task(project, member, "Nothing submitted")
    not_yet.reviewers.add(member)
    not_yet.assigned_members.add(submitter)

    client.force_login(user)
    response = client.get(reverse("projects:dashboard"), {"type": "review"})
    content = response.content.decode()

    assert response.status_code == 200
    assert "Mine to review" in content
    assert "Mine to do" not in content
    assert "Nothing submitted" not in content
    assert response.context["active_tasks_match_count"] == 1

    everything = client.get(reverse("projects:dashboard")).content.decode()
    assert "Nothing submitted" not in everything


@pytest.mark.django_db
def test_dashboard_splits_requests_into_join_requests_and_invitations(client, user, other_user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Managed", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    invited_to = create_project_with_owner(
        user=other_user,
        form_data={"name": "Invited Here", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    create_invitation(
        project=invited_to,
        email=user.email,
        privilege=MemberPrivileges.CONTRIBUTOR,
        added_by=other_user,
    )

    client.force_login(user)
    url = reverse("projects:dashboard")

    # The list alone: both projects' names are in the Project menu too.
    joins = client.get(url, {"type": "join_requests"})
    content = _active_task_rows(joins.content.decode())
    assert other_user.name in content
    assert "Invited Here" not in content
    assert joins.context["incoming_request_match_count"] == 1

    invites = client.get(url, {"type": "invitations"})
    content = _active_task_rows(invites.content.decode())
    assert "Invited Here" in content
    assert f"{other_user.name} requested to join" not in content
    assert invites.context["incoming_request_match_count"] == 1


@pytest.mark.django_db
def test_dashboard_link_and_empty_line_name_the_narrowed_set(client, user):
    """A filtered list holds every matching row, and its empty line says
    what it was filtered to."""
    from datetime import timedelta

    from django.utils import timezone

    from apps.projects.views import DashboardView

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Named", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    now = timezone.now()
    overflow = DashboardView.ITEM_LIMIT + 1
    for i in range(overflow):
        _task(
            project, member, f"Late task {i}", deadline=now - timedelta(days=i + 1)
        ).assigned_members.add(member)

    client.force_login(user)
    url = reverse("projects:dashboard")

    overdue = client.get(url, {"type": "overdue"})
    assert overdue.context["active_tasks_match_count"] == overflow
    assert len(overdue.context["open_work"]) == overflow
    assert 'id="dashboard-open-work-toggle"' in overdue.content.decode()

    # Nothing waits on the user's review.
    review = client.get(url, {"type": "review"}).content.decode()
    assert "No tasks to review right now" in review

    invitations = client.get(url, {"type": "invitations"}).content.decode()
    assert "No invitations right now" in invitations


@pytest.mark.django_db
def test_dashboard_request_rows_pill_lead_requests_only(client, user, other_user):
    """"Member" is what nearly every request asks for, so only the
    exception -- a request to lead the project -- carries a pill."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Pilled", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )

    client.force_login(user)
    content = client.get(reverse("projects:dashboard")).content.decode()
    assert other_user.name in content
    assert "Member" not in content

    lead_asker = get_user_model().objects.create_user(
        email="lead@test.com", password="password123", name="Lead Asker"
    )
    create_join_request(
        project=project, user=lead_asker, requested_privilege=MemberPrivileges.PROJECT_MANAGER
    )
    content = client.get(reverse("projects:dashboard")).content.decode()
    assert "Lead" in content
    assert "Member" not in content


@pytest.mark.django_db
def test_dashboard_request_rows_put_the_project_under_the_sentence(client, user, other_user):
    """A request card's sentence no longer names the project ("... requested
    to join your project." / "... invited you to join a project."); the
    project's name is a line of its own under it, as on a task card."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Asked Into", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    invited_to = create_project_with_owner(
        user=other_user,
        form_data={"name": "Invited Into", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    create_invitation(
        project=invited_to, email=user.email,
        privilege=MemberPrivileges.CONTRIBUTOR, added_by=other_user,
    )

    client.force_login(user)
    rows = _active_task_rows(client.get(reverse("projects:dashboard")).content.decode())

    assert "requested to join your project.</span>" in rows
    assert "invited you to join a project.</span>" in rows
    for name in ("Asked Into", "Invited Into"):
        assert f'<p class="text-xs text-brand-text/75 truncate">{name}</p>' in rows
        assert f'font-semibold text-brand-navy">{name}' not in rows


@pytest.mark.django_db
def test_dashboard_request_rows_are_links_without_a_review_button(client, user, other_user):
    """Each request row is one link, as a task row is to its task -- no
    separate Review button -- and its type pill is the word alone, "Join
    Request" or "Invitation"."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Managed", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    join_request = create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    invited_to = create_project_with_owner(
        user=other_user,
        form_data={"name": "Invited", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    invitation = create_invitation(
        project=invited_to,
        email=user.email,
        privilege=MemberPrivileges.CONTRIBUTOR,
        added_by=other_user,
    )

    client.force_login(user)
    content = client.get(reverse("projects:dashboard")).content.decode()
    start = content.index('<ul aria-label="Active tasks and requests"')
    rows = content[start : content.index("</ul>", start)]

    # A join request opens Contributors > Join requests with it on top, not
    # the review page itself: the Lead reviews it from there.
    list_url = reverse("projects:join_requests", kwargs={"pk": project.pk})
    # An invitation opens the project's own page, not a confirmation page.
    invite_url = reverse("projects:detail", kwargs={"pk": invited_to.pk})
    assert f'<a href="{list_url}?request={join_request.pk}"' in rows
    assert reverse(
        "projects:accept_or_decline", kwargs={"code": invitation.invitation_code}
    ) not in rows
    assert reverse(
        "projects:review_join_request",
        kwargs={"pk": project.pk, "join_request_pk": join_request.pk},
    ) not in rows
    assert f'<a href="{invite_url}"' in rows
    assert ">\n                Review\n" not in rows
    assert "btn-primary" not in rows

    pills = re.findall(r'<span class="[^"]*rounded-full[^"]*">([^<]*)</span>', rows)
    assert "Join Request" in pills
    assert "Invitation" in pills
    # Text only: no icon inside either pill.
    for label in ("Join Request", "Invitation"):
        pill_start = rows.rindex("<span", 0, rows.index(f">{label}</span>"))
        assert "<svg" not in rows[pill_start : rows.index(f">{label}</span>")]


@pytest.mark.django_db
@pytest.mark.parametrize("is_public", [True, False])
def test_project_page_shows_the_viewers_invitation(client, user, other_user, is_public):
    """An invitation opens on the invited project's page: who invited the
    viewer, as what and when, with Accept / Decline posting to the
    invitation, above the project's About and Contributors. A private
    project opens for the person invited to it."""
    project = create_project_with_owner(
        user=other_user,
        form_data={
            "name": "Invited Project",
            "abstract": "What the invited project is about.",
            "status": ProjectStatus.ACTIVE,
            "is_public": is_public,
        },
    )
    invitation = create_invitation(
        project=project, email=user.email,
        privilege=MemberPrivileges.PROJECT_MANAGER, added_by=other_user.name,
    )

    client.force_login(user)
    response = client.get(reverse("projects:detail", kwargs={"pk": project.pk}))
    content = response.content.decode()

    assert response.status_code == 200
    assert response.context["pending_invitation"] == invitation
    banner = content[content.index('id="project-invitation"') : content.index("</section>", content.index('id="project-invitation"'))]
    assert "You&rsquo;re invited" in banner
    assert other_user.name in banner
    assert "invited you to join this project as <strong>Lead</strong>" in banner
    accept_url = reverse("projects:accept_or_decline", kwargs={"code": invitation.invitation_code})
    assert f'action="{accept_url}"' in banner
    assert 'value="accept"' in banner and 'value="decline"' in banner
    # The project's information is on the same page, under the invitation.
    assert content.index('id="project-invitation"') < content.index("What the invited project is about.")
    assert ">Contributors</h2>" in content
    # No Request to join beside an invitation.
    assert "Request to join\n  </button>" not in content
    assert reverse("projects:request_to_join", kwargs={"pk": project.pk}) not in content

    # Accepting from the page joins the project.
    response = client.post(accept_url, {"action": "accept"})
    assert response.status_code == 302
    assert ProjectPrivilege.objects.filter(user=user, project=project).exists()


@pytest.mark.django_db
def test_project_page_shows_a_pending_join_request_as_a_panel(client, user, other_user):
    """A pending join request is a panel in the invitation's style: what the
    viewer asked to join as, their message, when, and Cancel request --
    which, over HTMX, swaps the panel for the Request to join button."""
    project = create_project_with_owner(
        user=other_user,
        form_data={"name": "Asked", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    join_request = create_join_request(
        project=project, user=user,
        requested_privilege=MemberPrivileges.CONTRIBUTOR, message="I can help with data.",
    )

    client.force_login(user)
    content = client.get(reverse("projects:detail", kwargs={"pk": project.pk})).content.decode()
    start = content.index('id="project-join-request"')
    panel = content[start : content.index("</section>", start)]

    # The invitation panel's style: a card with the coral rule on its left.
    assert "brand-card p-4 sm:p-5 border-l-4 border-l-brand-coral" in panel[: panel.index(">")]
    assert ">Request pending</h2>" in panel
    assert "You requested to join this project as <strong>Member</strong>." in panel
    assert "I can help with data." in panel
    assert "Requested " in panel
    cancel_url = reverse("projects:cancel_join_request", kwargs={"join_request_pk": join_request.pk})
    assert f'hx-post="{cancel_url}"' in panel and "Cancel request" in panel
    assert "Request pending (Member)" not in content

    response = client.post(cancel_url, HTTP_HX_REQUEST="true")
    swapped = response.content.decode()
    assert 'id="project-join-request"' not in swapped
    assert reverse("projects:request_to_join", kwargs={"pk": project.pk}) in swapped


@pytest.mark.django_db
def test_private_project_page_stays_closed_to_the_uninvited(client, user, other_user):
    project = create_project_with_owner(
        user=other_user,
        form_data={"name": "Closed", "status": ProjectStatus.ACTIVE, "is_public": False},
    )
    stranger = get_user_model().objects.create_user(
        email="stranger@test.com", password="password123", name="Stranger"
    )
    create_invitation(
        project=project, email=user.email,
        privilege=MemberPrivileges.CONTRIBUTOR, added_by=other_user.name,
    )
    url = reverse("projects:detail", kwargs={"pk": project.pk})

    client.force_login(stranger)
    assert client.get(url).status_code == 403

    # Once the invitation is declined, the private page closes again.
    client.force_login(user)
    assert client.get(url).status_code == 200
    invitation = Invitation.objects.get(project=project)
    client.post(
        reverse("projects:accept_or_decline", kwargs={"code": invitation.invitation_code}),
        {"action": "decline"},
    )
    assert client.get(url).status_code == 403


@pytest.mark.django_db
def test_join_requests_page_puts_the_requested_one_on_top(client, user, other_user):
    """?request=<pk> -- where a dashboard join request leads -- brings that
    request to the top of Contributors > Join requests and shades it, the
    rest following oldest first. Its Review button opens the usual dialog."""
    from datetime import timedelta

    from django.utils import timezone

    from apps.projects.models import JoinRequest

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Wanted", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    names = ["First Asker", "Second Asker", "Third Asker"]
    requests = []
    for days_ago, name in zip((3, 2, 1), names):
        asker = get_user_model().objects.create_user(
            email=f"{name.split()[0].lower()}@test.com", password="password123", name=name
        )
        jr = create_join_request(
            project=project, user=asker, requested_privilege=MemberPrivileges.CONTRIBUTOR
        )
        JoinRequest.objects.filter(pk=jr.pk).update(
            created_at=timezone.now() - timedelta(days=days_ago)
        )
        requests.append(jr)

    client.force_login(user)
    url = reverse("projects:join_requests", kwargs={"pk": project.pk})

    plain = client.get(url)
    assert [jr.user.name for jr in plain.context["join_requests"]] == names
    assert plain.context["focused_join_request_pk"] is None
    assert "data-focused-request" not in plain.content.decode()

    focused = client.get(url, {"request": requests[1].pk})
    assert [jr.user.name for jr in focused.context["join_requests"]] == [
        "Second Asker", "First Asker", "Third Asker",
    ]
    content = focused.content.decode()
    assert content.count("data-focused-request") == 1
    row = content[content.index("data-focused-request") :]
    row = row[: row.index("</tr>")]
    assert "Second Asker" in row
    assert reverse(
        "projects:review_join_request",
        kwargs={"pk": project.pk, "join_request_pk": requests[1].pk},
    ) in row


@pytest.mark.django_db
def test_join_requests_page_ignores_a_request_it_cannot_focus(client, user, other_user):
    """An answered request, another project's, or a garbled pk leaves the
    list in its usual order, unmarked."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Mine", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    elsewhere = create_project_with_owner(
        user=other_user,
        form_data={"name": "Elsewhere", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    answered = create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    answered.status = JoinRequestStatus.APPROVED
    answered.save(update_fields=["status"])
    foreign = create_join_request(
        project=elsewhere, user=user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )

    client.force_login(user)
    url = reverse("projects:join_requests", kwargs={"pk": project.pk})
    for value in (answered.pk, foreign.pk, "abc", ""):
        response = client.get(url, {"request": value})
        assert response.status_code == 200
        assert response.context["focused_join_request_pk"] is None
        assert "data-focused-request" not in response.content.decode()


# ---------------------------------------------------------------------------
# Discover projects: the projects you are already in
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_discover_marks_the_projects_you_belong_to(client, user, other_user):
    mine = create_project_with_owner(
        user=user,
        form_data={"name": "Mine", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    joined = create_project_with_owner(
        user=other_user,
        form_data={"name": "Joined", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    ProjectPrivilege.objects.create(
        project=joined, user=user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    theirs = create_project_with_owner(
        user=other_user,
        form_data={"name": "Theirs", "status": ProjectStatus.ACTIVE, "is_public": True},
    )

    client.force_login(user)
    rows = {
        row["project"].name: row["my_privilege"]
        for row in client.get(reverse("projects:list")).context["project_rows"]
    }
    assert rows["Mine"] == MemberPrivileges.PROJECT_MANAGER
    assert rows["Joined"] == MemberPrivileges.CONTRIBUTOR
    # Nothing on a project you have no standing in.
    assert rows["Theirs"] is None


@pytest.mark.django_db
def test_discover_shows_the_membership_pill(client, user, other_user):
    create_project_with_owner(
        user=user,
        form_data={"name": "Mine", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    create_project_with_owner(
        user=other_user,
        form_data={"name": "Theirs", "status": ProjectStatus.ACTIVE, "is_public": True},
    )

    client.force_login(user)
    body = client.get(reverse("projects:list")).content.decode()
    # "Lead" is the label for the privilege that owning a project grants.
    assert "Lead" in body


@pytest.mark.django_db
def test_discover_marks_nothing_for_an_anonymous_visitor(client, user):
    """The page is open to visitors, who belong to nothing."""
    create_project_with_owner(
        user=user,
        form_data={"name": "Mine", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    response = client.get(reverse("projects:list"))
    assert response.status_code == 200
    assert [row["my_privilege"] for row in response.context["project_rows"]] == [None]


# ---------------------------------------------------------------------------
# Project dashboard: wiki card
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_project_dashboard_hides_wiki_from_non_members(client, user, other_user):
    """The wiki is members-only, and so is its card on a public project."""
    from apps.wiki.services import create_page

    project = _make_project(user)
    create_page(project=project, actor=user, title="Internal notes")
    client.force_login(other_user)
    content = client.get(
        reverse("projects:detail", kwargs={"pk": project.pk})
    ).content.decode()
    assert "Internal notes" not in content
    assert "Wiki pages" not in content


# ---------------------------------------------------------------------------
# Contributors sub-pages: laid out like a Wiki sub-page
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name, heading",
    [
        ("projects:join_requests", "Pending join requests"),
        ("projects:project_invitations", "Pending invitation requests"),
    ],
)
def test_contributor_subpages_look_like_wiki_subpages(client, user, url_name, heading):
    project = _make_project(user)
    client.force_login(user)
    content = client.get(reverse(url_name, kwargs={"pk": project.pk})).content.decode()

    # The project's own header and tab strip, with Contributors as the tab.
    assert f">{project.name}</h1>" in content
    strip = content[content.index('aria-label="Project sections"'):]
    strip = strip[: strip.index("</nav>")]
    members_url = reverse("projects:members", kwargs={"pk": project.pk})
    assert f'href="{members_url}"\n       class="project-tab active"' in strip
    # Back to the tab first, then the page's own heading.
    back = f'href="{members_url}"\n     class="btn btn-sm btn-ghost text-brand-navy">&larr; All contributors</a>'
    assert back in content
    assert content.index(back) < content.index(f">{heading}</h2>")


# ---------------------------------------------------------------------------
# Project Overview: what the tab reports
# ---------------------------------------------------------------------------


def _summary_project(user, other_user):
    """A project with one task in each state the summary cards report."""
    from datetime import timedelta

    from django.utils import timezone

    from apps.projects.models import ContributionTracking as CT
    from apps.tasks.models import KanbanBoard, Milestone, Task
    from apps.tasks.services import close_task, mark_own_done

    project = _make_project(user)
    project.contribution_tracking = CT.CREDIT
    project.save()
    lead = ProjectMember.objects.filter(project=project, users=user).first()
    helper = ProjectMember.objects.create(project=project)
    helper.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    col = KanbanBoard.objects.create(project=project, name="Doing", container_order=0)

    def task(name, **kw):
        t = Task.objects.create(
            project=project, created_by=lead, container=col,
            container_task_order=Task.objects.count(), name=name, **kw,
        )
        t.assigned_members.add(helper)
        return t

    now = timezone.now()
    done = task("Done one")
    mark_own_done(task=done, member=helper)
    close_task(task=done, closed_by=lead)                       # completed
    waiting = task("Waiting one")
    mark_own_done(task=waiting, member=helper)                  # ready for a lead
    task("Late one", deadline=now - timedelta(days=2))          # overdue
    task("Soon one", deadline=now + timedelta(days=3))          # coming up
    Milestone.objects.create(project=project, name="Ship it", end_date=now + timedelta(days=1))
    finished_late = task("Finished late", deadline=now - timedelta(days=5))
    mark_own_done(task=finished_late, member=helper)
    close_task(task=finished_late, closed_by=lead)              # not overdue
    return project


@pytest.mark.django_db
def test_summary_on_an_empty_project(client, user):
    project = _make_project(user)
    client.force_login(user)
    response = client.get(reverse("projects:detail", kwargs={"pk": project.pk}))
    body = response.content.decode()
    assert "Nothing has happened here yet." in body


@pytest.mark.django_db
def test_summary_reports_activity(client, user, other_user):
    project = _summary_project(user, other_user)

    client.force_login(user)
    response = client.get(reverse("projects:detail", kwargs={"pk": project.pk}))
    summary = response.context["summary"]

    # A task finished after its deadline is not overdue.
    assert response.context["overdue_count"] == 1

    # Recent activity covers completions and done marks, newest first.
    verbs = [e["verb"] for e in summary["activity"]]
    assert "closed" in verbs and "marked their part done on" in verbs
    whens = [e["when"] for e in summary["activity"]]
    assert whens == sorted(whens, reverse=True)
    assert all(e["ago"] == "just now" for e in summary["activity"])

    body = response.content.decode()
    # The Progress, Needs attention and Coming up cards are gone.
    for heading in ("proj-progress-heading", "proj-attention-heading", "proj-upcoming-heading"):
        assert f'id="{heading}"' not in body


@pytest.mark.django_db
def test_summary_activity_lists_reviews_verifications_and_who_completed(client, user, other_user):
    from apps.tasks.models import KanbanBoard, Task
    from apps.tasks.services import close_task, mark_own_done, mark_reviewed, verify_part

    project = _make_project(user)
    lead = ProjectMember.objects.filter(project=project, users=user).first()  # Alice
    bob = ProjectMember.objects.create(project=project)
    bob.users.add(other_user)
    carol_user = get_user_model().objects.create_user(
        email="carol@example.com", password="pw-123456789", name="Carol"
    )
    carol = ProjectMember.objects.create(project=project)
    carol.users.add(carol_user)
    col = KanbanBoard.objects.create(project=project, name="Doing", container_order=0)

    reviewed = Task.objects.create(
        project=project, created_by=lead, container=col,
        container_task_order=0, name="Reviewed one",
    )
    reviewed.assigned_members.add(bob, carol)
    reviewed.reviewers.add(lead)
    bob_log = mark_own_done(task=reviewed, member=bob)
    carol_log = mark_own_done(task=reviewed, member=carol)

    by_hand = Task.objects.create(
        project=project, created_by=lead, container=col,
        container_task_order=1, name="Closed by hand",
    )
    close_task(task=by_hand, closed_by=lead)

    url = reverse("projects:detail", kwargs={"pk": project.pk})
    client.force_login(user)

    # Every part reviewed: a review line each, and the task stays open — only
    # a Lead completes a task.
    mark_reviewed(task_log=bob_log, reviewer=lead)
    mark_reviewed(task_log=carol_log, reviewer=lead)
    reviewed.refresh_from_db()
    assert reviewed.status == "NOT_COMPLETED"

    verify_part(task_log=bob_log, lead=lead)
    response = client.get(url)
    lines = [
        (e["who"], e["verb"], e["task"].name)
        for e in response.context["summary"]["activity"] if e["kind"] == "task"
    ]
    assert lines[0] == ("Alice", "verified Bob's part on", "Reviewed one")
    assert ("Alice", "reviewed Carol's part on", "Reviewed one") in lines
    assert ("Alice", "completed", "Reviewed one") not in lines
    assert ("Alice", "closed", "Closed by hand") in lines

    body = response.content.decode()
    assert "verified Bob&#x27;s part on" in body
    assert "reviewed Bob&#x27;s part on" in body


@pytest.mark.django_db
def test_summary_number_cards_open_their_tabs(client, user):
    project = _make_project(user)
    client.force_login(user)
    body = client.get(reverse("projects:detail", kwargs={"pk": project.pk})).content.decode()
    board = reverse("tasks:board", kwargs={"project_pk": project.pk})
    for url in (
        board,                                  # Tasks
        f"{board}?filter=overdue",              # Overdue: the board, overdue only
        reverse("projects:join_requests", kwargs={"pk": project.pk}),
        reverse("projects:members", kwargs={"pk": project.pk}),
        reverse("wiki:list", kwargs={"project_pk": project.pk}),
    ):
        assert f'<a href="{url}"\n   class="brand-card p-4' in body, url
    # The wiki's number is labelled "Wiki", not "Wiki pages".
    assert ">Wiki pages</span>" not in body
    assert ">Wiki</span>" in body


@pytest.mark.django_db
def test_overview_is_one_full_width_column(client, user):
    """About, then the Wiki, then Recent activity, each the full width."""
    project = _make_project(user)
    client.force_login(user)
    body = client.get(reverse("projects:detail", kwargs={"pk": project.pk})).content.decode()
    assert "proj-columns" not in body
    assert (
        body.index('id="proj-about-heading"')
        < body.index('id="proj-wiki-heading"')
        < body.index('id="proj-activity-heading"')
    )


@pytest.mark.django_db
def test_summary_is_a_report_not_a_workbench(client, user):
    """Adding and editing live on the tabs; the summary only reports."""
    project = _make_project(user)
    client.force_login(user)
    body = client.get(reverse("projects:detail", kwargs={"pk": project.pk})).content.decode()
    assert reverse("tasks:create", kwargs={"project_pk": project.pk}) not in body
    assert reverse("wiki:create", kwargs={"project_pk": project.pk}) not in body
    assert "Delete task confirmation" not in body


@pytest.mark.django_db
def test_overview_wiki_card_lists_the_pages_put_on_the_overview(client, user):
    """Only the pages a lead put on the Overview, in one list, the most
    recently updated first; a locked page carries a lock."""
    from apps.wiki.services import create_page, update_page

    project = _make_project(user)
    on = {"show_on_overview": True}
    create_page(project=project, actor=user, title="Team agreement", locked=True, **on)
    create_page(project=project, actor=user, title="Data protocol", locked=True, **on)
    notes = create_page(project=project, actor=user, title="Meeting notes", **on)
    create_page(project=project, actor=user, title="Glossary", **on)
    create_page(project=project, actor=user, title="Scratchpad")          # not on it
    create_page(project=project, actor=user, title="Old rules", locked=True)  # nor this
    update_page(page=notes, actor=user, title=notes.title, content_markdown="Updated.")

    client.force_login(user)
    response = client.get(reverse("projects:detail", kwargs={"pk": project.pk}))
    wiki = response.context["summary"]["wiki"]
    assert [page.title for page in wiki["pages"]] == [
        "Meeting notes", "Glossary", "Data protocol", "Team agreement",
    ]

    body = response.content.decode()
    card = body[body.index('id="proj-wiki-heading"'):]
    card = card[: card.index("</section>")]
    assert "Key pages" not in card and "Recently updated" not in card
    # One plain list, no rail.
    assert card.count("<ul") == 1 and "wiki-rail" not in card
    order = [card.index(f">{t}</a>") for t in ("Meeting notes", "Glossary", "Data protocol", "Team agreement")]
    assert order == sorted(order)
    assert card.count('aria-label="Locked page"') == 2
    assert "Scratchpad" not in card and "Old rules" not in card
    # No dates, no rules between rows; the wiki holds more, so "See all".
    assert "Oct" not in card and "divide-y" not in card
    assert "See all" in card


@pytest.mark.django_db
def test_overview_wiki_card_lists_every_page_put_on_the_overview(client, user):
    from apps.wiki.services import create_page

    project = _make_project(user)
    create_page(
        project=project, actor=user, title="Team agreement", locked=True, show_on_overview=True
    )
    for title in ("One", "Two", "Three", "Four", "Five", "Six"):
        create_page(project=project, actor=user, title=title, show_on_overview=True)

    client.force_login(user)
    url = reverse("projects:detail", kwargs={"pk": project.pk})
    response = client.get(url)
    titles = [page.title for page in response.context["summary"]["wiki"]["pages"]]
    # No cap, and newest update first: being locked does not move a page up.
    assert titles == ["Six", "Five", "Four", "Three", "Two", "One", "Team agreement"]

    card = _wiki_card(response.content.decode())
    assert all(f">{t}</a>" in card for t in titles)
    # Every page in the wiki is already listed: nothing more to see.
    assert "See all" not in card

    # A page not on the Overview: "See all" opens the Wiki for it.
    create_page(project=project, actor=user, title="Scratchpad")
    card = _wiki_card(client.get(url).content.decode())
    wiki_url = reverse("wiki:list", kwargs={"project_pk": project.pk})
    assert "Scratchpad" not in card
    assert f'<a href="{wiki_url}"' in card and "See all" in card
    # A plain button at the top right, beside the title, above the list.
    assert f'<a href="{wiki_url}" class="btn btn-sm btn-ghost">See all</a>' in card
    assert card.index("See all") < card.index("<ul")


def _wiki_card(body: str) -> str:
    """The Overview's Wiki card alone, out of the whole page."""
    card = body[body.index('id="proj-wiki-heading"'):]
    return card[: card.index("</section>")]


@pytest.mark.django_db
def test_overview_wiki_card_when_nothing_is_on_the_overview_or_written(client, user, other_user):
    from apps.wiki.services import create_page, update_page

    project = _make_project(user)
    url = reverse("projects:detail", kwargs={"pk": project.pk})
    client.force_login(user)
    body = client.get(url).content.decode()
    assert "No wiki pages yet." in body and "Go to the Wiki" in body

    # Pages, none on the Overview: the card says so, and a lead is told how
    # to put one there; a member is not.
    notes = create_page(project=project, actor=user, title="Notes")
    lead_body = client.get(url).content.decode()
    assert "No wiki pages are on the Overview yet." in lead_body
    assert "Show on Project Overview" in lead_body
    assert ">Notes</a>" not in _wiki_card(lead_body)

    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    client.force_login(other_user)
    member_body = client.get(url).content.decode()
    assert "No wiki pages are on the Overview yet." in member_body
    assert "Show on Project Overview" not in member_body

    # A lead puts it on the Overview: every member now sees it listed.
    update_page(
        page=notes, actor=user, title=notes.title, content_markdown="", show_on_overview=True
    )
    assert ">Notes</a>" in _wiki_card(client.get(url).content.decode())


@pytest.mark.django_db
def test_overview_wiki_follows_who_can_see_each_page(client, user, other_user):
    """A leads-only page is on a lead's Overview only — not on the card, in
    Recent activity or in the Wiki count for anyone else — and a visitor to
    a public project sees just the public pages put on the Overview."""
    from apps.wiki.models import WikiVisibility
    from apps.wiki.services import create_page

    project = _make_project(user)
    project.is_public = True
    project.save()
    on = {"show_on_overview": True}
    create_page(project=project, actor=user, title="Budget", visibility=WikiVisibility.LEADS, **on)
    create_page(project=project, actor=user, title="Protocol", **on)
    create_page(project=project, actor=user, title="About us", visibility=WikiVisibility.PUBLIC, **on)
    create_page(project=project, actor=user, title="Press kit", visibility=WikiVisibility.PUBLIC)
    url = reverse("projects:detail", kwargs={"pk": project.pk})

    client.force_login(user)
    lead = client.get(url)
    assert {p.title for p in lead.context["summary"]["wiki"]["pages"]} == {
        "Budget", "Protocol", "About us",
    }
    assert lead.context["wiki_page_count"] == 4

    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    client.force_login(other_user)
    contributor = client.get(url)
    assert {p.title for p in contributor.context["summary"]["wiki"]["pages"]} == {
        "Protocol", "About us",
    }
    assert contributor.context["wiki_page_count"] == 3
    assert "Budget" not in contributor.content.decode()  # not in Recent activity either

    # A visitor: not a member of this public project.
    member.delete()
    ProjectPrivilege.objects.filter(project=project, user=other_user).delete()
    visitor = client.get(url)
    assert [p.title for p in visitor.context["public_wiki_pages"]] == ["About us"]
    body = visitor.content.decode()
    assert 'id="proj-public-wiki-heading"' in body and ">About us</a>" in body
    assert "Protocol" not in body and "Budget" not in body and "Press kit" not in body


@pytest.mark.django_db
def test_members_table_hides_the_roles_column_by_default(client, user):
    """Roles is hidden for now: no header, no cells, and the (i) stops
    promising them. The column comes back with SHOW_MEMBER_ROLES."""
    from django.test import override_settings

    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    client.force_login(user)
    url = reverse("projects:members", kwargs={"pk": project.pk})

    content = client.get(url).content.decode()
    thead = content[content.index("<thead") : content.index("</thead>")]
    assert "Roles" not in thead
    assert "privilege and roles" not in content
    assert "Privilege" in thead

    with override_settings(SHOW_MEMBER_ROLES=True):
        content = client.get(url).content.decode()
    thead = content[content.index("<thead") : content.index("</thead>")]
    assert "Roles" in thead
    assert "privilege and roles" in content


@pytest.mark.django_db
def test_members_table_sorts_by_every_header_but_actions(client, user, other_user):
    """Name and Privilege are sort buttons, Actions is not, and each row
    carries what it sorts by — Privilege as a rank, Lead first."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    client.force_login(user)

    content = client.get(
        reverse("projects:members", kwargs={"pk": project.pk})
    ).content.decode()
    for key in ("name", "privilege"):
        assert f"@click=\"sortBy('{key}')\"" in content, key
    assert "sortBy('email')" not in content, "the email has no column to sort"
    assert "sortBy('roles')" not in content, "Roles is hidden, so is its sort"
    assert "sortBy('actions')" not in content
    assert '<th scope="col" class="text-right">Actions</th>' in content

    row = content[content.index(f'id="member-row-{member.pk}"') :]
    row = row[: row.index(">")]
    assert f'data-order="{member.pk}"' in row
    assert 'data-sort-privilege="1"' in row
    assert 'data-sort-privilege="0"' in content, "the Lead ranks first"

    with override_settings(SHOW_MEMBER_ROLES=True):
        content = client.get(
            reverse("projects:members", kwargs={"pk": project.pk})
        ).content.decode()
    assert "@click=\"sortBy('roles')\"" in content


@pytest.mark.django_db
def test_join_requests_table_sorts_by_every_header_but_actions(client, user, other_user):
    """User, Requested as, Message and Submitted are sort buttons, Actions is
    not, and each row carries what it sorts by."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    jr = JoinRequest.objects.create(
        project=project, user=other_user, message="Keen To Help",
        requested_privilege=MemberPrivileges.CONTRIBUTOR,
    )
    client.force_login(user)

    content = client.get(
        reverse("projects:join_requests", kwargs={"pk": project.pk})
    ).content.decode()
    for key in ("user", "privilege", "message", "submitted"):
        assert f"@click=\"sortBy('{key}')\"" in content, key
    assert '<th scope="col" class="text-right">Actions</th>' in content
    row = content[content.index('data-order="0"') :]
    row = row[: row.index(">")]
    assert 'data-sort-privilege="1"' in row
    assert 'data-sort-message="keen to help"' in row
    assert f'data-sort-submitted="{int(jr.created_at.timestamp())}"' in row


@pytest.mark.django_db
def test_invitation_requests_table_sorts_by_every_header_but_actions(client, user):
    """Invited, Privilege, Sent by and Date are sort buttons, Actions is not,
    and each row carries what it sorts by."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    invitation = Invitation.objects.create(
        project=project, email="Eve@Example.org",
        privilege=MemberPrivileges.PROJECT_MANAGER, invitation_code="sortme",
    )
    client.force_login(user)

    content = client.get(
        reverse("projects:project_invitations", kwargs={"pk": project.pk})
    ).content.decode()
    for key in ("invited", "privilege", "sender", "date"):
        assert f"@click=\"sortBy('{key}')\"" in content, key
    assert '<th scope="col" class="text-right">Actions</th>' in content
    row = content[content.index('data-order="0"') :]
    row = row[: row.index(">")]
    assert 'data-sort-invited="eve@example.org"' in row
    assert 'data-sort-privilege="0"' in row
    assert f'data-sort-date="{int(invitation.created_at.timestamp())}"' in row


@pytest.mark.django_db
def test_pending_requests_tables_show_privilege_as_plain_text(client, user, other_user):
    """Requested as and Privilege read as plain text, not a pill."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    JoinRequest.objects.create(
        project=project, user=other_user,
        requested_privilege=MemberPrivileges.PROJECT_MANAGER,
    )
    Invitation.objects.create(
        project=project, email="eve@example.org",
        privilege=MemberPrivileges.CONTRIBUTOR, invitation_code="plain",
    )
    client.force_login(user)

    for name, label in (("join_requests", "Lead"), ("project_invitations", "Member")):
        content = client.get(reverse(f"projects:{name}", kwargs={"pk": project.pk})).content.decode()
        tbody = content[content.index("<tbody") : content.index("</tbody>")]
        assert f'<td class="text-xs text-brand-text/80">{label}</td>' in tbody, name
        assert "rounded-full" not in tbody, f"{name} still draws a pill"


@pytest.mark.django_db
def test_members_table_puts_the_email_under_the_name(client, user, other_user):
    """No Email column: a person's email sits under their name, and a person
    with no name, whose email already stands in for it, is not shown twice."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    client.force_login(user)

    content = client.get(
        reverse("projects:members", kwargs={"pk": project.pk})
    ).content.decode()
    thead = content[content.index("<thead") : content.index("</thead>")]
    assert "Email" not in thead
    row = content[content.index(f'id="member-row-{member.pk}"') :]
    row = row[: row.index("</tr>")]
    name_cell = row[row.index("<td") : row.index("</td>")]
    assert other_user.name in name_cell
    assert f'<div class="text-xs text-brand-text/60">{other_user.email}</div>' in name_cell

    other_user.name = ""
    other_user.save(update_fields=["name"])
    content = client.get(
        reverse("projects:members", kwargs={"pk": project.pk})
    ).content.decode()
    row = content[content.index(f'id="member-row-{member.pk}"') :]
    name_cell = row[row.index("<td") : row.index("</td>")]
    assert name_cell.count(other_user.email) == 1


@pytest.mark.django_db
def test_members_table_shows_privilege_as_plain_text(client, user, other_user):
    """The Privilege cell reads as plain text, for a Lead too: no inline
    select, no pill."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    client.force_login(user)

    content = client.get(
        reverse("projects:members", kwargs={"pk": project.pk})
    ).content.decode()
    tbody = content[content.index("<tbody") : content.index("</tbody>")]
    assert '<td class="text-xs text-brand-text/80">Member</td>' in tbody
    assert '<td class="text-xs text-brand-text/80">Lead</td>' in tbody
    assert "<select" not in tbody
    assert "rounded-full text-xs font-medium" not in tbody


@pytest.mark.django_db
def test_members_table_offers_modify_privilege_to_a_lead(client, user, other_user):
    """A Lead gets Modify privilege under Actions, opening one shared modal;
    the last Lead's own row has it disabled; a Member gets neither."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    url = reverse("projects:members", kwargs={"pk": project.pk})
    update_url = reverse(
        "projects:update_privilege", kwargs={"pk": project.pk, "member_pk": member.pk}
    )

    client.force_login(user)
    content = client.get(url).content.decode()
    assert 'id="privilege-modal"' in content
    assert '<option value="PROJECT_MANAGER">Lead</option>' in content
    row = content[content.index(f'id="member-row-{member.pk}"') :]
    row = row[: row.index("</tr>")]
    assert f"openPrivilegeModal('{update_url}', 'Bob', 'CONTRIBUTOR', 'member-row-{member.pk}')" in row
    own = content[content.index("member-row-") :]
    own = own[: own.index("</tr>")]
    assert "Modify privilege" in own and "openPrivilegeModal" not in own, "the last Lead cannot step down"

    client.force_login(other_user)
    content = client.get(url).content.decode()
    assert "Modify privilege" not in content
    assert 'id="privilege-modal"' not in content


@pytest.mark.django_db
def test_members_table_action_buttons_styles(client, user, other_user):
    """Modify privilege looks like Resend on Pending invitation requests, a
    plain navy button; Remove is red text, like Cancel there."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    client.force_login(user)

    content = client.get(
        reverse("projects:members", kwargs={"pk": project.pk})
    ).content.decode()
    row = content[content.index(f'id="member-row-{member.pk}"') :]
    row = row[: row.index("</tr>")]
    red = 'class="btn btn-sm btn-ghost text-error hover:bg-error/10"'
    modify = row[row.index("openPrivilegeModal") - 200 : row.index("openPrivilegeModal")]
    assert 'class="btn btn-sm btn-ghost text-brand-navy hover:bg-brand-lighter"' in modify, "Modify privilege looks like Resend"
    remove = row[row.index("openRemoveMemberModal") - 200 : row.index("openRemoveMemberModal")]
    assert red in remove, "Remove is red text, like Cancel"
    assert "bg-brand-coral" not in row


@pytest.mark.django_db
def test_join_requests_review_button_looks_like_resend(client, user, other_user):
    """Review on Pending join requests wears Resend's plain navy style."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    JoinRequest.objects.create(project=project, user=other_user)
    client.force_login(user)

    content = client.get(
        reverse("projects:join_requests", kwargs={"pk": project.pk})
    ).content.decode()
    tbody = content[content.index("<tbody") : content.index("</tbody>")]
    assert 'class="btn btn-sm btn-ghost text-brand-navy hover:bg-brand-lighter"' in tbody
    assert "bg-brand-coral" not in tbody


@pytest.mark.django_db
def test_review_join_request_modal_is_the_plain_modal(client, user, other_user):
    """The Review modal has the Contributors modals' plain shape: a navy
    title with the submission date under it, the request in a sentence --
    "Name (email) wants to join as **Member**." -- Cancel / Decline /
    Approve on the right, and the app's close cross; no icon badge or
    pill."""
    from datetime import datetime, timezone as dt_timezone

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Bird Song", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    jr = JoinRequest.objects.create(
        project=project, user=other_user, message="Keen to help",
        requested_privilege=MemberPrivileges.CONTRIBUTOR,
    )
    JoinRequest.objects.filter(pk=jr.pk).update(
        created_at=datetime(2026, 3, 4, 12, tzinfo=dt_timezone.utc)
    )
    client.force_login(user)

    html = client.get(
        reverse(
            "projects:review_join_request",
            kwargs={"pk": project.pk, "join_request_pk": jr.pk},
        ),
        headers={"hx-request": "true"},
    ).content.decode()
    heading = '<h3 class="text-lg font-semibold text-brand-navy">Review join request</h3>'
    assert heading in html
    # The date sits right under the heading.
    submitted = '<p class="mt-1 text-xs text-brand-text/60">Submitted 2026-03-04</p>'
    assert html.index(heading) < html.index(submitted) < html.index("wants to join")
    assert html.count("2026-03-04") == 1
    # Name, linked to the requester's profile, then email in brackets; the
    # privilege in bold. No project name: the dialog opens over the
    # project's own page.
    profile = reverse("public_profile", kwargs={"pk": other_user.pk})
    assert (
        f'<a href="{profile}"\n       class="font-semibold text-brand-navy hover:text-brand-coral">'
        f"{other_user.name}</a> ({other_user.email})"
    ) in html
    assert "wants to join as <strong>Member</strong>." in html
    assert "Bird Song" not in html
    assert "Keen to help" in html
    assert html.index(">Cancel<") < html.index(">Decline<") < html.index("Approve")
    assert "rounded-full" not in html
    # The app's close "x" in the corner, which closes the dialog itself.
    assert (
        '<form method="dialog">\n    <button class="btn btn-sm btn-circle btn-ghost absolute right-2 top-2" aria-label="Close">&times;</button>'
        in html
    )


@pytest.mark.django_db
def test_review_join_request_modal_names_a_nameless_requester_once(client, user):
    """A requester with no name is shown by email, once -- not "email
    (email)" -- and a request to lead reads "as **Lead**"."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Bird Song", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    nameless = get_user_model().objects.create_user(
        email="noname@test.com", password="password123", name=""
    )
    jr = JoinRequest.objects.create(
        project=project, user=nameless,
        requested_privilege=MemberPrivileges.PROJECT_MANAGER,
    )
    client.force_login(user)

    html = client.get(
        reverse(
            "projects:review_join_request",
            kwargs={"pk": project.pk, "join_request_pk": jr.pk},
        ),
        headers={"hx-request": "true"},
    ).content.decode()
    profile = reverse("public_profile", kwargs={"pk": nameless.pk})
    assert f'<a href="{profile}"' in html
    assert ">noname@test.com</a>" in html
    assert html.count("noname@test.com") == 1
    assert "wants to join as <strong>Lead</strong>." in html


@pytest.mark.django_db
def test_cancel_invitation_asks_first(client, user):
    """Cancel opens a confirmation, in the Remove modal's design, that says
    it cannot be undone and that a new invitation is needed to invite them
    again; the row itself no longer posts the cancel."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    invitation = Invitation.objects.create(
        project=project, email="eve@example.org",
        privilege=MemberPrivileges.CONTRIBUTOR, invitation_code="askfirst",
    )
    client.force_login(user)
    cancel_url = reverse(
        "projects:cancel_invitation",
        kwargs={"pk": project.pk, "invitation_pk": invitation.pk},
    )

    content = client.get(
        reverse("projects:project_invitations", kwargs={"pk": project.pk})
    ).content.decode()
    tbody = content[content.index("<tbody") : content.index("</tbody>")]
    assert f"openCancelInvitationModal('{cancel_url}', 'eve@example.org')" in tbody
    assert f'action="{cancel_url}"' not in tbody, "the row no longer cancels at once"
    modal = content[content.index('id="cancel-invitation-modal"') :]
    modal = modal[: modal.index("</dialog>")]
    assert 'class="modal-box border border-error/40"' in modal
    assert "This cannot be undone." in modal
    assert "a new invitation will need to be sent" in modal

    # The confirmation's form posts to the same endpoint, which still cancels.
    client.post(cancel_url)
    assert not Invitation.objects.filter(pk=invitation.pk).exists()


@pytest.mark.django_db
def test_members_table_shows_when_each_member_joined(client, user, other_user):
    """A sortable Joined column gives the date the membership was created,
    written as tasks write dates ("Mar 4, 2026")."""
    from datetime import datetime, timezone as dt_tz

    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    joined = datetime(2026, 3, 4, 12, 0, tzinfo=dt_tz.utc)
    ProjectMember.objects.filter(pk=member.pk).update(created_at=joined)
    client.force_login(user)

    content = client.get(
        reverse("projects:members", kwargs={"pk": project.pk})
    ).content.decode()
    thead = content[content.index("<thead") : content.index("</thead>")]
    assert "sortBy('joined')" in thead
    assert thead.index("Privilege") < thead.index("Joined") < thead.index("Actions")
    row = content[content.index(f'id="member-row-{member.pk}"') :]
    row = row[: row.index("</tr>")]
    assert f'data-sort-joined="{int(joined.timestamp())}"' in row
    assert '<td class="text-xs text-brand-text/70 whitespace-nowrap">Mar 4, 2026</td>' in row


@pytest.mark.django_db
def test_privilege_change_redraws_the_viewers_own_row_out_of_band(client, user, other_user):
    """Promoting someone frees the last Lead's own buttons at once, and
    demoting them again locks them: the viewer's row rides along out of band."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    own = ProjectMember.objects.get(project=project, users=user)
    url = reverse(
        "projects:update_privilege", kwargs={"pk": project.pk, "member_pk": member.pk}
    )
    client.force_login(user)

    def own_row(html):
        start = html.index(f'id="member-row-{own.pk}"')
        return html[html.rindex("<tr", 0, start) : html.index("</tr>", start)]

    html = client.post(
        url, {"privilege": MemberPrivileges.PROJECT_MANAGER}, headers={"hx-request": "true"}
    ).content.decode()
    assert f'id="member-row-{member.pk}"' in html
    row = own_row(html)
    assert 'hx-swap-oob="true"' in row
    assert "openPrivilegeModal" in row and "openRemoveMemberModal" in row, "no longer the last Lead"

    html = client.post(
        url, {"privilege": MemberPrivileges.CONTRIBUTOR}, headers={"hx-request": "true"}
    ).content.decode()
    row = own_row(html)
    assert "openPrivilegeModal" not in row and "disabled" in row, "the last Lead again"


@pytest.mark.django_db
def test_removing_a_lead_redraws_the_viewers_own_row_out_of_band(client, user, other_user):
    """Removing the other Lead leaves the viewer the last one: the empty
    response that drops the row carries the viewer's row, now locked."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.create(project=project)
    member.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.PROJECT_MANAGER
    )
    own = ProjectMember.objects.get(project=project, users=user)
    client.force_login(user)

    html = client.post(
        reverse("projects:remove_member", kwargs={"pk": project.pk, "member_pk": member.pk}),
        headers={"hx-request": "true"},
    ).content.decode()
    assert f'id="member-row-{member.pk}"' not in html
    assert f'id="member-row-{own.pk}"' in html and 'hx-swap-oob="true"' in html
    assert "openRemoveMemberModal" not in html, "the viewer is the last Lead now"


@pytest.mark.django_db
def test_a_lead_stepping_down_reloads_the_page(client, user, other_user):
    """A Lead who demotes themselves gets the whole page reloaded (HX-Refresh)
    with a note, since nothing on it is theirs to act on any more."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    other = ProjectMember.objects.create(project=project)
    other.users.add(other_user)
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.PROJECT_MANAGER
    )
    own = ProjectMember.objects.get(project=project, users=user)
    client.force_login(user)

    response = client.post(
        reverse("projects:update_privilege", kwargs={"pk": project.pk, "member_pk": own.pk}),
        {"privilege": MemberPrivileges.CONTRIBUTOR},
        headers={"hx-request": "true"},
    )
    assert response.status_code == 200
    assert response["HX-Refresh"] == "true"
    assert ProjectPrivilege.objects.get(project=project, user=user).privilege == MemberPrivileges.CONTRIBUTOR

    page = client.get(reverse("projects:members", kwargs={"pk": project.pk})).content.decode()
    assert "You are now a Member of this project." in page
    assert "Modify privilege" not in page


@pytest.mark.django_db
def test_people_with_accounts_link_to_their_profile(client, user, other_user):
    """On Contributors, Pending join requests and Pending invitation requests
    a name with an account behind it opens that profile; an invited email
    with no account stays plain text."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    JoinRequest.objects.create(project=project, user=other_user)
    Invitation.objects.create(
        project=project, email=other_user.email, invited_user=other_user,
        privilege=MemberPrivileges.CONTRIBUTOR, invitation_code="has-account",
    )
    Invitation.objects.create(
        project=project, email="nobody@example.org",
        privilege=MemberPrivileges.CONTRIBUTOR, invitation_code="no-account",
    )
    client.force_login(user)

    def tbody(name):
        html = client.get(reverse(f"projects:{name}", kwargs={"pk": project.pk})).content.decode()
        return html[html.index("<tbody") : html.index("</tbody>")]

    members = tbody("members")
    assert f'href="{reverse("public_profile", kwargs={"pk": user.pk})}"' in members
    assert f'href="{reverse("public_profile", kwargs={"pk": other_user.pk})}"' in tbody("join_requests")
    invitations = tbody("project_invitations")
    assert f'href="{reverse("public_profile", kwargs={"pk": other_user.pk})}"' in invitations
    assert invitations.count('href="/people/') == 1, "the email with no account is not a link"
    assert "nobody@example.org" in invitations


@pytest.mark.django_db
def test_pending_requests_tables_write_dates_as_tasks_do(client, user, other_user):
    """Submitted (join requests) and Date (invitations) read "Mar 4, 2026"."""
    from datetime import datetime, timezone as dt_tz

    project = create_project_with_owner(
        user=user,
        form_data={"name": "P", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    when = datetime(2026, 3, 4, 12, 0, tzinfo=dt_tz.utc)
    jr = JoinRequest.objects.create(project=project, user=other_user)
    JoinRequest.objects.filter(pk=jr.pk).update(created_at=when)
    client.force_login(user)

    html = client.get(reverse("projects:join_requests", kwargs={"pk": project.pk})).content.decode()
    assert '<td class="text-xs text-brand-text/70 whitespace-nowrap">Mar 4, 2026</td>' in html
    assert "2026-03-04" not in html

    invitation = Invitation.objects.create(
        project=project, email="eve@example.org",
        privilege=MemberPrivileges.CONTRIBUTOR, invitation_code="dated",
    )
    Invitation.objects.filter(pk=invitation.pk).update(created_at=when)
    html = client.get(reverse("projects:project_invitations", kwargs={"pk": project.pk})).content.decode()
    assert '<td class="text-xs text-brand-text/70 whitespace-nowrap">Mar 4, 2026</td>' in html
    assert "2026-03-04" not in html


# ---------------------------------------------------------------------------
# Favorite projects
# ---------------------------------------------------------------------------


def _owned_project(user, name):
    return create_project_with_owner(
        user=user,
        form_data={"name": name, "status": ProjectStatus.ACTIVE, "is_public": True},
    )


@pytest.mark.django_db
def test_favorite_projects_lead_the_projects_page_in_the_sorts_order(client, user, other_user):
    """A user's favorites come first on their Projects page, each group in
    the chosen Sort's order; a favorite is the user's own, not shared."""
    first = _owned_project(user, "Alpha")
    second = _owned_project(user, "Bravo")
    third = _owned_project(user, "Charlie")
    third.favorited_by.add(user)
    first.favorited_by.add(user)
    # Another member's favorite does not move it on this user's page.
    ProjectPrivilege.objects.create(
        project=second, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    second.favorited_by.add(other_user)

    client.force_login(user)
    url = reverse("projects:my_list")

    def names(**params):
        return [row["project"].name for row in client.get(url, params).context["project_rows"]]

    assert names(sort="name_asc") == ["Alpha", "Charlie", "Bravo"]
    assert names(sort="name_desc") == ["Charlie", "Alpha", "Bravo"]
    # Newest first is the default: Charlie was made after Alpha.
    assert names() == ["Charlie", "Alpha", "Bravo"]

    content = client.get(url, {"sort": "name_asc"}).content.decode()
    for project, pressed in ((first, "true"), (second, "false"), (third, "true")):
        star = content[content.index(f'id="favorite-{project.pk}"') :]
        assert star[: star.index(">")].count(f'aria-pressed="{pressed}"') == 1


@pytest.mark.django_db
def test_favorite_star_toggles_on_and_off(client, user):
    """The star stars an unstarred project and unstars a starred one. Through
    HTMX it answers 204 with the event that reloads the list; without
    JavaScript it goes back to the page it came from."""
    project = _owned_project(user, "Starred")
    client.force_login(user)
    url = reverse("projects:toggle_favorite", kwargs={"pk": project.pk})

    response = client.post(url, HTTP_HX_REQUEST="true")
    assert response.status_code == 204
    assert response["HX-Trigger"] == "project-favorites-changed"
    assert project.favorited_by.filter(pk=user.pk).exists()

    back = reverse("projects:my_list") + "?sort=name_asc"
    response = client.post(url, {"next": back})
    assert response.status_code == 302 and response["Location"] == back
    assert not project.favorited_by.filter(pk=user.pk).exists()

    # Somewhere off the site is no place to go back to.
    response = client.post(url, {"next": "https://evil.example/"})
    assert response["Location"] == reverse("projects:my_list")


@pytest.mark.django_db
def test_only_members_can_favorite_a_project(client, user, other_user):
    """A project the user is not a member of is not on their list: 404, and
    the star takes a POST alone."""
    project = _owned_project(other_user, "Someone else's")
    client.force_login(user)
    url = reverse("projects:toggle_favorite", kwargs={"pk": project.pk})

    assert client.post(url).status_code == 404
    assert not project.favorited_by.exists()

    client.force_login(other_user)
    assert client.get(url).status_code == 405


@pytest.mark.django_db
def test_projects_page_reloads_its_list_when_a_favorite_changes(client, user):
    """The list listens for the star's event and reloads with the page's
    search and filters, the card's title link still opening the project."""
    project = _owned_project(user, "Linked")
    client.force_login(user)
    content = client.get(reverse("projects:my_list")).content.decode()

    results = content[content.index('<div id="project-results"') :]
    opening = results[: results.index(">")]
    assert 'hx-trigger="project-favorites-changed from:body"' in opening
    assert 'hx-include="#filter-form-my"' in opening
    assert f'href="{reverse("projects:detail", kwargs={"pk": project.pk})}"' in results


@pytest.mark.django_db
def test_favorite_star_sits_bottom_right_and_hides_until_hovered(client, user):
    """The star sits in the card's bottom-right corner. An unstarred one is
    hidden until the card is hovered or the star has keyboard focus (and
    shows on touch screens, which cannot hover); a starred one always
    shows."""
    starred = _owned_project(user, "Starred")
    plain = _owned_project(user, "Plain")
    starred.favorited_by.add(user)
    client.force_login(user)
    content = client.get(reverse("projects:my_list")).content.decode()

    def star(project):
        at = content.index(f'id="favorite-{project.pk}"')
        form = content.rindex("<form", 0, at)
        return content[form : content.index("</form>", at)]

    for project in (starred, plain):
        assert "absolute bottom-3 right-3" in star(project)
    hidden = ("opacity-0", "group-hover:opacity-100", "focus-visible:opacity-100",
              "[@media(hover:none)]:opacity-100")
    assert all(cls in star(plain) for cls in hidden)
    assert "opacity-0" not in star(starred)


@pytest.mark.django_db
def test_projects_page_pills_run_privilege_status_visibility(client, user):
    """Each card's pills read: the user's privilege, the project's status,
    its visibility -- e.g. Lead, Planning, Public."""
    create_project_with_owner(
        user=user,
        form_data={"name": "Pill order", "status": ProjectStatus.PLANNING, "is_public": True},
    )
    client.force_login(user)
    content = client.get(reverse("projects:my_list")).content.decode()
    card = content[content.index("Pill order") :]
    pills = card[: card.index("</form>")]
    assert pills.index(">\n              Lead") < pills.index("Planning") < pills.index(">Public<")


@pytest.mark.django_db
def test_dashboard_contributions_card_counts_the_users_contributions(client, user, other_user):
    """A Contributions card sits after Requests, shows every contribution
    credited to the user across their projects -- not anyone else's -- and
    opens the Contributions page."""
    from django.utils import timezone

    from apps.contributions.models import ContributionRecord

    first = _owned_project(user, "First")
    second = _owned_project(user, "Second")
    for project in (first, first, second):
        ContributionRecord.objects.create(user=user, project=project, closed_at=timezone.now())
    ContributionRecord.objects.create(user=other_user, project=first, closed_at=timezone.now())

    client.force_login(user)
    response = client.get(reverse("projects:dashboard"))
    assert response.context["contribution_total"] == 3

    content = response.content.decode()
    labels = re.findall(r'class="stat-label[^"]*">([^<]+)<', content)
    assert labels == ["Projects", "Tasks", "Requests", "Contributions"]
    card = content[content.index(f'href="{reverse("contributions:contributions")}"\n') :]
    card = card[: card.index("</a>")]
    assert ">Contributions<" in card and ">3</span>" in card


@pytest.mark.django_db
def test_sidebar_runs_in_the_agreed_order(client, user):
    """Dashboard, Projects, Tasks, Requests, Contributions, Notifications,
    Project discovery, People discovery."""
    client.force_login(user)
    content = client.get(reverse("projects:dashboard")).content.decode()
    nav = content[content.index('aria-label="Primary"') :]
    nav = nav[: nav.index("</nav>")]
    hrefs = re.findall(r'<a href="([^"]+)" class="sidebar-link', nav)
    assert hrefs == [
        reverse("projects:dashboard"),
        reverse("projects:my_list"),
        reverse("tasks:my_list"),
        reverse("projects:requests"),
        reverse("contributions:contributions"),
        reverse("notifications:list"),
        reverse("projects:list"),
        reverse("accounts:discover_people"),
    ]


@pytest.mark.django_db
def test_task_cards_show_the_date_before_the_flag_and_assignees_above_both(client, user):
    """On the Dashboard and the Tasks page a task card reads its due date,
    then the High priority flag. The Tasks page puts the assignees on a row
    of their own above them; the Dashboard leaves the assignees out."""
    from datetime import timedelta

    from django.utils import timezone

    project = _owned_project(user, "Ordered")
    member = ProjectMember.objects.filter(project=project, users=user).first()
    # Noon UTC, so the date reads the same in any zone the task may show in.
    deadline = (timezone.now() + timedelta(days=3)).replace(hour=12, minute=0, second=0, microsecond=0)
    task = _task(project, member, "Dated urgent task", is_priority=True, deadline=deadline)
    task.assigned_members.add(member)
    client.force_login(user)
    due = f"{deadline:%b} {deadline.day}, {deadline.year}"

    def card(content):
        start = content.index("Dated urgent task")
        return content[start : content.index("</a>", start)]

    dashboard = card(client.get(reverse("projects:dashboard")).content.decode())
    assert dashboard.index(due) < dashboard.index("High priority")
    assert user.name not in dashboard

    tasks = card(client.get(reverse("tasks:my_list")).content.decode())
    assert tasks.index(user.name) < tasks.index(due) < tasks.index("High priority")
    # The assignees row closes before the date's row opens.
    assignees_row_end = tasks.index("</div>", tasks.index(user.name))
    assert assignees_row_end < tasks.index(due)


# ---------------------------------------------------------------------------
# New items on the Dashboard
# ---------------------------------------------------------------------------


def _dashboard_row(content, text):
    """The <a> card of the Dashboard row that mentions ``text``."""
    at = content.index(text)
    start = content.rindex("<a ", 0, at)
    return content[start : content.index(">", start)]


@pytest.mark.django_db
def test_dashboard_newest_first_runs_on_when_the_task_came_to_need_the_user(
    client, user, other_user
):
    """Newest first puts first the task that most recently came to need the
    user -- put on it, or a part done that now waits on their review or
    verification -- not the most recently created. Oldest first reverses
    it. Opening a task does not move it."""
    from datetime import timedelta

    from django.utils import timezone

    from apps.core.enums import TaskStatus
    from apps.tasks.models import Task, TaskLog

    now = timezone.now()
    project = _owned_project(user, "Ordering")
    lead = ProjectMember.objects.filter(project=project, users=user).first()
    ProjectPrivilege.objects.create(
        project=project, user=other_user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    helper = ProjectMember.objects.create(project=project)
    helper.users.add(other_user)

    def make(name, created_ago, assigned_ago=None, done_ago=None, review=False):
        task = _task(project, lead, name)
        Task.objects.filter(pk=task.pk).update(created_at=now - created_ago)
        if assigned_ago is not None:  # the user's own part, to do
            task.assigned_members.add(lead)
            log = TaskLog.objects.create(task=task, assigned_to=lead)
            TaskLog.objects.filter(pk=log.pk).update(created_at=now - assigned_ago)
        if done_ago is not None:  # the helper's part, done
            task.assigned_members.add(helper)
            if review:
                task.reviewers.add(lead)
            log = TaskLog.objects.create(
                task=task, assigned_to=helper, status=TaskStatus.COMPLETED,
                completed_at=now - done_ago,
            )
            TaskLog.objects.filter(pk=log.pk).update(created_at=now - created_ago)

    days, hours = timedelta(days=1), timedelta(hours=1)
    make("Ten days old", 10 * days, assigned_ago=10 * days)
    make("Five days old", 5 * days, assigned_ago=5 * days)
    make("Old task newly assigned", 30 * days, assigned_ago=2 * hours)
    make("Old task just done, to verify", 20 * days, done_ago=1 * hours)
    make("Old task just done, to review", 25 * days, done_ago=0.5 * hours, review=True)
    expected = [
        "Old task just done, to review",
        "Old task just done, to verify",
        "Old task newly assigned",
        "Five days old",
        "Ten days old",
    ]

    def order(sort):
        content = client.get(reverse("projects:dashboard"), {"sort": sort}).content.decode()
        return sorted(expected, key=content.index)

    client.force_login(user)
    assert order("newest") == expected
    assert order("oldest") == expected[::-1]

    # Opening a task leaves it where it was.
    opened = Task.objects.get(name="Old task just done, to review")
    client.get(reverse("tasks:detail", kwargs={"project_pk": project.pk, "pk": opened.pk}))
    assert order("newest") == expected

    # Back from the task, the browser fetches the list again.
    response = client.get(reverse("projects:dashboard"))
    assert "no-store" in response["Cache-Control"]


@pytest.mark.django_db
def test_dashboard_marks_nothing_new(client, user, other_user):
    """The Dashboard has no "New" marks for now: a task just put on the
    user's list, a join request and an invitation just sent all look like
    any other row, and there is no "N new" beside the heading."""
    from apps.tasks.models import TaskLog

    project = _owned_project(user, "Fresh work")
    lead = ProjectMember.objects.filter(project=project, users=user).first()
    task = _task(project, lead, "Fresh task")
    task.assigned_members.add(lead)
    TaskLog.objects.create(task=task, assigned_to=lead)
    create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    elsewhere = _owned_project(other_user, "Inviting project")
    create_invitation(
        project=elsewhere, email=user.email,
        privilege=MemberPrivileges.CONTRIBUTOR, added_by=other_user.name,
    )

    client.force_login(user)
    content = client.get(reverse("projects:dashboard")).content.decode()
    for text in ("Fresh task", "requested to join your project.", "invited you to join a project."):
        card = _dashboard_row(content, text)
        assert "data-new" not in card and "border-l-brand-navy" not in card
    rows = content[content.index('id="dashboard-open-work-list"'):]
    rows = rows[: rows.index("</ul>")]
    assert ">New</span>" not in rows
    assert "New: " not in rows
    assert 'id="dashboard-open-work-new-count"' not in content


# ---------------------------------------------------------------------------
# Project tab → About: the web addresses in it are links
# ---------------------------------------------------------------------------


def _about_project(user):
    project = _make_project(user)
    project.abstract = "Data at https://example.org/data."
    project.description = "See www.example.com/notes or <b>this</b>."
    project.keywords = "birds, https://example.net/kw"
    project.save()
    return project


@pytest.mark.django_db
@pytest.mark.parametrize("as_member", [True, False])
def test_project_about_links_its_web_addresses(client, user, other_user, as_member):
    """Members and visitors each see an About on the Project tab; both link."""
    project = _about_project(user)
    client.force_login(user if as_member else other_user)
    content = client.get(reverse("projects:detail", kwargs={"pk": project.pk})).content.decode()

    for href, text in (
        ("https://example.org/data", "https://example.org/data"),
        ("https://www.example.com/notes", "www.example.com/notes"),
        ("https://example.net/kw", "https://example.net/kw"),
    ):
        assert re.search(
            rf'<a href="{re.escape(href)}"[^>]*target="_blank"[^>]*data-external-link>'
            rf"{re.escape(text)}</a>",
            content,
        ), href
    # The sentence's full stop stays outside the link, and the rest of the
    # text is still escaped.
    assert "https://example.org/data</a>." in content
    assert "&lt;b&gt;this&lt;/b&gt;" in content
    assert "<b>this</b>" not in content


# ---------------------------------------------------------------------------
# Dashboard: the Project control on "Active tasks and requests"
# ---------------------------------------------------------------------------


def _join_as_contributor(project, user):
    """Make ``user`` a Contributor on ``project``, with a member record
    tasks can be assigned to; return the member."""
    ProjectPrivilege.objects.create(
        project=project, user=user, privilege=MemberPrivileges.CONTRIBUTOR
    )
    member = ProjectMember.objects.create(project=project)
    member.users.add(user)
    return member


def _project_menu(content):
    """The Project control's options, as (value, label), in menu order."""
    start = content.index('id="project-filter-open-work"')
    menu = content[start : content.index('id="type-filter-open-work"', start)]
    return re.findall(r"pick\('([^']*)'\)[^>]*>([^<]*)<", menu)


@pytest.mark.django_db
def test_dashboard_project_menu_offers_every_project_of_the_user(client, user, other_user):
    """All projects, then each project the user is in or invited to, by
    name -- one with nothing waiting included; not a project they have no
    part in."""
    zeta = create_project_with_owner(
        user=user,
        form_data={"name": "Zeta study", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    alpha = create_project_with_owner(
        user=other_user,
        form_data={"name": "alpha review", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    _join_as_contributor(alpha, user)
    invited = create_project_with_owner(
        user=other_user,
        form_data={"name": "Mid trial", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    create_invitation(
        project=invited, email=user.email, privilege=MemberPrivileges.CONTRIBUTOR,
        added_by=other_user,
    )
    create_project_with_owner(
        user=other_user,
        form_data={"name": "Not mine", "status": ProjectStatus.ACTIVE, "is_public": True},
    )

    client.force_login(user)
    response = client.get(reverse("projects:dashboard"))
    content = response.content.decode()

    assert _project_menu(content) == [
        ("", "All projects"),
        (str(alpha.pk), "alpha review"),
        (str(invited.pk), "Mid trial"),
        (str(zeta.pk), "Zeta study"),
    ]
    # Nothing chosen: the button reads "Project" and the list is unfiltered.
    assert 'aria-label="Project: Project"' in content
    assert response.context["current_project"] == ""
    # The Project control comes before Type and Sort, in the one form.
    form_start = content.index('id="filter-form-open-work"')
    assert (
        form_start
        < content.index('id="project-filter-open-work"')
        < content.index('id="type-filter-open-work"')
        < content.index('id="sort-filter-open-work"')
        < content.index("</form>", form_start)
    )


@pytest.mark.django_db
def test_dashboard_project_menu_is_left_out_without_projects(client, user):
    client.force_login(user)
    content = client.get(reverse("projects:dashboard")).content.decode()
    assert 'id="project-filter-open-work"' not in content
    assert 'name="project"' not in content


@pytest.mark.django_db
def test_dashboard_project_filter_narrows_tasks_and_requests(client, user, other_user):
    """Choosing a project keeps that project's tasks and requests and drops
    the rest; the stat cards above the list still count everything."""
    first = create_project_with_owner(
        user=user,
        form_data={"name": "First", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    first_member = ProjectMember.objects.filter(project=first, users=user).first()
    _task(first, first_member, "First task").assigned_members.add(first_member)
    create_join_request(
        project=first, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )

    second = create_project_with_owner(
        user=user,
        form_data={"name": "Second", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    second_member = ProjectMember.objects.filter(project=second, users=user).first()
    _task(second, second_member, "Second task").assigned_members.add(second_member)

    invited = create_project_with_owner(
        user=other_user,
        form_data={"name": "Invited", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    create_invitation(
        project=invited, email=user.email, privilege=MemberPrivileges.CONTRIBUTOR,
        added_by=other_user,
    )

    client.force_login(user)
    url = reverse("projects:dashboard")

    everything = client.get(url)
    assert len(everything.context["open_work"]) == 4

    response = client.get(url, {"project": str(first.pk)})
    rows = _active_task_rows(response.content.decode())
    assert "First task" in rows
    assert f"{other_user.name}</span>" in rows
    assert "Second task" not in rows
    assert "Invited" not in rows
    assert response.context["current_project"] == str(first.pk)
    assert response.context["active_tasks_match_count"] == 1
    assert response.context["incoming_request_match_count"] == 1
    # The button names the project it is on, and the form keeps it.
    content = response.content.decode()
    assert 'aria-label="Project: First"' in content
    assert f'name="project" id="project-input-open-work" value="{first.pk}"' in content
    # The cards still count every project.
    assert response.context["incoming_request_count"] == 2
    assert response.context["active_tasks_total"] == everything.context["active_tasks_total"]

    # An invitation is filed under the project it invites to.
    invites = client.get(url, {"project": str(invited.pk)})
    assert [i["kind"] for i in invites.context["open_work"]] == ["invitation"]


@pytest.mark.django_db
def test_dashboard_project_filter_combines_with_type(client, user, other_user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Combined", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    _task(project, member, "Combined task").assigned_members.add(member)
    create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    other = create_project_with_owner(
        user=user,
        form_data={"name": "Elsewhere", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    other_member = ProjectMember.objects.filter(project=other, users=user).first()
    _task(other, other_member, "Elsewhere task").assigned_members.add(other_member)

    client.force_login(user)
    response = client.get(
        reverse("projects:dashboard"), {"project": str(project.pk), "type": "tasks"}
    )
    assert [i["obj"].name for i in response.context["open_work"]] == ["Combined task"]

    # Nothing of that type in that project: the empty line names both.
    empty = client.get(
        reverse("projects:dashboard"), {"project": str(other.pk), "type": "requests"}
    ).content.decode()
    assert "No requests in Elsewhere right now." in empty
    assert "Nothing waiting on you" not in empty


@pytest.mark.django_db
def test_dashboard_project_filter_ignores_projects_outside_the_users(client, user, other_user):
    """A hand-edited project id the user has no part in, or one that is not
    a number, is ignored: the list stays unfiltered."""
    mine = create_project_with_owner(
        user=user,
        form_data={"name": "Mine", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=mine, users=user).first()
    _task(mine, member, "Still listed").assigned_members.add(member)
    theirs = create_project_with_owner(
        user=other_user,
        form_data={"name": "Theirs", "status": ProjectStatus.ACTIVE, "is_public": True},
    )

    client.force_login(user)
    for bogus in (str(theirs.pk), "nope", "999999"):
        response = client.get(reverse("projects:dashboard"), {"project": bogus})
        assert response.status_code == 200
        assert response.context["current_project"] == ""
        assert "Still listed" in _active_task_rows(response.content.decode())


# ---------------------------------------------------------------------------
# Project Overview: the viewer's own active tasks and requests
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_project_overview_lists_only_this_projects_work_for_the_viewer(client, user, other_user):
    """A Contributor sees the tasks in this project waiting on them -- not
    another project's, and not a task of this one that waits on someone
    else. There are no request options or rows for them."""
    project = create_project_with_owner(
        user=other_user,
        form_data={"name": "Shared", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    lead_member = ProjectMember.objects.filter(project=project, users=other_user).first()
    member = _join_as_contributor(project, user)
    _task(project, lead_member, "Mine to do").assigned_members.add(member)
    _task(project, lead_member, "Not mine").assigned_members.add(lead_member)

    elsewhere = create_project_with_owner(
        user=user,
        form_data={"name": "Elsewhere", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    elsewhere_member = ProjectMember.objects.filter(project=elsewhere, users=user).first()
    _task(elsewhere, elsewhere_member, "Other project task").assigned_members.add(elsewhere_member)

    client.force_login(user)
    response = client.get(reverse("projects:detail", kwargs={"pk": project.pk}))
    content = response.content.decode()

    assert response.status_code == 200
    assert '<ul aria-label="Your active tasks"' in content
    assert [i["obj"].name for i in response.context["open_work"]] == ["Mine to do"]
    start = content.index('<ul aria-label="Your active tasks"')
    rows = content[start : content.index("</ul>", start)]
    assert ">To Do</span>" in rows
    # No project line (it is this page's project), and the row opens the
    # task pane, its link still the task's page.
    assert "Shared</p>" not in rows
    assert "open-task-pane" in rows
    # A Contributor answers no requests here: the Type menu has task options only.
    values = [v for v, _l in response.context["type_options"]]
    assert values == ["", "tasks", "todo", "review", "verify", "close", "overdue"]
    # Nor is there a Project control on a project's own page.
    assert 'id="project-filter-open-work"' not in content


@pytest.mark.django_db
def test_project_overview_shows_a_lead_this_projects_join_requests(client, user, other_user):
    """A Lead's list holds this project's join requests beside its tasks;
    another project's requests and invitations to the Lead stay off it."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Led", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    _task(project, member, "Lead task").assigned_members.add(member)
    create_join_request(
        project=project, user=other_user, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    other_led = create_project_with_owner(
        user=user,
        form_data={"name": "Other led", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    newcomer = get_user_model().objects.create_user(
        email="newcomer@test.com", password="password123", name="Newcomer"
    )
    create_join_request(
        project=other_led, user=newcomer, requested_privilege=MemberPrivileges.CONTRIBUTOR
    )
    inviting = create_project_with_owner(
        user=other_user,
        form_data={"name": "Inviting", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    create_invitation(
        project=inviting, email=user.email, privilege=MemberPrivileges.CONTRIBUTOR,
        added_by=other_user,
    )

    client.force_login(user)
    url = reverse("projects:detail", kwargs={"pk": project.pk})
    response = client.get(url)
    content = response.content.decode()

    assert '<ul aria-label="Your active tasks and requests"' in content
    kinds = sorted(i["kind"] for i in response.context["open_work"])
    assert kinds == ["join_request", "task"]
    assert "Newcomer" not in content
    values = [v for v, _l in response.context["type_options"]]
    assert "join_requests" in values and "invitations" not in values

    # The Type control narrows it here as on the Dashboard.
    requests_only = client.get(url, {"type": "join_requests"})
    assert [i["kind"] for i in requests_only.context["open_work"]] == ["join_request"]
    # A type this page does not offer falls back to All.
    assert client.get(url, {"type": "invitations"}).context["current_type"] == ""


@pytest.mark.django_db
def test_project_overview_says_when_nothing_waits_on_the_viewer(client, user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Quiet", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    client.force_login(user)
    url = reverse("projects:detail", kwargs={"pk": project.pk})
    content = client.get(url).content.decode()
    assert 'id="dashboard-open-work-heading"' in content
    assert "Nothing in this project is waiting on you." in content
    assert "Nothing waiting on you" not in content

    narrowed = client.get(url, {"type": "review"}).content.decode()
    assert "No tasks to review for you in this project right now." in narrowed


@pytest.mark.django_db
def test_project_overview_hides_the_list_from_non_members(client, user, other_user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Public", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    _task(project, member, "Members only task").assigned_members.add(member)

    client.force_login(other_user)
    response = client.get(reverse("projects:detail", kwargs={"pk": project.pk}))
    content = response.content.decode()
    assert response.status_code == 200
    assert 'id="dashboard-open-work"' not in content
    assert "open_work" not in response.context


@pytest.mark.django_db
def test_project_open_work_partial_follows_a_marked_part(client, user):
    """The list the Overview fetches again after a tick: a part marked done
    turns the row from To Do to To Verify for a Lead, at once."""
    from apps.tasks.models import TaskLog

    project = create_project_with_owner(
        user=user,
        form_data={"name": "Live", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    member = ProjectMember.objects.filter(project=project, users=user).first()
    task = _task(project, member, "Ticked task")
    task.assigned_members.add(member)

    client.force_login(user)
    url = reverse("projects:open_work", kwargs={"pk": project.pk})

    before = client.get(url)
    assert before.status_code == 200
    content = before.content.decode()
    # The section alone, ready to swap in for the page's own.
    assert '<section id="dashboard-open-work"' in content
    assert "<html" not in content
    assert ">To Do</span>" in content and ">To Verify</span>" not in content
    assert "no-cache" in before.headers.get("Cache-Control", "")

    TaskLog.objects.create(task=task, assigned_to=member, status=TaskStatus.COMPLETED)
    after = client.get(url).content.decode()
    assert ">To Verify</span>" in after and ">To Do</span>" not in after

    # The page's Type and Sort come along.
    narrowed = client.get(url, {"type": "todo"})
    assert narrowed.context["current_type"] == "todo"
    assert "No tasks to do for you in this project right now." in narrowed.content.decode()


@pytest.mark.django_db
def test_project_open_work_partial_is_for_members_only(client, user, other_user):
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Closed door", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    url = reverse("projects:open_work", kwargs={"pk": project.pk})
    assert client.get(url).status_code == 302  # to sign in
    client.force_login(other_user)
    assert client.get(url).status_code == 403


@pytest.mark.django_db
def test_project_overview_fetches_its_list_again_after_a_change(client, user):
    """The Overview's script points at the list's own address."""
    project = create_project_with_owner(
        user=user,
        form_data={"name": "Wired", "status": ProjectStatus.ACTIVE, "is_public": True},
    )
    client.force_login(user)
    content = client.get(reverse("projects:detail", kwargs={"pk": project.pk})).content.decode()
    assert reverse("projects:open_work", kwargs={"pk": project.pk}) in content
    assert "changesTask" in content
