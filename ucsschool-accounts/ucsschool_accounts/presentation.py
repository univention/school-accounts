# SPDX-FileCopyrightText: 2026 Univention GmbH
# SPDX-License-Identifier: AGPL-3.0-only
"""Presentation helpers for the server-rendered UI.

Pure functions that turn the raw domain data returned by ``business_logic`` into
view models the Jinja templates iterate over. This keeps permission resolution
and display formatting out of the templates without reintroducing a
representation port/adapter.
"""

from __future__ import annotations

import codecs
import csv
import io
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum, auto
from typing import TYPE_CHECKING, Protocol, TypeVar

from loguru import logger

from .constants import (
    PASSWORD_RESET_BULK_THRESHOLD,
    PASSWORD_RESET_MAX_TARGETS,
    PASSWORD_RESET_NAMED_LIMIT,
)
from .lang import N_, _
from .models import AttributeAccess, Permission

if TYPE_CHECKING:
    from collections.abc import Callable, Collection
    from datetime import date, datetime

    from .models import School, SchoolClass, User, UserAttributes, WorkGroup


class _HasId(Protocol):
    id: str


_Identifiable = TypeVar("_Identifiable", bound=_HasId)


# ---------------------------------------------------------------------------
# Raw data bundles returned by ``business_logic`` (input to the builders below)
# ---------------------------------------------------------------------------
@dataclass
class UserListData:
    users: list[User]
    schools: list[School]
    permissions: dict[str, list[Permission]]


@dataclass
class UserExportData:
    users: list[User]
    permissions: dict[str, list[Permission]]


@dataclass
class SchoolsData:
    schools: list[School]


class PasswordResetOutcomeCode(StrEnum):
    success = auto()
    permission_denied = auto()
    not_found = auto()
    rejected = auto()
    unconfirmed = auto()
    next_login_change_unsupported = auto()


class PasswordResetRequestError(StrEnum):
    """A whole-request validation failure - distinct from a per-target outcome.

    Set instead of populating ``outcomes`` at all: no targets selected, no
    password, or more targets than one request may carry.
    """

    no_targets = auto()
    empty_password = auto()
    too_many_targets = auto()


@dataclass
class PasswordResetSelectionData:
    """The selected users the actor may reset, plus how many were dropped.

    ``denied`` is reported rather than silently omitted: the confirmation step
    exists so the stated scope matches what the submit does.
    """

    users: list[User]
    denied: int = 0
    supports_change_on_next_login: bool = False
    request_error: PasswordResetRequestError | None = None
    # What the actor may read of each user, so the dialog names them no further
    # than the table does. A user missing here is named by username alone.
    permissions: dict[str, list[Permission]] = field(default_factory=dict[str, list[Permission]])


@dataclass
class PasswordResetOutcome:
    target_id: str
    outcome: PasswordResetOutcomeCode
    # Only ever set for ``rejected`` - the target system's own rejection reason,
    # normalized to a plain string by the adapter but otherwise unvetted (not
    # length-bounded). Never a translated string: the other codes carry no
    # dynamic detail, so they're conveyed by ``outcome`` alone.
    reason: str | None = None


@dataclass
class PasswordResetResultData:
    outcomes: list[PasswordResetOutcome]
    request_error: PasswordResetRequestError | None = None
    # What the write resolved, so re-rendering the dialog costs no second resolution.
    selection: PasswordResetSelectionData | None = None

    @property
    def password_rejection(self) -> str | None:
        """The reason, when every attempted write failed for the same one.

        One reason shared by every attempt is about the password, so it belongs on the
        field. A heuristic until the backend carries stable error codes (#231).
        """
        if any(outcome.outcome is PasswordResetOutcomeCode.success for outcome in self.outcomes):
            return None
        reasons = {
            outcome.reason
            for outcome in self.outcomes
            if outcome.outcome is PasswordResetOutcomeCode.rejected
        }
        return reasons.pop() if len(reasons) == 1 else None


