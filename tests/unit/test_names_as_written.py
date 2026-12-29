"""The menu and the lists show a custom property's name as it is written, and their own words in the reader's language."""
import os
import re
from types import SimpleNamespace

import pytest
from flask import Flask
from flask_babel import Babel
from flask_themes2 import Themes
from markupsafe import Markup
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import cps

cps.cli_param.gd_path = os.devnull

from cps import app, db, jinjia, render_template, ub, web

THEMES = {"standard": 0, "caliBlur": 1}
# "Title" is also a word of Calibre-Web, "Titre" in French
NAMES = ["% complete", "100 % of %(what)s", "<b>Size</b>", "Title", "Reader's age: from"]


@pytest.fixture(scope="module")
def site():
    """Calibre-Web's templates and translations in an application of their own; a link to a page is just "#"."""
    site = Flask("cps")
    site.secret_key = "test"
    site.register_blueprint(jinjia.jinjia)
    site.jinja_env.filters["media_kind"] = app.jinja_env.filters["media_kind"]
    site.jinja_env.globals["csrf_token"] = lambda: ""
    site.context_processor(lambda: {"current_user": web.current_user})
    site.url_build_error_handlers.append(lambda error, endpoint, values: "#")
    Themes().init_themes(site)
    Babel(site, locale_selector=lambda: web.current_user.locale)
    return site


@pytest.fixture
def library(monkeypatch):
    """An empty library with one custom property, for somebody who sees the whole menu."""
    user = SimpleNamespace(id=1, name="ann", locale="en", is_anonymous=False, is_authenticated=True, denied=[""],
                           role_admin=lambda: False, role_upload=lambda: False, filter_language=lambda: "all",
                           list_denied_tags=lambda: [""], list_allowed_tags=lambda: [""],
                           check_visibility=lambda element: True, get_view_property=lambda page, name: None)
    column = SimpleNamespace(id=1, name="", datatype="text")
    config = SimpleNamespace(config_theme=0, config_calibre_web_title="Library", config_upload_formats="epub",
                             config_read_column=0, config_restricted_column=0, db_configured=True)
    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {"calibre": None}})
    db.Base.metadata.create_all(engine)
    ub.Base.metadata.create_all(engine)
    with Session(engine) as session:
        calibre_db = type("Library", (db.CalibreDB,), {
            "config": config, "session": session, "create_functions": lambda self: None,
            "get_browseable_cc_columns": lambda self, config: [column]})()
        monkeypatch.setattr(cps, "calibre_db", calibre_db)
        monkeypatch.setattr(web, "calibre_db", calibre_db)
        monkeypatch.setattr(web, "get_browseable_custom_column", lambda column_id: column)
        monkeypatch.setattr(web, "get_custom_column_entries", lambda *asked, **order: [])
        monkeypatch.setattr(db, "cc_classes", {1: SimpleNamespace(value=db.Books.title)})
        monkeypatch.setattr(ub, "session", session)
        monkeypatch.setattr(render_template, "config", config)
        for module in (db, web, render_template):
            monkeypatch.setattr(module, "current_user", user)
        yield SimpleNamespace(user=user, column=column, config=config)
    engine.dispose()


@pytest.fixture
def ask_for(library, site):
    """The page that a function of web.py gives, in a theme and a language."""
    def ask(function, theme, language, *values):
        library.config.config_theme = THEMES[theme]
        library.user.locale = language
        with site.test_request_context():
            return getattr(function, "__wrapped__", function)(*values)
    return ask


def heading(page):
    """The heading above a list, as a reader sees it."""
    return Markup(re.search(r"<h([12]) class=[^>]*>(.*?)</h\1>", page, re.DOTALL).group(2)).striptags()


def menu(page):
    """The entries of the menu by their id, as a reader sees them."""
    return {name: Markup(text).striptags() for name, text in
            re.findall(r'<li id="nav_(\w+)"[^>]*><a [^>]*><i [^>]*></i>(.*?)</a>', page, re.DOTALL)}


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("language", ["en", "fr"])
@pytest.mark.parametrize("name", NAMES)
def test_a_custom_property_is_named_as_it_is_written(library, ask_for, name, language, theme):
    library.column.name = name

    page = ask_for(web.custom_property_list, theme, language, 1)

    assert menu(page)["custom_column_1"] == heading(page) == name


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("language, authors, series, languages", [
    ("en", "Authors", "Series", "Languages"), ("fr", "Auteurs", "Séries", "Langues"),
])
def test_the_menu_and_the_lists_stay_translated(ask_for, theme, language, authors, series, languages):
    page = ask_for(web.author_list, theme, language)

    entries = menu(page)
    assert (entries["author"], entries["serie"], entries["lang"]) == (authors, series, languages)
    assert heading(page) == authors
    assert f"<title>Library | {authors}</title>" in page
    # the series come as a grid
    assert heading(ask_for(web.series_list, theme, language)) == series
