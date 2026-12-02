# SPDX-FileCopyrightText: 2024-2026 Univention GmbH
# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the UI router (shell + interactive-login routes)."""

from __future__ import annotations

import asyncio
import codecs
import gc
import re
import sys
from http.cookies import SimpleCookie
from typing import TYPE_CHECKING, Any, Callable, Coroutine, Generator, cast
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from pytest_mock import MockerFixture
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.types import Scope

from ucsschool_accounts import business_logic, routes
from ucsschool_accounts.adapters.authentication import NeverAuthenticatedAdapter
from ucsschool_accounts.adapters.permissions import FilePermissionsAdapter
from ucsschool_accounts.adapters.school_classes import FileSchoolClassesPersistenceAdapter
from ucsschool_accounts.adapters.schools import FileSchoolsPersistenceAdapter
from ucsschool_accounts.adapters.users import FileUsersPersistenceAdapter
from ucsschool_accounts.adapters.work_groups import FileWorkGroupsPersistenceAdapter
from ucsschool_accounts.constants import AUTH_LOGIN_PATH, FRONTEND_PREFIX, PASSWORD_RESET_NAMED_LIMIT
from ucsschool_accounts.errors import (
    KelvinAPIUnavailableError,
    ObjectNotFoundError,
    PasswordChangeOnNextLoginUnsupportedError,
    PasswordResetRejectedError,
    PermissionsError,
)
from ucsschool_accounts.main import (
    CORRELATION_ID_HEADER_NAME,
    CORRELATION_ID_MAX_LENGTH,
    app,
)
from ucsschool_accounts.models import Permission, Target, TargetObjectType, User
from ucsschool_accounts.ports import FastAPIAuthenticationPort
from ucsschool_accounts.presentation import OptionGroup
from ucsschool_accounts.routes import _abandon, auth_port, render_static

if sys.version_info >= (3, 12):
    from typing import override
else:
    from typing_extensions import override

if TYPE_CHECKING:
    from http.cookies import Morsel


class _StubAuth(FastAPIAuthenticationPort):
    """Auth adapter double exercising the route wiring without a real OIDC flow."""

    async def get_authentication_dependency(self) -> Callable[..., Coroutine[Any, Any, str]]:
        async def _dep(request: Request) -> str:
            return await self.get_authenticated_id(request)

        return _dep

    async def get_authenticated_id(self, request: Request) -> str:
        return "dev"

    @override
    async def login_redirect(self, request: Request, next_url: str = "") -> Response:
        return RedirectResponse(f"https://kc/auth?next={next_url}", status_code=303)

    @override
    async def complete_login(self, request: Request) -> Response:
        return RedirectResponse(f"{FRONTEND_PREFIX}/done", status_code=303)

    @override
    async def logout(self, request: Request) -> Response:
        return RedirectResponse("https://kc/logout", status_code=303)


class _NamedAuth(_StubAuth):
    @override
    async def get_display_name(self, request: Request) -> str:
        return "Mina Teacher"


class _CsrfIssuingAuth(FastAPIAuthenticationPort):
    """Auth adapter double issuing a known, recognisable CSRF token."""

    TOKEN: str = "token-from-the-session"

    @override
    async def get_authentication_dependency(self) -> Callable[..., Coroutine[Any, Any, str]]:
        async def _dep(request: Request) -> str:
            return await self.get_authenticated_id(request)

        return _dep

    @override
    async def get_authenticated_id(self, request: Request) -> str:
        return "dev"

    @override
    async def issue_csrf_token(self, request: Request) -> str:
        return self.TOKEN


class _CsrfRejectAuth(FastAPIAuthenticationPort):
    """Auth adapter double whose CSRF check always rejects."""

    @override
    async def get_authentication_dependency(self) -> Callable[..., Coroutine[Any, Any, str]]:
        async def _dep(request: Request) -> str:
            return await self.get_authenticated_id(request)

        return _dep

    @override
    async def get_authenticated_id(self, request: Request) -> str:
        return "dev"

    @override
    async def check_csrf(self, request: Request, submitted: str | None) -> bool:
        return False


class _CsrfCheckingAuth(_CsrfIssuingAuth):
    """Auth adapter double accepting only the token it issues."""

    @override
    async def check_csrf(self, request: Request, submitted: str | None) -> bool:
        return submitted == self.TOKEN


@pytest.fixture
def override_auth() -> Generator[Callable[[FastAPIAuthenticationPort], None], None, None]:
    def _override(adapter: FastAPIAuthenticationPort) -> None:
        app.dependency_overrides[auth_port] = lambda: adapter

    yield _override
    app.dependency_overrides.pop(auth_port, None)


def _lower_the_reset_limit(mocker: MockerFixture, limit: int) -> None:
    """Lower the ceiling on how many accounts one reset may name.

    A route crosses both modules and each reads the constant at call time, so
    patching only one leaves the other enforcing the real limit.
    """
    mocker.patch("ucsschool_accounts.business_logic.PASSWORD_RESET_MAX_TARGETS", limit)
    mocker.patch("ucsschool_accounts.presentation.PASSWORD_RESET_MAX_TARGETS", limit)


def _post_reset(
    test_client: TestClient,
    user_id: str | list[str],
    password: str | None = "new-password",
    **extra: str,
) -> httpx.Response:
    """Submit the reset form. ``password=None`` omits the field entirely, which is a
    different request from submitting it empty."""
    data: dict[str, str | list[str]] = {"user_id": user_id, **extra}
    if password is not None:
        data["password"] = password
    # TestClient is typed against the absent httpx2, so its calls come back Unknown.
    return cast(
        httpx.Response,
        test_client.post(f"{FRONTEND_PREFIX}/users/password-reset", data=data),
    )


def _post_selection(
    test_client: TestClient, path: str, user_id: str | list[str], **extra: str | list[str]
) -> httpx.Response:
    """Post the selection form's ticks, and any ``extra`` fields, to ``path``."""
    # TestClient is typed against the absent httpx2, so its calls come back Unknown.
    return cast(
        httpx.Response,
        test_client.post(f"{FRONTEND_PREFIX}{path}", data={"user_id": user_id, **extra}),
    )


def _post_confirm(test_client: TestClient, user_id: str | list[str]) -> httpx.Response:
    """Ask for the confirmation dialog over a selection."""
    return _post_selection(test_client, "/users/password-reset/confirm", user_id)


def test_root_redirects_to_users(test_client: TestClient):
    response = test_client.get(FRONTEND_PREFIX, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].endswith("/users")


def test_a_page_may_be_framed_by_its_own_origin(test_client: TestClient):
    response = test_client.get(f"{FRONTEND_PREFIX}/users")
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'self'"


def test_an_oversized_request_id_is_capped(test_client: TestClient):
    response = test_client.get(
        f"{FRONTEND_PREFIX}/users", headers={CORRELATION_ID_HEADER_NAME: "x" * 5000}
    )
    assert response.headers[CORRELATION_ID_HEADER_NAME] == "x" * CORRELATION_ID_MAX_LENGTH


@pytest.mark.parametrize(
    ("headers", "status_code", "retarget"),
    [({}, 500, None), ({"HX-Request": "true"}, 200, "#toast-region")],
    ids=["page", "htmx"],
)
def test_an_unhandled_error_still_carries_the_request_id(
    test_client: TestClient,
    mocker: MockerFixture,
    headers: dict[str, str],
    status_code: int,
    retarget: str | None,
):
    mocker.patch.object(FileUsersPersistenceAdapter, "get_users", side_effect=RuntimeError("boom"))
    # The session client's lifespan already configured the adapters; this one only stops re-raising.
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get(
        f"{FRONTEND_PREFIX}/users",
        params={"school": "school1", "group": "school_class:1a"},
        headers={**headers, CORRELATION_ID_HEADER_NAME: "abc"},
    )
    assert response.status_code == status_code
    assert response.headers.get("HX-Retarget") == retarget
    assert response.headers[CORRELATION_ID_HEADER_NAME] == "abc"
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'self'"
    assert "An unexpected error occurred" in response.text


