# SPDX-FileCopyrightText: 2026 Univention GmbH
# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for the presentation view-model builders."""

from __future__ import annotations

import codecs
import csv
import io
from datetime import date, datetime
from typing import TYPE_CHECKING

import pytest

from ucsschool_accounts import presentation
from ucsschool_accounts.constants import (
    PASSWORD_RESET_BULK_THRESHOLD,
    PASSWORD_RESET_NAMED_LIMIT,
)
from ucsschool_accounts.models import (
    AttributeAccess,
    Permission,
    School,
    SchoolClass,
    User,
    UserAttributes,
    WorkGroup,
)

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.mark.parametrize(
    "name,permissions,expected",
    [
        ("username", set(), AttributeAccess.READ),  # username is implicitly readable
        ("first_name", set(), AttributeAccess.NONE),
        ("first_name", {Permission.read_first_name}, AttributeAccess.READ),
        ("password", set(), AttributeAccess.NONE),
        ("password", {Permission.write_password}, AttributeAccess.WRITE),
        (
            "first_name",
            {Permission.read_first_name, Permission.write_password},
            AttributeAccess.READ,  # an unrelated write permission doesn't upgrade a different field
        ),
        ("nonexistent", {Permission.read_first_name}, AttributeAccess.NONE),  # ValueError branches
    ],
)
def test_attribute_access(name: str, permissions: set[Permission], expected: AttributeAccess):
    assert presentation._attribute_access(name, permissions) is expected


def test_build_school_options_sorts_by_display_name():
    data = presentation.SchoolsData(
        schools=[School(id="b", display_name="Beta"), School(id="a", display_name="Alpha")]
    )
    options = presentation.build_school_options(data)
    assert [(o.value, o.label) for o in options] == [("a", "Alpha"), ("b", "Beta")]


def test_build_options_sorts_by_display_name():
    items = [
        SchoolClass(id="2b", display_name="2b", school="s"),
        SchoolClass(id="1a", display_name="1a", school="s"),
    ]
    assert [(o.value, o.label) for o in presentation.build_options(items)] == [
        ("1a", "1a"),
        ("2b", "2b"),
    ]


def test_build_options_marks_selected():
    items = [
        SchoolClass(id="1a", display_name="1a", school="s"),
        SchoolClass(id="2b", display_name="2b", school="s"),
    ]
    options = presentation.build_options(items, selected=["1a"])
    assert {o.value: o.selected for o in options} == {"1a": True, "2b": False}


def test_build_school_options_filters_by_query():
    data = presentation.SchoolsData(
        schools=[
            School(id="a", display_name="Alpha School"),
            School(id="b", display_name="Beta School"),
        ]
    )
    # Case-insensitive substring match on the display name.
    assert [o.value for o in presentation.build_school_options(data, query="  bEtA ")] == ["b"]
    # An empty query returns the full list.
    assert [o.value for o in presentation.build_school_options(data, query="")] == ["a", "b"]


def test_build_options_filters_by_query():
    items = [
        SchoolClass(id="1a", display_name="1a", school="s"),
        SchoolClass(id="2b", display_name="2b", school="s"),
    ]
    assert [o.value for o in presentation.build_options(items, query="2")] == ["2b"]


def test_build_school_options_marks_selected():
    data = presentation.SchoolsData(
        schools=[School(id="a", display_name="Alpha"), School(id="b", display_name="Beta")]
    )
    options = presentation.build_school_options(data, selected="b")
    assert {o.value: o.selected for o in options} == {"a": False, "b": True}


@pytest.mark.parametrize(
    "value,expected",
    [
        ("school_class:1a", ("school_class", "1a")),
        ("work_group:w1a", ("work_group", "w1a")),
        ("school_class:a:b", ("school_class", "a:b")),  # only the first colon separates
        (None, ("", "")),
        ("", ("", "")),
        ("1a", ("", "")),  # no separator
        ("school_class:", ("", "")),  # no id
        ("teacher:1a", ("", "")),  # unknown kind
        (presentation.ALL_GROUPS, ("", "")),  # the reset option means "no filter"
    ],
)
def test_split_group_value(value: str | None, expected: tuple[str, str]):
    assert presentation.split_group_value(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [("teacher", "teacher"), ("school_admin", "school_admin"), ("headmaster", ""), ("", ""), (None, "")],
)
def test_role_filter_value(value: str | None, expected: str):
    assert presentation.role_filter_value(value) == expected


def test_build_role_options():
    options = presentation.build_role_options("en", selected="staff")
    assert [(option.value, option.label, option.selected) for option in options] == [
        ("student", "Student", False),
        ("teacher", "Teacher", False),
        ("legal_guardian", "Legal Guardian", False),
        ("staff", "Staff", True),
        ("school_admin", "School Admin", False),
    ]


def test_build_role_options_in_german():
    options = presentation.build_role_options("de")
    assert [option.label for option in options][:2] == ["Schüler", "Lehrer"]
    assert not any(option.selected for option in options)


def _group_sections():
    return (
        [
            SchoolClass(id="2b", display_name="2b", school="s"),
            SchoolClass(id="1a", display_name="1a", school="s"),
        ],
        [WorkGroup(id="w1a", display_name="w1a", school="s")],
    )


