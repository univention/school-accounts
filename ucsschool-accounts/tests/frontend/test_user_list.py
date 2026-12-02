# SPDX-FileCopyrightText: 2026 Univention GmbH
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import re
import uuid
from typing import TYPE_CHECKING
from urllib.parse import quote_plus

import pytest
from playwright.sync_api import expect

from tests.frontend.conftest import FRONTEND_PREFIX, wait_until_held

if TYPE_CHECKING:
    from collections.abc import Callable

    from playwright.sync_api import Locator, Page, Request, Route

# Long enough for the search box's 500ms input delay to have run out.
PAST_SEARCH_DELAY_MS = 700


@pytest.mark.frontend
def test_the_page_renders_through_the_design_system(signed_in: Page) -> None:
    expect(signed_in.locator("u-page-header")).to_have_text("School Accounts")


@pytest.mark.frontend
def test_the_user_list_starts_empty_until_a_school_is_picked(signed_in: Page, seeded: bool) -> None:
    if seeded:
        pytest.skip("the seeded login user has one school, which the list selects by itself")
    expect(signed_in.locator("#results-region")).to_contain_text(
        "Select a school and a group to list users."
    )


@pytest.mark.frontend
@pytest.mark.usefixtures("seeded_only")
def test_the_only_school_is_selected_without_a_click(signed_in: Page, school_id: str) -> None:
    expect(signed_in.locator("#school-list")).to_have_attribute("value", school_id)
    expect(signed_in.locator("#results-region")).to_contain_text(
        "Select a class or work group to list its users."
    )


@pytest.mark.frontend
def test_selecting_a_school_asks_for_a_group(
    signed_in: Page, select_school: Callable[..., None], school: str, listed_user: str
) -> None:
    select_school(school)

    expect(signed_in.locator("#results-region")).to_contain_text(
        "Select a class or work group to list its users."
    )
    expect(signed_in.locator("#results-region")).not_to_contain_text(listed_user)


@pytest.mark.frontend
def test_all_groups_swaps_in_the_users_of_the_school(
    signed_in: Page,
    list_school: Callable[..., None],
    school: str,
    listed_user: str,
) -> None:
    list_school(school)
    expect(signed_in.locator("#results-region")).to_contain_text(listed_user)


@pytest.mark.frontend
def test_a_group_narrows_the_result_further(
    signed_in: Page, select_school: Callable[..., None], school: str
) -> None:
    """U0015: the list view can be scoped by school and by class or work group."""
    select_school(school)

    # nth(0) is "All classes and work groups".
    signed_in.locator("#group-list").get_by_role("option").nth(1).click()

    expect(signed_in).to_have_url(re.compile(r"[?&]group="))


@pytest.mark.frontend
def test_a_filtered_list_view_is_bookmarkable(signed_in: Page, school_id: str, listed_user: str) -> None:
    """U0035: the URL carries the school and the group, and opening it reproduces the same state."""
    signed_in.goto(f"{FRONTEND_PREFIX}/users?school={school_id}&group=all")

    expect(signed_in.locator("#results-region")).to_contain_text(listed_user)
    expect(signed_in.locator("#school-list")).to_have_attribute("value", school_id)
    expect(signed_in.locator("#group-list")).to_have_attribute("value", "all")


def search_box(page: Page) -> Locator:
    # The text field sits in u-input's shadow root, which Playwright's CSS reaches into.
    return page.locator("#user-search input")


def search(page: Page, text: str) -> None:
    with page.expect_response(re.compile(r"/users\?(.*&)?q=")):
        search_box(page).fill(text)


@pytest.mark.frontend
def test_typing_narrows_the_rows_and_leaves_the_box_alone(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str
) -> None:
    """Only the rows are swapped, so the text and the focus stay as typed. The search
    is one history entry, however many pauses it took to type."""
    list_school(school)
    history_length = signed_in.evaluate("history.length")

    search(signed_in, listed_user[:3])
    search(signed_in, listed_user)

    expect(signed_in.locator("#user-rows")).to_contain_text(listed_user)
    expect(signed_in).to_have_url(re.compile(rf"[?&]q={re.escape(quote_plus(listed_user))}(&|$)"))
    expect(search_box(signed_in)).to_have_value(listed_user)
    expect(search_box(signed_in)).to_be_focused()
    assert signed_in.evaluate("history.length") == history_length + 1