@dataclass
class PasswordResetOutcomeRow:
    target_id: str
    label: str
    # The target system's own rejection reason - see ``PasswordResetOutcome.reason``.
    # Never translated, unlike ``label``.
    reason: str | None = None


# ---------------------------------------------------------------------------
# View models consumed by the templates
# ---------------------------------------------------------------------------
@dataclass
class Option:
    value: str
    label: str
    selected: bool = False
    disabled: bool = False


@dataclass
class OptionGroup:
    heading: str
    options: list[Option]


@dataclass
class Column:
    label: str


@dataclass
class Cell:
    # ``visible`` is False when the actor has no read/write access to the
    # attribute. Such a cell carries no value at all, and the template renders
    # nothing for it.
    visible: bool
    kind: str
    text: str | None = None
    items: list[str] = field(default_factory=list)
    activated: bool | None = None


class IndicatorKind(StrEnum):
    password_reset_denied = auto()


@dataclass
class Indicator:
    """A mark beside a row's checkbox. ``label`` is its tooltip and accessible name."""

    kind: IndicatorKind
    label: str


@dataclass
class Row:
    id: str
    cells: list[Cell]
    # Accessible name for the checkbox; not indexed out of ``cells``, so reordering
    # a column cannot relabel the control.
    label: str = ""
    # Shown beside the label where a dialog names the row, as the reset dialog does.
    username: str = ""
    # Every row is selectable for the export; the reset names a ticked row that
    # lacks this and offers to untick it.
    resettable: bool = False
    indicators: list[Indicator] = field(default_factory=list[Indicator])


@dataclass
class UserListView:
    columns: list[Column]
    rows: list[Row]
    # What to say instead of "No users found." when the list was never asked
    # for, or the search matched none of its users. An empty table and an
    # unanswered question look alike otherwise.
    hint: str = ""
    # What a screen reader hears once a search has swapped the rows: the focus
    # stays in the search box, so the table changing is silent otherwise.
    status: str = ""
    school: str = ""
    group: str = ""
    search_placeholder: str = ""


@dataclass
class PasswordResetAccount:
    """One named account in the confirmation dialog."""

    name: str
    username: str


@dataclass
class RoleTally:
    label: str
    # A dual-role user counts under both, so tallies can exceed the total.
    count: int


@dataclass
class PasswordResetConfirmation:
    target_ids: list[str]
    accounts: list[PasswordResetAccount]
    role_tallies: list[RoleTally]
    denied: int = 0
    supports_change_on_next_login: bool = False

    @property
    def count(self) -> int:
        return len(self.target_ids)

    @property
    def mixed_roles(self) -> bool:
        return len(self.role_tallies) > 1

    @property
    def bulk(self) -> bool:
        return self.count > PASSWORD_RESET_BULK_THRESHOLD


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _attribute_access(name: str, permissions: set[Permission]) -> AttributeAccess:
    """Resolve an attribute's access level from the actor's permissions.

    ``username`` is always readable; a matching ``write-*`` permission upgrades
    ``read`` to ``write``. Names without a corresponding permission member
    simply stay ``NONE`` (the ``Permission(...)`` lookup raises ``ValueError``).
    """
    access = AttributeAccess.READ if name == "username" else AttributeAccess.NONE
    try:
        if Permission(f"read-{name}") in permissions:
            access = AttributeAccess.READ
    except ValueError:
        pass
    try:
        if Permission(f"write-{name}") in permissions:
            access = AttributeAccess.WRITE
    except ValueError:
        pass
    return access


def _readable(name: str, permissions: set[Permission]) -> bool:
    """Whether the actor may see attribute ``name`` at all.

    The one rule for every place an attribute shows up: cells, names, the reset
    dialog and the CSV export, so none of them reads out what another hides.
    """
    return _attribute_access(name, permissions) is not AttributeAccess.NONE


def _find_by_id(items: Collection[_Identifiable], item_id: str) -> _Identifiable:
    try:
        return next(item for item in items if item.id == item_id)
    except StopIteration:
        raise KeyError(item_id, len(items))


