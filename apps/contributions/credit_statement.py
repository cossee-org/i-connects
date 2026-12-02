"""A project's CRediT author statement, written from its contribution ledger.

The ledger already says who has been credited with which role; a journal
asks for the same facts as a sentence ("Conceptualization: A.B. and C.D.
Software: C.D.") or, for its production system, as JATS XML. This module
turns the one into the other, after the manner of tenzing
(https://marton-balazs-kovacs.github.io/tenzing/).

A statement names roles, not how often each was earned: someone credited
with Software on five tasks is listed under Software once. "Other" is not
a CRediT role, so credit recorded under it is left out (and counted, so the
page can say so); the legacy "Writing" type is read as "Writing – original
draft", which is what it meant.

Options, each with a fallback so a stale link still renders:

- ``order``   — ``role``: one line per CRediT role, naming who held it;
                ``contributor``: one line per person, naming their roles.
- ``names``   — ``full`` names, or ``initials`` ("A.B.").
- ``authors`` — the order people are listed in: ``credit`` (most roles
                first, then by name) or ``name`` (alphabetical by surname).
                A ledger knows nothing of author order on the paper, so
                these are the two orders it can offer; the text is meant to
                be edited once pasted.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from xml.etree import ElementTree as ET

from apps.core.enums import CREDIT_ROLES, ContributionType, sort_contribution_types

from .models import ContributionRecord

ORDER_BY_ROLE = "role"
ORDER_BY_CONTRIBUTOR = "contributor"
ORDER_CHOICES = [
    (ORDER_BY_ROLE, "By role"),
    (ORDER_BY_CONTRIBUTOR, "By contributor"),
]

NAMES_FULL = "full"
NAMES_INITIALS = "initials"
NAMES_CHOICES = [
    (NAMES_FULL, "Full names"),
    (NAMES_INITIALS, "Initials"),
]

AUTHORS_BY_CREDIT = "credit"
AUTHORS_BY_NAME = "name"
AUTHORS_CHOICES = [
    (AUTHORS_BY_CREDIT, "Most roles first"),
    (AUTHORS_BY_NAME, "Alphabetical"),
]

CREDIT_VOCAB_IDENTIFIER = "https://credit.niso.org/"

#: Each CRediT role's term page, as JATS 1.3 cites it in
#: ``vocab-term-identifier``.
CREDIT_ROLE_SLUGS: dict[str, str] = {
    ContributionType.CONCEPTUALIZATION: "conceptualization",
    ContributionType.DATA_CURATION: "data-curation",
    ContributionType.FORMAL_ANALYSIS: "formal-analysis",
    ContributionType.FUNDING_ACQUISITION: "funding-acquisition",
    ContributionType.INVESTIGATION: "investigation",
    ContributionType.METHODOLOGY: "methodology",
    ContributionType.PROJECT_ADMINISTRATION: "project-administration",
    ContributionType.RESOURCES: "resources",
    ContributionType.SOFTWARE: "software",
    ContributionType.SUPERVISION: "supervision",
    ContributionType.VALIDATION: "validation",
    ContributionType.VISUALIZATION: "visualization",
    ContributionType.WRITING_ORIGINAL_DRAFT: "writing-original-draft",
    ContributionType.WRITING_REVIEW_EDITING: "writing-review-editing",
}

#: Types the ledger holds that are not CRediT's own, mapped onto the role
#: they stand for. One that maps to None is left out of the statement.
_ROLE_FOR_TYPE: dict[str, str | None] = {
    ContributionType.WRITING: ContributionType.WRITING_ORIGINAL_DRAFT,
    ContributionType.OTHER: None,
}


def credit_role_for(contribution_type: str) -> str | None:
    """The CRediT role a ledger type counts as, or None for none."""
    if contribution_type in CREDIT_ROLES:
        return contribution_type
    return _ROLE_FOR_TYPE.get(contribution_type)


def _pick(value: str | None, choices: list[tuple[str, str]]) -> str:
    allowed = [v for v, _label in choices]
    return value if value in allowed else allowed[0]


def resolve_statement_options(
    order: str | None = None,
    names: str | None = None,
    authors: str | None = None,
) -> dict[str, str]:
    """Normalise the requested options; anything unknown takes the default."""
    return {
        "order": _pick(order, ORDER_CHOICES),
        "names": _pick(names, NAMES_CHOICES),
        "authors": _pick(authors, AUTHORS_CHOICES),
    }


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def _initial_of(word: str) -> str:
    """"Jean-Paul" → "J.-P.", "van" → "v."; empty for a word with no letter."""
    parts = []
    for piece in word.split("-"):
        letter = next((ch for ch in piece if ch.isalpha()), "")
        if letter:
            parts.append(f"{letter}.")
    return "-".join(parts)


def initials_for(user) -> str:
    """A person's initials, from their given and family names.

    Falls back to the account name they signed up with. Someone known only
    by their email has no initials to give, so they are named in full
    rather than by a guess.
    """
    full = f"{(user.given_name or '').strip()} {(user.family_name or '').strip()}"
    words = full.split() or (user.name or "").split()
    # A bracketed word is a note on the name ("Alice Chen (PM)"), not part
    # of it.
    initials = "".join(
        _initial_of(w) for w in words if not w.startswith(("(", "["))
    )
    return initials or user.display_name


def surname_sort_key(user) -> tuple[str, str]:
    """Alphabetical by family name, then given name.

    Someone with no family name on file sorts under the last word of the
    name they are displayed under.
    """
    family = (user.family_name or "").strip()
    given = (user.given_name or "").strip()
    if not family:
        words = user.display_name.split()
        family = words[-1] if words else ""
        given = " ".join(words[:-1])
    return (family.lower(), given.lower())


def _join_names(items: list[str]) -> str:
    """"A", "A and B", "A, B and C"."""
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _end_sentence(text: str) -> str:
    """Close with a full stop, unless it already ends on one ("A.B.")."""
    return text if text.endswith(".") else f"{text}."


def _normalise_orcid(raw: str | None) -> str:
    """The bare ORCID iD, whether it was saved bare or as its URL."""
    value = (raw or "").strip()
    value = re.sub(r"^(https?://)?(www\.)?orcid\.org/", "", value, flags=re.I)
    return value.strip("/")


# ---------------------------------------------------------------------------
# The statement
# ---------------------------------------------------------------------------


@dataclass
class StatementContributor:
    user: object
    roles: list[str] = field(default_factory=list)  # CRediT values, in order
    label: str = ""  # their name as the statement writes it

    @property
    def role_labels(self) -> list[str]:
        labels = dict(ContributionType.choices)
        return [labels[r] for r in self.roles]

    @property
    def roles_text(self) -> str:
        """"Conceptualization, Software and Validation." — full stop included."""
        return _end_sentence(_join_names(self.role_labels))


@dataclass
class StatementRole:
    value: str
    label: str
    contributors: list[StatementContributor] = field(default_factory=list)

    @property
    def names_text(self) -> str:
        """"A.B., C.D. and E.F." — a sentence's end, full stop included."""
        return _end_sentence(_join_names([c.label for c in self.contributors]))


