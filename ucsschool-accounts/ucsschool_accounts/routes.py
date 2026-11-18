# SPDX-FileCopyrightText: 2024-2026 Univention GmbH
# SPDX-License-Identifier: AGPL-3.0-only
"""UI router.

Serves the server-rendered HTML/HTMX UI. Handlers call ``business_logic.*`` and
render Jinja templates (full pages + HTMX fragments). There is no JSON API.

All routes require an authenticated session via the ``current_actor`` dependency,
except the interactive-login routes (login / callback / logout), which establish
or tear down that session.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Annotated, cast
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from loguru import logger
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.responses import RedirectResponse, Response

from . import business_logic, presentation
from .adapter_registry import port_dep
from .adapters.base import kelvin_session_scope
from .adapters.request_cache import (
    RequestCachedSchoolClassesAdapter,
    RequestCachedSchoolsAdapter,
    RequestCachedWorkGroupsAdapter,
)
from .constants import (
    AUTH_CALLBACK_PATH,
    AUTH_LOGGED_OUT_PATH,
    AUTH_LOGIN_PATH,
    AUTH_LOGOUT_PATH,
    CSRF_HEADER_NAME,
    FORM_MAX_FIELDS,
    FRONTEND_PREFIX,
    PASSWORD_RESET_NAMED_LIMIT,
    SESSION_COOKIE_PATH,
    SESSION_COOKIE_SECURE,
    TEMPLATES_DIR,
)
from .correlation_id import correlation_id_ctx_var
from .errors import PermissionsError
from .lang import _, get_lang
from .models import School, UsersGetRequest
from .ports import (
    FastAPIAuthenticationPort,
    PermissionsPort,
    SchoolClassesPersistencePort,
    SchoolsPersistencePort,
    UsersPersistencePort,
    WorkGroupsPersistencePort,
)


def _static_url(path: str) -> str:
    return f"{FRONTEND_PREFIX}/static/{path}"


templates = Jinja2Templates(directory=TEMPLATES_DIR)
# `env.globals` is typed against Jinja's default globals (range, dict, cycler, ...),
# so a type checker rejects new keys unless we widen the type here.
env_globals = cast("dict[str, object]", templates.env.globals)
# Build static asset URLs relative to the UI prefix (StaticFiles is mounted at
# ``{FRONTEND_PREFIX}/static`` in main.py).
env_globals["static"] = _static_url
# Expose the UI prefix so templates can build ``hx-*`` URLs to other routes.
env_globals["frontend_prefix"] = FRONTEND_PREFIX
# The all-groups sentinel is rendered as an option value, so templates need it too.
env_globals["all_groups_value"] = presentation.ALL_GROUPS
# The popup that names the rows a reset cannot reach does so client-side, and
# names as many as the server-rendered reset dialog does.
env_globals["password_reset_named_limit"] = PASSWORD_RESET_NAMED_LIMIT
env_globals["column_separator"] = presentation.COLUMN_SEPARATOR
# What a listing request swaps: the region on a filter change, its rows while
# typing. htmx names it in ``HX-Target``.
RESULTS_TARGET_IDS = frozenset({"results-region", "user-rows"})
# htmx names it in ``HX-Trigger`` when typing sent the request.
SEARCH_INPUT_ID = "user-search"
# htmx names it in ``HX-Trigger`` when a request changes only the table's columns,
# not which users it lists: the column picker, sent by the menu's Apply button.
COLUMNS_TRIGGER_IDS = frozenset({"column-picker"})
# Holds the columns picked in this browser. A cookie, not the browser's local
# storage: a page load sends it, so the first answer already has the right
# columns instead of a second request asking for them again.
# One cookie per preference, named ucsschool_accounts_pref_<name>: in a shared
# one, two requests changing different preferences at once would each write
# back the other's old value.
COLUMNS_COOKIE_NAME = "ucsschool_accounts_pref_columns"
COLUMNS_COOKIE_MAX_AGE = 365 * 24 * 60 * 60


async def kelvin_session(request: Request) -> AsyncIterator[None]:
    """Give every route one Kelvin session, closed when the response is done.

    Declared on the router so a new route cannot forget it, and so the adapters
    keep their own signatures - they read the scope rather than being handed it.
    """
    async with kelvin_session_scope(request_id=correlation_id_ctx_var.get(), language=get_lang(request)):
        yield


router = APIRouter(prefix=FRONTEND_PREFIX, dependencies=[Depends(kelvin_session)])

# Module-level dependency callables so tests can target them via
# ``app.dependency_overrides``.
auth_port = port_dep(FastAPIAuthenticationPort)
users_persistence = port_dep(UsersPersistencePort)
schools_persistence = port_dep(SchoolsPersistencePort)
school_classes_persistence = port_dep(SchoolClassesPersistencePort)
work_groups_persistence = port_dep(WorkGroupsPersistencePort)
permissions = port_dep(PermissionsPort)

AuthDep = Annotated[FastAPIAuthenticationPort, Depends(auth_port)]
UsersAdapterDep = Annotated[UsersPersistencePort, Depends(users_persistence)]
PermissionsAdapterDep = Annotated[PermissionsPort, Depends(permissions)]


# Async without an await: FastAPI hands a sync dependency to a threadpool, which
# is real overhead per request for a wrapper that only constructs an object.
#
# The three read-only lookups below are asked for the same school more than once
# per request (filter sidebar and table both need the group display names), so
# each handler gets a memoizing decorator instead of the raw adapter. FastAPI
# resolves a dependency once per request, which is what scopes the cache: every
# parameter of a handler shares one instance, and the next request starts empty.
async def cached_schools_persistence(  # NOSONAR(S7503)
    adapter: Annotated[SchoolsPersistencePort, Depends(schools_persistence)],
) -> SchoolsPersistencePort:
    return RequestCachedSchoolsAdapter(adapter)


async def cached_school_classes_persistence(  # NOSONAR(S7503)
    adapter: Annotated[SchoolClassesPersistencePort, Depends(school_classes_persistence)],
) -> SchoolClassesPersistencePort:
    return RequestCachedSchoolClassesAdapter(adapter)


async def cached_work_groups_persistence(  # NOSONAR(S7503)
    adapter: Annotated[WorkGroupsPersistencePort, Depends(work_groups_persistence)],
) -> WorkGroupsPersistencePort:
    return RequestCachedWorkGroupsAdapter(adapter)


SchoolsAdapterDep = Annotated[SchoolsPersistencePort, Depends(cached_schools_persistence)]
SchoolClassesAdapterDep = Annotated[
    SchoolClassesPersistencePort, Depends(cached_school_classes_persistence)
]
WorkGroupsAdapterDep = Annotated[WorkGroupsPersistencePort, Depends(cached_work_groups_persistence)]


async def current_actor(request: Request, auth: AuthDep) -> str:
    """Resolve the authenticated actor id, or raise ``NotAuthenticatedError``."""
    actor = await auth.get_authenticated_id(request)
    request.state.actor_id = actor
    request.state.actor_name = await auth.get_display_name(request) or actor
    return actor


ActorDep = Annotated[str, Depends(current_actor)]


async def verified_csrf(request: Request, auth: AuthDep) -> None:
    """Reject an unsafe htmx request whose CSRF token header is missing or wrong."""
    if not await auth.check_csrf(request, request.headers.get(CSRF_HEADER_NAME)):
        raise PermissionsError(
            _(
                "Invalid or missing security token. Please reload the page and try again.",
                lang=get_lang(request),
            )
        )


CsrfDep = Annotated[None, Depends(verified_csrf)]


async def read_form(request: Request) -> FormData:
    """The submitted form, with room for one field per user of a whole school.

    Every read goes through here: Starlette parses the form once, on the first
    call, with that call's limit, and hands later calls the same result.
    """
    try:
        return await request.form(max_fields=FORM_MAX_FIELDS)
    except HTTPException as exc:
        # Starlette's own 400 would answer with JSON; this one gets the HTML treatment.
        raise RequestValidationError([{"type": "form", "msg": exc.detail}]) from exc


def selected_ids(form: FormData) -> list[str]:
    """The user ids the selection form submitted."""
    return [str(value) for value in form.getlist("user_id")]


def render_static(request: Request, name: str, **context: object) -> HTMLResponse:
    """Render chrome that carries no form: the error toast and message page.

    Issues no CSRF token on purpose: the exception handlers use this, and some
    fire *because* authentication is unusable.
    """
    lang = get_lang(request)
    context.setdefault("lang", lang)
    context.setdefault("actor_name", getattr(request.state, "actor_name", ""))
    context["_"] = partial(_, lang=lang)
    return templates.TemplateResponse(request, name, context)


async def render(
    request: Request, name: str, auth: FastAPIAuthenticationPort, **context: object
) -> HTMLResponse:
    """Render ``name`` with the request's language, translation helper and CSRF token bound.

    Templates get ``{{ _("text") }}``, ``{{ lang }}`` and ``{{ csrf_token }}``.
    The token is issued here, not per route; ``render_static`` is the token-less path.
    """
    context.setdefault("csrf_token", await auth.issue_csrf_token(request))
    return render_static(request, name, **context)


@router.get(AUTH_LOGIN_PATH)
async def login(
    request: Request,
    auth: AuthDep,
    next: str = "",
) -> Response:
    """Begin the interactive login: redirect to Keycloak (auth code + PKCE)."""
    return await auth.login_redirect(request, next)


@router.get(AUTH_CALLBACK_PATH)
async def auth_callback(request: Request, auth: AuthDep) -> Response:
    """Handle the Keycloak redirect: create the session and set the cookie."""
    return await auth.complete_login(request)


# POST-only: `SameSite=lax` still sends the cookie on a top-level GET navigation, so a
# cross-site link or a prefetcher could otherwise end the session.
@router.post(AUTH_LOGOUT_PATH)
async def logout(request: Request, auth: AuthDep) -> Response:
    """End the local session and redirect into Keycloak's RP-initiated logout."""
    return await auth.logout(request)