@pytest.mark.frontend
def test_back_after_a_search_keeps_the_group(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    list_school(school)
    group = signed_in.locator("#group-list").get_by_role("option").nth(1)
    group_label = group.inner_text().strip()
    group.click()
    expect(signed_in).not_to_have_url(re.compile(r"[?&]group=all(&|$)"))
    group_url = signed_in.url
    nobody = f"nobody-{uuid.uuid4().hex[:8]}"
    search(signed_in, nobody)
    # The response event fires on the headers; htmx pushes the URL once the body is in.
    expect(signed_in).to_have_url(re.compile(rf"[?&]q={nobody}(&|$)"))

    signed_in.go_back()

    expect(signed_in).to_have_url(group_url)
    expect(signed_in.locator("#results-region strong")).to_contain_text(group_label)
    expect(signed_in.locator("#user-rows")).not_to_contain_text(f"No users match “{nobody}”.")
    expect(search_box(signed_in)).to_have_value("")


@pytest.mark.frontend
def test_spaces_alone_do_not_search_again(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str
) -> None:
    """Spaces leave the search words unchanged, so the box sends no request and the URL stays."""
    list_school(school)
    search(signed_in, listed_user)
    expect(signed_in).to_have_url(re.compile(r"[?&]q="))
    searched_url = signed_in.url
    sent: list[str] = []

    def record(request: Request) -> None:
        if "q=" in request.url:
            sent.append(request.url)

    signed_in.on("request", record)

    search_box(signed_in).press_sequentially("  ")
    search_box(signed_in).press("Home")
    search_box(signed_in).press_sequentially(" ")
    signed_in.wait_for_timeout(PAST_SEARCH_DELAY_MS)

    assert sent == []
    expect(signed_in).to_have_url(searched_url)


def _toast_instead_of_rows(route: Route) -> None:
    """What ``main._html_error`` answers an htmx request with: a 200, retargeted."""
    route.fulfill(
        status=200,
        content_type="text/html",
        headers={"HX-Retarget": "#toast-region", "HX-Reswap": "beforeend", "HX-Reselect": "unset"},
        body="<span></span>",
    )


@pytest.mark.frontend
@pytest.mark.parametrize("failure", ["unreachable", "error toast"])
def test_a_failed_search_is_sent_again_for_the_same_words(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str, failure: str
) -> None:
    """After a failed search, typing the same words sends the search again."""
    list_school(school)
    searched = re.compile(r"/users\?(.*&)?q=")
    signed_in.route(
        searched, (lambda route: route.abort()) if failure == "unreachable" else _toast_instead_of_rows
    )

    def is_search(request: Request) -> bool:
        return searched.search(request.url) is not None

    with signed_in.expect_event(
        "requestfinished" if failure == "error toast" else "requestfailed", is_search
    ):
        search_box(signed_in).fill(listed_user)
    signed_in.unroute(searched)

    # After a search that worked, a trailing space sends nothing and this times out.
    search(signed_in, f"{listed_user} ")

    expect(signed_in.locator("#user-rows")).to_contain_text(listed_user)


@pytest.mark.frontend
def test_a_search_that_matches_nobody_says_so_and_clearing_it_lists_again(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str
) -> None:
    list_school(school)
    nobody = f"nobody-{uuid.uuid4().hex[:8]}"

    search(signed_in, nobody)

    expect(signed_in.locator("#user-rows")).to_contain_text(f"No users match “{nobody}”.")
    expect(signed_in.locator("#user-rows")).not_to_contain_text(listed_user)

    with signed_in.expect_response(re.compile(r"/users\?")):
        search_box(signed_in).fill("")

    expect(signed_in.locator("#user-rows")).to_contain_text(listed_user)
    expect(signed_in).not_to_have_url(re.compile(r"[?&]q="))


@pytest.mark.frontend
@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (414, "The search is too long. Please shorten it."),
        (502, "An unexpected error occurred. Please try again later."),
        ("no connection", "An unexpected error occurred. Please try again later."),
    ],
)
def test_a_search_that_fails_in_front_of_the_app_says_so(
    signed_in: Page,
    list_school: Callable[..., None],
    school: str,
    listed_user: str,
    failure: int | str,
    message: str,
) -> None:
    """The proxy answers a search past its request line with a 414, which htmx swaps nothing for."""
    list_school(school)
    signed_in.route(
        re.compile(r"/users\?(.*&)?q="),
        lambda route: route.fulfill(status=failure) if isinstance(failure, int) else route.abort(),
    )

    search_box(signed_in).fill(f"nobody-{uuid.uuid4().hex[:8]}")

    expect(signed_in.locator("#toast-region")).to_contain_text(message)
    expect(signed_in.locator("#user-rows")).to_contain_text(listed_user)


@pytest.mark.frontend
def test_a_search_tells_a_screen_reader_what_it_found(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str
) -> None:
    """WCAG 4.1.3: the focus stays in the box, so the result is announced. Only a live
    region already on the page when its text changes is announced reliably, so the
    swap has to fill it, not replace it."""
    list_school(school)
    status = signed_in.locator("search").get_by_role("status")
    region = status.element_handle()

    search(signed_in, listed_user)
    expect(status).to_have_text(
        re.compile(rf"^Users found for “{re.escape(listed_user)}”: [1-9][0-9]*\.$")
    )

    nobody = f"nobody-{uuid.uuid4().hex[:8]}"
    search(signed_in, nobody)
    expect(status).to_have_text(f"No users match “{nobody}”.")
    assert region.evaluate("element => element.isConnected")
    expect(signed_in.locator("#user-rows")).not_to_have_attribute("aria-busy", "true")