# Literals, not derived from the role id: a computed msgid is invisible to extraction.
# Also the roles the role filter offers, in this order.
_ROLE_LABELS = {
    "student": N_("Student"),
    "teacher": N_("Teacher"),
    "legal_guardian": N_("Legal Guardian"),
    "staff": N_("Staff"),
    "school_admin": N_("School Admin"),
}


def _display_name(user: User, permissions: set[Permission]) -> str:
    """A person's name for labels and dialogs, falling back to the username.

    Built only from the parts the actor may read, like the cells: the name shows
    up in tooltips, popups and the reset dialog, and would read out a column the
    table hides.
    """
    attributes = user.attributes
    parts = [
        value
        for name, value in (("first_name", attributes.first_name), ("last_name", attributes.last_name))
        if _readable(name, permissions)
    ]
    return " ".join(part for part in parts if part) or attributes.username


def role_key(role: str) -> str:
    """The bare role name of a ``<role>:<context>:<id>`` string (``student``)."""
    return role.split(":", 1)[0]


def _role_label(role: str, lang: str) -> str:
    """A translated label for a role; an unlisted one degrades to its title-cased key."""
    key = role_key(role)
    return _(_ROLE_LABELS.get(key, key.replace("_", " ").title()), lang=lang)


def _format_role(schools: list[School], role: str, lang: str, selected_school: School | None) -> str:
    school = _find_by_id(schools, role.rsplit(":", 1)[1])
    if selected_school is not None and school.id == selected_school.id:
        return f"{_role_label(role, lang)}"
    else:
        return f"{_role_label(role, lang)} ({school.display_name})"


_DATE_FORMATS = {"en": "%Y-%m-%d", "de": "%d.%m.%Y"}


def _date_text(value: date | None, lang: str) -> str | None:
    return value.strftime(_DATE_FORMATS.get(lang, "%Y-%m-%d")) if value else None


def _flag_text(value: bool | None, lang: str) -> str | None:
    """Yes or no, or ``None`` when the source cannot tell: an unknown value is not a no."""
    if value is None:
        return None
    return _("Yes", lang=lang) if value else _("No", lang=lang)


def _text_cell(text: str | None) -> Cell:
    return Cell(visible=True, kind="text", text=text)


def _activated_cell(activated: bool, lang: str) -> Cell:
    return Cell(
        visible=True,
        kind="boolean",
        activated=activated,
        text=_("Activated", lang=lang) if activated else _("Deactivated", lang=lang),
    )


# ---------------------------------------------------------------------------
# Columns of the user table
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _RowContext:
    """What a column needs, besides the user's attributes, to fill its cell."""

    schools: list[School]
    lang: str
    selected_school: School | None


@dataclass(frozen=True)
class _UserColumn:
    """One column the user table can show.

    ``key`` is the value the column menu sends, and also the attribute name the
    actor's ``read-<key>`` permission is looked up by - so a column cannot show
    an attribute under a permission meant for another one. ``cell`` is only
    called when the actor holds that permission.
    """

    key: str
    # An ``N_()`` msgid, translated when the table is built.
    label: str
    cell: Callable[[UserAttributes, _RowContext], Cell]
    searchable: bool = False
    # Shown to whoever has not picked any columns yet.
    default: bool = False
    # Shown whatever the pick: without them a row would not say whose it is.
    always_shown: bool = False


# Joins the keys of a column selection. Not a comma, which a URL percent-encodes:
# the value travels as a query parameter and sits in a cookie.
COLUMN_SEPARATOR = "."

# Kelvin only sends the flag this column shows when its mapped_udm_properties.json
# lists pwdChangeNextLogin, so not every installation can offer the column.
CHANGE_ON_NEXT_LOGIN_COLUMN = "change_password_on_next_login"