def test_build_group_options_prefixes_and_sorts():
    classes, work_groups = _group_sections()
    sections = presentation.build_group_options(classes, work_groups, "en")
    assert [s.heading for s in sections] == ["Classes", "Work Groups"]
    assert [o.value for o in sections[0].options] == ["school_class:1a", "school_class:2b"]
    assert [o.label for o in sections[0].options] == ["1a", "2b"]
    assert [o.value for o in sections[1].options] == ["work_group:w1a"]


def test_build_group_options_headings_are_translated():
    classes, work_groups = _group_sections()
    sections = presentation.build_group_options(classes, work_groups, "de")
    assert [s.heading for s in sections] == ["Klassen", "Arbeitsgruppen"]


def test_build_group_options_marks_selected_across_sections():
    classes, work_groups = _group_sections()
    sections = presentation.build_group_options(classes, work_groups, "en", selected="work_group:w1a")
    # The prefix is what disambiguates, so no class is selected by a bare id match.
    assert [o.selected for o in sections[0].options] == [False, False]
    assert [o.selected for o in sections[1].options] == [True]


def test_build_group_options_filters_both_sections_by_query():
    classes, work_groups = _group_sections()
    sections = presentation.build_group_options(classes, work_groups, "en", query="1a")
    assert [o.value for o in sections[0].options] == ["school_class:1a"]
    assert [o.value for o in sections[1].options] == ["work_group:w1a"]


def test_list_columns_labels():
    assert [c.label for c in presentation.list_columns("en")] == [
        "Last name",
        "First name",
        "Username",
        "Roles",
        "Activated",
    ]


_ALL_KEYS = [
    "last_name",
    "first_name",
    "username",
    "email",
    "roles",
    "activated",
    "change_password_on_next_login",
    "expiration_date",
    "birthday",
]
_ALWAYS_SHOWN = ("last_name", "first_name", "username")
_EVERY_COLUMN = presentation.column_selection(".".join(_ALL_KEYS))


def _cells_by_key(
    view: presentation.UserListView, selection: presentation.ColumnSelection
) -> dict[str, presentation.Cell]:
    return dict(zip((c.key for c in selection.columns), view.rows[0].cells, strict=True))


def test_every_column_in_its_fixed_order():
    columns = presentation.list_columns("en", _EVERY_COLUMN)
    assert [c.label for c in columns] == [
        "Last name",
        "First name",
        "Username",
        "Email",
        "Roles",
        "Activated",
        "Must change password",
        "Account expiration date",
        "Birthday",
    ]


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, ("last_name", "first_name", "username", "roles", "activated")),
        # Always the table's order, whatever order the value names them in.
        ("birthday.email.last_name", (*_ALWAYS_SHOWN, "email", "birthday")),
        (" roles . username ", (*_ALWAYS_SHOWN, "roles")),
        # The names, which the table always shows, need not be named.
        ("email", (*_ALWAYS_SHOWN, "email")),
        ("last_name", _ALWAYS_SHOWN),
        # Unknown names are dropped; a value naming nothing known was not picked in the menu,
        # which always sends the names.
        ("email.shoe_size", (*_ALWAYS_SHOWN, "email")),
        ("shoe_size", ("last_name", "first_name", "username", "roles", "activated")),
        (".", ("last_name", "first_name", "username", "roles", "activated")),
        ("", ("last_name", "first_name", "username", "roles", "activated")),
        ("  ", ("last_name", "first_name", "username", "roles", "activated")),
    ],
)
def test_column_selection(raw: str | None, expected: tuple[str, ...]):
    assert presentation.column_selection(raw).keys == expected


def test_column_selection_value_round_trips():
    for raw in ("email.birthday", "username", None):
        selection = presentation.column_selection(raw)
        assert presentation.column_selection(selection.value) == selection


def test_build_column_options():
    options = presentation.build_column_options("en", presentation.column_selection("email.roles"))
    assert [o.value for o in options] == _ALL_KEYS
    assert [o.value for o in options if o.selected] == [*_ALWAYS_SHOWN, "email", "roles"]
    assert options[3].label == "Email"


def test_build_column_options_greys_out_the_names():
    """The names are always shown, so the menu shows them ticked and out of reach."""
    options = presentation.build_column_options("en", presentation.column_selection(None))
    assert [o.value for o in options if o.disabled] == list(_ALWAYS_SHOWN)
    assert all(o.selected for o in options if o.disabled)


_WITHOUT_CHANGE_ON_NEXT_LOGIN = [key for key in _ALL_KEYS if key != "change_password_on_next_login"]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("email.change_password_on_next_login.birthday", (*_ALWAYS_SHOWN, "email", "birthday")),
        ("change_password_on_next_login", ("last_name", "first_name", "username", "roles", "activated")),
        (None, ("last_name", "first_name", "username", "roles", "activated")),
        ("shoe_size", ("last_name", "first_name", "username", "roles", "activated")),
    ],
)
def test_column_selection_without_the_change_on_next_login_flag(
    raw: str | None, expected: tuple[str, ...]
):
    """A backend that has the flag for no user would leave that column empty in every row."""
    selection = presentation.column_selection(raw, change_on_next_login_exposed=False)
    assert selection.keys == expected
    assert list(selection.offered) == _WITHOUT_CHANGE_ON_NEXT_LOGIN
    options = presentation.build_column_options("en", selection)
    assert [o.value for o in options] == _WITHOUT_CHANGE_ON_NEXT_LOGIN


