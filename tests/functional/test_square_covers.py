"""Square covers feature tests."""

import os
from urllib.parse import urljoin

import pytest
from pytest_bdd import (
    given,
    parsers,
    scenario,
    then,
    when,
)
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.support.ui import WebDriverWait

from tests.functional.conftest import login_if_not_logged_in, visit_website

TILES = """[...document.querySelectorAll(".book .cover")].filter((tile) => tile.offsetWidth).map((tile) => {
    const cover = tile.querySelector("img:last-of-type"), copy = tile.querySelector(".square-cover-blur");
    const box = tile.getBoundingClientRect(), picture = cover.getBoundingClientRect();
    return {box: [box.width, box.height].map(Math.round), picture: [picture.width, picture.height].map(Math.round),
            fit: getComputedStyle(cover).objectFit, copy: copy && getComputedStyle(copy).display};
})
"""


def tiles(browser):
    """The covers of the first page, loaded anew"""
    browser.visit(urljoin(browser.url, "/"))
    return browser.evaluate_script(TILES)


def save_view_settings(browser, square_covers, theme):
    browser.visit(urljoin(browser.url, "/admin/viewconfig"))
    browser.find_by_css("[data-bs-target='#collapsefour']").first.click()
    assert browser.is_element_present_by_css("#collapsefour.show", wait_time=10), "Expected to see the view settings"
    browser.find_by_xpath(f"//select[@id='config_theme']/option[.='{theme}']").first.click()
    (browser.check if square_covers else browser.uncheck)("config_square_covers")
    browser.find_by_css("button[name='submit']").first.click()
    assert browser.is_element_present_by_id("flash_success", wait_time=10), "Expected to see the settings saved"


def press_the_button(browser, on):
    browser.find_by_id("square_covers").first.click()
    assert browser.is_element_present_by_css(f"#square_covers[aria-pressed='{str(on).lower()}']", wait_time=10), (
        "Expected the button to say whether it is on")


@pytest.fixture
def window(browser):
    """Leaves the window as it was"""
    size = browser.driver.get_window_size()
    yield
    browser.driver.set_window_size(size["width"], size["height"])


@pytest.fixture
def no_choice(browser):
    """Leaves the user who is logged in without a choice of their own, as on a new install"""
    def forget():
        browser.visit(urljoin(browser.url, "/"))
        browser.execute_script("""$.ajax({method: "post", async: false, contentType: "application/json",
            url: getPath() + "/ajax/view", data: JSON.stringify({covers: {square: null}})})""")
    yield forget
    forget()


@pytest.fixture
def view_settings(browser, no_choice, window):
    """Leaves the view settings as they are on a new install"""
    no_choice()
    yield
    save_view_settings(browser, False, "Standard Theme")


@scenario("square_covers.feature", "Show square covers by default")
def test_show_square_covers_by_default():
    """Show square covers by default"""


@scenario("square_covers.feature", "Choose square covers for oneself")
def test_choose_square_covers_for_oneself():
    """Choose square covers for oneself"""


@scenario("square_covers.feature", "Press the button on a page that was open for over an hour")
def test_press_the_button_on_a_page_that_was_open_for_over_an_hour():
    """Press the button on a page that was open for over an hour"""


@given("Calibre-Web is running and I am logged in as admin")
def _(browser, step_context):
    """Calibre-Web is running and I am logged in as admin"""
    visit_website(browser, step_context)
    login_if_not_logged_in(browser, "Admin", "changeme")


@given("the first page shows a book")
def _(browser):
    """the first page shows a book"""
    if not tiles(browser):
        browser.fill("btn-upload", os.path.join(os.getcwd(), "tests/functional/files/The_King_In_Yellow.epub"))
        assert browser.is_element_present_by_id("title", wait_time=10), "Expected to see the page of the book"


@when(parsers.parse("I choose the theme {theme} and show square covers by default"))
def _(browser, step_context, view_settings, theme):
    """I choose the theme <theme> and show square covers by default"""
    step_context["theme"] = theme
    save_view_settings(browser, True, theme)


@given(parsers.parse("I browse as {person}"))
def _(browser, window, no_choice, person):
    """I browse as <person>"""
    no_choice()
    if "guest" in person:
        browser.find_by_id("logout").first.click()
        assert browser.is_element_not_present_by_id("logout", wait_time=10), "Expected to be logged out"
    if "phone" in person:
        browser.driver.set_window_size(500, 800)
    browser.visit(urljoin(browser.url, "/"))


@given("the page has been open for over an hour")
def _(browser):
    """the page has been open for over an hour"""
    browser.execute_script("""window.openForAnHour = true;
        history.replaceState({}, null, "/page/2"); // as scrolling through a long list does
        $(document).on("ajaxSend", (event, request) => request.setRequestHeader("X-CSRFToken", "expired"))""")


@when("I press the button for square covers, which loads the page again")
def _(browser):
    """I press the button for square covers, which loads the page again"""
    browser.find_by_id("square_covers").first.click()
    # a browser refuses the question while it changes the page
    WebDriverWait(browser.driver, 10, ignored_exceptions=[WebDriverException]).until(
        lambda driver: driver.execute_script("return !window.openForAnHour && document.readyState === 'complete'"),
        "Expected the page to load again")
    assert "/page/" not in browser.url, "Expected the list to start again from its top"


@when("I press the button for square covers")
def _(browser):
    """I press the button for square covers"""
    press_the_button(browser, True)


def check_squares(browser, copy):
    covers = tiles(browser)
    assert covers, "Expected to see a book"
    for cover in covers:
        assert cover["box"][0] == cover["box"][1] and cover["picture"] == cover["box"], cover
        assert (cover["fit"], cover["copy"]) == ("contain", copy), cover


@then("each cover on the first page sits whole in a square, over a blurred copy of itself")
def _(browser):
    """each cover on the first page sits whole in a square, over a blurred copy of itself"""
    check_squares(browser, "block")


@then(parsers.parse("on a phone the rest of the square is {rest}"))
def _(browser, rest):
    """on a phone the rest of the square is <rest>"""
    browser.driver.set_window_size(500, 800)
    check_squares(browser, {"blurred": "block", "plain": "none"}[rest])


def check_own_shapes(browser):
    covers = tiles(browser)
    assert covers and all(cover["copy"] is None for cover in covers), covers
    # the book is upright, whatever else the library holds
    assert any(cover["box"][0] < cover["box"][1] for cover in covers), covers


@then("each cover has its own shape again once I uncheck the box")
def _(browser, step_context):
    """each cover has its own shape again once I uncheck the box"""
    save_view_settings(browser, False, step_context["theme"])
    check_own_shapes(browser)


@then("each cover has its own shape again once I press the button again")
def _(browser):
    """each cover has its own shape again once I press the button again"""
    press_the_button(browser, False)
    check_own_shapes(browser)