@router.get(AUTH_LOGGED_OUT_PATH, response_class=HTMLResponse)
def logged_out(request: Request) -> HTMLResponse:
    """Confirm the logout where it happened, which is inside the portal frame when embedded."""
    return render_static(request, "pages/logged_out.html")


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def shell(_request: Request, _actor: ActorDep) -> Response:
    """Land on the user list (requires an authenticated session)."""
    return RedirectResponse(f"{FRONTEND_PREFIX}/users", status_code=303)


@router.get("/users", response_class=HTMLResponse)
async def users_list(
    request: Request,
    actor: ActorDep,
    users_adapter: UsersAdapterDep,
    schools_adapter: SchoolsAdapterDep,
    school_classes_adapter: SchoolClassesAdapterDep,
    work_groups_adapter: WorkGroupsAdapterDep,
    permissions_adapter: PermissionsAdapterDep,
    auth: AuthDep,
    school: str | None = None,
    group: str | None = None,
    role: str | None = None,
    q: str | None = None,
    columns: str | None = None,
) -> HTMLResponse:
    """Render the list view, empty or with ``school``/``group``/``role``/``q``.

    ``group`` is a combined ``kind:id`` value because both datasets share one
    single-select control. ``q`` narrows what the group lists to the users
    whose shown names hold every one of its words.

    ``columns`` is the table's columns, sent only by the column menu's Apply.
    Every other request gets the columns this browser kept in its cookie, or
    the defaults. They are not part of the URL, so a shared link shows the
    receiver's own columns.
    """
    lang = get_lang(request)
    kept_columns = request.cookies.get(COLUMNS_COOKIE_NAME)
    role = presentation.role_filter_value(role)
    roles = presentation.build_role_options(lang, role)
    search = presentation.search_query(q)
    schools = await business_logic.get_schools(
        schools_adapter, permissions_adapter, users_adapter, actor, lang
    )
    # Not asked any earlier: the adapter learns whether the backend exposes the
    # flag from the users it has read, and get_schools() above is the first call
    # to read one, the actor.
    shown = presentation.column_selection(
        kept_columns if columns is None else columns,
        users_adapter.supports_password_change_on_next_login(),
    )
    if school is None and len(schools.schools) == 1:
        # With one school there is nothing to choose, and an empty page that waits
        # for the obvious click is only a detour. Nothing is listed yet: that still
        # takes a group, or a role, as it does after the click.
        school = schools.schools[0].id
        logger.debug("Selected the only school the actor can filter by.", school=school)
    school_options = presentation.build_school_options(schools, selected=school or "")
    selected_school = next((sch for sch in schools.schools if sch.id == school), None)

    if school is None:
        response = await render(
            request,
            "pages/user_list.html",
            auth,
            schools=school_options,
            selected_school=None,
            selected_group="",
            group_sections=[],
            query="",
            roles=roles,
            columns=presentation.build_column_options(lang, shown),
            shown_columns=shown.value,
            search_query=search,
            view=_list_view(None, lang, known_school=False, selected_school=None, columns=shown),
        )
        _set_history(request, response, _push_url(None, "", role, search))
        _keep_columns(response, kept_columns, shown)
        return response

    # htmx asks this route for the whole page and keeps only #results-region
    # (`hx-select`), so a filter change rebuilt the group control - every class
    # and work group of the school, the most expensive thing on the page - and
    # threw it away. Answer such a request with the region it actually takes.
    listing = _Listing(
        users=users_adapter,
        schools=schools_adapter,
        school_classes=school_classes_adapter,
        work_groups=work_groups_adapter,
        permissions=permissions_adapter,
        actor=actor,
        school=school,
        role=role,
        lang=lang,
        known_school=any(option.value == school for option in school_options),
        results_only=(
            request.headers.get("HX-Request") == "true"
            and request.headers.get("HX-Target") in RESULTS_TARGET_IDS
        ),
    )
    # Listing a whole school is a choice, not the default. Nothing selected means
    # nothing is listed: a school of thousands takes seconds to fetch and seconds
    # more to render, and the bulk reset it feeds refuses more than
    # PASSWORD_RESET_MAX_TARGETS anyway, so nobody should wait for one they did
    # not ask for.
    selection = _GroupSelection.from_value(group)
    if role and not selection.lists_users:
        # A role is a choice too: it says who to list but not where, so it reads
        # as every group of the school rather than as nothing selected.
        logger.debug("Selected every group of the school for a role filter.", school=school, role=role)
        selection = _GroupSelection(all_groups=True)
    group_sections, data, selection = await _resolve_listing(listing, selection)
    group_label = await listing.group_label(selection)
    response = await render(
        request,
        "fragments/results_region.html" if listing.results_only else "pages/user_list.html",
        auth,
        schools=school_options,
        selected_school=school,
        selected_group=selection.value,
        group_sections=group_sections,
        query="",
        roles=roles,
        columns=presentation.build_column_options(lang, shown),
        shown_columns=shown.value,
        search_query=search,
        view=_list_view(data, lang, listing.known_school, selected_school, group_label, search, shown),
    )
    _set_history(request, response, _push_url(school, selection.value, role, search))
    # One URL, two bodies. A browser going back to a pushed URL may otherwise
    # show the fragment it cached for it as the whole page.
    response.headers.add_vary_header("HX-Request, HX-Target")
    _keep_columns(response, kept_columns, shown)
    return response