def test_build_user_list_shows_only_the_picked_columns():
    user = _user(email="kim@example.org")
    selection = presentation.column_selection("email")
    view = presentation.build_user_list(
        _list_data(user, list(Permission)), "en", _SCHOOL1, columns=selection
    )
    assert [c.label for c in view.columns] == ["Last name", "First name", "Username", "Email"]
    assert [c.text for c in view.rows[0].cells] == ["Klein", "Kim", "kim", "kim@example.org"]


def test_empty_user_list_view_heads_the_picked_columns():
    view = presentation.empty_user_list_view("en", columns=presentation.column_selection("email"))
    assert [c.label for c in view.columns] == ["Last name", "First name", "Username", "Email"]


_SEARCH_WITH_EMAIL = "Search shown names, usernames and email addresses"
_SEARCH_WITHOUT_EMAIL = "Search shown names and usernames"


@pytest.mark.parametrize(
    "columns,expected",
    [
        (None, _SEARCH_WITHOUT_EMAIL),
        ("roles.birthday", _SEARCH_WITHOUT_EMAIL),
        ("email", _SEARCH_WITH_EMAIL),
        (".".join(_ALL_KEYS), _SEARCH_WITH_EMAIL),
    ],
)
def test_the_search_placeholder_names_the_email_address_only_while_it_is_shown(
    columns: str | None, expected: str
):
    selection = presentation.column_selection(columns)
    data = _list_data(_user(), list(Permission))
    assert (
        presentation.build_user_list(data, "en", _SCHOOL1, columns=selection).search_placeholder
        == expected
    )
    assert presentation.empty_user_list_view("en", columns=selection).search_placeholder == expected


def test_the_search_placeholder_is_translated():
    view = presentation.empty_user_list_view("de", columns=presentation.column_selection("email"))
    assert view.search_placeholder == "Angezeigte Namen, Benutzernamen und E-Mail-Adressen durchsuchen"
    view = presentation.empty_user_list_view("de")
    assert view.search_placeholder == "Angezeigte Namen und Benutzernamen durchsuchen"


def test_the_email_address_is_the_only_searchable_column_that_can_be_hidden():
    """The placeholder names the searched columns by hand. A new searchable column the
    user can hide needs a wording of its own there, and this fails until it has one."""
    hideable = [c.key for c in presentation._USER_COLUMNS if c.searchable and not c.always_shown]
    assert hideable == ["email"]


@pytest.mark.parametrize(
    "overrides,lang,expected",
    [
        (
            {
                "email": "kim@example.org",
                "change_password_on_next_login": True,
                "expiration_date": date(2027, 7, 31),
                "birthday": date(1990, 2, 3),
            },
            "en",
            ["kim@example.org", "Yes", "2027-07-31", "1990-02-03"],
        ),
        (
            {
                "change_password_on_next_login": False,
                "expiration_date": date(2027, 7, 31),
                "birthday": date(1990, 2, 3),
            },
            "de",
            [None, "Nein", "31.07.2027", "03.02.1990"],
        ),
        # Not set, or not known to the source: nothing, rather than a "No" nobody said.
        ({}, "en", [None, None, None, None]),
    ],
)
def test_build_user_list_additional_columns(
    overrides: dict[str, object], lang: str, expected: list[str | None]
):
    selection = presentation.column_selection(
        "email.change_password_on_next_login.expiration_date.birthday"
    )
    data = _list_data(_user(**overrides), list(Permission))
    cells = presentation.build_user_list(data, lang, _SCHOOL1, columns=selection).rows[0].cells
    assert [(c.visible, c.kind, c.text) for c in cells[len(_ALWAYS_SHOWN) :]] == [
        (True, "text", text) for text in expected
    ]


@pytest.mark.parametrize(
    "key,permission",
    [
        ("email", Permission.read_email),
        ("change_password_on_next_login", Permission.read_change_password_on_next_login),
        ("expiration_date", Permission.read_expiration_date),
        ("birthday", Permission.read_birthday),
    ],
)
def test_an_additional_column_needs_its_own_read_permission(key: str, permission: Permission):
    user = _user(
        email="kim@example.org",
        change_password_on_next_login=True,
        expiration_date=date(2027, 7, 31),
        birthday=date(1990, 2, 3),
    )
    selection = presentation.column_selection(key)
    granted = presentation.build_user_list(
        _list_data(user, [permission]), "en", _SCHOOL1, columns=selection
    )
    assert _cells_by_key(granted, selection)[key].visible is True
    others = [p for p in Permission if p is not permission]
    denied = presentation.build_user_list(_list_data(user, others), "en", _SCHOOL1, columns=selection)
    assert _cells_by_key(denied, selection)[key] == presentation.Cell(visible=False, kind="hidden")


def test_list_columns_are_translated():
    assert [c.label for c in presentation.list_columns("de")][:3] == [
        "Nachname",
        "Vorname",
        "Benutzername",
    ]


_SCHOOL1 = School(id="school1", display_name="School 1")
_SCHOOL2 = School(id="school2", display_name="School 2")