@dataclass
class CreditStatement:
    options: dict[str, str]
    contributors: list[StatementContributor]
    roles: list[StatementRole]
    #: Records left out because their type is not a CRediT role ("Other").
    left_out: int = 0
    #: Initials standing for more than one person: ``{"A.B.": [names]}``.
    ambiguous_initials: dict[str, list[str]] = field(default_factory=dict)

    @property
    def lines(self) -> list[str]:
        """The statement, one sentence per role or per person."""
        if self.options["order"] == ORDER_BY_CONTRIBUTOR:
            return [f"{c.label}: {c.roles_text}" for c in self.contributors]
        return [f"{role.label}: {role.names_text}" for role in self.roles]

    @property
    def left_out_note(self) -> str:
        """What the statement leaves out, said in a sentence; empty if nothing."""
        if not self.left_out:
            return ""
        if self.left_out == 1:
            return (
                "1 contribution recorded as Other is left out, since Other "
                "is not a CRediT role."
            )
        return (
            f"{self.left_out} contributions recorded as Other are left out, "
            "since Other is not a CRediT role."
        )

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def __bool__(self) -> bool:
        return bool(self.contributors)


def build_credit_statement(
    project,
    *,
    order: str | None = None,
    names: str | None = None,
    authors: str | None = None,
) -> CreditStatement:
    """Gather a project's CRediT roles, person by person and role by role.

    Everyone holding credit on the project is in it — including someone who
    has since left, whose credit stands — and nobody without any.
    """
    options = resolve_statement_options(order, names, authors)

    records = ContributionRecord.objects.filter(project=project).select_related(
        "user"
    )
    roles_by_user: dict[int, set[str]] = {}
    users: dict[int, object] = {}
    left_out = 0
    for rec in records:
        role = credit_role_for(rec.contribution_type)
        if role is None:
            left_out += 1
            continue
        users.setdefault(rec.user_id, rec.user)
        roles_by_user.setdefault(rec.user_id, set()).add(role)

    contributors = [
        StatementContributor(user=users[uid], roles=sort_contribution_types(roles))
        for uid, roles in roles_by_user.items()
    ]

    # Name order first, so the stable sort by role count below keeps people
    # level on roles in alphabetical order.
    contributors.sort(key=lambda c: (surname_sort_key(c.user), c.user.pk))
    if options["authors"] == AUTHORS_BY_CREDIT:
        contributors.sort(key=lambda c: -len(c.roles))

    ambiguous: dict[str, list[str]] = {}
    if options["names"] == NAMES_INITIALS:
        for c in contributors:
            c.label = initials_for(c.user)
        counts = Counter(c.label for c in contributors)
        for c in contributors:
            if counts[c.label] > 1:
                ambiguous.setdefault(c.label, []).append(c.user.display_name)
    else:
        for c in contributors:
            c.label = c.user.display_name

    labels = dict(ContributionType.choices)
    roles = []
    for value in sort_contribution_types({r for c in contributors for r in c.roles}):
        roles.append(
            StatementRole(
                value=value,
                label=labels[value],
                # In the statement's author order, so each line reads the
                # way the by-contributor version does.
                contributors=[c for c in contributors if value in c.roles],
            )
        )

    return CreditStatement(
        options=options,
        contributors=contributors,
        roles=roles,
        left_out=left_out,
        ambiguous_initials=ambiguous,
    )