@dataclass(frozen=True)
class _GroupSelection:
    """What the request asked the table to list, once the group value is read.

    Three states, not two: no selection lists nobody, ``all_groups`` lists the
    whole school, and a kind/id pair lists one group. The URL tells them apart,
    so a reload and a shared link land where the click did.
    """

    kind: str = ""
    item_id: str = ""
    all_groups: bool = False

    @classmethod
    def from_value(cls, value: str | None) -> _GroupSelection:
        kind, item_id = presentation.split_group_value(value)
        return cls(kind, item_id, (value or "") == presentation.ALL_GROUPS)

    @property
    def lists_users(self) -> bool:
        return bool(self.kind) or self.all_groups

    @property
    def school_classes(self) -> list[str]:
        return [self.item_id] if self.kind == presentation.SCHOOL_CLASS_KIND else []

    @property
    def work_groups(self) -> list[str]:
        return [self.item_id] if self.kind == presentation.WORK_GROUP_KIND else []

    @property
    def value(self) -> str:
        """The control's value, and the ``group`` of the pushed URL."""
        if self.kind:
            return f"{self.kind}:{self.item_id}"
        return presentation.ALL_GROUPS if self.all_groups else ""


@dataclass(frozen=True)
class _Listing:
    """One request's view of a school, and what it is allowed to skip.

    The handler is left with reading the request and rendering the answer; the
    three reads behind a listing are their own thing, and they need most of the
    same arguments, so they travel together rather than as a parameter list.
    """

    users: UsersPersistencePort
    schools: SchoolsPersistencePort
    school_classes: SchoolClassesPersistencePort
    work_groups: WorkGroupsPersistencePort
    permissions: PermissionsPort
    actor: str
    school: str
    role: str
    lang: str
    # A deep link can outlive its school. Nothing is read for one the domain no
    # longer has (the file adapter raises on an unknown id).
    known_school: bool
    # htmx keeps only #results-region of the response, or only its rows, so the
    # filter control it would discard is not built.
    results_only: bool

    async def group_sections(self, selection: _GroupSelection) -> list[presentation.OptionGroup]:
        if not self.known_school:
            logger.debug(
                "Requested a school the actor cannot filter by; rendering it without group filters.",
                actor_id=self.actor,
                school=self.school,
            )
            return []
        if self.results_only:
            return []
        return await _group_sections(
            self.school_classes,
            self.work_groups,
            self.permissions,
            self.users,
            self.actor,
            self.school,
            self.lang,
            selected=selection.value if selection.kind else "",
        )

    def users_of(self, selection: _GroupSelection) -> Awaitable[presentation.UserListData | None]:
        return business_logic.get_users(
            self.users,
            self.schools,
            self.permissions,
            self.actor,
            UsersGetRequest(
                school=self.school,
                school_classes=selection.school_classes,
                work_groups=selection.work_groups,
                role=self.role,
            ),
            self.lang,
        )

    async def holds(self, selection: _GroupSelection, data: presentation.UserListData) -> bool:
        """Whether the school still holds the selected group.

        A deep link outlives the group it names, and for a moment after a school
        change the results request still carries the previous school's
        selection. A group that listed somebody plainly holds, so only an empty
        result has to ask - and that read is the same group the listing just
        fetched for its members. Asked by name, so it is one lookup when this
        request builds no control, and nothing at all when it does - the
        whole-school read the control needs already answers it.
        """
        if not self.known_school:
            return False
        if data.users:
            return True
        names = [selection.item_id]
        if selection.kind == presentation.SCHOOL_CLASS_KIND:
            return bool(await self.school_classes.get_school_classes_by_name(self.school, names))
        return bool(await self.work_groups.get_work_groups_by_name(self.school, names))

    async def group_label(self, selection: _GroupSelection) -> str:
        """The display name of the selected group, for the results heading.

        Read by name, not off the filter control: a results-only request never
        builds one, and where one is built the whole-school read behind it has
        already answered this.
        """
        if not self.known_school or not selection.kind:
            return ""
        names = [selection.item_id]
        groups = (
            await self.school_classes.get_school_classes_by_name(self.school, names)
            if selection.kind == presentation.SCHOOL_CLASS_KIND
            else await self.work_groups.get_work_groups_by_name(self.school, names)
        )
        return groups[0].display_name if groups else ""