# The table's order. The menu shows or hides columns but cannot move them.
_USER_COLUMNS: tuple[_UserColumn, ...] = (
    _UserColumn(
        "last_name",
        N_("Last name"),
        lambda user, _row: _text_cell(user.last_name),
        searchable=True,
        default=True,
        always_shown=True,
    ),
    _UserColumn(
        "first_name",
        N_("First name"),
        lambda user, _row: _text_cell(user.first_name),
        searchable=True,
        default=True,
        always_shown=True,
    ),
    _UserColumn(
        "username",
        N_("Username"),
        lambda user, _row: _text_cell(user.username),
        searchable=True,
        default=True,
        always_shown=True,
    ),
    _UserColumn("email", N_("Email"), lambda user, _row: _text_cell(user.email), searchable=True),
    _UserColumn(
        "roles",
        N_("Roles"),
        lambda user, row: Cell(
            visible=True,
            kind="list",
            items=[
                _format_role(row.schools, role, row.lang, row.selected_school) for role in user.roles
            ],
        ),
        default=True,
    ),
    _UserColumn(
        "activated",
        N_("Activated"),
        lambda user, row: _activated_cell(not user.disabled, row.lang),
        default=True,
    ),
    _UserColumn(
        CHANGE_ON_NEXT_LOGIN_COLUMN,
        N_("Must change password"),
        lambda user, row: _text_cell(_flag_text(user.change_password_on_next_login, row.lang)),
    ),
    _UserColumn(
        "expiration_date",
        N_("Account expiration date"),
        lambda user, row: _text_cell(_date_text(user.expiration_date, row.lang)),
    ),
    _UserColumn(
        "birthday",
        N_("Birthday"),
        lambda user, row: _text_cell(_date_text(user.birthday, row.lang)),
    ),
)


_ALL_COLUMN_KEYS = tuple(column.key for column in _USER_COLUMNS)
_ALWAYS_SHOWN_COLUMN_KEYS = frozenset(column.key for column in _USER_COLUMNS if column.always_shown)


@dataclass(frozen=True)
class ColumnSelection:
    """The columns picked to be shown, in the table's order."""

    keys: tuple[str, ...]
    # What the column menu offers: every column the backend can fill.
    offered: tuple[str, ...] = _ALL_COLUMN_KEYS

    @property
    def columns(self) -> list[_UserColumn]:
        return [column for column in _USER_COLUMNS if column.key in self.keys]

    @property
    def value(self) -> str:
        """The selection as the column menu sends it and the cookie keeps it."""
        return COLUMN_SEPARATOR.join(self.keys)


DEFAULT_COLUMNS = ColumnSelection(tuple(column.key for column in _USER_COLUMNS if column.default))


def column_selection(raw: str | None, change_on_next_login_exposed: bool = True) -> ColumnSelection:
    """Read a ``COLUMN_SEPARATOR``-joined column selection; ``None`` is "never picked".

    The always-shown columns join every selection, whether it names them or
    not. The menu always sends them, so a selection naming no known column did
    not come from it - it was kept from a release with other columns, or edited
    by hand - and falls back to the defaults.

    When ``change_on_next_login_exposed`` is false, the backend has that flag
    for no user, so the column would be empty in every row and only make the
    user wonder why. It is then neither offered nor shown.
    """
    offered = tuple(
        key
        for key in _ALL_COLUMN_KEYS
        if change_on_next_login_exposed or key != CHANGE_ON_NEXT_LOGIN_COLUMN
    )
    if raw is None:
        return ColumnSelection(DEFAULT_COLUMNS.keys, offered)
    wanted = {part.strip() for part in raw.split(COLUMN_SEPARATOR)}
    if not any(key in wanted for key in offered):
        logger.debug("Ignored a column selection naming no known column.", value=raw)
        return ColumnSelection(DEFAULT_COLUMNS.keys, offered)
    return ColumnSelection(
        tuple(key for key in offered if key in wanted or key in _ALWAYS_SHOWN_COLUMN_KEYS),
        offered,
    )