def _user(**overrides: object) -> User:
    attributes = UserAttributes(
        last_name="Klein",
        first_name="Kim",
        username="kim",
        disabled=False,
        schools=["school1"],
        school_classes={"school1": ["1a"]},
        work_groups={"school1": ["w1a"]},
        roles=["teacher:school:school1"],
    )
    return User(id="u1", attributes=attributes.model_copy(update=overrides))


def _list_data(user: User, permissions: list[Permission]) -> presentation.UserListData:
    return presentation.UserListData(
        users=[user],
        schools=[_SCHOOL1, _SCHOOL2],
        permissions={user.id: permissions},
    )


def test_build_user_list_full_access():
    view = presentation.build_user_list(_list_data(_user(), list(Permission)), "en", _SCHOOL1)
    cells = view.rows[0].cells
    assert cells[0].kind == "text"
    assert cells[0].visible
    assert cells[0].text == "Klein"
    assert cells[2].text == "kim"
    assert cells[3].items == ["Teacher"]
    assert cells[4].kind == "boolean"
    assert cells[4].activated is True
    assert cells[4].text == "Activated"


@pytest.mark.parametrize(
    "selected,expected",
    [
        (_SCHOOL1, ["Teacher", "Student (School 2)"]),
        (_SCHOOL2, ["Teacher (School 1)", "Student"]),
    ],
)
def test_role_cell_names_the_school_only_for_a_role_held_outside_the_selected_one(
    selected: School, expected: list[str]
):
    user = _user(roles=["teacher:school:school1", "student:school:school2"])
    view = presentation.build_user_list(_list_data(user, list(Permission)), "en", selected)
    assert view.rows[0].cells[3].items == expected


@pytest.mark.parametrize(
    "role,lang,expected",
    [
        ("student:school:school1", "de", "Schüler"),
        ("teacher:school:school1", "de", "Lehrer"),
        ("staff:school:school1", "de", "Mitarbeiter"),
        ("school_admin:school:school1", "de", "Schuladmin"),
        ("legal_guardian:school:school1", "de", "Erziehungsberechtigter"),
        ("teacher:school:school1", "en", "Teacher"),
    ],
)
def test_role_cell_is_translated(role: str, lang: str, expected: str):
    data = _list_data(_user(roles=[role]), list(Permission))
    view = presentation.build_user_list(data, lang, _SCHOOL1)
    assert view.rows[0].cells[3].items == [expected]


def test_build_user_list_hidden_cells_hold_no_value():
    user = _user(disabled=True, email="kim@example.org")
    data = _list_data(user, [Permission.read_last_name])
    view = presentation.build_user_list(data, "en", _SCHOOL1, columns=_EVERY_COLUMN)
    cells = dict(zip(_ALL_KEYS, view.rows[0].cells, strict=True))
    assert cells["last_name"].visible is True
    assert cells["username"].visible is True  # implicitly readable
    hidden = {key: cell for key, cell in cells.items() if key not in ("last_name", "username")}
    assert hidden
    for cell in hidden.values():
        assert cell == presentation.Cell(visible=False, kind="hidden")


def test_build_user_list_deactivated():
    data = _list_data(_user(disabled=True), [Permission.read_activated])
    cell = presentation.build_user_list(data, "en", _SCHOOL1).rows[0].cells[4]
    assert (cell.visible, cell.activated, cell.text) == (True, False, "Deactivated")


def test_a_dangling_school_reference_in_a_role_breaks_the_list():
    data = _list_data(_user(roles=["teacher:school:ghost"]), list(Permission))
    with pytest.raises(KeyError):
        presentation.build_user_list(data, "en", _SCHOOL1)


def test_build_user_list_skips_users_without_permissions():
    view = presentation.build_user_list(_list_data(_user(), []), "en", _SCHOOL1)
    assert view.rows == []


@pytest.mark.parametrize("group_label", ["", "1a"])
def test_build_user_list_names_the_filtered_school_and_group(group_label: str):
    view = presentation.build_user_list(
        _list_data(_user(), list(Permission)), "en", _SCHOOL1, group_label
    )
    assert (view.school, view.group) == ("School 1", group_label)


def test_empty_user_list_view_names_nothing():
    view = presentation.empty_user_list_view("en")
    assert (view.school, view.group) == ("", "")


@pytest.mark.parametrize(
    "query,listed",
    [
        ("", True),
        ("   ", True),
        ("kim", True),
        ("KLEIN", True),
        ("lei", True),
        # Every term has to be found, each in any of the columns.
        ("klein kim", True),
        ("kim  kk1", True),
        ("kim nobody", False),
    ],
)
def test_build_user_list_keeps_the_rows_matching_every_search_term(query: str, listed: bool):
    data = _list_data(_user(username="kk1"), list(Permission))
    view = presentation.build_user_list(data, "en", _SCHOOL1, query=query)
    assert bool(view.rows) is listed


@pytest.mark.parametrize(
    "last_name,query",
    [
        ("Müller", "muller"),
        ("Müller", "MÜLLER"),
        # Composed and decomposed forms of the same name are one name.
        ("Müller", "müller"),
        ("Müller", "müller"),
    ],
)
def test_build_user_list_search_ignores_case_and_accents(last_name: str, query: str):
    data = _list_data(_user(last_name=last_name), list(Permission))
    assert presentation.build_user_list(data, "en", _SCHOOL1, query=query).rows