async def _resolve_listing(
    listing: _Listing, selection: _GroupSelection
) -> tuple[list[presentation.OptionGroup], presentation.UserListData | None, _GroupSelection]:
    """The filter control, the table's data and the selection that survived.

    None of the three reads needs another's result, and each is a read of its
    own, so the page cost their sum while they ran in turn. Where they read the
    same thing the request caches collapse it.
    """
    if not selection.lists_users:
        return await listing.group_sections(selection), None, selection
    # Started first so it runs alongside the listing; the listing is awaited
    # first because whether the group holds is read off what it returned.
    sections = asyncio.create_task(listing.group_sections(selection))
    try:
        data = await listing.users_of(selection)
        held = data is not None and (not selection.kind or await listing.holds(selection, data))
    except BaseException:
        await _abandon(sections)
        raise
    if held:
        return await sections, data, selection
    if data is not None:
        logger.debug(
            "Dropped a group filter the selected school does not have.",
            school=listing.school,
            group_kind=selection.kind,
            group_id=selection.item_id,
        )
    # Whatever the speculative read returned answers a question nobody
    # asked, so it goes with the selection.
    return await sections, None, _GroupSelection()


async def _abandon(task: asyncio.Task[list[presentation.OptionGroup]]) -> None:
    """Cancel ``task`` and wait until it is done.

    Left running, it would go on using the request's Kelvin session after the
    scope closed it, and fail unawaited - logged by asyncio later, without the
    request's correlation id, as a second traceback pointing away from the
    error that ended the request. Cancelling a task that already failed marks
    its error as seen, so that one is not logged either.
    """
    task.cancel()
    await asyncio.wait([task])