def build_column_options(lang: str, selection: ColumnSelection) -> list[Option]:
    return [
        Option(
            value=column.key,
            label=_(column.label, lang=lang),
            selected=column.key in selection.keys,
            disabled=column.always_shown,
        )
        for column in _USER_COLUMNS
        if column.key in selection.offered
    ]


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------
# Classes and work groups share one filter control, so their option values are
# prefixed with the kind they came from and split apart again server-side.
SCHOOL_CLASS_KIND = "school_class"
WORK_GROUP_KIND = "work_group"
# The control is single-select and always has a selection, so "no group filter"
# needs a value of its own rather than being the absence of one.
ALL_GROUPS = "all"


def build_school_options(data: SchoolsData, query: str = "", selected: str = "") -> list[Option]:
    needle = query.strip().casefold()
    return [
        Option(value=school.id, label=school.display_name, selected=school.id == selected)
        for school in sorted(data.schools, key=lambda s: s.display_name)
        if needle in school.display_name.casefold()
    ]


def build_options(
    items: list[SchoolClass] | list[WorkGroup],
    selected: Collection[str] = (),
    query: str = "",
) -> list[Option]:
    selected_ids = set(selected)
    needle = query.strip().casefold()
    return [
        Option(value=item.id, label=item.display_name, selected=item.id in selected_ids)
        for item in sorted(items, key=lambda i: i.display_name)
        if needle in item.display_name.casefold()
    ]


def split_group_value(value: str | None) -> tuple[str, str]:
    """Split a combined ``kind:id`` filter value into its two parts.

    Anything that is not a known kind yields ``("", "")``, so a stale or
    hand-edited deep link degrades to "no group filter" instead of erroring.
    Only the first colon separates, leaving ids that contain one intact.
    """
    kind, _sep, item_id = (value or "").partition(":")
    if kind not in (SCHOOL_CLASS_KIND, WORK_GROUP_KIND) or not item_id:
        if value and value != ALL_GROUPS:
            logger.debug("Ignored an unrecognised group filter value.", value=value)
        return "", ""
    return kind, item_id


def build_group_options(
    school_classes: list[SchoolClass],
    work_groups: list[WorkGroup],
    lang: str,
    selected: str = "",
    query: str = "",
) -> list[OptionGroup]:
    """Build the sections of the combined class/work-group filter.

    Both datasets feed a single-select control, so each value carries its kind as
    a prefix; ``selected`` is such a prefixed value.
    """
    groups: list[OptionGroup] = []
    sections: list[tuple[str, str, list[SchoolClass] | list[WorkGroup]]] = [
        (SCHOOL_CLASS_KIND, _("Classes", lang=lang), school_classes),
        (WORK_GROUP_KIND, _("Work Groups", lang=lang), work_groups),
    ]
    for kind, heading, items in sections:
        options: list[Option] = []
        for option in build_options(items, query=query):
            value = f"{kind}:{option.value}"
            options.append(Option(value=value, label=option.label, selected=value == selected))
        groups.append(OptionGroup(heading=heading, options=options))
    return groups


def role_filter_value(value: str | None) -> str:
    """The role a request filters by, or ``""`` for none.

    A role the filter does not offer degrades to "no role filter", like an
    unknown group, so a stale or hand-edited deep link still lists users.
    """
    if not value:
        return ""
    if value not in _ROLE_LABELS:
        logger.debug("Ignored an unrecognized role filter value.", value=value)
        return ""
    return value


def build_role_options(lang: str, selected: str = "") -> list[Option]:
    """One option per role, whatever the school holds or the actor may read.

    Kelvin's role catalog is fixed too, so the list does not differ by domain.
    """
    return [
        Option(value=role, label=_(label, lang=lang), selected=role == selected)
        for role, label in _ROLE_LABELS.items()
    ]