def _get(test_client: TestClient, path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    # TestClient is typed against the absent httpx2, so its calls come back Unknown.
    return cast(
        httpx.Response,
        test_client.get(path, headers=headers),  # pyright: ignore[reportUnknownMemberType]
    )


@pytest.mark.parametrize(
    "path",
    [f"{FRONTEND_PREFIX}/users/example", "/elsewhere", f"{FRONTEND_PREFIX}/static/missing.js"],
    ids=["in-the-router", "outside-the-prefix", "static-file"],
)
def test_an_unknown_path_is_answered_with_a_message_page(test_client: TestClient, path: str):
    """Not FastAPI's JSON, which the portal frame would show raw."""
    response = _get(test_client, path)
    assert response.status_code == 404
    assert response.headers["Content-Type"].startswith("text/html")
    assert "The requested page does not exist." in response.text
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'self'"


def test_a_method_the_route_does_not_answer_is_answered_with_a_message_page(
    test_client: TestClient,
):
    response = _get(test_client, f"{FRONTEND_PREFIX}/users/export")
    assert response.status_code == 405
    assert response.headers["Content-Type"].startswith("text/html")
    assert response.headers["Allow"] == "POST"
    assert "Invalid request." in response.text


@pytest.mark.parametrize(
    "path", [f"{FRONTEND_PREFIX}/users/example", f"{FRONTEND_PREFIX}/users/export"], ids=["404", "405"]
)
def test_an_htmx_request_no_route_answers_gets_a_toast(test_client: TestClient, path: str):
    response = _get(test_client, path, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert response.headers["HX-Retarget"] == "#toast-region"
    assert "<u-toast-item" in response.text


def test_users_list_renders_filter_form(test_client: TestClient):
    response = test_client.get(f"{FRONTEND_PREFIX}/users")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    body = response.text
    # Application shell (base.html) built from the design system.
    assert "<html" in body
    assert "data-theme" in body
    assert "<u-page" in body
    # Fixed layout: header + filters stay put; only the results region scrolls,
    # with the table's column headers pinned.
    assert 'variant="fixed"' in body
    assert "grow scroll" in body
    assert "sticky-header" in body
    assert "vendor/univention-design-system.js" in body
    assert "vendor/htmx.min.js" in body
    assert "vendor/alpine.min.js" in body
    # The design-system stylesheet is a render-blocking <link> carrying the marker
    # attribute (prevents the flash of unstyled content; module skips self-injection).
    assert 'rel="stylesheet" href="' in body
    assert "vendor/univention-design-system.css" in body
    assert "data-univention-design-system" in body
    # Filter sidebar: school list select (preloaded items) wired to the cascade + search.
    assert "<u-form" in body
    assert 'name="school"' in body
    assert "<u-list-select" in body
    assert "School 1" in body
    assert f"{FRONTEND_PREFIX}/users/filters" in body
    # Classes and work groups share one control, so there is a single dependent
    # options endpoint rather than one per dataset.
    assert 'name="group"' in body
    # Each list filters its own items server-side via the design system's
    # ``u-search`` event (debounced), hitting its own options endpoint.
    assert 'id="school-list"' in body
    assert f"{FRONTEND_PREFIX}/users/schools" in body
    assert f"{FRONTEND_PREFIX}/users/groups" in body
    assert 'hx-trigger="u-search delay:300ms"' in body
    # The cascade listens for the school list's u-change now that its own hx-get
    # is spent on item search.
    assert 'hx-trigger="u-change[filterChanged(event)] from:#school-list"' in body
    # Sidebar next to the results column, both stretched to full height.
    assert 'align="stretch"' in body
    assert 'basis="sm"' in body
    # Changing either list searches immediately; there is no submit button. Both
    # triggers are guarded: the list select fires u-change on a click that re-picks
    # the active item too, and refetching would discard the selection.
    assert 'hx-trigger="u-change[filterChanged(event)] delay:100ms"' in body
    # The guard reads an absent group as nothing selected. Reading it as the
    # all-groups option would swallow the first click on that option after a
    # school pick, whose pushed URL carries no group at all.
    assert '.get(name) ?? "")' in body
    assert 'type="submit"' not in body[body.index("<u-form") : body.index("</u-form>")]
    # The reset option is offered but never preselected: listing a whole school
    # is a choice, and the table says so instead of making it.
    assert 'value="all"' in body
    assert 'value="all" selected' not in body
    assert "All classes and work groups" in body
    assert "Select a school and a group to list users." in body
    # Only the route's HX-Push-Url pushes: the attribute would also push after an
    # error toast, recording a filter whose results never loaded.
    assert "hx-push-url" not in body
    assert 'hx-select="#results-region"' in body
    # The cascade (school -> filters) must not inherit the form's select,
    # or its fragment response would blank out the dependent filters. Nor its
    # indicator, or typing in an option filter would show the table as loading.
    # Nor hx-include (the role and the search box) or hx-sync: an option filter's
    # own requests carry neither, and must not cancel a listing. Nor hx-disabled-elt:
    # an option filter does not list, so it leaves the column menu on.
    assert 'hx-disinherit="hx-select hx-indicator hx-include hx-sync hx-disabled-elt"' in body
    # While the results load, htmx marks the region and its bar shows.
    assert 'hx-indicator="#results-region"' in body
    assert '<progress class="htmx-indicator" aria-hidden="true"></progress>' in body
    # Out of flow, or it would keep its column gap and push the table down.
    assert "#results-region > progress {" in body
    # ...and the rows it is about to replace go, the column headers stay.
    assert '#results-region.htmx-request u-table > :not([slot="header"])' in body
    # htmx snapshots the page after the click that set the school but before the
    # results swap, so a restored snapshot pairs a school with the old table.
    assert 'hx-history="false"' in body
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users"
    # Empty results table (column headers only) rendered on initial load.
    assert '<p class="table-hint">' in body


def test_users_filters_returns_combined_control_for_school(test_client: TestClient):
    response = test_client.get(f"{FRONTEND_PREFIX}/users/filters", params={"school": "school1"})
    assert response.status_code == 200
    body = response.text
    # The cascade returns the whole control, not just its items, so that switching
    # school drops the previous selection the element was holding.
    assert "<u-list-select" in body
    assert 'name="group"' in body
    # Both datasets arrive as labelled groups of one single-select list, behind
    # the reset option. A fresh school starts on nothing, so no option comes
    # back selected and no users are listed until one is picked.
    assert body.count("<u-list-select-group") == 2
    assert 'value="school_class:1a"' in body
    assert 'value="work_group:w1a"' in body
    assert " selected>" not in body
    # The control carries the selected school baked into its own hx-vals so the
    # item-search requests are not overridden by the inherited cascade hx-vals
    # (whose u-change value is absent on the list select's u-search event).
    assert 'school: "school1"' in body
    assert "hx-include=" not in body


def _fragment(test_client: TestClient, path: str, **params: str) -> str:
    response = cast(
        httpx.Response,
        test_client.get(
            f"{FRONTEND_PREFIX}{path}",
            params=params,
        ),
    )
    assert response.status_code == 200
    return response.text


def _list_select_tag(body: str, element_id: str) -> str:
    match = re.search(rf'<u-list-select[^>]*id="{element_id}"[^>]*>', body)
    assert match is not None
    return match.group()


def _schools_visible_to_actor(mocker: MockerFixture, count: int) -> None:
    async def _get_permissions(_actor: object, targets: list[Target]) -> dict[str, list[Permission]]:
        return {
            target.old_target.id: [Permission.use_as_filter]
            for target in targets[:count]
            if target.old_target is not None
        }

    mocker.patch.object(FilePermissionsAdapter, "get_permissions", side_effect=_get_permissions)


def test_school_list_is_filterable_beyond_five_schools(test_client: TestClient):
    # The fixture holds seven schools, all of them usable as a filter by ``dev``.
    body = _users_page(test_client, "en")
    assert "filterable" in _list_select_tag(body, "school-list")


def test_school_list_drops_the_filter_at_five_schools(test_client: TestClient, mocker: MockerFixture):
    _schools_visible_to_actor(mocker, 5)
    body = _users_page(test_client, "en")
    assert "filterable" not in _list_select_tag(body, "school-list")


def test_the_only_school_is_selected_without_a_click(test_client: TestClient, mocker: MockerFixture):
    _schools_visible_to_actor(mocker, 1)
    response = _users_response(test_client, {"HX-Request": "true"})
    body = response.text
    assert 'value="school1"' in _list_select_tag(body, "school-list")
    assert 'id="group-list"' in body
    assert "Select a class or work group to list its users." in body
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?school=school1"


def test_no_school_is_selected_while_there_is_a_choice(test_client: TestClient, mocker: MockerFixture):
    _schools_visible_to_actor(mocker, 2)
    body = _users_page(test_client, "en")
    assert "value=" not in _list_select_tag(body, "school-list")
    assert "Select a school and a group to list users." in body


def test_group_list_is_filterable_beyond_five_options(test_client: TestClient):
    # school1 contributes 2 classes + 2 work groups + the reset item; school2 one more of each.
    few = _fragment(test_client, "/users/filters", school="school1")
    assert "filterable" not in _list_select_tag(few, "group-list")
    many = _fragment(test_client, "/users/filters", school="school2")
    assert "filterable" in _list_select_tag(many, "group-list")


def test_option_search_never_rerenders_the_control(test_client: TestClient):
    """Filterability is decided on the unfiltered set: a query returns items only.

    Were the control itself swapped here, a query matching five or fewer options
    would pull the search box out from under the cursor.
    """
    for path, params in (
        ("/users/schools", {"q": "Test"}),
        ("/users/groups", {"school": "school1", "q": "w"}),
    ):
        body = _fragment(test_client, path, **params)
        assert "<u-list-select-item" in body
        assert re.search(r"<u-list-select[ >]", body) is None


def test_users_school_options_filtered_by_query(test_client: TestClient):
    # Only schools whose display name contains the query come back as options.
    response = test_client.get(f"{FRONTEND_PREFIX}/users/schools", params={"q": "Test"})
    assert response.status_code == 200
    body = response.text
    assert "<u-list-select-item" in body
    assert "Test School 1" in body
    assert ">School 1<" not in body  # plain "School 1" is filtered out


def test_users_school_options_unfiltered(test_client: TestClient):
    # TestClient is typed against the absent httpx2, so its calls come back Unknown.
    response = cast(
        httpx.Response,
        test_client.get(f"{FRONTEND_PREFIX}/users/schools"),
    )
    assert response.status_code == 200
    assert "School 1" in response.text
    assert "Test School 1" in response.text


def test_users_group_options_filtered_by_query(test_client: TestClient):
    # One query filters both datasets; each surviving value keeps its kind prefix.
    response = test_client.get(f"{FRONTEND_PREFIX}/users/groups", params={"school": "school1", "q": "2"})
    assert response.status_code == 200
    body = response.text
    assert "<u-list-select-group" in body
    assert 'value="school_class:2b"' in body
    assert 'value="school_class:1a"' not in body
    assert 'value="work_group:w2b"' in body
    assert 'value="work_group:w1a"' not in body


def test_users_group_options_omit_empty_sections(test_client: TestClient):
    # A query matching only work groups must not leave an empty classes heading.
    response = test_client.get(f"{FRONTEND_PREFIX}/users/groups", params={"school": "school1", "q": "w"})
    assert response.status_code == 200
    body = response.text
    assert body.count("<u-list-select-group") == 1
    assert 'value="work_group:w1a"' in body
    assert "school_class:" not in body


def test_users_group_options_hide_reset_while_filtering(test_client: TestClient):
    # The reset option would otherwise keep the list non-empty for every query,
    # so a search with no matches could never reach the empty state.
    filtered = test_client.get(f"{FRONTEND_PREFIX}/users/groups", params={"school": "school1", "q": "w"})
    assert 'value="all"' not in filtered.text
    unfiltered = test_client.get(f"{FRONTEND_PREFIX}/users/groups", params={"school": "school1"})
    assert 'value="all"' in unfiltered.text


def test_group_options_empty_without_school(test_client: TestClient):
    # Typing before a school is selected must not error; it yields no options.
    response = test_client.get(f"{FRONTEND_PREFIX}/users/groups", params={"q": "1"})
    assert response.status_code == 200
    body = response.text
    assert "<u-list-select-item" not in body
    assert "Select a school first" in body


def _get_users(
    test_client: TestClient, headers: dict[str, str] | None = None, **params: str
) -> httpx.Response:
    # TestClient is typed against the absent httpx2, so its calls come back Unknown.
    return cast(
        httpx.Response,
        test_client.get(f"{FRONTEND_PREFIX}/users", params=params, headers=headers),
    )


def test_typing_and_a_filter_change_share_one_sync(test_client: TestClient):
    """A filter change cancels typing, which it carries along; typing waits for a filter change.

    Pinned as markup because a browser test cannot make a group change cancelling
    typing race reliably; test_typing_while_a_group_loads covers typing behind a
    group change."""
    body = _get_users(test_client, school="school1").text
    start = body.index('id="user-search"')
    search = body[start : body.index("</u-input>", start)]
    filter_form = body[body.index("<u-form") : body.index("</u-form>")]
    role_filter = body[body.index("<u-filter-chips") : body.index("<u-filter-chip ")]
    for filter_change in (filter_form, role_filter):
        assert 'hx-sync="#results-column:replace"' in filter_change
    assert 'hx-sync="#results-column:queue last"' in search
    assert 'id="results-column"' in body


def test_a_group_change_keeps_the_search_box_it_replaces(test_client: TestClient):
    """Text typed while a group change loads is not in its answer, so the box must stay.

    Pinned as markup for the same reason as the sync; test_typing_while_a_group_loads
    is the browser test."""
    body = _get_users(test_client, school="school1").text
    start = body.index('id="user-search"')
    assert "hx-preserve" in body[start : body.index("</u-input>", start)]


def test_users_text_search_narrows_the_listing(test_client: TestClient):
    unfiltered = _get_users(test_client, school="school1", group="all").text
    assert "max.muster" in unfiltered
    assert "kim.klein" in unfiltered

    response = _get_users(test_client, school="school1", group="all", q="  Muster ")
    assert "max.muster" in response.text
    assert "kim.klein" not in response.text
    # A reload shows the search the table was narrowed by.
    assert 'value="Muster"' in response.text
    assert (
        response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?school=school1&group=all&q=Muster"
    )


def test_users_text_search_says_when_it_left_nobody(test_client: TestClient):
    response = _get_users(test_client, school="school1", group="all", q="nobody")
    assert "No users match “nobody”." in response.text


def test_users_starting_a_search_pushes_a_history_entry(test_client: TestClient):
    """The first search request pushes a history entry, so Back returns to the same group
    without the search."""
    headers = {
        "HX-Request": "true",
        "HX-Target": "user-rows",
        "HX-Trigger": "user-search",
        "HX-Current-URL": f"http://testserver{FRONTEND_PREFIX}/users?school=school1&group=all",
    }
    response = _get_users(test_client, headers, school="school1", group="all", q="ma")
    assert "HX-Replace-Url" not in response.headers
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?school=school1&group=all&q=ma"


def test_users_typing_on_replaces_the_history_entry(test_client: TestClient):
    """Typing on replaces the entry the search pushed. One pushed entry per pause would
    make Back step through every prefix of the search."""
    headers = {
        "HX-Request": "true",
        "HX-Target": "user-rows",
        "HX-Trigger": "user-search",
        "HX-Current-URL": f"http://testserver{FRONTEND_PREFIX}/users?school=school1&group=all&q=ma",
    }
    response = _get_users(test_client, headers, school="school1", group="all", q="max")
    assert "HX-Push-Url" not in response.headers
    assert (
        response.headers["HX-Replace-Url"] == f"{FRONTEND_PREFIX}/users?school=school1&group=all&q=max"
    )


def test_users_emptying_the_search_pushes_a_history_entry(test_client: TestClient):
    """Replacing the search's entry with the group's URL would put that URL twice in a row,
    and Back would seem to do nothing."""
    headers = {
        "HX-Request": "true",
        "HX-Target": "user-rows",
        "HX-Trigger": "user-search",
        "HX-Current-URL": f"http://testserver{FRONTEND_PREFIX}/users?school=school1&group=all&q=max",
    }
    response = _get_users(test_client, headers, school="school1", group="all", q="")
    assert "HX-Replace-Url" not in response.headers
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?school=school1&group=all"


@pytest.mark.parametrize("q", [pytest.param("", id="empty"), pytest.param("max", id="searched")])
def test_users_searching_the_same_words_again_adds_no_history_entry(test_client: TestClient, q: str):
    """Enter in a box whose words were already searched: back would seem to do nothing."""
    page = f"{FRONTEND_PREFIX}/users?school=school1&group=all" + (f"&q={q}" if q else "")
    headers = {
        "HX-Request": "true",
        "HX-Target": "user-rows",
        "HX-Trigger": "user-search",
        "HX-Current-URL": f"http://testserver{page}",
    }
    response = _get_users(test_client, headers, school="school1", group="all", q=q)
    assert "HX-Push-Url" not in response.headers
    assert response.headers["HX-Replace-Url"] == page


@pytest.mark.parametrize("trigger", ["filter-form", "role-filter"])
def test_users_a_filter_change_during_a_search_pushes_a_history_entry(
    test_client: TestClient, trigger: str
):
    """Only typing refines the search's entry; a group or role change made while
    searching gets its own, so Back returns to the previous filter."""
    headers = {
        "HX-Request": "true",
        "HX-Target": "results-region",
        "HX-Trigger": trigger,
        "HX-Current-URL": f"http://testserver{FRONTEND_PREFIX}/users?school=school1&group=all&q=max",
    }
    response = _get_users(test_client, headers, school="school1", group="school_class:1a", q="max")
    assert "HX-Replace-Url" not in response.headers
    assert response.headers["HX-Push-Url"] == (
        f"{FRONTEND_PREFIX}/users?school=school1&group=school_class%3A1a&q=max"
    )


def test_typing_renders_only_the_results_region(test_client: TestClient, mocker: MockerFixture):
    """A typing request skips the group control, as a filter change does: htmx keeps only
    the rows."""
    all_classes_spy = mocker.spy(FileSchoolClassesPersistenceAdapter, "get_school_classes")
    headers = {"HX-Request": "true", "HX-Target": "user-rows", "HX-Trigger": "user-search"}
    body = _get_users(test_client, headers, school="school1", group="all", q="max").text
    assert body.lstrip().startswith('<u-vstack id="results-region"')
    assert "<u-list-select" not in body
    assert 'id="user-rows"' in body
    assert "max.muster" in body
    assert all_classes_spy.call_count == 0


def test_users_text_search_is_kept_whole_in_the_pushed_url(test_client: TestClient):
    """A long search is not cut short in the pushed URL, so a reload searches for what the
    box shows."""
    response = _get_users(test_client, school="school1", group="all", q="x" * 150)
    assert response.headers["HX-Push-Url"].endswith("&q=" + "x" * 150)


def test_users_typing_before_a_school_is_picked(test_client: TestClient):
    """Before a school is picked the list stays empty, but typing still puts the search into
    the URL."""
    headers = {"HX-Request": "true", "HX-Trigger": "user-search"}
    response = _get_users(test_client, headers, q="anna")
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?q=anna"


def test_users_text_search_is_escaped_where_it_is_shown(test_client: TestClient):
    """The box's value and the no-match hint both repeat ``q``, and a shared link can set it
    to anything, so both are escaped."""
    q = '"><script>alert(1)</script>'
    body = _get_users(test_client, school="school1", group="all", q=q).text
    assert "<script>alert(1)" not in body
    assert 'value="&#34;&gt;&lt;script&gt;alert(1)&lt;/script&gt;"' in body
    assert "No users match “&#34;&gt;&lt;script&gt;alert(1)&lt;/script&gt;”." in body


def test_users_deep_link_without_a_school_keeps_the_search(test_client: TestClient):
    response = _get_users(test_client, q="anna")
    assert 'value="anna"' in response.text
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?q=anna"


def test_users_search_renders_results(test_client: TestClient):
    # ``all`` because a school on its own lists nobody.
    response = test_client.get(f"{FRONTEND_PREFIX}/users", params={"school": "school1", "group": "all"})
    assert response.status_code == 200
    body = response.text
    assert "<u-table" in body
    assert "max.muster" in body  # user1's username
    assert ">Teacher<" in body  # a role in the listed school renders without it
    assert ">Student (School 2)<" in body  # a role elsewhere names its school
    assert "<u-badge" in body  # activated status badge
    # The searched school is preselected on the school list (deep-link friendly).
    assert 'value="school1" selected' in body


def test_kelvin_is_given_the_request_id_the_app_logs_under(
    test_client: TestClient, mocker: MockerFixture
):
    scope = mocker.spy(routes, "kelvin_session_scope")
    test_client.get(f"{FRONTEND_PREFIX}/users", headers={CORRELATION_ID_HEADER_NAME: "the-request"})
    assert scope.call_args.kwargs["request_id"] == "the-request"


def _users_response(
    test_client: TestClient, headers: dict[str, str] | None = None, **params: str | list[str]
) -> httpx.Response:
    # Starlette annotates TestClient against httpx2, which this project does not
    # install, so every httpx type in its signature resolves to Unknown. The cast
    # confines that to one call site instead of leaking into every assertion.
    # TestClient is typed against the absent httpx2, so its calls come back Unknown.
    response = cast(
        httpx.Response,
        test_client.get(f"{FRONTEND_PREFIX}/users", params=params, headers=headers),
    )
    assert response.status_code == 200
    return response


def _users_page(test_client: TestClient, accept_language: str, **params: str | list[str]) -> str:
    return _users_response(test_client, {"Accept-Language": accept_language}, **params).text


@pytest.mark.parametrize(("accept_language", "sent"), [("de-DE,de;q=0.9", "de"), ("", "en")])
def test_kelvin_is_asked_for_the_language_the_ui_renders_in(
    test_client: TestClient, mocker: MockerFixture, accept_language: str, sent: str
):
    scope = mocker.spy(routes, "kelvin_session_scope")
    _users_page(test_client, accept_language)
    assert scope.call_args.kwargs["language"] == sent


def test_german_accept_language_renders_german_template_strings(test_client: TestClient):
    """Every string asserted here lives in a Jinja template, not in Python."""
    body = _users_page(test_client, "de-DE,de;q=0.9")
    assert '<html lang="de"' in body
    assert "<title>Schulzugänge</title>" in body  # base.html
    assert "Schulzugänge</u-page-header>" in body  # macros/layout.html
    assert "Zum dunklen Design wechseln" in body  # macros/layout.html
    assert "Klassen &amp; Arbeitsgruppen" in body  # pages/user_list.html, escaped "&"
    assert "Alle Klassen und Arbeitsgruppen" in body  # fragments/group_options.html
    assert "Schulen filtern" in body  # pages/user_list.html


def test_german_accept_language_translates_runtime_composed_role_msgids(test_client: TestClient):
    """The role label reaches `_()` through a variable, so only `N_` markers extract it."""
    body = _users_page(test_client, "de", school="school1", group="all")
    assert ">Lehrer<" in body
    assert ">Schüler (School 2)<" in body
    assert ">Teacher<" not in body
    assert ">Student (School 2)<" not in body


def test_german_accept_language_renders_the_password_reset_dialog_in_german(
    test_client: TestClient,
):
    """The dialog is rendered from its own fragment, so the page-level test above
    never reaches it - and an unextracted string there fails silently in English."""
    response = test_client.post(
        f"{FRONTEND_PREFIX}/users/password-reset/confirm",
        data={"user_id": "test_user1"},
        headers={"Accept-Language": "de"},
    )
    assert response.status_code == 200
    body = response.text
    assert "Passwort zurücksetzen" in body  # heading
    assert "Neues Passwort" in body  # the password field's label
    assert "Passwort setzen" in body  # the submit
    assert "Abbrechen" in body
    assert "Setzt die Passwörter zurück für" in body  # the confirmation gate
    assert "Set password" not in body


def test_english_accept_language_still_renders_english(test_client: TestClient):
    body = _users_page(test_client, "en-GB,en")
    assert '<html lang="en"' in body
    assert "<title>School Accounts</title>" in body
    assert "Schulzugänge" not in body


@pytest.mark.parametrize("group", ["school_class:1a", "work_group:w1a"])
def test_users_deep_link_preselects_filters(test_client: TestClient, group: str):
    response = test_client.get(f"{FRONTEND_PREFIX}/users", params={"school": "school1", "group": group})
    assert response.status_code == 200
    body = response.text
    assert 'value="school1" selected' in body
    # The deep-linked class or work group renders preselected in the combined list.
    assert f'value="{group}" selected' in body


def test_users_deep_link_to_an_empty_work_group_keeps_the_selection(test_client: TestClient):
    """A work group with no members still exists, so the filter stays and the table
    is empty - the one case where listing nobody is not an answer in itself, and
    the only one that still costs a lookup of its own."""
    response = test_client.get(
        f"{FRONTEND_PREFIX}/users", params={"school": "school2", "group": "work_group:w1a"}
    )
    assert response.status_code == 200
    body = response.text
    assert 'value="work_group:w1a" selected' in body
    assert "Select a class or work group to list its users." not in body


@pytest.mark.parametrize(
    "group",
    [
        "nonsense",
        "unknown_kind:1a",
        "school_class:",
        "",
        "school_class:3c",  # exists, but belongs to another school
    ],
)
def test_users_deep_link_ignores_unusable_group(test_client: TestClient, group: str):
    # A stale or hand-edited link must degrade to "nothing selected", not error,
    # and must not echo the unusable value back onto the control.
    response = test_client.get(f"{FRONTEND_PREFIX}/users", params={"school": "school1", "group": group})
    assert response.status_code == 200
    body = response.text
    # The school stays preselected; nothing in the combined list is.
    assert 'value="school1" selected' in body
    assert 'value="all" selected' not in body
    assert 'value="school_class:1a" selected' not in body
    assert 'value="work_group:w1a" selected' not in body
    # Degrading to the whole school would list thousands nobody asked for.
    assert "max.muster" not in body
    assert "Select a class or work group to list its users." in body


@pytest.mark.parametrize("group", ["school_class:1a", "work_group:w1a"])
@pytest.mark.parametrize("htmx_headers", [{}, {"HX-Request": "true", "HX-Target": "results-region"}])
def test_users_deep_link_ignores_a_group_the_actor_may_not_filter_by(
    test_client: TestClient, mocker: MockerFixture, group: str, htmx_headers: dict[str, str]
):
    """The link names the group whose members the service account reads, so it
    reaches no further than the filter control - also where no control is built."""
    get_permissions = FilePermissionsAdapter.get_permissions

    async def _no_group_filters(
        self: FilePermissionsAdapter, actor: User, targets: list[Target]
    ) -> dict[str, list[Permission]]:
        permissions = await get_permissions(self, actor, targets)
        for target in targets:
            if target.old_target and target.old_target.type in (
                TargetObjectType.SCHOOL_CLASS,
                TargetObjectType.WORK_GROUP,
            ):
                permissions[target.old_target.id] = []
        return permissions

    mocker.patch.object(FilePermissionsAdapter, "get_permissions", _no_group_filters)
    get_users_spy = mocker.spy(FileUsersPersistenceAdapter, "get_users")

    response = test_client.get(
        f"{FRONTEND_PREFIX}/users", params={"school": "school1", "group": group}, headers=htmx_headers
    )

    assert response.status_code == 200
    assert f'value="{group}" selected' not in response.text
    assert "Select a class or work group to list its users." in response.text
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?school=school1"
    assert get_users_spy.call_count == 0


def test_users_deep_link_to_all_groups_lists_the_school(test_client: TestClient):
    """``all`` is a selection like any other, and the only one that lists a whole
    school - reachable and shareable, never arrived at by default."""
    response = test_client.get(f"{FRONTEND_PREFIX}/users", params={"school": "school1", "group": "all"})
    assert response.status_code == 200
    body = response.text
    assert 'value="all" selected' in body
    assert "max.muster" in body
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?school=school1&group=all"


def _chip_values(body: str, selected: bool = False) -> list[str]:
    pattern = r'<u-filter-chip id="role-filter-\w+" value="(\w+)"' + (" selected" if selected else "")
    return re.findall(pattern, body)


def _rows(body: str) -> str:
    return body[body.index("<u-tbody") : body.index("</u-tbody>")]


@pytest.mark.parametrize("params", [{}, {"school": "school1"}, {"school": "school1", "group": "all"}])
def test_the_role_filter_offers_every_role_one_at_a_time(
    test_client: TestClient, params: dict[str, str]
):
    body = _users_page(test_client, "en", **params)
    assert _chip_values(body) == ["student", "teacher", "legal_guardian", "staff", "school_admin"]
    assert _chip_values(body, selected=True) == []
    chips = body[body.index("<u-filter-chips") : body.index("<u-filter-chip ")]
    assert 'selection="single"' in chips
    assert 'hx-trigger="u-change"' in chips
    # The listing's cheaper fragment answers it, and the page while no school is chosen.
    assert 'hx-target="#results-region"' in chips
    assert 'hx-select="#results-region"' in chips
    assert 'hx-include="#filter-form > form, #user-search"' in chips
    assert 'id="filter-form"' in body


def test_the_role_filter_labels_are_translated(test_client: TestClient):
    body = _users_page(test_client, "de", school="school1")
    assert 'all-label="Alle"' in body
    assert ">Schüler</u-filter-chip>" in body


def test_users_deep_link_by_role_lists_only_that_role(test_client: TestClient):
    response = _users_response(test_client, school="school1", group="all", role="school_admin")
    body = response.text
    assert _chip_values(body, selected=True) == ["school_admin"]
    rows = _rows(body)
    assert rows.count('<u-tr role="row">') == 1
    assert "max.muster" not in rows
    assert response.headers["HX-Push-Url"] == (
        f"{FRONTEND_PREFIX}/users?school=school1&group=all&role=school_admin"
    )


def test_a_role_held_only_at_another_school_lists_nobody(test_client: TestClient):
    """kim.klein is a student at school2 only."""
    body = _users_page(test_client, "en", school="school1", group="all", role="student")
    assert "kim.klein" not in body
    assert "No users found." in body


def test_users_deep_link_ignores_an_unknown_role(test_client: TestClient):
    response = _users_response(test_client, school="school1", group="all", role="headmaster")
    assert "max.muster" in response.text
    assert _chip_values(response.text, selected=True) == []
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?school=school1&group=all"


def test_a_role_without_a_school_is_kept_for_the_next_choice(test_client: TestClient):
    response = _users_response(test_client, role="teacher")
    assert _chip_values(response.text, selected=True) == ["teacher"]
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?role=teacher"


def test_a_role_change_is_answered_with_the_filtered_results_region(test_client: TestClient):
    body = _users_response(
        test_client,
        {"HX-Request": "true", "HX-Target": "results-region"},
        school="school1",
        group="all",
        role="teacher",
    ).text
    assert body.lstrip().startswith('<u-vstack id="results-region"')
    assert _chip_values(body, selected=True) == ["teacher"]
    assert _rows(body).count('<u-tr role="row">') == 3


def _column_headers(body: str) -> list[str]:
    """The table's column labels, without the select-all checkbox's header."""
    return re.findall(r'<u-th(?: role="columnheader" direction="none")?>([^<]+)</u-th>', body)


def _column_boxes(body: str, checked: bool = False) -> list[str]:
    pattern = (
        r'<input type="checkbox" autocomplete="off" class="checkbox checkbox-sm"'
        r' id="column-\w+" value="(\w+)"'
    )
    pattern += " checked" if checked else ""
    return re.findall(pattern, body)


def _shown_columns(body: str) -> str:
    """What the browser keeps: read from the table, which every listing request swaps."""
    found = set(re.findall(r'<u-table [^>]*data-columns="([^"]*)"', body))
    assert len(found) == 1
    return found.pop()


_DEFAULT_HEADERS = ["Last name", "First name", "Username", "Roles", "Activated"]
_EVERY_COLUMN = [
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


@pytest.mark.parametrize("params", [{}, {"school": "school1"}, {"school": "school1", "group": "all"}])
def test_the_column_menu_offers_every_column_with_the_defaults_ticked(
    test_client: TestClient, params: dict[str, str]
):
    body = _users_page(test_client, "en", **params)
    assert _column_boxes(body) == _EVERY_COLUMN
    assert _column_boxes(body, checked=True) == [
        "last_name",
        "first_name",
        "username",
        "roles",
        "activated",
    ]
    assert _column_headers(body) == _DEFAULT_HEADERS
    assert _shown_columns(body) == "last_name.first_name.username.roles.activated"
    start = body.index('id="column-picker"')
    picker = body[start : body.index("<button", start)]
    # Only Apply sends the ticks, not each tick on its own, and only when they differ
    # from the columns shown.
    assert 'hx-trigger="click[columnsChanged()] from:#apply-columns"' in picker
    assert "hx-vals='js:{columns: pickedColumns(this)}'" in picker
    # Swaps only the rows, like the search box: the same users come back.
    assert 'hx-include="#listed-filter, #user-search"' in picker
    assert 'hx-target="#user-rows"' in picker
    assert 'hx-select="#user-rows > *"' in picker
    assert 'hx-sync="#results-column:queue last"' in picker
    # Not the region: marking it hides the rows, which would flicker on every Apply.
    assert 'hx-indicator="#results-region > progress"' in picker
    menu = body[start : body.index("</u-hstack>", start)]
    # Closes the menu by itself; the picker sends the request.
    assert re.search(
        r'<button type="button" id="apply-columns" class="btn btn-sm btn-primary"'
        r' popovertarget="column-menu" popovertargetaction="hide">\s*Apply\s*</button>',
        menu,
    )
    assert 'popovertarget="column-menu"' in menu
    # Only a cogwheel shows. The name is hidden text, not aria-label, which no
    # visible text would contain (WCAG's label in name).
    button = re.search(r'<button([^>]*data-tooltip="Columns"[^>]*)>(.*?)</button>', menu, re.DOTALL)
    assert button is not None
    assert "aria-label" not in button[1]
    assert "<svg" in button[2]
    assert re.search(r'<span class="sr-only">\s*Columns\s*</span>', button[2])
    assert '<div id="column-menu" popover class="dropdown"' in menu
    # Not posted along with the reset form it sits in.
    assert "name=" not in menu


@pytest.mark.parametrize("params", [{}, {"school": "school1", "group": "all"}])
def test_every_listing_disables_the_column_menu(test_client: TestClient, params: dict[str, str]):
    """An Apply that waited for a filter change was dropped with the region it sat in,
    so the cogwheel and Apply are off while any listing loads. Apply's own turns off
    the cogwheel, and hands the focus back to it once it is on again."""
    body = _users_page(test_client, "en", **params)

    def opening_tag(marker: str) -> str:
        # Attribute values may hold a ">" themselves (hx-select="#user-rows > *").
        start = body.rindex("<", 0, body.index(marker))
        tag = re.match(r"""<[^\s>]+(?:"[^"]*"|'[^']*'|[^"'>])*>""", body[start:])
        assert tag is not None
        return tag[0]

    disabling = 'hx-disabled-elt="#column-picker button"'
    for marker in ('id="filter-form"', 'id="user-search"', 'id="role-filter"'):
        assert disabling in opening_tag(marker), marker
    # Not the school search or the group cascade inside the filter form.
    assert 'hx-disinherit="hx-select hx-indicator hx-include hx-sync hx-disabled-elt"' in opening_tag(
        'id="filter-form"'
    )
    assert body.count("hx-disabled-elt=") == 4
    picker = opening_tag('id="column-picker"')
    # Not Apply, which would no longer close the menu.
    assert 'hx-disabled-elt="#column-button"' in picker
    assert "document.getElementById('column-button')?.focus(" in picker
    assert 'id="column-button"' in opening_tag('data-tooltip="Columns"')


@pytest.mark.parametrize("params", [{}, {"school": "school1", "group": "all"}])
def test_the_change_on_next_login_column_needs_the_backend_to_expose_the_flag(
    test_client: TestClient, mocker: MockerFixture, params: dict[str, str]
):
    """Kelvin sends pwdChangeNextLogin only where it is mapped, and the column would stay empty."""
    mocker.patch.object(
        FileUsersPersistenceAdapter, "supports_password_change_on_next_login", return_value=False
    )
    body = _users_page(
        test_client,
        "en",
        columns="email.change_password_on_next_login",
        **params,
    )
    assert _column_boxes(body) == [
        key for key in _EVERY_COLUMN if key != "change_password_on_next_login"
    ]
    assert _column_headers(body) == [*_NAME_HEADERS, "Email"]
    assert _shown_columns(body) == f"{_NAME_COLUMNS}.email"


_NAME_HEADERS = ["Last name", "First name", "Username"]
_NAME_COLUMNS = "last_name.first_name.username"


@pytest.fixture(autouse=True)
def forget_the_kept_columns(test_client: TestClient) -> Generator[None, None, None]:
    """The client is shared by the whole session, and keeps the cookies it is sent:
    an Apply in one test would otherwise decide the columns of every later one."""
    yield
    test_client.cookies.delete(routes.COLUMNS_COOKIE_NAME)


def _kept(value: str) -> dict[str, str]:
    return {"Cookie": f"{routes.COLUMNS_COOKIE_NAME}={value}"}


def _columns_cookie(response: httpx.Response) -> Morsel[str] | None:
    cookie: SimpleCookie = SimpleCookie()
    for value in response.headers.get_list("set-cookie"):
        cookie.load(value)
    return cookie.get(routes.COLUMNS_COOKIE_NAME)


def test_the_column_menu_opens_on_the_shown_columns(test_client: TestClient):
    """Checked as markup only; the browser tests run it. The page script holds no
    column state of its own: the cookie does."""
    body = _users_page(test_client, "en", school="school1", group="all")
    assert 'document.addEventListener("beforetoggle"' in body
    assert "localStorage" not in body


@pytest.mark.parametrize("params", [{}, {"school": "school1", "group": "all"}])
def test_a_page_load_shows_the_kept_columns(test_client: TestClient, params: dict[str, str]):
    """The cookie comes with the page load, so it needs no second request for them."""
    response = _users_response(test_client, _kept(f"{_NAME_COLUMNS}.email"), **params)
    assert _column_headers(response.text) == [*_NAME_HEADERS, "Email"]
    assert _column_boxes(response.text, checked=True) == [*_NAME_COLUMNS.split("."), "email"]
    # Already what the cookie holds.
    assert _columns_cookie(response) is None


def test_apply_wins_over_the_kept_columns(test_client: TestClient):
    response = _users_response(
        test_client, _kept(f"{_NAME_COLUMNS}.email"), columns="birthday", school="school1", group="all"
    )
    assert _column_headers(response.text) == [*_NAME_HEADERS, "Birthday"]


@pytest.mark.parametrize("params", [{}, {"school": "school1", "group": "all"}])
def test_apply_keeps_the_columns_in_a_cookie(test_client: TestClient, params: dict[str, str]):
    """What was rendered, in the table's order, scoped like the session cookie."""
    response = _users_response(test_client, None, columns="birthday.email.shoe_size", **params)
    morsel = _columns_cookie(response)
    assert morsel is not None
    assert morsel.value == f"{_NAME_COLUMNS}.email.birthday"
    assert morsel["path"] == routes.SESSION_COOKIE_PATH
    assert morsel["max-age"] == str(routes.COLUMNS_COOKIE_MAX_AGE)
    assert morsel["httponly"] is True
    assert morsel["samesite"].lower() == "lax"
    assert bool(morsel["secure"]) is routes.SESSION_COOKIE_SECURE


@pytest.mark.parametrize(
    ("kept", "columns"),
    [
        # Apply on the defaults.
        (f"{_NAME_COLUMNS}.email", "last_name.first_name.username.roles.activated"),
        # Kept from a release that had other columns.
        ("shoe_size", None),
    ],
)
def test_the_defaults_delete_the_cookie(test_client: TestClient, kept: str, columns: str | None):
    """So a release that changes the defaults reaches whoever is on them."""
    params = {"school": "school1", "group": "all"} | ({"columns": columns} if columns else {})
    response = _users_response(test_client, _kept(kept), **params)
    assert _column_headers(response.text) == _DEFAULT_HEADERS
    morsel = _columns_cookie(response)
    assert morsel is not None
    assert morsel.value == ""
    assert morsel["max-age"] == "0"
    assert morsel["path"] == routes.SESSION_COOKIE_PATH


def test_no_cookie_is_set_for_the_defaults_never_changed(test_client: TestClient):
    response = _users_response(test_client, None, school="school1", group="all")
    assert "set-cookie" not in response.headers


def test_the_column_menu_is_translated(test_client: TestClient):
    body = _users_page(test_client, "de", school="school1")
    picker = body[
        body.index('id="column-picker"') : body.index("</u-hstack>", body.index('id="column-picker"'))
    ]
    assert 'aria-label="Spalten"' in picker
    assert 'data-tooltip="Spalten"' in picker
    assert re.search(r'<span class="sr-only">\s*Spalten\s*</span>', picker)
    assert re.search(r'value="email">\s*E-Mail\s*</label>', picker)
    assert re.search(r'id="apply-columns"[^>]*>\s*Übernehmen\s*</button>', picker)
    assert "Angezeigte Namen und Benutzernamen durchsuchen" in body


@pytest.mark.parametrize(
    "columns,headers,shown",
    [
        ("email.username", [*_NAME_HEADERS, "Email"], f"{_NAME_COLUMNS}.email"),
        ("email.birthday", [*_NAME_HEADERS, "Email", "Birthday"], f"{_NAME_COLUMNS}.email.birthday"),
        ("username", _NAME_HEADERS, _NAME_COLUMNS),
        # Kept from a release with other columns: the cookie keeps what comes back.
        ("shoe_size", _DEFAULT_HEADERS, "last_name.first_name.username.roles.activated"),
        ("", _DEFAULT_HEADERS, "last_name.first_name.username.roles.activated"),
    ],
)
@pytest.mark.parametrize("params", [{}, {"school": "school1", "group": "all"}])
def test_the_columns_parameter_decides_the_columns(
    test_client: TestClient, columns: str, headers: list[str], shown: str, params: dict[str, str]
):
    response = _users_response(test_client, None, columns=columns, **params)
    assert _column_headers(response.text) == headers
    assert _shown_columns(response.text) == shown


def test_the_names_are_ticked_and_disabled(test_client: TestClient):
    """The table always shows them, so the menu offers no way to hide them."""
    body = _users_page(test_client, "en", school="school1", group="all", columns="email")
    disabled = re.findall(r'<input type="checkbox" [^>]*value="(\w+)" checked disabled>', body)
    assert disabled == ["last_name", "first_name", "username"]
    assert len(re.findall(r'<input type="checkbox" [^>]* disabled>', body)) == 3


def test_a_column_change_replaces_the_history_entry(test_client: TestClient):
    """The columns are not part of the URL, so Apply would push the URL it is on
    again, and back would seem to do nothing."""
    headers = {"HX-Request": "true", "HX-Target": "user-rows", "HX-Trigger": "column-picker"}
    response = _users_response(test_client, headers, columns="email", school="school1", group="all")
    assert "HX-Push-Url" not in response.headers
    assert response.headers["HX-Replace-Url"] == f"{FRONTEND_PREFIX}/users?school=school1&group=all"


def test_the_columns_stay_out_of_the_pushed_url(test_client: TestClient):
    """A shared link shows the receiver the columns their own browser keeps."""
    response = _users_response(test_client, None, columns="email", school="school1", group="all")
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?school=school1&group=all"


@pytest.mark.parametrize(
    "columns,placeholder",
    [
        ("", "Search shown names and usernames"),
        ("email", "Search shown names, usernames and email addresses"),
    ],
)
@pytest.mark.parametrize("params", [{}, {"school": "school1", "group": "all"}])
def test_the_search_placeholder_follows_the_columns(
    test_client: TestClient, columns: str, placeholder: str, params: dict[str, str]
):
    """The box carries it on a page load; the table carries it for a swap, which leaves
    the box as it was."""
    body = _users_page(test_client, "en", columns=columns, **params)
    assert re.search(rf'<u-input\s+id="user-search"[^>]*placeholder="{placeholder}"', body)
    assert re.findall(r'<u-table [^>]*data-search-placeholder="([^"]*)"', body) == [placeholder]


def test_the_listing_shows_the_additional_columns(test_client: TestClient):
    body = _users_page(test_client, "en", school="school1", group="all", columns="username.email")
    assert "max.muster@school1.example.org" in _rows(body)


@pytest.mark.parametrize(
    "columns,query,listed",
    [
        ("username.email", "school1.example", True),
        # Hidden, so not searched.
        ("username", "school1.example", False),
        # Shown without being named, so searched.
        ("email", "Mustermann", True),
        ("last_name.username", "Mustermann", True),
    ],
)
def test_a_search_covers_the_shown_columns_only(
    test_client: TestClient, columns: str, query: str, listed: bool
):
    headers = {"HX-Request": "true", "HX-Target": "user-rows", "HX-Trigger": "user-search"}
    body = _users_response(
        test_client, headers, school="school1", group="all", q=query, columns=columns
    ).text
    assert ("max.muster" in body) is listed


def _listed_filter(body: str) -> str:
    return body[body.index('id="listed-filter"') :].split("</div>", 1)[0]


@pytest.mark.parametrize("group", [[], [""], ["bogus"]])
def test_a_role_without_a_group_lists_all_groups(test_client: TestClient, group: list[str]):
    """A role says who to list; with no group picked yet, it lists them school-wide."""
    response = _users_response(test_client, school="school1", group=group, role="teacher")
    body = response.text
    assert 'value="all" selected' in body
    assert _rows(body).count('<u-tr role="row">') == 3
    assert (
        response.headers["HX-Push-Url"]
        == f"{FRONTEND_PREFIX}/users?school=school1&group=all&role=teacher"
    )


def test_a_role_change_fragment_lists_all_groups(test_client: TestClient):
    """The chips swap only the results, so the sidebar learns the group from #listed-filter."""
    body = _users_response(
        test_client,
        {"HX-Request": "true", "HX-Target": "results-region"},
        school="school1",
        role="teacher",
    ).text
    assert body.lstrip().startswith('<u-vstack id="results-region"')
    assert '<input type="hidden" name="group" value="all">' in _listed_filter(body)
    assert _rows(body).count('<u-tr role="row">') == 3


def test_a_role_keeps_a_picked_group(test_client: TestClient):
    response = _users_response(test_client, school="school1", group="school_class:1a", role="teacher")
    assert response.headers["HX-Push-Url"] == (
        f"{FRONTEND_PREFIX}/users?school=school1&group=school_class%3A1a&role=teacher"
    )


def test_an_unknown_role_without_a_group_lists_nobody(test_client: TestClient):
    response = _users_response(test_client, school="school1", role="headmaster")
    assert "Select a class or work group to list its users." in response.text
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?school=school1"


@pytest.mark.parametrize(("role", "selected"), [("teacher", True), ("headmaster", False), ("", False)])
def test_a_school_change_with_a_role_starts_on_all_groups(
    test_client: TestClient, role: str, selected: bool
):
    body = _fragment(test_client, "/users/filters", school="school1", role=role)
    assert ('value="all" selected' in body) is selected


def test_a_search_narrows_the_listed_role(test_client: TestClient):
    """The search sends the role of the listed table, not the chips' current selection,
    which may belong to a role change that has not landed."""
    body = _users_page(test_client, "en", school="school1", group="all", role="teacher")
    assert '<input type="hidden" name="role" value="teacher">' in _listed_filter(body)
    body = _users_page(test_client, "en", school="school1", group="all")
    assert 'name="role"' not in _listed_filter(body)


def test_choosing_a_school_does_not_read_its_users(test_client: TestClient, mocker: MockerFixture):
    """A school of thousands costs seconds to fetch and seconds more to render,
    and the bulk reset refuses more than PASSWORD_RESET_MAX_TARGETS of them."""
    get_users_spy = mocker.spy(FileUsersPersistenceAdapter, "get_users")

    response = test_client.get(f"{FRONTEND_PREFIX}/users", params={"school": "school1"})

    assert response.status_code == 200
    assert "Select a class or work group to list its users." in response.text
    assert get_users_spy.call_count == 0
    # The filter control is loaded, so the next click is the only thing missing.
    assert 'value="school_class:1a"' in response.text
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?school=school1"


def test_users_search_empty_state(test_client: TestClient):
    response = test_client.get(
        f"{FRONTEND_PREFIX}/users", params={"school": "NON_EXISTENT", "group": "all"}
    )
    assert response.status_code == 200
    body = response.text
    # After the table, not in it: a CSS table has no colspan.
    assert body.index("</u-table>") < body.index('<p class="table-hint">No users found.</p>')


def test_users_deep_link_to_a_vanished_school_asks_for_a_new_one(test_client: TestClient):
    """There are no groups to offer for a school that is gone, so pointing at the
    group control would be a dead end."""
    body = test_client.get(f"{FRONTEND_PREFIX}/users", params={"school": "NON_EXISTENT"}).text
    assert "Select a school and a group to list users." in body


def test_a_group_of_a_vanished_school_is_not_looked_up(test_client: TestClient, mocker: MockerFixture):
    """Both halves of the link are stale together. Nothing can hold the group, so
    asking whether the school does is a round trip with one possible answer."""
    by_name_spy = mocker.spy(FileSchoolClassesPersistenceAdapter, "get_school_classes_by_name")

    body = test_client.get(
        f"{FRONTEND_PREFIX}/users",
        params={"school": "NON_EXISTENT", "group": "school_class:1a"},
    ).text

    assert "Select a school and a group to list users." in body
    assert 'value="school_class:1a" selected' not in body
    assert by_name_spy.call_count == 0


@pytest.mark.parametrize("group", ["school_class:1a", "all"])
def test_a_failed_listing_cancels_the_group_lookup_it_started(
    test_client: TestClient, mocker: MockerFixture, group: str
):
    """Left running, the lookup would outlive the request's Kelvin session and
    fail unawaited, with nothing tying the traceback to the request."""
    started = asyncio.Event()
    cancelled: list[bool] = []

    async def _blocks(*_args: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def _fails(*_args: object, **_kwargs: object) -> None:
        await started.wait()
        raise PermissionsError("Kelvin said no.")

    mocker.patch.object(FileSchoolClassesPersistenceAdapter, "get_school_classes", _blocks)
    mocker.patch.object(FileUsersPersistenceAdapter, "get_users", _fails)

    response = test_client.get(f"{FRONTEND_PREFIX}/users", params={"school": "school1", "group": group})

    assert response.status_code == 403
    assert cancelled == [True]


@pytest.mark.asyncio
async def test_abandoning_a_lookup_that_already_failed_keeps_its_error_quiet():
    """Otherwise asyncio reports it once the task is collected, detached from the
    request - the second traceback the cancel is there to prevent."""
    reported: list[dict[str, object]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, context: reported.append(context))

    async def _fails() -> list[OptionGroup]:
        raise RuntimeError("the group lookup broke too")

    task = asyncio.create_task(_fails())
    await asyncio.wait([task])
    await _abandon(task)
    del task
    gc.collect()

    assert reported == []


def test_login_route_redirects_to_idp(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    override_auth(_StubAuth())
    response = test_client.get(
        f"{FRONTEND_PREFIX}{AUTH_LOGIN_PATH}", params={"next": "/ui/users"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "https://kc/auth?next=/ui/users"


def test_callback_route(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    override_auth(_StubAuth())
    response = test_client.get(f"{FRONTEND_PREFIX}/auth/callback", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].endswith("/done")


def test_logout_route(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    override_auth(_StubAuth())
    response = test_client.post(f"{FRONTEND_PREFIX}/auth/logout", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "https://kc/logout"


def test_logged_out_offers_a_new_login(test_client: TestClient):
    response = test_client.get(f"{FRONTEND_PREFIX}/auth/logged-out", follow_redirects=False)
    assert response.status_code == 200
    assert "You have been logged out." in response.text
    assert f'href="{FRONTEND_PREFIX}/">Log in again</a>' in response.text
    assert "/auth/logout" not in response.text


def test_logout_route_rejects_get(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    override_auth(_StubAuth())
    response = test_client.get(f"{FRONTEND_PREFIX}/auth/logout", follow_redirects=False)
    assert response.status_code == 405


def test_header_logs_out_under_the_display_name(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    override_auth(_NamedAuth())
    body = test_client.get(f"{FRONTEND_PREFIX}/users").text
    assert f'<form method="post" action="{FRONTEND_PREFIX}/auth/logout">' in body
    assert "Mina Teacher (logout)" in body


def test_header_falls_back_to_the_actor_id(test_client: TestClient):
    assert "dev (logout)" in test_client.get(f"{FRONTEND_PREFIX}/users").text


def test_a_page_rendered_without_an_actor_has_no_logout_button():
    scope: Scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""}
    body = bytes(render_static(Request(scope), "pages/message.html", message="Nope").body)
    assert b"auth/logout" not in body


def test_protected_route_redirects_when_unauthenticated(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    override_auth(NeverAuthenticatedAdapter())
    response = test_client.get(FRONTEND_PREFIX, follow_redirects=False)
    assert response.status_code == 303
    assert AUTH_LOGIN_PATH in response.headers["location"]


def test_protected_route_htmx_redirect_when_unauthenticated(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    override_auth(NeverAuthenticatedAdapter())
    response = test_client.get(FRONTEND_PREFIX, headers={"HX-Request": "true"}, follow_redirects=False)
    assert response.status_code == 200
    assert AUTH_LOGIN_PATH in response.headers["HX-Redirect"]


def _login_next(
    test_client: TestClient, method: str, path: str, header: str = "location", **kwargs: Any
) -> str:
    """Send a request nobody is signed in for, and return where its login comes back to."""
    response = cast(
        httpx.Response,
        test_client.request(  # pyright: ignore[reportUnknownMemberType]
            method, f"{FRONTEND_PREFIX}{path}", follow_redirects=False, **kwargs
        ),
    )
    return parse_qs(urlsplit(response.headers[header]).query)["next"][0]


def test_unauthenticated_page_load_returns_to_the_page_with_its_filters(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    override_auth(NeverAuthenticatedAdapter())
    next_url = _login_next(test_client, "GET", "/users", params={"school": "school1", "q": "kim"})
    assert next_url == f"{FRONTEND_PREFIX}/users?school=school1&q=kim"


def test_unauthenticated_htmx_request_returns_to_the_page_it_came_from(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    """Not to the fragment it fetched: that is no page to land on."""
    override_auth(NeverAuthenticatedAdapter())
    page = f"{FRONTEND_PREFIX}/users?school=school1&group=all"
    next_url = _login_next(
        test_client,
        "GET",
        "/users/schools",
        header="HX-Redirect",
        headers={"HX-Request": "true", "HX-Current-URL": f"https://portal.example{page}"},
    )
    assert next_url == page


def test_unauthenticated_export_returns_to_the_list_it_was_sent_from(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    """The export is a POST: coming back to it would be a GET it does not answer."""
    override_auth(NeverAuthenticatedAdapter())
    page = f"{FRONTEND_PREFIX}/users?school=school1&group=all"
    next_url = _login_next(
        test_client,
        "POST",
        "/users/export",
        header="HX-Redirect",
        data={"user_id": "test_user1"},
        headers={"HX-Request": "true", "HX-Current-URL": f"https://portal.example{page}"},
    )
    assert next_url == page


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="no page"),
        pytest.param({"Referer": "https://portal.example/elsewhere"}, id="referer"),
        pytest.param(
            {"HX-Request": "true", "HX-Current-URL": "https://evil.example/elsewhere"}, id="foreign"
        ),
    ],
)
def test_unauthenticated_post_from_elsewhere_returns_to_the_list(
    test_client: TestClient,
    override_auth: Callable[[FastAPIAuthenticationPort], None],
    headers: dict[str, str],
):
    """Only htmx names the page it was sent from; a Referer is not trusted for it."""
    override_auth(NeverAuthenticatedAdapter())
    next_url = _login_next(
        test_client,
        "POST",
        "/users/export",
        header="HX-Redirect" if "HX-Request" in headers else "location",
        data={"user_id": "test_user1"},
        headers=headers,
    )
    assert next_url == f"{FRONTEND_PREFIX}/users"


def test_error_toast_is_not_swapped_out_of_band(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    """The global handler retargets the whole fragment, so an oob swap would double it."""
    override_auth(_CsrfRejectAuth())
    response = test_client.post(
        f"{FRONTEND_PREFIX}/users/password-reset",
        data={"user_id": "test_user1", "password": "new-password"},
        headers={"HX-Request": "true"},
    )
    assert response.headers["HX-Retarget"] == "#toast-region"
    assert "hx-swap-oob" not in response.text


@pytest.mark.parametrize(
    "path,data",
    [
        ("/users/password-reset", {"user_id": "test_user1", "password": "new-password"}),
        ("/users/password-reset/confirm", {"user_id": "test_user1"}),
        ("/users/export", {"user_id": "test_user1"}),
    ],
)
def test_unsafe_routes_reject_a_missing_csrf_token(
    test_client: TestClient,
    override_auth: Callable[[FastAPIAuthenticationPort], None],
    path: str,
    data: dict[str, str],
):
    """Every unsafe method carries the token, including the one that only renders."""
    override_auth(_CsrfRejectAuth())
    response = test_client.post(f"{FRONTEND_PREFIX}{path}", data=data)
    assert response.status_code == 403
    assert "security token" in response.text


def test_password_reset_happy_path(
    test_client: TestClient, patch_set_password: Callable[[dict[str, Exception]], MagicMock]
):
    patch_set_password({})
    response = _post_reset(test_client, ["test_user1", "test_user2"], "new-password")
    assert response.status_code == 200
    assert "2 of 2" in response.text
    assert 'variant="success"' in response.text
    # All-succeeded is the toast's job; nothing is listed per user.
    assert 'data-target-id="' not in response.text
    # htmx inserts an OOB element's *children*, so the wrapper carries the attribute.
    assert re.search(r'<div hx-swap-oob="beforeend:#toast-region">\s*<u-toast-item', response.text)


def test_password_reset_never_echoes_the_password(
    test_client: TestClient, patch_set_password: Callable[[dict[str, Exception]], MagicMock]
):
    """The one value in this flow that must not survive into a response."""
    secret = "n0t-in-the-response"  # noqa: S105
    patch_set_password({})
    response = _post_reset(test_client, ["test_user1", "test_user2"], secret)
    assert response.status_code == 200
    assert secret not in response.text
    assert secret not in str(response.headers)


def test_password_reset_never_echoes_a_rejected_password(
    test_client: TestClient, rejecting_set_password: Callable[[str | Callable[[str], str]], MagicMock]
):
    """Not even on the failure path, where the backend's reason is rendered."""
    secret = "n0t-in-the-response"  # noqa: S105
    rejecting_set_password("policy violation")
    response = _post_reset(test_client, "test_user1", secret)
    assert "policy violation" in response.text
    assert secret not in response.text


def test_password_reset_permission_denied(test_client: TestClient, mocker: MockerFixture):
    mocker.patch.object(FilePermissionsAdapter, "get_permissions", return_value={})
    response = _post_reset(test_client, "test_user1", "new-password")
    assert response.status_code == 200
    assert "0 of 1" in response.text
    assert 'variant="error"' in response.text


def test_a_partial_failure_lists_only_the_accounts_that_failed(
    test_client: TestClient, patch_set_password: Callable[[dict[str, Exception]], MagicMock]
):
    """Two things about one response: it counts, and it keeps only the failures
    ticked so a retry does not mean hunting them down in the table again."""
    patch_set_password({"test_user2": ObjectNotFoundError(identifier="test_user2")})
    response = _post_reset(test_client, ["test_user1", "test_user2"], "new-password")
    assert response.status_code == 200
    assert "1 of 2" in response.text
    assert 'variant="error"' in response.text
    assert 'data-target-id="test_user2"' in response.text
    assert 'data-target-id="test_user1"' not in response.text


def test_a_refused_password_reopens_the_dialog_over_the_selection_the_write_resolved(
    test_client: TestClient,
    mocker: MockerFixture,
    rejecting_set_password: Callable[[str | Callable[[str], str]], MagicMock],
):
    """Nothing was written and every attempt failed alike, so the password is at fault
    and its reason belongs on the field. Re-rendering the dialog must then cost nothing:
    the write already read every target and asked Cerbos about all of them."""
    rejecting_set_password("Password too short")
    permissions_spy = mocker.spy(FilePermissionsAdapter, "get_permissions")
    response = _post_reset(test_client, ["test_user1", "test_user2"], "short")
    assert response.status_code == 200
    assert response.headers["HX-Retarget"] == "#password-reset-dialog-region"
    assert 'error="Password too short"' in response.text
    assert "<dialog" in response.text
    assert 'value="test_user1"' in response.text
    assert 'value="test_user2"' in response.text
    assert permissions_spy.call_count == 1


def test_password_reset_differing_reasons_stay_in_the_result_list(
    test_client: TestClient, rejecting_set_password: Callable[[str | Callable[[str], str]], MagicMock]
):
    """Reasons that differ per user are about the users, not the password."""
    rejecting_set_password(lambda identifier: f"rejected {identifier}")
    response = _post_reset(test_client, ["test_user1", "test_user2"], "new-password")
    assert "HX-Retarget" not in response.headers
    assert "Rejected" in response.text
    assert "rejected test_user1" in response.text
    assert "rejected test_user2" in response.text


def test_password_reset_a_partial_success_stays_in_the_result_list(
    test_client: TestClient, patch_set_password: Callable[[dict[str, Exception]], MagicMock]
):
    """One success means the password worked, so the failure is that user's."""
    patch_set_password(
        {"test_user2": PasswordResetRejectedError(identifier="test_user2", message="Password too short")}
    )
    response = _post_reset(test_client, ["test_user1", "test_user2"], "new-password")
    assert "HX-Retarget" not in response.headers
    assert "1 of 2" in response.text
    assert "Password too short" in response.text


def test_password_reset_reports_an_account_that_cannot_be_forced_to_change_it(
    test_client: TestClient, patch_set_password: Callable[[dict[str, Exception]], MagicMock]
):
    """The password is left alone, so the account belongs in the failure list."""
    patch_set_password(
        {"test_user2": PasswordChangeOnNextLoginUnsupportedError(identifier="test_user2")}
    )
    response = _post_reset(test_client, ["test_user1", "test_user2"], change_on_next_login="on")
    assert "HX-Retarget" not in response.headers
    assert "1 of 2" in response.text
    assert 'variant="error"' in response.text
    assert 'data-target-id="test_user2"' in response.text
    assert "the password was left unchanged" in response.text


def test_password_reset_confirm_refuses_an_oversized_selection_as_a_toast(
    test_client: TestClient, mocker: MockerFixture
):
    """No dialog: nothing was resolved, so it would have nothing to state. The
    wording is the submit's, and no user is fetched to produce it."""
    get_user_mock = mocker.patch.object(FileUsersPersistenceAdapter, "get_user")
    _lower_the_reset_limit(mocker, 2)
    response = _post_confirm(test_client, ["test_user1", "test_user2", "test_user3"])
    assert response.status_code == 200
    assert response.headers["HX-Retarget"] == "#toast-region"
    assert response.headers["HX-Reswap"] == "beforeend"
    assert "Select at most 2 users at once" in response.text
    assert 'variant="error"' in response.text
    assert "<dialog" not in response.text
    get_user_mock.assert_not_called()


def test_password_reset_unknown_user_reports_not_found(test_client: TestClient):
    response = _post_reset(test_client, "NON_EXISTENT", "new-password")
    assert response.status_code == 200
    assert "0 of 1" in response.text
    assert 'variant="error"' in response.text


def test_password_reset_no_users_selected_shows_error(test_client: TestClient):
    response = test_client.post(
        f"{FRONTEND_PREFIX}/users/password-reset",
        data={"password": "new-password"},  # no user_id at all, so not _post_reset
    )
    assert response.status_code == 200
    assert 'variant="error"' in response.text
    assert "Password reset for" not in response.text
    assert "Select at least one user" in response.text


def test_password_reset_too_many_targets_is_refused(test_client: TestClient, mocker: MockerFixture):
    set_password_mock = mocker.patch.object(
        FileUsersPersistenceAdapter, "set_password", new_callable=mocker.AsyncMock
    )
    _lower_the_reset_limit(mocker, 2)
    response = _post_reset(test_client, ["test_user1", "test_user2", "test_user3"])
    assert response.status_code == 200
    assert 'variant="error"' in response.text
    assert "Select at most 2 users at once" in response.text
    set_password_mock.assert_not_called()


@pytest.mark.parametrize(
    "password",
    [pytest.param("", id="submitted-empty"), pytest.param(None, id="field-absent")],
)
def test_password_reset_without_a_password_is_refused(
    test_client: TestClient,
    patch_set_password: Callable[[dict[str, Exception]], MagicMock],
    password: str | None,
):
    """A browser that drops the field and one that sends it blank must read alike."""
    set_password_mock = patch_set_password({})
    response = _post_reset(test_client, "test_user1", password)
    assert response.status_code == 200
    assert 'variant="error"' in response.text
    assert "A new password is required" in response.text
    set_password_mock.assert_not_called()


def test_changing_a_filter_starts_a_fresh_selection(test_client: TestClient):
    """A new filter is a new selection: the filter form does not send the ticked ids,
    and a request naming them anyway gets a list with nothing selected.

    A group is named because the table only lists once one is chosen."""
    body = _users_page(
        test_client,
        "en",
        school="school1",
        group="school_class:1a",
        user_id=["user1", "elsewhere"],
    )
    filter_form, selection_form = body.split('id="selection-form"', 1)
    # The role filter sits in the selection form, but a GET sends no enclosing form.
    # The school cascade takes the role alone, to preselect all groups with one.
    assert re.findall(r'hx-include="([^"]*)"', filter_form) == [
        "#role-filter, #user-search",
        "#role-filter",
    ]
    # Nor does the column menu's, which narrows the listed table like the search box.
    assert re.findall(r'hx-include="([^"]*)"', selection_form) == [
        "#listed-filter",
        "#filter-form > form, #user-search",
        "#listed-filter, #user-search",
    ]
    rows = selection_form[selection_form.index("<u-tbody") : selection_form.index("</u-tbody>")]
    assert "checked" not in rows
    assert '<input type="hidden" name="user_id"' not in selection_form


def test_the_selection_form_carries_no_school(test_client: TestClient):
    """The selection is resolved by name in one search, so the school it was made in
    is no longer part of the request - and it never was safe as a form field, because
    the filter form includes this one and its own `school` would win."""
    body = test_client.get(f"{FRONTEND_PREFIX}/users", params={"school": "school1"}).text
    selection_form = body[body.index('id="selection-form"') :]
    assert 'name="school"' not in selection_form
    assert '"school"' not in selection_form


def test_only_the_posting_form_sends_the_csrf_token(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    """The filter form only ever GETs, and htmx inherits hx-headers, so declaring the
    token any higher would attach it to every safe request on the page."""
    override_auth(_CsrfIssuingAuth())
    body = test_client.get(f"{FRONTEND_PREFIX}/users", params={"school": "school1"}).text
    filter_form, selection_form = body.split('id="selection-form"', 1)
    assert f'{{"X-CSRF-Token": "{_CsrfIssuingAuth.TOKEN}"}}' in selection_form
    assert "hx-headers" not in filter_form


def _selection_form(body: str) -> str:
    return body[body.index('id="selection-form"') :]


def _results_heading(test_client: TestClient, **params: str) -> str:
    form = _selection_form(_users_page(test_client, "en", **params))
    start = form.index("<strong")
    return form[start : form.index("</strong>", start)]


def test_the_results_heading_names_the_school(test_client: TestClient):
    assert "School 1" in _results_heading(test_client, school="school1")


@pytest.mark.parametrize("group,expected", [("school_class:1a", "1a"), ("work_group:w1a", "w1a")])
def test_the_results_heading_appends_the_picked_group(
    test_client: TestClient, group: str, expected: str
):
    heading = _results_heading(test_client, school="school1", group=group)
    assert "School 1" in heading
    assert "›" in heading
    assert expected in heading


def test_the_results_heading_keeps_the_group_on_a_filter_change(test_client: TestClient):
    """A results-only request builds no group control, so a heading taking the
    label off one would drop the group the click just picked."""
    response = cast(
        httpx.Response,
        test_client.get(
            f"{FRONTEND_PREFIX}/users",
            params={"school": "school1", "group": "school_class:1a"},
            headers={"HX-Request": "true", "HX-Target": "results-region"},
        ),
    )
    body = response.text
    start = body.index("<strong")
    heading = body[start : body.index("</strong>", start)]
    assert "School 1" in heading
    assert "1a" in heading


def test_the_results_heading_drops_the_all_groups_filter(test_client: TestClient):
    assert "›" not in _results_heading(test_client, school="school1", group="all")


def test_the_results_card_has_no_heading_without_a_school(test_client: TestClient):
    assert "<strong" not in _selection_form(_users_page(test_client, "en"))


def test_users_list_pushed_url_keeps_the_group_filter(test_client: TestClient):
    response = test_client.get(
        f"{FRONTEND_PREFIX}/users", params={"school": "school1", "group": "school_class:1a"}
    )
    assert response.headers["HX-Push-Url"] == (
        f"{FRONTEND_PREFIX}/users?school=school1&group=school_class%3A1a"
    )


def test_users_list_reads_each_school_once_per_request(test_client: TestClient, mocker: MockerFixture):
    """The sidebar and the table both need the school list; the request-scoped
    cache in the DI layer is what stops it being fetched twice. The table shows
    no groups, so the sidebar's reads are the only group reads.
    """
    schools_spy = mocker.spy(FileSchoolsPersistenceAdapter, "get_schools")
    all_classes_spy = mocker.spy(FileSchoolClassesPersistenceAdapter, "get_school_classes")
    all_work_groups_spy = mocker.spy(FileWorkGroupsPersistenceAdapter, "get_work_groups")
    classes_spy = mocker.spy(FileSchoolClassesPersistenceAdapter, "get_school_classes_by_name")
    work_groups_spy = mocker.spy(FileWorkGroupsPersistenceAdapter, "get_work_groups_by_name")

    response = test_client.get(f"{FRONTEND_PREFIX}/users", params={"school": "school2", "group": "all"})
    assert response.status_code == 200

    # The school list is needed for the filter and to name each user's schools.
    assert schools_spy.call_count == 1
    # Once each for the sidebar, and only for the selected school.
    # ``args[0]`` is the adapter instance - these spy on the class.
    assert [call.args[1] for call in all_classes_spy.call_args_list] == ["school2"]
    assert [call.args[1] for call in all_work_groups_spy.call_args_list] == ["school2"]
    classes_spy.assert_not_called()
    work_groups_spy.assert_not_called()


def test_password_reset_confirm_renders_the_dialog(test_client: TestClient):
    response = _post_confirm(test_client, ["test_user1", "test_user2"])
    assert response.status_code == 200
    body = response.text
    assert re.search(r'<dialog\s+id="password-reset-dialog"', body)
    assert "following 2 accounts" in body
    assert '<input type="hidden" name="user_id" value="test_user1" />' in body
    assert '<input type="hidden" name="user_id" value="test_user2" />' in body
    # new-password so the browser cannot offer the actor's own credentials.
    assert 'autocomplete="new-password"' in body


def test_render_puts_the_sessions_csrf_token_in_the_dialog(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    """The token comes from render(), so a form only has to name {{ csrf_token }}."""
    override_auth(_CsrfIssuingAuth())
    response = _post_confirm(test_client, "test_user1")
    assert f'{{"X-CSRF-Token": "{_CsrfIssuingAuth.TOKEN}"}}' in response.text


def test_password_reset_confirm_does_not_promise_a_list_it_will_not_render(
    test_client: TestClient, mocker: MockerFixture
):
    """Above PASSWORD_RESET_NAMED_LIMIT no names are rendered, so the sentence must
    not end on a colon - between that limit and the bulk threshold nothing follows it."""
    mocker.patch("ucsschool_accounts.presentation.PASSWORD_RESET_NAMED_LIMIT", 1)
    response = _post_confirm(test_client, ["test_user1", "test_user2"])
    body = response.text
    assert "will be set for 2 accounts." in body
    assert "the following" not in body


def test_password_reset_confirm_warns_about_a_role_spanning_selection(test_client: TestClient):
    """test_user1 is a teacher, test_user4 a school admin - disjoint roles."""
    response = _post_confirm(test_client, ["test_user1", "test_user4"])
    body = response.text
    assert "Several roles in one selection" in body


@pytest.mark.parametrize("supported", [True, False])
def test_password_reset_confirm_offers_change_on_next_login_only_when_supported(
    test_client: TestClient, mocker: MockerFixture, supported: bool
):
    """Kelvin 422s an unmapped udm_property, which would fail the reset itself."""
    mocker.patch.object(
        FileUsersPersistenceAdapter,
        "supports_password_change_on_next_login",
        return_value=supported,
    )
    response = _post_confirm(test_client, ["test_user1"])
    assert ('name="change_on_next_login"' in response.text) is supported


def test_password_reset_forwards_change_on_next_login(test_client: TestClient, mocker: MockerFixture):
    set_password = mocker.patch.object(FileUsersPersistenceAdapter, "set_password")
    _post_reset(test_client, ["test_user1"], change_on_next_login="on")
    set_password.assert_awaited_once_with("test_user1", "new-password", True)


def test_password_reset_without_the_box_ticked_does_not_force_a_change(
    test_client: TestClient, mocker: MockerFixture
):
    set_password = mocker.patch.object(FileUsersPersistenceAdapter, "set_password")
    _post_reset(test_client, ["test_user1"], "new-password")
    set_password.assert_awaited_once_with("test_user1", "new-password", False)


def test_password_reset_confirm_reports_accounts_it_may_not_reset(
    test_client: TestClient, mocker: MockerFixture
):
    mocker.patch.object(
        FilePermissionsAdapter,
        "get_permissions",
        return_value={"test_user1": [Permission.write_password]},
    )
    response = _post_confirm(test_client, ["test_user1", "test_user2"])
    assert "not yours to reset" in response.text


def test_password_reset_confirm_with_nothing_resettable_offers_only_a_close(
    test_client: TestClient, mocker: MockerFixture
):
    mocker.patch.object(FilePermissionsAdapter, "get_permissions", return_value={})
    response = _post_confirm(test_client, "test_user1")
    body = response.text
    assert "None of the selected accounts" in body
    assert 'name="password"' not in body


def _post_export(
    test_client: TestClient, user_id: str | list[str], **extra: str | list[str]
) -> httpx.Response:
    return _post_selection(test_client, "/users/export", user_id, **extra)


def test_export_answers_with_the_selection_as_a_csv_file(test_client: TestClient):
    response = _post_export(test_client, ["test_user2", "test_user1"])
    assert response.status_code == 200
    assert response.headers["Content-Type"] == "text/csv; charset=utf-16"
    assert re.fullmatch(
        r'attachment; filename="users_\d{4}-\d\d-\d\d_\d\d_\d\d_\d\d\.csv"',
        response.headers["Content-Disposition"],
    )
    assert response.headers["Cache-Control"] == "no-store"
    expected = (
        "Firstname\tLastname\tUsername\r\n"
        "firstname2\tlastname2\tfirstname2.lastname2\r\n"
        "firstname\tlastname\tfirstname.lastname\r\n"
    )
    assert response.content == codecs.BOM_UTF16_LE + expected.encode("utf-16-le")


def test_export_takes_the_csrf_token_from_its_header(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    override_auth(_CsrfCheckingAuth())
    response = cast(
        httpx.Response,
        test_client.post(  # pyright: ignore[reportUnknownMemberType]
            f"{FRONTEND_PREFIX}/users/export",
            data={"user_id": "test_user1"},
            headers={"X-CSRF-Token": _CsrfCheckingAuth.TOKEN},
        ),
    )
    assert response.status_code == 200
    assert response.headers["Content-Disposition"].startswith("attachment")


def test_a_refused_export_is_a_toast(
    test_client: TestClient, override_auth: Callable[[FastAPIAuthenticationPort], None]
):
    """``saveExport()`` finds no file in it and lets htmx swap it like any other error."""
    override_auth(_CsrfRejectAuth())
    response = cast(
        httpx.Response,
        test_client.post(  # pyright: ignore[reportUnknownMemberType]
            f"{FRONTEND_PREFIX}/users/export",
            data={"user_id": "test_user1"},
            headers={"HX-Request": "true"},
        ),
    )
    assert response.headers["HX-Retarget"] == "#toast-region"
    assert "Content-Disposition" not in response.headers
    assert "Please reload the page and try again." in response.text


def test_the_export_button_posts_through_htmx(test_client: TestClient):
    """Inside the selection form, whose hx-headers carry the CSRF token."""
    body = _users_page(test_client, "en", school="school1")
    button = body[body.index('id="export-csv"') :]
    button = button[: button.index(">")]
    assert f'hx-post="{FRONTEND_PREFIX}/users/export"' in button
    assert 'hx-swap="none"' in button
    assert "responseType = 'arraybuffer'" in button
    form_start = body.index('id="selection-form"')
    assert form_start < body.index('id="export-csv"') < body.index("</u-form>", form_start)


def test_export_names_the_file_after_the_listed_filter(test_client: TestClient):
    """The group is named by its id alone, whatever its kind. A role filter is not named."""
    response = _post_export(
        test_client, "test_user1", school="test_school1", group="school_class:1a", role="student"
    )
    assert re.fullmatch(
        r'attachment; filename="test_school1_1a_\d{4}-\d\d-\d\d_\d\d_\d\d_\d\d\.csv"',
        response.headers["Content-Disposition"],
    )


def test_export_names_the_file_with_the_browsers_local_time(test_client: TestClient):
    """The file is named with the ``local_time`` the browser sends."""
    response = _post_export(test_client, "test_user1", local_time="2026-10-27T14:30:05")
    assert response.headers["Content-Disposition"] == (
        'attachment; filename="users_2026-10-27_14_30_05.csv"'
    )


@pytest.mark.parametrize("local_time", ["", "yesterday", "2026-10-27T14:30:05+01:00"])
def test_export_falls_back_to_the_servers_time(test_client: TestClient, local_time: str):
    """It only names the file: an old page or a hand-made request still gets its export."""
    response = _post_export(test_client, "test_user1", local_time=local_time)
    assert response.status_code == 200
    assert re.fullmatch(
        r'attachment; filename="users_\d{4}-\d\d-\d\d_\d\d_\d\d_\d\d\.csv"',
        response.headers["Content-Disposition"],
    )


def test_export_leaves_out_a_user_the_actor_cannot_see(test_client: TestClient, mocker: MockerFixture):
    mocker.patch.object(
        FilePermissionsAdapter,
        "get_permissions",
        return_value={"test_user1": [Permission.read_last_name]},
    )
    response = _post_export(test_client, ["test_user1", "test_user2"])
    rows = response.content.decode("utf-16").splitlines()
    assert rows == ["Firstname\tLastname\tUsername", "\tlastname\tfirstname.lastname"]


# More ids than Starlette's default form limit of 1000 fields.
_A_WHOLE_SCHOOL = [f"no-such-user-{i}" for i in range(1500)]


def test_export_takes_more_than_a_thousand_users(test_client: TestClient):
    """With nothing ticked, the export sends one id per listed user."""
    response = _post_export(test_client, ["test_user1", *_A_WHOLE_SCHOOL])
    assert response.status_code == 200
    rows = response.content.decode("utf-16").splitlines()
    assert rows[1:] == ["firstname\tlastname\tfirstname.lastname"]


def test_password_reset_confirm_names_the_ceiling_above_a_thousand_users(test_client: TestClient):
    """A selection above Starlette's 1000-field limit is read and gets the ceiling's message."""
    response = _post_confirm(test_client, _A_WHOLE_SCHOOL)
    assert response.status_code == 200
    assert "Select at most 200 users at once" in response.text


def test_a_form_beyond_the_field_limit_is_refused_as_html(
    test_client: TestClient, mocker: MockerFixture
):
    """Starlette answers its own limit with JSON, which the frame would show raw."""
    mocker.patch.object(routes, "FORM_MAX_FIELDS", 2)
    response = _post_export(test_client, ["test_user1", "test_user2", "test_user3"])
    assert response.status_code == 422
    assert response.headers["Content-Type"].startswith("text/html")
    assert "Invalid request." in response.text


def test_a_user_the_actor_may_not_reset_can_still_be_selected(
    test_client: TestClient, mocker: MockerFixture
):
    """Selecting is for the export too, which needs nothing beyond seeing the user."""
    get_permissions = FilePermissionsAdapter.get_permissions

    async def _no_resets(
        self: FilePermissionsAdapter, actor: User, targets: list[Target]
    ) -> dict[str, list[Permission]]:
        granted = await get_permissions(self, actor, targets)
        return {
            key: [p for p in value if p != Permission.write_password] for key, value in granted.items()
        }

    mocker.patch.object(FilePermissionsAdapter, "get_permissions", _no_resets)
    body = _users_page(test_client, "en", school="test_school1", group="all")
    checkbox = _checkbox(body, "test_user1")
    assert "data-resettable" not in checkbox
    # The reset button's tooltip and its popup name the row by them.
    assert 'data-label="firstname lastname"' in checkbox
    assert 'data-username="firstname.lastname"' in checkbox
    assert _DENIED_INDICATOR in _selection_cell(body, "test_user1")


def test_a_user_the_actor_may_reset_is_marked_resettable(test_client: TestClient):
    """The page keeps the reset button off while a ticked row lacks the mark."""
    body = _users_page(test_client, "en", school="test_school1", group="all")
    checkbox = _checkbox(body, "test_user1")
    assert "data-resettable" in checkbox
    assert "data-label" not in checkbox
    assert "data-username" not in checkbox
    assert _DENIED_INDICATOR not in _selection_cell(body, "test_user1")


def test_the_denied_popup_names_as_many_users_as_the_reset_dialog(test_client: TestClient):
    """Above the reset dialog's limit the popup gives only the count, as that dialog does."""
    body = _users_page(test_client, "en", school="test_school1", group="all")
    popup = body[body.index('id="password-reset-denied-dialog"') : body.index("</dialog>")]
    assert f'x-if="denied.length > 0 && denied.length <= {PASSWORD_RESET_NAMED_LIMIT}"' in popup
    assert f'x-if="denied.length > {PASSWORD_RESET_NAMED_LIMIT}"' in popup
    assert 'x-text="user.username"' in popup


_DENIED_INDICATOR = 'aria-label="You are not allowed to reset this user&#39;s password."'


def _selection_cell(body: str, user_id: str) -> str:
    """The rest of the cell that holds a row's checkbox, where its indicators sit."""
    start = body.index(f'id="select-{user_id}"')
    return body[start : body.index("</u-td>", start)]


def _checkbox(body: str, user_id: str) -> str:
    match = re.search(rf'<u-checkbox\s+id="select-{re.escape(user_id)}"[^>]*>', body)
    assert match, f"no checkbox for {user_id}"
    return match.group(0)


def test_a_kelvin_failure_becomes_a_toast_for_htmx(test_client: TestClient, mocker: MockerFixture):
    """htmx swaps nothing on a 5xx, so an unhandled backend failure shows the user nothing."""
    mocker.patch.object(
        FileUsersPersistenceAdapter, "get_users", side_effect=KelvinAPIUnavailableError()
    )
    response = test_client.get(
        f"{FRONTEND_PREFIX}/users",
        params={"school": "school1", "group": "school_class:1a"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    assert response.headers["HX-Retarget"] == "#toast-region"
    # Without this the filter form's hx-select="#results-region" picks nothing out of the
    # toast fragment and htmx swaps an empty string over the toast region.
    assert response.headers["HX-Reselect"] == "unset"
    assert "currently unavailable" in response.text


def test_a_kelvin_failure_becomes_a_message_page_without_htmx(
    test_client: TestClient, mocker: MockerFixture
):
    mocker.patch.object(
        FileUsersPersistenceAdapter, "get_users", side_effect=KelvinAPIUnavailableError()
    )
    response = cast(
        httpx.Response,
        test_client.get(  # pyright: ignore[reportUnknownMemberType]
            f"{FRONTEND_PREFIX}/users", params={"school": "school1", "group": "school_class:1a"}
        ),
    )
    assert response.status_code == 502
    assert "currently unavailable" in response.text


def test_the_user_page_loads_its_filter_and_its_table_together(
    test_client: TestClient, mocker: MockerFixture
):
    """Each is a whole-school read and neither needs the other's result, so the
    page used to cost their sum."""
    order: list[str] = []
    real_filters = business_logic.get_group_filters
    real_users = business_logic.get_users

    async def _filters(*args: Any, **kwargs: Any):
        order.append("filters:start")
        result = await real_filters(*args, **kwargs)
        order.append("filters:end")
        return result

    async def _users(*args: Any, **kwargs: Any):
        order.append("users:start")
        result = await real_users(*args, **kwargs)
        order.append("users:end")
        return result

    mocker.patch.object(business_logic, "get_group_filters", _filters)
    mocker.patch.object(business_logic, "get_users", _users)

    response = test_client.get(f"{FRONTEND_PREFIX}/users?school=school1&group=all")

    assert response.status_code == 200
    assert order.index("users:start") < order.index("filters:end")


def test_a_filter_change_renders_only_the_results_region(test_client: TestClient, mocker: MockerFixture):
    """htmx keeps only #results-region of this route's response, so building the
    group control for one is work thrown away - and it is the page's slowest."""
    all_classes_spy = mocker.spy(FileSchoolClassesPersistenceAdapter, "get_school_classes")
    all_work_groups_spy = mocker.spy(FileWorkGroupsPersistenceAdapter, "get_work_groups")

    response = test_client.get(
        f"{FRONTEND_PREFIX}/users",
        params={"school": "school1", "group": "school_class:1a"},
        headers={"HX-Request": "true", "HX-Target": "results-region"},
    )

    assert response.status_code == 200
    body = response.text
    assert body.lstrip().startswith('<u-vstack id="results-region"')
    assert "<html" not in body
    assert "<u-list-select" not in body
    # The rows are there; the control they were filtered by is not rebuilt.
    assert "max.muster" in body
    assert all_classes_spy.call_count == 0
    assert all_work_groups_spy.call_count == 0
    assert response.headers["HX-Push-Url"] == (
        f"{FRONTEND_PREFIX}/users?school=school1&group=school_class%3A1a"
    )


@pytest.mark.parametrize("htmx_headers", [{}, {"HX-Request": "true", "HX-Target": "results-region"}])
def test_the_list_says_it_varies_by_the_htmx_target(
    test_client: TestClient, htmx_headers: dict[str, str]
):
    """A filter change pushes the URL it got a fragment for, so a cache keyed by
    the URL alone would hand that fragment back as the page."""
    response = test_client.get(
        f"{FRONTEND_PREFIX}/users",
        params={"school": "school1", "group": "school_class:1a"},
        headers=htmx_headers,
    )

    assert {"hx-request", "hx-target"} <= {
        value.strip().lower() for value in response.headers["Vary"].split(",")
    }


@pytest.mark.parametrize("params", [{}, {"school": "school1", "group": "all"}])
def test_the_list_says_it_varies_by_the_kept_columns(test_client: TestClient, params: dict[str, str]):
    """After an Apply the same URL renders other columns, so an answer cached
    before it is not one to show again."""
    response = _users_response(test_client, None, **params)
    assert "cookie" in {value.strip().lower() for value in response.headers["Vary"].split(",")}


def test_a_filter_change_still_rejects_a_group_the_school_lacks(
    test_client: TestClient, mocker: MockerFixture
):
    """Without the control to check against, the group is confirmed by name -
    one lookup, against the whole-school read a full page load would do."""
    by_name_spy = mocker.spy(FileSchoolClassesPersistenceAdapter, "get_school_classes_by_name")

    response = test_client.get(
        f"{FRONTEND_PREFIX}/users",
        params={"school": "school1", "group": "school_class:3c"},  # belongs to another school
        headers={"HX-Request": "true", "HX-Target": "results-region"},
    )

    assert response.status_code == 200
    assert "Select a class or work group to list its users." in response.text
    assert ("school1", ["3c"]) in [call.args[1:] for call in by_name_spy.call_args_list]
    assert response.headers["HX-Push-Url"] == f"{FRONTEND_PREFIX}/users?school=school1"