def _list_view(
    data: presentation.UserListData | None,
    lang: str,
    known_school: bool,
    selected_school: School | None,
    group_label: str = "",
    search: str = "",
    columns: presentation.ColumnSelection = presentation.DEFAULT_COLUMNS,
) -> presentation.UserListView:
    """The table, or the reason there is not one yet.

    An empty table reads as an answer, and nothing was asked until a school and
    a group have been picked - so say which of the two is missing.
    """
    if data is not None:
        return presentation.build_user_list(data, lang, selected_school, group_label, search, columns)
    if known_school:
        hint = _("Select a class or work group to list its users.", lang=lang)
    else:
        # A link to a school that is gone has no groups to offer.
        hint = _("Select a school and a group to list users.", lang=lang)
    return presentation.empty_user_list_view(
        lang,
        hint=hint,
        school=selected_school.display_name if selected_school else "",
        group=group_label,
        columns=columns,
    )


def _keep_columns(response: HTMLResponse, kept: str | None, shown: presentation.ColumnSelection) -> None:
    """Make the cookie hold ``shown``, the columns this response rendered.

    Written from what was rendered, not from what was asked for: the selection
    drops columns this release no longer has, so the cookie forgets them instead
    of sending their names with every request. The defaults delete the cookie, so
    a release that changes them reaches whoever never picked other columns.

    HttpOnly, as the page never reads it: the table says which columns it shows
    (``data-columns``).
    """
    # The same URL renders other columns once the cookie changes, so a cached
    # answer from before an Apply is not one to reuse.
    response.headers.add_vary_header("Cookie")
    value = None if shown.keys == presentation.DEFAULT_COLUMNS.keys else shown.value
    if value == kept:
        return
    if value is None:
        response.delete_cookie(COLUMNS_COOKIE_NAME, path=SESSION_COOKIE_PATH)
        return
    response.set_cookie(
        COLUMNS_COOKIE_NAME,
        value,
        max_age=COLUMNS_COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=SESSION_COOKIE_SECURE,
        path=SESSION_COOKIE_PATH,
    )