def test_build_user_list_search_never_matches_a_hidden_attribute():
    """A word found only in a column the actor may not read does not keep the row.
    Otherwise typing guesses would read that attribute out, row by row."""
    user = _user(first_name="Kim", username="kk1")
    assert presentation.build_user_list(
        _list_data(user, list(Permission)), "en", _SCHOOL1, query="kim"
    ).rows
    data = _list_data(user, [Permission.read_last_name])
    assert presentation.build_user_list(data, "en", _SCHOOL1, query="kim").rows == []


@pytest.mark.parametrize("query", ["teacher", "activated", "yes", "2027", "1990"])
def test_build_user_list_search_covers_only_the_searchable_columns(query: str):
    user = _user(
        change_password_on_next_login=True,
        expiration_date=date(2027, 7, 31),
        birthday=date(1990, 2, 3),
    )
    data = _list_data(user, list(Permission))
    assert (
        presentation.build_user_list(data, "en", _SCHOOL1, query=query, columns=_EVERY_COLUMN).rows == []
    )


def test_build_user_list_search_finds_part_of_a_shown_email_address():
    data = _list_data(_user(email="k.klein@example.org"), list(Permission))
    selection = presentation.column_selection("last_name.email")
    assert presentation.build_user_list(data, "en", _SCHOOL1, query="example", columns=selection).rows


@pytest.mark.parametrize(
    "columns,query",
    [
        ("last_name.first_name.username", "example"),
        # The default columns leave the email address out, so its search does too.
        (None, "example"),
    ],
)
def test_build_user_list_search_skips_a_hidden_column(columns: str | None, query: str):
    data = _list_data(_user(email="k.klein@example.org"), list(Permission))
    selection = presentation.column_selection(columns)
    assert presentation.build_user_list(data, "en", _SCHOOL1, query=query, columns=selection).rows == []


def test_build_user_list_search_never_matches_an_unreadable_email_address():
    data = _list_data(_user(email="k.klein@example.org"), [Permission.read_last_name])
    selection = presentation.column_selection("last_name.email")
    assert (
        presentation.build_user_list(data, "en", _SCHOOL1, query="example", columns=selection).rows == []
    )


def test_build_user_list_search_reads_every_term():
    """Every word filters, not just the first few: only the eleventh and last one matches nothing."""
    data = _list_data(_user(), list(Permission))
    query = "k i m l e n ki kl le in nobody"
    assert presentation.build_user_list(data, "en", _SCHOOL1, query=query).rows == []


@pytest.mark.parametrize(
    "lang,expected", [("en", "No users match “nobody”."), ("de", "Keine Benutzer passen zu „nobody“.")]
)
def test_build_user_list_says_when_the_search_left_nobody(lang: str, expected: str):
    data = _list_data(_user(), list(Permission))
    assert presentation.build_user_list(data, lang, _SCHOOL1, query="nobody").hint == expected


def _two_users_data() -> presentation.UserListData:
    """Kim and two Alexes, one of whom the actor holds no permission on: not counted."""
    alex = _user(first_name="Alex")
    users = [_user(), alex.model_copy(update={"id": "u2"}), alex.model_copy(update={"id": "u3"})]
    return presentation.UserListData(
        users=users,
        schools=[_SCHOOL1],
        permissions={"u1": list(Permission), "u3": list(Permission)},
    )


@pytest.mark.parametrize("lang,expected", [("en", "Users found: 2."), ("de", "Gefundene Benutzer: 2.")])
def test_build_user_list_counts_the_listed_users_for_a_screen_reader(lang: str, expected: str):
    assert presentation.build_user_list(_two_users_data(), lang, _SCHOOL1).status == expected


@pytest.mark.parametrize(
    "lang,expected", [("en", "Users found for “alex”: 1."), ("de", "Gefundene Benutzer für „alex“: 1.")]
)
def test_build_user_list_counts_only_what_the_search_kept(lang: str, expected: str):
    view = presentation.build_user_list(_two_users_data(), lang, _SCHOOL1, query="alex")
    assert view.status == expected


def test_build_user_list_status_changes_when_a_refined_search_finds_as_many():
    statuses = {
        presentation.build_user_list(_two_users_data(), "en", _SCHOOL1, query=query).status
        for query in ("ale", "alex")
    }
    assert len(statuses) == 2


def test_build_user_list_status_says_what_an_empty_table_says():
    data = _list_data(_user(), list(Permission))
    assert presentation.build_user_list(data, "en", _SCHOOL1, query="nobody").status == (
        "No users match “nobody”."
    )
    empty_group = presentation.UserListData(users=[], schools=[_SCHOOL1], permissions={})
    assert presentation.build_user_list(empty_group, "en", _SCHOOL1).status == "No users found."
    assert presentation.empty_user_list_view("en", hint="Pick one.").status == "Pick one."


def test_build_user_list_leaves_an_empty_group_to_say_so_itself():
    """A group without users shows the usual "No users found.", not "No users match …":
    the search did not empty it."""
    data = presentation.UserListData(users=[], schools=[_SCHOOL1], permissions={})
    assert presentation.build_user_list(data, "en", _SCHOOL1, query="nobody").hint == ""


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, ""),
        ("", ""),
        ("  kim  klein ", "kim  klein"),
        ("x" * 150, "x" * 150),
    ],
)
def test_search_query_trims(raw: str | None, expected: str):
    assert presentation.search_query(raw) == expected