# ---------------------------------------------------------------------------
# JATS XML
# ---------------------------------------------------------------------------


def credit_statement_jats(statement: CreditStatement) -> str:
    """The statement as a JATS ``<contrib-group>``, in its author order.

    Each person is a ``<contrib>`` with their ORCID iD when they have one,
    their name, a ``<role vocab="credit">`` per CRediT role in the form
    JATS 1.3 and the NISO CRediT guidance give, and their institution.
    A publisher's production system reads roles from this rather than from
    the prose statement.
    """
    labels = dict(ContributionType.choices)
    group = ET.Element("contrib-group")
    for c in statement.contributors:
        user = c.user
        contrib = ET.SubElement(group, "contrib", {"contrib-type": "author"})
        orcid = _normalise_orcid(getattr(user, "orcid", ""))
        if orcid:
            ET.SubElement(
                contrib, "contrib-id", {"contrib-id-type": "orcid"}
            ).text = f"https://orcid.org/{orcid}"
        given = (user.given_name or "").strip()
        family = (user.family_name or "").strip()
        if family:
            name = ET.SubElement(contrib, "name")
            ET.SubElement(name, "surname").text = family
            if given:
                ET.SubElement(name, "given-names").text = given
        else:
            ET.SubElement(contrib, "string-name").text = user.display_name
        for role in c.roles:
            ET.SubElement(
                contrib,
                "role",
                {
                    "vocab": "credit",
                    "vocab-identifier": CREDIT_VOCAB_IDENTIFIER,
                    "vocab-term": labels[role],
                    "vocab-term-identifier": (
                        f"{CREDIT_VOCAB_IDENTIFIER}contributor-roles/"
                        f"{CREDIT_ROLE_SLUGS[role]}/"
                    ),
                },
            ).text = labels[role]
        institution = (getattr(user, "institution", "") or "").strip()
        if institution:
            ET.SubElement(contrib, "aff").text = institution
    ET.indent(group, space="  ")
    body = ET.tostring(group, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{body}\n'