def _set_history(request: Request, response: HTMLResponse, url: str) -> None:
    """Point the address bar at ``url``.

    Typing replaces the entry while both the current URL and ``url`` carry a
    search; anything else pushes. A search is then one entry: back undoes it and
    keeps the group, instead of stepping through every prefix typed. The URL
    already shown (Enter in an unchanged search box) is replaced, not pushed: back
    would otherwise seem to do nothing. A change of columns replaces it too: the
    columns are not part of the URL, so back could not undo it anyway.
    """
    current = urlsplit(request.headers.get("HX-Current-URL", ""))
    trigger = request.headers.get("HX-Trigger")
    refining = all("q" in parse_qs(each) for each in (current.query, urlsplit(url).query))
    unchanged = urlunsplit(("", "", current.path, current.query, "")) == url
    replace = unchanged or trigger in COLUMNS_TRIGGER_IDS or (trigger == SEARCH_INPUT_ID and refining)
    response.headers["HX-Replace-Url" if replace else "HX-Push-Url"] = url


def _push_url(school: str | None, selected_group: str, role: str, search: str) -> str:
    """The canonical, shareable URL for a filter state.

    Set unconditionally as ``HX-Push-Url`` or ``HX-Replace-Url``, which htmx
    prefers over the request URL - that is what keeps an empty group selection
    and an empty search out of the address bar.
    """
    params = {"school": school} if school else {}
    if selected_group:
        params["group"] = selected_group
    if role:
        params["role"] = role
    if search:
        params["q"] = search
    return f"{FRONTEND_PREFIX}/users" + (f"?{urlencode(params)}" if params else "")