def test_build_password_reset_summary_all_succeeded():
    data = presentation.PasswordResetResultData(
        outcomes=[
            presentation.PasswordResetOutcome(
                target_id="user1", outcome=presentation.PasswordResetOutcomeCode.success
            ),
            presentation.PasswordResetOutcome(
                target_id="user2", outcome=presentation.PasswordResetOutcomeCode.success
            ),
        ]
    )
    message, variant = presentation.build_password_reset_summary(data, "en")
    assert message == "Password reset for 2 of 2 users."
    assert variant == "success"


def test_build_password_reset_summary_partial_failure():
    data = presentation.PasswordResetResultData(
        outcomes=[
            presentation.PasswordResetOutcome(
                target_id="user1", outcome=presentation.PasswordResetOutcomeCode.success
            ),
            presentation.PasswordResetOutcome(
                target_id="user2", outcome=presentation.PasswordResetOutcomeCode.permission_denied
            ),
        ]
    )
    message, variant = presentation.build_password_reset_summary(data, "en")
    assert message == "Password reset for 1 of 2 users."
    assert variant == "error"


def test_build_password_reset_summary_no_targets_selected():
    data = presentation.PasswordResetResultData(
        outcomes=[], request_error=presentation.PasswordResetRequestError.no_targets
    )
    message, variant = presentation.build_password_reset_summary(data, "en")
    assert message == "Select at least one user before resetting passwords."
    assert variant == "error"


def test_build_password_reset_summary_empty_password():
    data = presentation.PasswordResetResultData(
        outcomes=[], request_error=presentation.PasswordResetRequestError.empty_password
    )
    message, variant = presentation.build_password_reset_summary(data, "en")
    assert message == "A new password is required."
    assert variant == "error"


def test_build_password_reset_summary_too_many_targets(mocker: MockerFixture):
    mocker.patch.object(presentation, "PASSWORD_RESET_MAX_TARGETS", 100)
    data = presentation.PasswordResetResultData(
        outcomes=[], request_error=presentation.PasswordResetRequestError.too_many_targets
    )
    message, variant = presentation.build_password_reset_summary(data, "en")
    assert message == "Select at most 100 users at once."
    assert variant == "error"


@pytest.mark.parametrize(
    "code,expected_label",
    [
        (presentation.PasswordResetOutcomeCode.permission_denied, "Permission denied"),
        (presentation.PasswordResetOutcomeCode.not_found, "User not found"),
        (presentation.PasswordResetOutcomeCode.rejected, "Rejected"),
        # The write may well have landed, so the label must not read as a failure.
        (
            presentation.PasswordResetOutcomeCode.unconfirmed,
            "Could not be confirmed - the password may have been changed. "
            "Please check this account before retrying.",
        ),
        (
            presentation.PasswordResetOutcomeCode.next_login_change_unsupported,
            "This account cannot be required to change its password at the next login, "
            "so the password was left unchanged.",
        ),
    ],
)
def test_build_password_reset_outcome_rows_labels(
    code: presentation.PasswordResetOutcomeCode, expected_label: str
):
    data = presentation.PasswordResetResultData(
        outcomes=[presentation.PasswordResetOutcome(target_id="user1", outcome=code)]
    )
    rows = presentation.build_password_reset_outcome_rows(data, "en")
    assert rows == [
        presentation.PasswordResetOutcomeRow(target_id="user1", label=expected_label, reason=None)
    ]


def test_build_password_reset_outcome_rows_omit_successes():
    """Successes are the toast's job; the list is what still needs acting on."""
    data = presentation.PasswordResetResultData(
        outcomes=[
            presentation.PasswordResetOutcome(
                target_id="user1", outcome=presentation.PasswordResetOutcomeCode.success
            ),
            presentation.PasswordResetOutcome(
                target_id="user2", outcome=presentation.PasswordResetOutcomeCode.not_found
            ),
        ]
    )
    rows = presentation.build_password_reset_outcome_rows(data, "en")
    assert [row.target_id for row in rows] == ["user2"]


def test_build_password_reset_outcome_rows_carries_reason():
    data = presentation.PasswordResetResultData(
        outcomes=[
            presentation.PasswordResetOutcome(
                target_id="user1",
                outcome=presentation.PasswordResetOutcomeCode.rejected,
                reason="Password too short",
            )
        ]
    )
    rows = presentation.build_password_reset_outcome_rows(data, "en")
    assert rows == [
        presentation.PasswordResetOutcomeRow(
            target_id="user1", label="Rejected", reason="Password too short"
        )
    ]


_NAME_PERMISSIONS = [
    Permission.read_first_name,
    Permission.read_last_name,
    Permission.read_roles,
    Permission.write_password,
]


def _selection(*users: User, denied: int = 0, permissions: list[Permission] = _NAME_PERMISSIONS):
    return presentation.PasswordResetSelectionData(
        users=list(users), denied=denied, permissions={user.id: permissions for user in users}
    )


def test_build_user_list_carries_the_row_id_label_and_username():
    """Without write-password too: every listed row can be selected, for the export."""
    view = presentation.build_user_list(
        _list_data(_user(), [Permission.read_first_name, Permission.read_last_name]), "en", _SCHOOL1
    )
    assert [row.id for row in view.rows] == ["u1"]
    assert view.rows[0].label == "Kim Klein"
    assert view.rows[0].username == "kim"


