"""Tests for the CRediT statement written from a project's ledger."""

from __future__ import annotations

import pytest
import re

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.contributions.credit_statement import (
    build_credit_statement,
    credit_statement_jats,
    initials_for,
)
from apps.contributions.services import add_contribution
from apps.core.enums import ContributionType as CT
from apps.core.enums import MemberPrivileges, ProjectStatus
from apps.projects.models import ContributionTracking, ProjectMember, ProjectPrivilege
from apps.projects.services import create_project_with_owner

User = get_user_model()


def _person(email, given="", family="", **extra):
    return User.objects.create_user(
        email=email,
        password="password123",
        given_name=given,
        family_name=family,
        email_confirmed_at=timezone.now(),
        **extra,
    )


def _project(owner, tracking=ContributionTracking.CREDIT):
    return create_project_with_owner(
        user=owner,
        form_data={
            "name": "Meta-analysis",
            "status": ProjectStatus.ACTIVE,
            "is_public": True,
            "contribution_tracking": tracking,
        },
    )


def _join(project, user, privilege=MemberPrivileges.CONTRIBUTOR):
    member = ProjectMember.objects.create(project=project)
    member.users.add(user)
    ProjectPrivilege.objects.create(project=project, user=user, privilege=privilege)


def _credit(project, user, *types):
    for ctype in types:
        add_contribution(project=project, user=user, contribution_type=ctype)


@pytest.fixture
def team(db):
    """A lead and two members, credited across a few roles."""
    ada = _person("ada@test.com", "Ada", "Lovelace", orcid="0000-0002-1825-0097",
                  institution="University of London")
    alan = _person("alan@test.com", "Alan", "Turing")
    grace = _person("grace@test.com", "Grace", "Hopper")
    project = _project(ada)
    _join(project, alan)
    _join(project, grace)
    _credit(project, ada, CT.CONCEPTUALIZATION, CT.SUPERVISION)
    _credit(project, alan, CT.SOFTWARE, CT.SOFTWARE, CT.FORMAL_ANALYSIS,
            CT.CONCEPTUALIZATION)
    _credit(project, grace, CT.SOFTWARE)
    return project, ada, alan, grace


# ---------------------------------------------------------------------------
# The statement
# ---------------------------------------------------------------------------


def test_by_role_names_each_role_once_in_credit_order(team):
    project, *_ = team
    statement = build_credit_statement(project)
    assert statement.lines == [
        "Conceptualization: Alan Turing and Ada Lovelace.",
        "Formal analysis: Alan Turing.",
        "Software: Alan Turing and Grace Hopper.",
        "Supervision: Ada Lovelace.",
    ]


def test_by_contributor_lists_each_persons_roles(team):
    project, *_ = team
    statement = build_credit_statement(project, order="contributor")
    assert statement.lines == [
        "Alan Turing: Conceptualization, Formal analysis and Software.",
        "Ada Lovelace: Conceptualization and Supervision.",
        "Grace Hopper: Software.",
    ]


def test_alphabetical_lists_people_by_surname(team):
    project, *_ = team
    statement = build_credit_statement(project, order="contributor", authors="name")
    assert [c.label for c in statement.contributors] == [
        "Grace Hopper",
        "Ada Lovelace",
        "Alan Turing",
    ]


def test_initials(team):
    project, *_ = team
    statement = build_credit_statement(project, names="initials")
    assert statement.lines[0] == "Conceptualization: A.T. and A.L."
    assert statement.ambiguous_initials == {}


def test_initials_shared_by_two_people_are_flagged(db):
    ann = _person("ann@test.com", "Ann", "Lee")
    andy = _person("andy@test.com", "Andy", "Lim")
    project = _project(ann)
    _credit(project, ann, CT.SOFTWARE)
    _credit(project, andy, CT.SOFTWARE)
    statement = build_credit_statement(project, names="initials")
    assert sorted(statement.ambiguous_initials["A.L."]) == ["Andy Lim", "Ann Lee"]


@pytest.mark.parametrize(
    "given,family,name,expected",
    [
        ("Jean-Paul", "Sartre", "", "J.-P.S."),
        ("Ludwig", "van Beethoven", "", "L.v.B."),
        ("", "", "Marie Curie", "M.C."),
        ("", "", "Alice Chen (PM)", "A.C."),
    ],
)
def test_initials_for(db, given, family, name, expected):
    user = _person(f"{expected}@test.com", given, family, name=name)
    assert initials_for(user) == expected


def test_someone_known_only_by_email_is_named_in_full(db):
    user = _person("anon@test.com")
    assert initials_for(user) == "anon@test.com"


def test_other_is_left_out_and_legacy_writing_reads_as_original_draft(db):
    ada = _person("ada@test.com", "Ada", "Lovelace")
    project = _project(ada)
    _credit(project, ada, CT.OTHER, CT.OTHER, CT.WRITING)
    statement = build_credit_statement(project)
    assert statement.lines == ["Writing – original draft: Ada Lovelace."]
    assert statement.left_out == 2


def test_a_member_with_no_credit_is_not_named(team):
    project, *_ = team
    _join(project, _person("idle@test.com", "Idle", "Member"))
    statement = build_credit_statement(project)
    assert "Idle Member" not in statement.text