async def _group_sections(
    school_classes_adapter: SchoolClassesPersistencePort,
    work_groups_adapter: WorkGroupsPersistencePort,
    permissions_adapter: PermissionsPort,
    users_adapter: UsersPersistencePort,
    actor: str,
    school: str,
    lang: str,
    selected: str = "",
    query: str = "",
) -> list[presentation.OptionGroup]:
    """Load both filterable datasets for ``school`` as combined filter sections."""
    school_classes, work_groups = await business_logic.get_group_filters(
        school_classes_adapter,
        work_groups_adapter,
        permissions_adapter,
        users_adapter,
        actor,
        school,
        lang,
    )
    return presentation.build_group_options(
        school_classes,
        work_groups,
        lang,
        selected=selected,
        query=query,
    )


@router.get("/users/filters", response_class=HTMLResponse)
async def users_filters(
    request: Request,
    school: str,
    actor: ActorDep,
    auth: AuthDep,
    school_classes_adapter: SchoolClassesAdapterDep,
    work_groups_adapter: WorkGroupsAdapterDep,
    permissions_adapter: PermissionsAdapterDep,
    users_adapter: UsersAdapterDep,
    role: str | None = None,
) -> HTMLResponse:
    """Return the combined class/work-group filter for the selected school (cascade).

    Swaps the whole control rather than just its items: ``u-list-select`` keeps
    its ``value`` across an item swap, so replacing the element is what drops the
    previous school's selection.
    """
    lang = get_lang(request)
    return await render(
        request,
        "fragments/user_filters.html",
        auth,
        selected_school=school,
        # A fresh school starts with nothing selected, so nothing is listed until
        # the user says what they want to see - unless a role already says it,
        # which `users_list` reads as every group, as it does here.
        selected_group=presentation.ALL_GROUPS if presentation.role_filter_value(role) else "",
        query="",
        group_sections=await _group_sections(
            school_classes_adapter,
            work_groups_adapter,
            permissions_adapter,
            users_adapter,
            actor,
            school,
            lang,
        ),
    )


# NOTE: The ``q`` filtering in the two handlers below is applied in-memory in the
# presentation layer over the full option list the adapter returns. This is a
# stopgap: the persistence ports (schools/school-classes/work-groups) should grow
# a query parameter so the filtering happens at the data source, avoiding fetching
# and permission-checking every option on each keystroke.
@router.get("/users/schools", response_class=HTMLResponse)
async def users_school_options(
    request: Request,
    actor: ActorDep,
    auth: AuthDep,
    users_adapter: UsersAdapterDep,
    schools_adapter: SchoolsAdapterDep,
    permissions_adapter: PermissionsAdapterDep,
    q: str = "",
) -> HTMLResponse:
    """Return the school list-select options filtered by the typed query (``u-search``)."""
    lang = get_lang(request)
    schools = await business_logic.get_schools(
        schools_adapter, permissions_adapter, users_adapter, actor, lang
    )
    return await render(
        request,
        "fragments/school_options.html",
        auth,
        schools=presentation.build_school_options(schools, query=q),
    )


@router.get("/users/groups", response_class=HTMLResponse)
async def users_group_options(
    request: Request,
    actor: ActorDep,
    auth: AuthDep,
    school_classes_adapter: SchoolClassesAdapterDep,
    work_groups_adapter: WorkGroupsAdapterDep,
    permissions_adapter: PermissionsAdapterDep,
    users_adapter: UsersAdapterDep,
    school: str = "",
    q: str = "",
) -> HTMLResponse:
    """Return the combined class/work-group items for a school, filtered by query."""
    lang = get_lang(request)
    sections: list[presentation.OptionGroup] = []
    # No school selected yet (e.g. typing before a school is chosen) → no options.
    if school:
        sections = await _group_sections(
            school_classes_adapter,
            work_groups_adapter,
            permissions_adapter,
            users_adapter,
            actor,
            school,
            lang,
            query=q,
        )
    return await render(
        request,
        "fragments/group_options.html",
        auth,
        selected_school=school,
        group_sections=sections,
        # The element keeps its own selection across an item swap, so the
        # fragment does not need to know which value is currently selected.
        selected_group="",
        query=q,
    )


def _export_time(value: object) -> datetime:
    """The browser's local time, which ``exportParameters()`` sends as ``YYYY-MM-DDTHH:MM:SS``.

    It only names the file, so anything else - an old page, a hand-made request -
    falls back to the server's clock rather than failing the export.
    """
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return datetime.now()