def empty_user_list_view(
    lang: str,
    hint: str = "",
    school: str = "",
    group: str = "",
    columns: ColumnSelection = DEFAULT_COLUMNS,
) -> UserListView:
    """A table with no rows, saying why rather than showing an empty result."""
    return UserListView(
        columns=list_columns(lang, columns),
        rows=[],
        hint=hint,
        status=_status([], hint, "", lang),
        school=school,
        group=group,
        search_placeholder=_search_placeholder(columns, lang),
    )


def _status(rows: list[Row], hint: str, query: str, lang: str) -> str:
    """Says what the table shows: how many users, or the text standing in for them.

    Names the query, or a refined search finding as many users as the last one
    would leave the live region unchanged, and a screen reader silent.
    """
    if not rows:
        return hint or _("No users found.", lang=lang)
    # Not "{count} users found.": there is no plural form, and one user is common.
    if query:
        return _("Users found for “{query}”: {count}.", lang=lang).format(query=query, count=len(rows))
    return _("Users found: {count}.", lang=lang).format(count=len(rows))


def _search_placeholder(columns: ColumnSelection, lang: str) -> str:
    """Only email is checked: it is the only searchable column the user can hide."""
    if "email" in columns.keys:
        return _("Search shown names, usernames and email addresses", lang=lang)
    return _("Search shown names and usernames", lang=lang)


def list_columns(lang: str, columns: ColumnSelection = DEFAULT_COLUMNS) -> list[Column]:
    return [Column(label=_(column.label, lang=lang)) for column in columns.columns]


def _user_cells(
    user: User, columns: list[_UserColumn], permissions: set[Permission], row: _RowContext
) -> list[Cell]:
    return [
        (
            column.cell(user.attributes, row)
            if _readable(column.key, permissions)
            else Cell(visible=False, kind="hidden")
        )
        for column in columns
    ]


def search_query(raw: str | None) -> str:
    """Trimmed, not capped: the box has no ``maxlength``, so a cap would search
    less than it shows. The request-line limit bounds ``q``."""
    return (raw or "").strip()


