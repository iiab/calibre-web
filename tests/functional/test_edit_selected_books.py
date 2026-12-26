"""Edit selected books feature tests."""

import os
from urllib.parse import urljoin

from pytest_bdd import (
    given,
    scenario,
    then,
    when,
)

from tests.functional.conftest import login_if_not_logged_in, visit_website

LANGUAGE = "Creole; Haitian"
SUGGESTION = f'//*[contains(@class, "tt-suggestion")][.="{LANGUAGE}"]'


def languages_in_list(browser):
    """The languages of each book, from a list of books loaded anew"""
    browser.visit(urljoin(browser.url, "/table"))
    if not browser.is_element_present_by_name("btSelectItem", wait_time=10):
        return []
    return browser.evaluate_script('$("#books-table").bootstrapTable("getData").map((book) => book.languages)')


@scenario("edit_selected_books.feature", "Set the language of all books")
def test_set_language_of_all_books():
    """Set the language of all books"""


@given("Calibre-Web is running and I am logged in as admin")
def _(browser, step_context):
    """Calibre-Web is running and I am logged in as admin"""
    visit_website(browser, step_context)
    login_if_not_logged_in(browser, "Admin", "changeme")


@given("the library has a book")
def _(browser):
    """the library has a book"""
    if not languages_in_list(browser):
        browser.fill("btn-upload", os.path.join(os.getcwd(), "tests/functional/files/The_King_In_Yellow.epub"))
        assert browser.is_element_present_by_id("title", wait_time=10), "Expected to see the page of the book"


@when("I select all books and type part of a language's name")
def _(browser, step_context):
    """I select all books and type part of a language's name"""
    step_context["languages"] = languages_in_list(browser)
    browser.find_by_name("btSelectAll").first.click()
    browser.find_by_id("edit_selected_books").click()
    # Once it has faded in, the form takes the focus, which would close the suggestions
    assert browser.is_element_present_by_css("#edit_selected_modal:focus", wait_time=10), "Expected to see the form"
    browser.find_by_id("languages_input").type("haitian")


@then("I should see the whole name suggested")
def _(browser):
    """I should see the whole name suggested"""
    assert browser.is_element_present_by_xpath(SUGGESTION, wait_time=10), "Expected to see the language"


@then("each book takes the language I choose")
def _(browser):
    """each book takes the language I choose"""
    browser.find_by_xpath(SUGGESTION).click()
    browser.find_by_id("edit_selected_confirm").click()
    assert browser.is_element_present_by_id("flash_success", wait_time=10), "Expected to see the changes applied"
    assert set(languages_in_list(browser)) == {LANGUAGE}


@scenario("edit_selected_books.feature", "Save part of a language's name")
def test_save_part_of_a_language_name():
    """Save part of a language's name"""


@when("I save it as it is")
def _(browser):
    """I save it as it is"""
    browser.find_by_id("edit_selected_confirm").click()


@then("I should see that it is no language")
def _(browser):
    """I should see that it is no language"""
    assert browser.is_element_present_by_id("flash_danger", wait_time=10), "Expected to see an error"


@then("each book keeps its languages")
def _(browser, step_context):
    """each book keeps its languages"""
    assert any(step_context["languages"]), "Expected a book with a language"
    assert languages_in_list(browser) == step_context["languages"]