@pytest.mark.parametrize(
    ("permissions", "label"),
    [
        ([Permission.read_last_name], "Klein"),
        ([Permission.read_first_name], "Kim"),
        ([Permission.read_roles], "kim"),
    ],
)
def test_build_user_list_labels_a_row_with_readable_name_parts(
    permissions: list[Permission], label: str
):
    """The label shows in tooltips and popups, so it must not read out a hidden column."""
    view = presentation.build_user_list(_list_data(_user(), permissions), "en", _SCHOOL1)
    assert view.rows[0].label == label
    assert view.rows[0].resettable is False


def test_build_user_list_marks_a_row_with_write_password_resettable():
    view = presentation.build_user_list(
        _list_data(_user(), [Permission.read_last_name, Permission.write_password]), "en", _SCHOOL1
    )
    assert view.rows[0].resettable is True
    assert view.rows[0].indicators == []


@pytest.mark.parametrize(
    ("lang", "label"),
    [
        ("en", "You are not allowed to reset this user's password."),
        ("de", "Sie dürfen das Passwort dieses Benutzers nicht zurücksetzen."),
    ],
)
def test_build_user_list_marks_a_row_without_write_password(lang: str, label: str):
    view = presentation.build_user_list(_list_data(_user(), [Permission.read_last_name]), lang, _SCHOOL1)
    assert view.rows[0].indicators == [
        presentation.Indicator(presentation.IndicatorKind.password_reset_denied, label)
    ]


def _export(*users: User, permissions: list[Permission] | None = None) -> list[list[str]]:
    """Build the export and read it back the way a spreadsheet would."""
    granted = (
        [Permission.read_first_name, Permission.read_last_name] if permissions is None else permissions
    )
    raw = presentation.build_user_export(
        presentation.UserExportData(users=list(users), permissions={user.id: granted for user in users})
    )
    assert raw.startswith(codecs.BOM_UTF16_LE)
    return list(csv.reader(io.StringIO(raw.decode("utf-16"), newline=""), delimiter="\t"))


def test_build_user_export_is_the_class_list_modules_default_format():
    raw = presentation.build_user_export(
        presentation.UserExportData(
            users=[_user()], permissions={"u1": [Permission.read_first_name, Permission.read_last_name]}
        )
    )
    expected = "Firstname\tLastname\tUsername\r\nKim\tKlein\tkim\r\n"
    assert raw == codecs.BOM_UTF16_LE + expected.encode("utf-16-le")


def test_build_user_export_keeps_umlauts_and_quotes_separators():
    user = _user(first_name="Jürgen\tß", last_name='Öz "Ça"')
    assert _export(user)[1] == ["Jürgen\tß", 'Öz "Ça"', "kim"]


def test_build_user_export_rows_follow_the_selection():
    users = [_user(), User(id="u2", attributes=_user(username="ada").attributes)]
    assert [row[2] for row in _export(*users)[1:]] == ["kim", "ada"]


@pytest.mark.parametrize(
    "permissions,expected",
    [
        pytest.param([Permission.read_first_name], ["Kim", "", "kim"], id="last-name-hidden"),
        pytest.param([Permission.read_last_name], ["", "Klein", "kim"], id="first-name-hidden"),
        pytest.param([Permission.read_roles], ["", "", "kim"], id="username-is-implicit"),
    ],
)
def test_build_user_export_leaves_an_unreadable_attribute_empty(
    permissions: list[Permission], expected: list[str]
):
    assert _export(_user(), permissions=permissions)[1] == expected


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t", "\r", "\n"])
def test_build_user_export_turns_a_formula_into_text(prefix: str):
    user = _user(first_name=f"{prefix}SUM(A1)", last_name=f"{prefix}1", username=f"{prefix}x")
    assert _export(user)[1] == [f"'{prefix}SUM(A1)", f"'{prefix}1", f"'{prefix}x"]


def test_build_user_export_leaves_a_harmless_value_alone():
    assert _export(_user(first_name="Anne-Marie", last_name="O'Neil"))[1] == [
        "Anne-Marie",
        "O'Neil",
        "kim",
    ]


def test_build_user_export_of_nobody_is_the_header_alone():
    assert _export() == [["Firstname", "Lastname", "Username"]]


def test_build_password_reset_confirmation_names_a_small_selection():
    confirmation = presentation.build_password_reset_confirmation(_selection(_user()), "en")
    assert confirmation.count == 1
    assert confirmation.target_ids == ["u1"]
    assert [(a.name, a.username) for a in confirmation.accounts] == [("Kim Klein", "kim")]


def test_build_password_reset_confirmation_falls_back_to_the_username_without_a_name():
    confirmation = presentation.build_password_reset_confirmation(
        _selection(_user(first_name="", last_name="")), "en"
    )
    assert confirmation.accounts[0].name == "kim"


def test_build_password_reset_confirmation_names_only_readable_parts():
    confirmation = presentation.build_password_reset_confirmation(
        _selection(_user(), permissions=[Permission.read_last_name, Permission.write_password]), "en"
    )
    assert [(a.name, a.username) for a in confirmation.accounts] == [("Klein", "kim")]