@pytest.mark.frontend
def test_a_group_change_keeps_the_search(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    list_school(school)
    nobody = f"nobody-{uuid.uuid4().hex[:8]}"
    search(signed_in, nobody)

    # nth(0) is "All classes and work groups", the one listed already.
    signed_in.locator("#group-list").get_by_role("option").nth(1).click()

    expect(signed_in).not_to_have_url(re.compile(r"[?&]group=all(&|$)"))
    expect(signed_in).to_have_url(re.compile(rf"[?&]q={nobody}(&|$)"))
    expect(search_box(signed_in)).to_have_value(nobody)
    expect(signed_in.locator("#user-rows")).to_contain_text(f"No users match “{nobody}”.")


@pytest.mark.frontend
def test_a_group_change_brings_the_search_still_waiting_out_its_delay(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """The group change sends the words typed just before it, so the search they started
    has nothing left to fetch."""
    list_school(school)
    searches: list[str] = []

    def record(request: Request) -> None:
        if request.headers.get("hx-target") == "user-rows":
            searches.append(request.url)

    signed_in.on("request", record)
    nobody = f"nobody-{uuid.uuid4().hex[:8]}"
    search_box(signed_in).fill(nobody)
    with signed_in.expect_response(
        lambda response: response.request.headers.get("hx-target") == "results-region"
    ):
        signed_in.locator("#group-list").get_by_role("option").nth(1).click()
    signed_in.wait_for_timeout(PAST_SEARCH_DELAY_MS)

    expect(signed_in.locator("#user-rows")).to_contain_text(f"No users match “{nobody}”.")
    assert searches == []


@pytest.mark.frontend
def test_typing_while_a_group_loads(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """The group change lands whole, and the text typed meanwhile stays and filters it.

    Its answer is held back until the typing has sent its own request. Cancelling
    the group change would leave the heading and the history on the previous group;
    redrawing the box from the group change's `q` would drop the text."""
    list_school(school)
    # Takes Chromium down the path of a browser without moveBefore, where htmx
    # re-inserts the box instead of moving it, and the focus drops to <body>.
    signed_in.evaluate("delete Element.prototype.moveBefore")
    held: list[Route] = []

    def hold_group_changes(route: Route) -> None:
        if route.request.headers.get("hx-target") == "results-region":
            held.append(route)
        else:
            route.continue_()

    signed_in.route(re.compile(r"/users\?"), hold_group_changes)
    history_length = signed_in.evaluate("history.length")
    group = signed_in.locator("#group-list").get_by_role("option").nth(1)
    group_label = group.inner_text().strip()
    with signed_in.expect_request(lambda request: request.headers.get("hx-target") == "results-region"):
        group.click()
    wait_until_held(signed_in, held)

    nobody = f"nobody-{uuid.uuid4().hex[:8]}"
    search_box(signed_in).fill(nobody)
    # So the search's request is due while the group change loads.
    signed_in.wait_for_timeout(PAST_SEARCH_DELAY_MS)
    held.pop().continue_()

    expect(signed_in.locator("#user-rows")).to_contain_text(f"No users match “{nobody}”.")
    expect(signed_in.locator("#results-region strong")).to_contain_text(group_label)
    expect(signed_in).not_to_have_url(re.compile(r"[?&]group=all(&|$)"))
    expect(signed_in).to_have_url(re.compile(rf"[?&]q={nobody}(&|$)"))
    assert signed_in.evaluate("history.length") == history_length + 2  # The group, then the search.
    expect(search_box(signed_in)).to_have_value(nobody)
    expect(search_box(signed_in)).to_be_focused()


@pytest.mark.frontend
def test_a_new_search_cancels_the_one_still_loading(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str
) -> None:
    """The first search's answer is held back. Waiting for it would show the new rows
    only after two whole listings, and its late answer must not replace them."""
    list_school(school)
    history_length = signed_in.evaluate("history.length")
    held: list[Route] = []

    def hold_the_first_search(route: Route) -> None:
        if held:
            route.continue_()
        else:
            held.append(route)

    signed_in.route(re.compile(r"/users\?(.*&)?q="), hold_the_first_search)
    search_box(signed_in).fill(listed_user)
    wait_until_held(signed_in, held)

    nobody = f"nobody-{uuid.uuid4().hex[:8]}"
    with signed_in.expect_event("requestfailed", lambda request: request.url == held[0].request.url):
        search(signed_in, nobody)

    expect(signed_in.locator("#user-rows")).to_contain_text(f"No users match “{nobody}”.")
    held[0].continue_()
    signed_in.wait_for_timeout(PAST_SEARCH_DELAY_MS)
    expect(signed_in.locator("#user-rows")).to_contain_text(f"No users match “{nobody}”.")
    expect(signed_in).to_have_url(re.compile(rf"[?&]q={nobody}(&|$)"))
    assert signed_in.evaluate("history.length") == history_length + 1


@pytest.mark.frontend
def test_a_search_after_a_failed_group_change_narrows_what_is_listed(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """After a failed group change the sidebar already shows the new group, while the table
    still lists the old one. A search narrows the old one, which its heading names."""
    list_school(school)
    listing_url = signed_in.url
    heading = signed_in.locator("#results-region strong").inner_text()
    signed_in.route(
        re.compile(r"/users\?"),
        lambda route: (
            route.abort()
            if route.request.headers.get("hx-target") == "results-region"
            else route.fallback()
        ),
    )
    with signed_in.expect_event(
        "requestfailed", lambda request: request.headers.get("hx-target") == "results-region"
    ):
        signed_in.locator("#group-list").get_by_role("option").nth(1).click()
    signed_in.unroute(re.compile(r"/users\?"))

    nobody = f"nobody-{uuid.uuid4().hex[:8]}"
    search(signed_in, nobody)

    expect(signed_in).to_have_url(f"{listing_url}&q={nobody}")
    expect(signed_in.locator("#results-region strong")).to_have_text(heading)
    expect(signed_in.locator("#user-rows")).to_contain_text(f"No users match “{nobody}”.")


@pytest.mark.frontend
@pytest.mark.parametrize("search", ["delayed", "loading"])
def test_back_during_a_search_lands_where_it_points(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str, search: str
) -> None:
    """Back drops a search still waiting out its delay or loading.

    Its answer is held back until the restored page is in. Without the guard, that late
    answer would rewrite the URL, swap its rows into a listing it does not belong to,
    and leave the box with the text typed before Back."""
    list_school(school)
    listing_url = signed_in.url
    signed_in.locator("#group-list").get_by_role("option").nth(1).click()
    expect(signed_in).not_to_have_url(re.compile(r"[?&]group=all(&|$)"))
    held: list[Route] = []
    signed_in.route(re.compile(r"/users\?(.*&)?q="), lambda route: held.append(route))

    search_box(signed_in).fill(f"nobody-{uuid.uuid4().hex[:8]}")
    if search == "loading":
        wait_until_held(signed_in, held)
    signed_in.go_back()
    expect(signed_in.locator("#user-rows")).to_contain_text(listed_user)
    for route in held:
        route.continue_()
    # A search still waiting out its delay would have sent its request by now.
    signed_in.wait_for_timeout(PAST_SEARCH_DELAY_MS)

    assert len(held) == (search == "loading")
    expect(signed_in).to_have_url(listing_url)
    expect(signed_in.locator("#user-rows")).to_contain_text(listed_user)
    expect(search_box(signed_in)).to_have_value("")


@pytest.mark.frontend
@pytest.mark.parametrize("failure", ["error status", "network error"])
def test_back_reloads_when_the_restore_fails(
    signed_in: Page, list_school: Callable[..., None], school: str, failure: str
) -> None:
    """A failed restore swaps nothing, so the page left behind would stay under the new
    URL with every filter blocked by the back-navigation guard."""
    list_school(school)
    listing_url = signed_in.url
    group = signed_in.locator("#group-list").get_by_role("option").nth(1)
    group.click()
    expect(signed_in).not_to_have_url(re.compile(r"[?&]group=all(&|$)"))

    def fail_the_restore(route: Route) -> None:
        if route.request.headers.get("hx-history-restore-request") != "true":
            route.continue_()
        elif failure == "error status":
            route.fulfill(status=502)
        else:
            route.abort()

    signed_in.route(re.compile(r"/users\?"), fail_the_restore)
    signed_in.go_back()

    expect(signed_in).to_have_url(listing_url)
    expect(signed_in.locator("#group-list")).to_have_attribute("value", "all")
    group.click()
    expect(signed_in).not_to_have_url(re.compile(r"[?&]group=all(&|$)"))


@pytest.mark.frontend
def test_an_unknown_school_falls_back_instead_of_failing(signed_in: Page) -> None:
    """U0036: a URL naming a school that does not exist renders the view with nothing chosen."""
    signed_in.goto(f"{FRONTEND_PREFIX}/users?school=school-that-does-not-exist")

    expect(signed_in.locator("u-table")).to_be_visible()
    expect(signed_in.locator("#results-region")).to_contain_text(
        "Select a school and a group to list users."
    )


def _choose_role(page: Page, role: str) -> None:
    page.locator(f'#role-filter u-filter-chip[value="{role}"]').click()
    expect(page).to_have_url(re.compile(rf"[?&]role={role}(&|$)"))


def _role_cells(page: Page) -> list[str]:
    """The listed rows' role cells, waiting for at least one, so a check over every
    cell cannot pass on an empty table."""
    cells = page.locator("#results-region u-tbody u-tr u-td:nth-child(5)")
    expect(cells.first).to_be_visible()
    return cells.all_inner_texts()


@pytest.mark.frontend
def test_a_role_narrows_the_list_to_users_holding_it(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    list_school(school)

    _choose_role(signed_in, "teacher")

    assert all("Teacher" in cell for cell in _role_cells(signed_in))


@pytest.mark.frontend
def test_only_one_role_is_selected_at_a_time(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str
) -> None:
    list_school(school)
    _choose_role(signed_in, "student")

    _choose_role(signed_in, "teacher")

    expect(signed_in.locator("#role-filter u-filter-chip[selected]")).to_have_attribute(
        "value", "teacher"
    )
    signed_in.locator('#role-filter u-filter-chip[value="teacher"]').click()
    expect(signed_in).not_to_have_url(re.compile(r"[?&]role="))
    expect(signed_in.locator("#results-region")).to_contain_text(listed_user)


@pytest.mark.frontend
def test_all_clears_the_role(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str
) -> None:
    list_school(school)
    _choose_role(signed_in, "student")

    signed_in.locator("#role-filter").get_by_role("button", name="All").click()

    expect(signed_in).not_to_have_url(re.compile(r"[?&]role="))
    expect(signed_in.locator("#results-region")).to_contain_text(listed_user)
    expect(signed_in.locator("#role-filter u-filter-chip[selected]")).to_have_count(0)


@pytest.mark.frontend
def test_a_group_change_keeps_the_role(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    list_school(school)
    _choose_role(signed_in, "teacher")

    # nth(0) is "All classes and work groups".
    signed_in.locator("#group-list").get_by_role("option").nth(1).click()

    expect(signed_in).to_have_url(re.compile(r"[?&]group=(school_class|work_group)"))
    expect(signed_in).to_have_url(re.compile(r"[?&]role=teacher(&|$)"))
    expect(signed_in.locator("#role-filter u-filter-chip[selected]")).to_have_attribute(
        "value", "teacher"
    )


@pytest.mark.frontend
def test_a_role_without_a_group_selects_all_in_the_sidebar(
    signed_in: Page, select_school: Callable[..., None], school: str
) -> None:
    """The role chips swap only the results, so the sidebar is told of the selection."""
    select_school(school)

    _choose_role(signed_in, "teacher")

    expect(signed_in).to_have_url(re.compile(r"[?&]group=all(&|$)"))
    expect(signed_in.locator("#group-list")).to_have_js_property("value", "all")
    expect(signed_in.locator('#group-list u-list-select-item[value="all"]')).to_have_attribute(
        "aria-selected", "true"
    )
    assert all("Teacher" in cell for cell in _role_cells(signed_in))


@pytest.mark.frontend
def test_the_role_and_the_search_keep_each_other(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    list_school(school)
    nobody = f"nobody-{uuid.uuid4().hex[:8]}"
    search(signed_in, nobody)

    _choose_role(signed_in, "teacher")

    expect(signed_in).to_have_url(re.compile(rf"[?&]q={nobody}(&|$)"))
    expect(search_box(signed_in)).to_have_value(nobody)

    search(signed_in, f"{nobody}x")

    expect(signed_in).to_have_url(re.compile(r"[?&]role=teacher(&|$)"))
    expect(signed_in.locator("#role-filter u-filter-chip[selected]")).to_have_attribute(
        "value", "teacher"
    )


@pytest.mark.frontend
def test_the_chosen_role_keeps_the_keyboard_focus(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    list_school(school)
    signed_in.locator('#role-filter u-filter-chip[value="staff"]').focus()

    signed_in.keyboard.press("Space")

    expect(signed_in).to_have_url(re.compile(r"[?&]role=staff(&|$)"))
    expect(signed_in.locator('#role-filter u-filter-chip[value="staff"]')).to_be_focused()


@pytest.mark.frontend
def test_all_keeps_the_keyboard_focus(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    list_school(school)
    _choose_role(signed_in, "staff")
    all_button = signed_in.locator("#role-filter").get_by_role("button", name="All")
    all_button.focus()

    signed_in.keyboard.press("Space")

    expect(signed_in).not_to_have_url(re.compile(r"[?&]role="))
    expect(all_button).to_be_focused()


@pytest.mark.frontend
def test_history_navigation_reruns_the_page_script_without_error(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    errors: list[str] = []
    signed_in.on("pageerror", lambda error: errors.append(error.message))
    list_school(school)
    _choose_role(signed_in, "student")

    signed_in.go_back()
    expect(signed_in).not_to_have_url(re.compile(r"[?&]role="))
    expect(signed_in.locator("#role-filter u-filter-chip[selected]")).to_have_count(0)
    signed_in.go_forward()
    expect(signed_in).to_have_url(re.compile(r"[?&]role=student(&|$)"))
    expect(signed_in.locator("#role-filter u-filter-chip[selected]")).to_have_attribute(
        "value", "student"
    )

    assert errors == []


def _column_menu(page: Page) -> Locator:
    return page.locator("#column-menu")


def _open_column_menu(page: Page) -> None:
    if not _column_menu(page).is_visible():
        page.get_by_role("button", name="Columns", exact=True).click()
        expect(_column_menu(page)).to_be_visible()


def _pick_columns(page: Page, *labels: str) -> None:
    """Tick or untick each column by its label, then apply them, which closes the menu."""
    _open_column_menu(page)
    for label in labels:
        _column_menu(page).get_by_label(label, exact=True).click()
    with page.expect_response(re.compile(r"/users\?(.*&)?columns=")):
        page.locator("#apply-columns").click()
    expect(_column_menu(page)).to_be_hidden()


def _column_requests(page: Page) -> list[Request]:
    """Every listing request naming columns from now on."""
    sent: list[Request] = []

    def record(request: Request) -> None:
        if re.search(r"/users\?(.*&)?columns=", request.url):
            sent.append(request)

    page.on("request", record)
    return sent


def _column_header(page: Page) -> Locator:
    return page.locator('#user-rows u-tr[slot="header"]')


@pytest.mark.frontend
def test_a_picked_column_is_shown_and_kept_after_a_reload(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    list_school(school)
    expect(_column_header(signed_in)).not_to_contain_text("Email")
    url = signed_in.url

    _pick_columns(signed_in, "Email")

    expect(_column_header(signed_in)).to_contain_text("Email")
    # Kept in the browser, not in the URL: a shared link shows the receiver's own columns.
    expect(signed_in).to_have_url(url)
    history_length = signed_in.evaluate("history.length")

    # The page load sends the cookie, so its answer already has them.
    signed_in.reload()

    expect(_column_header(signed_in)).to_contain_text("Email")
    expect(_column_menu(signed_in).get_by_label("Email", exact=True)).to_be_checked()
    expect(signed_in).to_have_url(url)
    assert signed_in.evaluate("history.length") == history_length

    _pick_columns(signed_in, "Email")
    signed_in.reload()

    expect(_column_header(signed_in)).not_to_contain_text("Email")
    expect(_column_menu(signed_in).get_by_label("Email", exact=True)).not_to_be_checked()


@pytest.mark.frontend
def test_a_failed_apply_is_undone(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """The menu opens on the columns the table shows, not on the pick that failed."""
    list_school(school)
    signed_in.route(re.compile(r"/users\?(.*&)?columns="), lambda route: route.fulfill(status=502))

    _pick_columns(signed_in, "Birthday")

    expect(_column_header(signed_in)).not_to_contain_text("Birthday")
    _open_column_menu(signed_in)
    expect(_column_menu(signed_in).get_by_label("Birthday", exact=True)).not_to_be_checked()


@pytest.mark.frontend
def test_the_ticks_take_effect_on_apply(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """Several ticks go out in one request, sent by Apply, which closes the menu."""
    list_school(school)
    sent = _column_requests(signed_in)
    _open_column_menu(signed_in)

    _column_menu(signed_in).get_by_label("Email", exact=True).click()
    _column_menu(signed_in).get_by_label("Birthday", exact=True).click()

    expect(_column_menu(signed_in)).to_be_visible()
    expect(_column_header(signed_in)).not_to_contain_text("Email")
    assert sent == []

    with signed_in.expect_response(re.compile(r"/users\?(.*&)?columns=")):
        signed_in.locator("#apply-columns").click()

    expect(_column_menu(signed_in)).to_be_hidden()
    expect(_column_header(signed_in)).to_contain_text("Email")
    expect(_column_header(signed_in)).to_contain_text("Birthday")
    assert len(sent) == 1


@pytest.mark.frontend
def test_closing_the_column_menu_drops_its_ticks(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """Escape, like a click outside, leaves the table as it was, and the menu opens again
    on the columns it shows."""
    list_school(school)
    sent = _column_requests(signed_in)
    _open_column_menu(signed_in)
    _column_menu(signed_in).get_by_label("Email", exact=True).click()

    signed_in.keyboard.press("Escape")

    expect(_column_menu(signed_in)).to_be_hidden()
    expect(_column_header(signed_in)).not_to_contain_text("Email")
    _open_column_menu(signed_in)
    expect(_column_menu(signed_in).get_by_label("Email", exact=True)).not_to_be_checked()
    assert sent == []


@pytest.mark.frontend
def test_apply_on_the_columns_shown_sends_nothing(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """A tick taken back again leaves the columns as they are, so Apply only closes the
    menu instead of fetching the same rows once more."""
    list_school(school)
    sent = _column_requests(signed_in)
    _open_column_menu(signed_in)
    _column_menu(signed_in).get_by_label("Email", exact=True).click()
    _column_menu(signed_in).get_by_label("Email", exact=True).click()

    signed_in.locator("#apply-columns").click()

    expect(_column_menu(signed_in)).to_be_hidden()
    expect(_column_button(signed_in)).to_be_enabled()
    expect(_column_button(signed_in)).to_be_focused()
    # Long enough for the request to have gone out.
    signed_in.wait_for_timeout(500)
    assert sent == []
    _pick_columns(signed_in, "Email")
    expect(_column_header(signed_in)).to_contain_text("Email")


@pytest.mark.frontend
def test_the_column_button_is_named_by_its_tooltip(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """The button shows only a cogwheel, so its name comes from its label and its
    tooltip. The tooltip opens below the button, where the menu opens too, so it
    stays away while the menu is open."""
    list_school(school)
    button = signed_in.get_by_role("button", name="Columns", exact=True)
    tooltip = signed_in.locator("#tooltip")

    button.hover()
    expect(tooltip).to_be_visible()
    expect(tooltip).to_have_text("Columns")

    button.click()
    expect(_column_menu(signed_in)).to_be_visible()
    expect(tooltip).to_be_hidden()
    # Away and back, as the open menu may cover anything below the button.
    signed_in.mouse.move(0, 0)
    button.hover()
    # Longer than the tooltip's hover delay.
    signed_in.wait_for_timeout(600)
    expect(tooltip).to_be_hidden()


def _column_button(page: Page) -> Locator:
    return page.get_by_role("button", name="Columns", exact=True)


@pytest.mark.frontend
@pytest.mark.parametrize("listing", ["group change", "search"])
def test_the_column_menu_is_off_while_a_listing_loads(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str, listing: str
) -> None:
    """An Apply would wait for the listing, and one behind a group change was dropped
    with the region it sat in. Both of the menu's buttons are off until the answer is in."""
    list_school(school)
    held: list[Route] = []

    def hold_the_listing(route: Route) -> None:
        if route.request.headers.get("hx-trigger") != "column-picker" and not held:
            held.append(route)
        else:
            route.fallback()

    signed_in.route(re.compile(r"/users\?"), hold_the_listing)
    if listing == "search":
        search_box(signed_in).fill(listed_user)
    else:
        signed_in.locator("#group-list").get_by_role("option").nth(1).click()
    wait_until_held(signed_in, held)

    expect(_column_button(signed_in)).to_be_disabled()
    expect(signed_in.locator("#apply-columns")).to_be_disabled()
    held[0].continue_()
    expect(_column_button(signed_in)).to_be_enabled()
    expect(signed_in.locator("#apply-columns")).to_be_enabled()
    _pick_columns(signed_in, "Email")
    expect(_column_header(signed_in)).to_contain_text("Email")


@pytest.mark.frontend
@pytest.mark.parametrize("answer", ["rows", "error"])
def test_the_column_button_is_off_while_apply_loads_and_gets_the_focus_back(
    signed_in: Page, list_school: Callable[..., None], school: str, answer: str
) -> None:
    """Apply disables the cogwheel too, so the focus the closing menu hands back to it
    falls to the body. It comes back once the cogwheel is on again, answer or error."""
    list_school(school)
    held: list[Route] = []

    def hold(route: Route) -> None:
        held.append(route)

    signed_in.route(re.compile(r"/users\?(.*&)?columns="), hold)
    _open_column_menu(signed_in)
    _column_menu(signed_in).get_by_label("Email", exact=True).click()
    signed_in.locator("#apply-columns").click()
    wait_until_held(signed_in, held)

    expect(_column_button(signed_in)).to_be_disabled()
    if answer == "rows":
        held[0].continue_()
        expect(_column_header(signed_in)).to_contain_text("Email")
    else:
        held[0].fulfill(status=502)
        expect(signed_in.locator("#toast-region")).to_contain_text("An unexpected error occurred.")
    expect(_column_button(signed_in)).to_be_enabled()
    expect(_column_button(signed_in)).to_be_focused()


@pytest.mark.frontend
def test_apply_leaves_the_focus_where_the_user_moved_it(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """The cogwheel takes the focus back only from the body, not from the search box."""
    list_school(school)
    held: list[Route] = []

    def hold(route: Route) -> None:
        held.append(route)

    signed_in.route(re.compile(r"/users\?(.*&)?columns="), hold)
    _pick_columns_without_waiting(signed_in, "Email")
    wait_until_held(signed_in, held)
    search_box(signed_in).focus()

    held[0].continue_()

    expect(_column_header(signed_in)).to_contain_text("Email")
    expect(_column_button(signed_in)).to_be_enabled()
    expect(search_box(signed_in)).to_be_focused()


def _pick_columns_without_waiting(page: Page, *labels: str) -> None:
    _open_column_menu(page)
    for label in labels:
        _column_menu(page).get_by_label(label, exact=True).click()
    page.locator("#apply-columns").click()


@pytest.mark.frontend
def test_applied_columns_keep_the_rows_on_screen(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str
) -> None:
    """Apply lists the same users, so their rows stay while it loads; hiding them, as a
    filter change does, would flicker. The request is held until that is checked."""
    list_school(school)
    held: list[Route] = []

    # A function, not held.append: Playwright marks its handler with an attribute,
    # which a built-in method can't carry.
    def hold(route: Route) -> None:
        held.append(route)

    signed_in.route(re.compile(r"/users\?(.*&)?columns="), hold)
    _open_column_menu(signed_in)
    _column_menu(signed_in).get_by_label("Email", exact=True).click()

    signed_in.locator("#apply-columns").click()

    expect(signed_in.locator("#results-region > progress")).to_have_class(re.compile("htmx-request"))
    expect(signed_in.locator("#results-region")).not_to_have_class(re.compile("htmx-request"))
    expect(signed_in.locator("#user-rows u-tbody")).to_contain_text(listed_user)
    assert len(held) == 1
    held[0].continue_()
    expect(_column_header(signed_in)).to_contain_text("Email")


@pytest.mark.frontend
def test_applied_columns_search_their_rows_again(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str
) -> None:
    """The menu sends the search along, so the rows it swaps in are searched again."""
    list_school(school)
    search(signed_in, listed_user)
    rows = signed_in.locator('#user-rows u-tr[role="row"]:not([slot])')
    expect(rows.first).to_contain_text(listed_user)
    found = rows.count()

    _pick_columns(signed_in, "Email")

    expect(_column_header(signed_in)).to_contain_text("Email")
    expect(rows).to_have_count(found)
    expect(search_box(signed_in)).to_have_value(listed_user)


@pytest.mark.frontend
def test_the_search_placeholder_names_the_email_address_while_it_is_shown(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """Apply swaps only the rows, not the box, which takes the new placeholder from
    the table. A reload brings the picked columns back, and the placeholder with them."""
    list_school(school)
    without_email = "Search shown names and usernames"
    with_email = "Search shown names, usernames and email addresses"
    expect(search_box(signed_in)).to_have_attribute("placeholder", without_email)

    _pick_columns(signed_in, "Email")
    expect(search_box(signed_in)).to_have_attribute("placeholder", with_email)

    signed_in.reload()
    expect(_column_header(signed_in)).to_contain_text("Email")
    expect(search_box(signed_in)).to_have_attribute("placeholder", with_email)

    _pick_columns(signed_in, "Email")
    expect(search_box(signed_in)).to_have_attribute("placeholder", without_email)


@pytest.mark.frontend
def test_the_names_stay_ticked_and_shown(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """Their boxes are greyed out, so unticking every other column leaves the names."""
    list_school(school)
    menu = _column_menu(signed_in)

    _pick_columns(signed_in, "Roles", "Activated")
    _open_column_menu(signed_in)

    for label in ("Last name", "First name", "Username"):
        expect(menu.get_by_label(label, exact=True)).to_be_checked()
        expect(menu.get_by_label(label, exact=True)).to_be_disabled()
        expect(_column_header(signed_in)).to_contain_text(label)
    expect(menu.locator("input:enabled:checked")).to_have_count(0)
    expect(_column_header(signed_in)).not_to_contain_text("Roles")
    signed_in.reload()
    expect(_column_header(signed_in)).not_to_contain_text("Roles")
    expect(_column_header(signed_in)).to_contain_text("Username")


@pytest.mark.frontend
def test_a_reload_lists_the_picked_columns_in_one_request(
    signed_in: Page, list_school: Callable[..., None], school: str
) -> None:
    """The cookie comes with the page load. In local storage, which a page load does not
    send, the columns needed a second request for the region, which listed every user twice."""
    list_school(school)
    _pick_columns(signed_in, "Email")
    listings: list[str] = []
    signed_in.on(
        "request",
        lambda request: listings.append(request.url) if "/users?" in request.url else None,
    )

    signed_in.reload()

    expect(_column_header(signed_in)).to_contain_text("Email")
    # Long enough for a second request to have gone out.
    signed_in.wait_for_timeout(500)
    assert len(listings) == 1


@pytest.mark.frontend
def test_a_search_keeps_the_picked_columns(
    signed_in: Page, list_school: Callable[..., None], school: str, listed_user: str
) -> None:
    """Only Apply names the columns; every other request gets them from the cookie."""
    list_school(school)
    _pick_columns(signed_in, "Email")

    search(signed_in, listed_user)

    expect(_column_header(signed_in)).to_contain_text("Email")
    _open_column_menu(signed_in)
    expect(_column_menu(signed_in).get_by_label("Email", exact=True)).to_be_checked()