def _fold(text: str) -> str:
    """``text`` with case and accents ignored: "muller" finds "Müller".

    Teachers often type a name without its accents, and a directory can hold a
    character composed or decomposed - folding both sides makes them all equal.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    unmarked = "".join(char for char in decomposed if not unicodedata.combining(char))
    return unmarked.lower()


def _search_terms(query: str) -> list[str]:
    return list(dict.fromkeys(_fold(term) for term in query.split()))


def _matches(columns: list[_UserColumn], cells: list[Cell], terms: list[str]) -> bool:
    """Whether every term is part of some text the row shows in a searchable column.

    Only what the actor can read takes part: a match on a hidden attribute would
    keep its row, and typing guesses would read the attribute out row by row.
    Searching the cells, not the user, is what rules that out - and it is also
    what keeps a column the user hid out of the search.
    """
    texts = [
        _fold(cell.text)
        for column, cell in zip(columns, cells, strict=True)
        if column.searchable and cell.visible and cell.text
    ]
    return all(any(term in text for text in texts) for term in terms)


def _indicators(resettable: bool, lang: str) -> list[Indicator]:
    if resettable:
        return []
    return [
        Indicator(
            IndicatorKind.password_reset_denied,
            _("You are not allowed to reset this user's password.", lang=lang),
        )
    ]


def build_user_list(
    data: UserListData,
    lang: str,
    selected_school: School | None,
    group_label: str = "",
    query: str = "",
    columns: ColumnSelection = DEFAULT_COLUMNS,
) -> UserListView:
    rows: list[Row] = []
    hidden = 0
    terms = _search_terms(query)
    shown = columns.columns
    context = _RowContext(schools=data.schools, lang=lang, selected_school=selected_school)
    for user in data.users:
        permissions = set(data.permissions.get(user.id, []))
        # A user is only listed if the actor holds at least one permission on
        # them (``username`` alone is implicit and never produced in isolation).
        if not permissions:
            hidden += 1
            continue
        try:
            cells = _user_cells(user, shown, permissions, context)
        except KeyError as exc:
            # TODO univention/dev/education/user-management#214
            #      Handle this properly and context dependent, e.g. as a toast for the user.
            logger.error(
                "Cannot render the user list: a user belongs to a school that the backend did "
                "not return. Check that user's schools in the Kelvin REST API.",
                user_id=user.id,
                missing_id=exc.args[0],
                candidate_count=exc.args[1],
            )
            raise
        if terms and not _matches(shown, cells, terms):
            continue
        resettable = Permission.write_password in permissions
        rows.append(
            Row(
                id=user.id,
                cells=cells,
                label=_display_name(user, permissions),
                username=user.attributes.username,
                resettable=resettable,
                indicators=_indicators(resettable, lang),
            )
        )
    if hidden:
        logger.debug(
            "Left users out of the list: the actor holds no permission on them.",
            hidden_count=hidden,
            fetched_count=len(data.users),
        )
    hint = ""
    if terms:
        listed = len(data.users) - hidden
        logger.debug(
            "Narrowed the user list to a search.",
            term_count=len(terms),
            listed_count=listed,
            matched_count=len(rows),
        )
        if listed and not rows:
            # "No users found." would blame the group for what the search did.
            hint = _("No users match “{query}”.", lang=lang).format(query=query)
    return UserListView(
        columns=list_columns(lang, columns),
        rows=rows,
        hint=hint,
        status=_status(rows, hint, query, lang),
        school=selected_school.display_name if selected_school else "",
        group=group_label,
        search_placeholder=_search_placeholder(columns, lang),
    )


def build_password_reset_confirmation(
    data: PasswordResetSelectionData, lang: str
) -> PasswordResetConfirmation:
    """Build the confirmation dialog's view model for a selection.

    Names every account up to ``PASSWORD_RESET_NAMED_LIMIT`` and tallies the roles,
    so the dialog can state the scope before it can be submitted.
    """
    # Deduped per user: one role in two schools counts once, two roles count twice.
    # Only roles the actor may read: with the names listed beside them, a tally
    # would tell whose roles the table hides.
    tallies = Counter(
        key
        for user in data.users
        if _readable("roles", set(data.permissions.get(user.id, [])))
        for key in dict.fromkeys(role_key(role) for role in user.attributes.roles)
    )

    accounts: list[PasswordResetAccount] = []
    if len(data.users) <= PASSWORD_RESET_NAMED_LIMIT:
        accounts = [
            PasswordResetAccount(
                name=_display_name(user, set(data.permissions.get(user.id, []))),
                username=user.attributes.username,
            )
            for user in data.users
        ]
    return PasswordResetConfirmation(
        target_ids=[user.id for user in data.users],
        accounts=accounts,
        # Sorted so the mixed-roles warning names the dominant role first.
        role_tallies=sorted(
            (RoleTally(label=_role_label(role, lang), count=count) for role, count in tallies.items()),
            key=lambda tally: (-tally.count, tally.label),
        ),
        denied=data.denied,
        supports_change_on_next_login=data.supports_change_on_next_login,
    )


def build_password_reset_summary(data: PasswordResetResultData, lang: str) -> tuple[str, str]:
    """Summarize a bulk password reset as a single toast message + variant.

    Interim rendering only - the UI issue for this feature replaces this with a
    per-user result region once its confirmation-dialog dependency exists.
    """
    if data.request_error == PasswordResetRequestError.no_targets:
        return _("Select at least one user before resetting passwords.", lang=lang), "error"
    if data.request_error == PasswordResetRequestError.empty_password:
        return _("A new password is required.", lang=lang), "error"
    if data.request_error == PasswordResetRequestError.too_many_targets:
        return (
            _("Select at most {max_targets} users at once.", lang=lang).format(
                max_targets=PASSWORD_RESET_MAX_TARGETS
            ),
            "error",
        )
    succeeded = sum(
        1 for outcome in data.outcomes if outcome.outcome == PasswordResetOutcomeCode.success
    )
    total = len(data.outcomes)
    message = _("Password reset for {succeeded} of {total} users.", lang=lang).format(
        succeeded=succeeded, total=total
    )
    variant = "success" if succeeded == total else "error"
    return message, variant


def build_password_reset_outcome_rows(
    data: PasswordResetResultData, lang: str
) -> list[PasswordResetOutcomeRow]:
    """The failures of a bulk reset, one row each, with their reason.

    Failures only: the toast carries "reset N of M", and listing successes buries
    the rows that need acting on. Empty means everything succeeded.
    """
    labels = {
        PasswordResetOutcomeCode.permission_denied: _("Permission denied", lang=lang),
        PasswordResetOutcomeCode.not_found: _("User not found", lang=lang),
        PasswordResetOutcomeCode.rejected: _("Rejected", lang=lang),
        PasswordResetOutcomeCode.unconfirmed: _(
            "Could not be confirmed - the password may have been changed. "
            "Please check this account before retrying.",
            lang=lang,
        ),
        PasswordResetOutcomeCode.next_login_change_unsupported: _(
            "This account cannot be required to change its password at the next login, "
            "so the password was left unchanged.",
            lang=lang,
        ),
    }
    return [
        PasswordResetOutcomeRow(
            target_id=outcome.target_id, label=labels[outcome.outcome], reason=outcome.reason
        )
        for outcome in data.outcomes
        if outcome.outcome != PasswordResetOutcomeCode.success
    ]


# The columns of the old UCS@school class list module's default
# (``ucsschool/umc/lists/class/attributes``) without the class, in its order and
# with its header. Not translated, as there: a header that changes with the UI
# language breaks every spreadsheet built on the file.
_EXPORT_COLUMNS: tuple[tuple[str, str, Callable[[UserAttributes], str]], ...] = (
    ("first_name", "Firstname", lambda attributes: attributes.first_name),
    ("last_name", "Lastname", lambda attributes: attributes.last_name),
    ("username", "Username", lambda attributes: attributes.username),
)
# What makes a spreadsheet read a cell as a formula (OWASP, "CSV Injection").
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def _export_value(value: str) -> str:
    """A leading apostrophe makes the spreadsheet take the cell as text."""
    return f"'{value}" if value.startswith(_FORMULA_PREFIXES) else value


def build_user_export(data: UserExportData) -> bytes:
    """The selected users as the class list module's default ("Excel") CSV.

    UTF-16LE with a BOM and tab-separated: the one format that Excel opens with
    columns and correct umlauts in a German and an English locale alike, and
    LibreOffice detects. An attribute the actor cannot read stays empty, decided
    per user as for the table's cells.
    """
    with io.StringIO(newline="") as buffer:
        writer = csv.writer(buffer, delimiter="\t")
        writer.writerow(header for _name, header, _value in _EXPORT_COLUMNS)
        for user in data.users:
            permissions = set(data.permissions.get(user.id, []))
            writer.writerow(
                (_export_value(value(user.attributes)) if _readable(name, permissions) else "")
                for name, _header, value in _EXPORT_COLUMNS
            )
        return codecs.BOM_UTF16_LE + buffer.getvalue().encode("utf-16-le")


# Anything else in a part becomes a hyphen: the parts come from the client, and the
# name goes into a header and into the user's file system.
_UNSAFE_FILENAME_CHARACTERS = re.compile(r"[^A-Za-z0-9_.-]+")


def build_export_filename(school: str, group: str, now: datetime) -> str:
    """Name the file after the list it came from: its school and group, where set.

    Ids, not display names: ASCII, and what the list's URL carries. The timestamp is
    the old class list module's; ``users`` stands in for a list without a school.
    """
    parts = (_UNSAFE_FILENAME_CHARACTERS.sub("-", part).strip(".-") for part in (school, group))
    prefix = "_".join(part for part in parts if part) or "users"
    return f"{prefix}_{now:%Y-%m-%d_%H_%M_%S}.csv"