def test_build_password_reset_confirmation_falls_back_to_the_username():
    selection = presentation.PasswordResetSelectionData(users=[_user()])
    confirmation = presentation.build_password_reset_confirmation(selection, "en")
    assert confirmation.accounts[0].name == "kim"


def test_build_password_reset_confirmation_still_names_a_selection_at_the_limit():
    users = [User(id=f"u{i}", attributes=_user().attributes) for i in range(PASSWORD_RESET_NAMED_LIMIT)]
    confirmation = presentation.build_password_reset_confirmation(_selection(*users), "en")
    assert len(confirmation.accounts) == PASSWORD_RESET_NAMED_LIMIT


def test_build_password_reset_confirmation_stops_naming_above_the_limit():
    users = [
        User(id=f"u{i}", attributes=_user().attributes) for i in range(PASSWORD_RESET_NAMED_LIMIT + 1)
    ]
    confirmation = presentation.build_password_reset_confirmation(_selection(*users), "en")
    assert confirmation.count == PASSWORD_RESET_NAMED_LIMIT + 1
    assert confirmation.accounts == []


def test_build_password_reset_confirmation_tallies_roles_largest_first():
    confirmation = presentation.build_password_reset_confirmation(
        _selection(
            _user(roles=["student:school:school1"]),
            User(
                id="u2",
                attributes=_user(roles=["student:school:school1"]).attributes,
            ),
            User(id="u3", attributes=_user(roles=["teacher:school:school1"]).attributes),
        ),
        "en",
    )
    assert [(t.label, t.count) for t in confirmation.role_tallies] == [("Student", 2), ("Teacher", 1)]
    assert confirmation.mixed_roles is True


def test_build_password_reset_confirmation_counts_a_dual_role_user_under_both():
    confirmation = presentation.build_password_reset_confirmation(
        _selection(_user(roles=["teacher:school:school1", "student:school:school2"])), "en"
    )
    assert {t.label: t.count for t in confirmation.role_tallies} == {"Teacher": 1, "Student": 1}


def test_build_password_reset_confirmation_counts_one_role_in_two_schools_once():
    confirmation = presentation.build_password_reset_confirmation(
        _selection(_user(roles=["teacher:school:school1", "teacher:school:school2"])), "en"
    )
    assert [(t.label, t.count) for t in confirmation.role_tallies] == [("Teacher", 1)]
    assert confirmation.mixed_roles is False


def test_build_password_reset_confirmation_tallies_only_readable_roles():
    """The table hides the roles column for such a user, so the dialog must not tell them."""
    hidden = User(id="u2", attributes=_user(roles=["student:school:school1"]).attributes)
    selection = presentation.PasswordResetSelectionData(
        users=[_user(roles=["teacher:school:school1"]), hidden],
        permissions={
            "u1": _NAME_PERMISSIONS,
            "u2": [Permission.read_first_name, Permission.read_last_name, Permission.write_password],
        },
    )
    confirmation = presentation.build_password_reset_confirmation(selection, "en")
    assert [(t.label, t.count) for t in confirmation.role_tallies] == [("Teacher", 1)]
    assert confirmation.mixed_roles is False


def test_build_password_reset_confirmation_translates_role_labels():
    confirmation = presentation.build_password_reset_confirmation(
        _selection(_user(roles=["teacher:school:school1"])), "de"
    )
    assert confirmation.role_tallies[0].label == "Lehrer"


@pytest.mark.parametrize(
    "count,escalated",
    [(PASSWORD_RESET_BULK_THRESHOLD, False), (PASSWORD_RESET_BULK_THRESHOLD + 1, True)],
)
def test_build_password_reset_confirmation_escalates_only_above_the_threshold(
    count: int, escalated: bool
):
    """A whole class is the feature's normal case, not an escalation."""
    users = [User(id=f"u{i}", attributes=_user().attributes) for i in range(count)]
    assert presentation.build_password_reset_confirmation(_selection(*users), "en").bulk is escalated


def test_build_password_reset_confirmation_reports_dropped_accounts():
    confirmation = presentation.build_password_reset_confirmation(_selection(_user(), denied=3), "en")
    assert confirmation.denied == 3


_EXPORTED_AT = datetime(2026, 10, 28, 14, 30, 5)


@pytest.mark.parametrize(
    ("school", "group", "expected"),
    [
        ("goethe", "5a", "goethe_5a_2026-10-28_14_30_05.csv"),
        ("goethe", "", "goethe_2026-10-28_14_30_05.csv"),
        ("goethe", "Erste-Hilfe-AG", "goethe_Erste-Hilfe-AG_2026-10-28_14_30_05.csv"),
        ("", "", "users_2026-10-28_14_30_05.csv"),
        # Sent by the client and written into a header: nothing but [A-Za-z0-9_.-] stays.
        ('a"b\r\nc', "../5 ä", "a-b-c_5_2026-10-28_14_30_05.csv"),
        ("...", "", "users_2026-10-28_14_30_05.csv"),
        ("school_1", "", "school_1_2026-10-28_14_30_05.csv"),
    ],
)
def test_build_export_filename_names_the_listed_filter(school: str, group: str, expected: str):
    assert presentation.build_export_filename(school, group, _EXPORTED_AT) == expected