def test_unknown_options_fall_back_to_defaults(team):
    project, *_ = team
    statement = build_credit_statement(
        project, order="sideways", names="nicknames", authors="?"
    )
    assert statement.options == {
        "order": "role",
        "names": "full",
        "authors": "credit",
    }


# ---------------------------------------------------------------------------
# JATS
# ---------------------------------------------------------------------------


def test_jats_carries_names_orcid_roles_and_institution(team):
    project, *_ = team
    xml = credit_statement_jats(build_credit_statement(project))
    assert xml.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<contrib-group>')
    assert (
        '<contrib-id contrib-id-type="orcid">'
        "https://orcid.org/0000-0002-1825-0097</contrib-id>"
    ) in xml
    assert "<surname>Lovelace</surname>" in xml
    assert "<given-names>Ada</given-names>" in xml
    assert (
        '<role vocab="credit" vocab-identifier="https://credit.niso.org/" '
        'vocab-term="Formal analysis" '
        'vocab-term-identifier="https://credit.niso.org/contributor-roles/'
        'formal-analysis/">Formal analysis</role>'
    ) in xml
    assert "<aff>University of London</aff>" in xml
    assert xml.count("<contrib ") == 3


def test_jats_escapes_and_falls_back_to_a_string_name(db):
    user = _person("x@test.com", name="R&D <Team>")
    project = _project(user)
    _credit(project, user, CT.RESOURCES)
    xml = credit_statement_jats(build_credit_statement(project))
    assert "<string-name>R&amp;D &lt;Team&gt;</string-name>" in xml


# ---------------------------------------------------------------------------
# Pages and downloads
# ---------------------------------------------------------------------------


def test_the_export_menu_opens_the_statement_modal(client, team):
    """One Export menu: the statement first, then the CSVs."""
    project, _ada, alan, _grace = team
    client.force_login(alan)
    body = client.get(
        reverse("projects:contribution_tracking", args=[project.pk])
    ).content.decode()
    assert body.count("data-export-menu") == 1
    assert re.search(r"</svg>\s*Export\s*<svg", body)
    assert 'id="credit-statement-modal"' in body
    assert (
        body.index("CRediT statement…")
        < body.index('aria-label="Download the contribution matrix as CSV"')
    )
    # Not a view of its own any more, and fetched only when opened.
    assert "$store.credit.viewMode === 'statement'" not in body
    assert 'data-testid="credit-statement"' not in body


def test_the_statement_modal_body(client, team):
    project, _ada, alan, _grace = team
    client.force_login(alan)
    body = client.get(
        reverse("projects:credit_statement", args=[project.pk])
    ).content.decode()
    assert "Software:</span> Alan Turing and Grace Hopper." in body
    assert "Copy statement" in body and "JATS (XML)" in body


def test_the_statement_modal_refuses_a_non_member(client, team):
    project, *_ = team
    client.force_login(_person("out@test.com", "Out", "Sider"))
    resp = client.get(reverse("projects:credit_statement", args=[project.pk]))
    assert resp.status_code in (302, 403, 404)


def test_the_statement_partial_honours_the_options(client, team):
    project, ada, *_ = team
    client.force_login(ada)
    resp = client.get(
        reverse("projects:credit_statement", args=[project.pk]),
        {"order": "contributor", "names": "initials"},
    )
    body = resp.content.decode()
    assert "A.L.:</span> Conceptualization and Supervision." in body
    assert "?order=contributor&amp;names=initials&amp;authors=credit" in body


def test_text_download(client, team):
    project, _ada, alan, _grace = team
    client.force_login(alan)
    url = reverse(
        "contributions:credit_statement_download",
        kwargs={"project_pk": project.pk, "fmt": "txt"},
    )
    resp = client.get(url, {"names": "initials"})
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("text/plain")
    assert 'filename="credit-statement-meta-analysis-' in resp["Content-Disposition"]
    assert resp.content.decode().splitlines()[0] == (
        "Conceptualization: A.T. and A.L."
    )


def test_jats_download(client, team):
    project, ada, *_ = team
    client.force_login(ada)
    url = reverse(
        "contributions:credit_statement_download",
        kwargs={"project_pk": project.pk, "fmt": "xml"},
    )
    resp = client.get(url)
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("application/xml")
    assert b"<contrib-group>" in resp.content


def test_downloads_refuse_a_non_member(client, team):
    project, *_ = team
    client.force_login(_person("out@test.com", "Out", "Sider"))
    for fmt in ("txt", "xml"):
        url = reverse(
            "contributions:credit_statement_download",
            kwargs={"project_pk": project.pk, "fmt": fmt},
        )
        assert client.get(url).status_code == 403


def test_download_of_an_unknown_format_is_not_found(client, team):
    project, ada, *_ = team
    client.force_login(ada)
    url = reverse(
        "contributions:credit_statement_download",
        kwargs={"project_pk": project.pk, "fmt": "docx"},
    )
    assert client.get(url).status_code == 404


def test_download_on_a_project_not_tracking_credit_is_not_found(client, db):
    ada = _person("ada@test.com", "Ada", "Lovelace")
    project = _project(ada, tracking=ContributionTracking.NONE)
    client.force_login(ada)
    url = reverse(
        "contributions:credit_statement_download",
        kwargs={"project_pk": project.pk, "fmt": "txt"},
    )
    assert client.get(url).status_code == 404