@router.post("/users/export")
async def users_export(
    request: Request,
    actor: ActorDep,
    users_adapter: UsersAdapterDep,
    permissions_adapter: PermissionsAdapterDep,
    _csrf: CsrfDep,
) -> Response:
    """The selected users as a CSV file - the one response that is not HTML.

    The export button fetches it through htmx and ``saveExport()`` hands the bytes
    to the browser as a ``blob:`` download. A failure is the usual error toast.
    POST for an unbounded id list, as for the password reset.
    """
    form = await read_form(request)
    data = await business_logic.get_export_selection(
        users_adapter, permissions_adapter, actor, selected_ids(form), get_lang(request)
    )
    # The export button sends the filter the table was listed with, #listed-filter.
    filename = presentation.build_export_filename(
        str(form.get("school") or ""),
        _GroupSelection.from_value(str(form.get("group") or "")).item_id,
        _export_time(form.get("local_time")),
    )
    return Response(
        presentation.build_user_export(data),
        media_type="text/csv; charset=utf-16",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            # Names of pupils; no shared cache has any business keeping them.
            "Cache-Control": "no-store",
        },
    )


async def _password_reset_dialog(
    request: Request,
    auth: FastAPIAuthenticationPort,
    data: presentation.PasswordResetSelectionData,
    password_error: str = "",
) -> HTMLResponse:
    """The confirmation dialog for a resolved selection, before and after a submit."""
    return await render(
        request,
        "fragments/password_reset_dialog.html",
        auth,
        confirmation=presentation.build_password_reset_confirmation(data, get_lang(request)),
        password_error=password_error,
    )


@router.post("/users/password-reset/confirm", response_class=HTMLResponse)
async def users_password_reset_confirm(
    request: Request,
    actor: ActorDep,
    auth: AuthDep,
    users_adapter: UsersAdapterDep,
    permissions_adapter: PermissionsAdapterDep,
    _csrf: CsrfDep,
) -> HTMLResponse:
    """Render the confirmation dialog for the current selection.

    POST despite reading nothing: the id list has no length ceiling and this is a
    transient step, not a shareable URL. Every unsafe method carries the token.
    """
    lang = get_lang(request)
    form = await read_form(request)
    data = await business_logic.get_password_reset_selection(
        users_adapter, permissions_adapter, actor, selected_ids(form), lang
    )
    if data.request_error is not None:
        # Nothing was resolved, so a dialog would have nothing to state.
        message, variant = presentation.build_password_reset_summary(
            presentation.PasswordResetResultData(outcomes=[], request_error=data.request_error),
            lang,
        )
        response = render_static(request, "fragments/toast.html", message=message, variant=variant)
        response.headers["HX-Retarget"] = "#toast-region"
        response.headers["HX-Reswap"] = "beforeend"
        return response
    return await _password_reset_dialog(request, auth, data)


@router.post("/users/password-reset", response_class=HTMLResponse)
async def users_password_reset(
    request: Request,
    actor: ActorDep,
    auth: AuthDep,
    users_adapter: UsersAdapterDep,
    permissions_adapter: PermissionsAdapterDep,
    _csrf: CsrfDep,
) -> HTMLResponse:
    """Set one password for every selected user (bulk reset).

    Renders a summary toast plus a per-target outcome list.
    """
    lang = get_lang(request)
    form = await read_form(request)
    result = await business_logic.set_passwords(
        users_adapter,
        permissions_adapter,
        actor,
        selected_ids(form),
        str(form.get("password", "")),
        lang,
        change_on_next_login=bool(form.get("change_on_next_login")),
    )
    rejection = result.password_rejection
    if rejection is not None and result.selection is not None:
        # The password is what needs fixing, so keep the dialog and put the reason on
        # the field. The write already resolved the selection; re-resolving costs a
        # second round of Kelvin reads and a Cerbos batch for nothing.
        response = await _password_reset_dialog(
            request, auth, result.selection, password_error=rejection
        )
        response.headers["HX-Retarget"] = "#password-reset-dialog-region"
        response.headers["HX-Reswap"] = "innerHTML"
        return response

    message, variant = presentation.build_password_reset_summary(result, lang)
    rows = presentation.build_password_reset_outcome_rows(result, lang)
    return await render(
        request,
        "fragments/password_reset_result.html",
        auth,
        message=message,
        variant=variant,
        rows=rows,
    )
