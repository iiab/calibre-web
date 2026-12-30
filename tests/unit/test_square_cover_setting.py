import glob
import os
import re
from types import SimpleNamespace

import jinja2
import pytest
from cryptography.fernet import Fernet
from flask import Flask
from sqlalchemy import create_engine, text
from sqlalchemy.orm import scoped_session, sessionmaker

import cps

cps.cli_param.gd_path = os.devnull

from cps import admin, config_sql, cw_login, jinjia, themes, ub
from cps.MyLoginManager import MyLoginManager
from tests.unit.test_media_kind import item, rendered_cover


def pictures(page):
    """The attributes of each picture, those without a value under "rest" """
    value = r'([a-z]+)="([^"]*)"'
    return [dict(re.findall(value, picture), rest=re.sub(value, "", picture).split())
            for picture in re.findall(r"<img(.*?)/>", page, re.S)]


@pytest.mark.parametrize("formats", [("MP4",), ("OGG",), ("PNG",), ("EPUB",)])
def test_a_square_holds_the_cover_over_a_copy_of_itself(formats):
    book = item(*formats)
    book.title, book.id = "A title", 1

    copy, cover = pictures(rendered_cover(book, square_covers=True))

    # one address for both, so a browser asks for the picture once, and only when the tile comes near
    assert copy["src"] == cover["src"] == "/cover/1/og"
    assert copy["srcset"] == cover["srcset"] == "/cover/1/sm 1x"
    assert copy["loading"] == cover["loading"] == "lazy"
    # hidden until a style sheet shows it, so paper has each cover once
    assert ("hidden" in copy["rest"], "hidden" in cover["rest"]) == (True, False)
    # a screen reader names the item once
    assert (copy["alt"], cover["alt"]) == ("", "A title")
    # no picture has a kind, whose own shape would come before the square
    assert (copy["class"], cover["class"]) == ("square-cover-blur", "square-cover-image")


def test_without_the_switch_a_cover_is_one_picture_with_its_kind():
    book = item("MP4")
    book.title, book.id = "A title", 1

    page = rendered_cover(book)

    assert [picture["class"].split()[-1] for picture in pictures(page)] == ["kind-video"]
    assert "square-cover" not in page


@pytest.fixture
def settings(tmp_path, monkeypatch):
    """The settings of an older install, whose table has no such switch yet"""
    monkeypatch.setattr(cps.cli_param, "logpath", str(tmp_path / "calibre-web.log"))
    (tmp_path / "metadata.db").touch()
    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    config_sql._Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    session.add(config_sql._Settings(config_calibre_dir=str(tmp_path)))
    session.commit()
    session.execute(text("ALTER TABLE settings DROP COLUMN config_square_covers"))
    session.commit()

    config_sql._migrate_table(session, config_sql._Settings)

    config = config_sql.ConfigSQL()
    config._session, config._fernet, config.cli = session, Fernet(Fernet.generate_key()), SimpleNamespace()
    config.load()
    yield config
    session.remove()
    engine.dispose()


def test_an_older_install_starts_with_the_switch_off(settings):
    assert settings.config_square_covers is False


@pytest.fixture
def save_form(settings, monkeypatch):
    monkeypatch.setattr(admin, "config", settings)
    monkeypatch.setattr(admin, "view_configuration", lambda: None)
    monkeypatch.setattr(admin, "flash", lambda *_, **__: None)
    monkeypatch.setattr(admin, "_", str)

    def save(**form):
        with cps.app.test_request_context("/admin/viewconfig", method="POST", data=form):
            admin.update_view_configuration.__wrapped__.__wrapped__()
    return save


def test_the_view_settings_turn_the_switch_on_and_off(settings, save_form):
    for form, on in (({"config_square_covers": "on"}, True), ({}, False)):
        save_form(**form)
        settings.load()
        assert settings.config_square_covers is on, "Expected the choice to be kept after a restart"


def test_a_form_that_cannot_be_saved_leaves_the_switch(settings, save_form):
    with pytest.raises(ValueError):
        save_form(config_square_covers="on", config_books_per_page="many")

    assert settings.config_square_covers is False


@pytest.fixture
def user(settings, monkeypatch):
    """Somebody who is logged in, on the library with the settings above"""
    user = ub.User(name="Somebody", view_settings={})
    monkeypatch.setattr(ub, "session", SimpleNamespace(commit=lambda: None))
    monkeypatch.setattr(jinjia, "config", settings)
    monkeypatch.setattr(jinjia, "current_user", user)
    return user


@pytest.mark.parametrize("default", [False, True])
def test_a_user_without_a_choice_has_the_look_of_the_admin(settings, user, default):
    settings.config_square_covers = default

    assert jinjia.square_covers() is default


@pytest.mark.parametrize("choice", [False, True])
def test_the_choice_of_a_user_comes_before_the_look_of_the_admin(settings, user, choice):
    user.set_view_property("covers", "square", not choice)
    user.set_view_property("covers", "square", choice)

    for default in (False, True):
        settings.config_square_covers = default
        assert jinjia.square_covers() is choice


@pytest.mark.parametrize("kept", [None, "x", [], {"covers": "x"}, {"covers": [1]}, {"covers": {"square": "false"}},
                                  {"covers": {"square": 1}}])
def test_settings_edited_by_hand_count_as_no_choice(settings, user, kept):
    user.view_settings = kept

    for default in (False, True):
        settings.config_square_covers = default
        assert jinjia.square_covers() is default


@pytest.fixture(params=["basic", "strong"])
def guest_browser(monkeypatch, request):
    """A guest's browser on a site with the session protection of the parameter"""
    monkeypatch.setattr(ub.Anonymous, "loadSettings", lambda guest: None)
    site = Flask(__name__)
    site.secret_key = "of this test"
    logins = MyLoginManager(site)
    logins.anonymous_user, logins.session_protection = ub.Anonymous, request.param
    logins.user_loader(lambda *login: None)
    guest = cw_login.current_user
    site.add_url_rule("/choose/<choice>", "choose",
                      lambda choice: guest.set_view_property("covers", "square", choice) or "")
    site.add_url_rule("/page", "page", lambda: guest.get_view_property("covers", "square") or "none")
    return site.test_client()


def test_a_guest_keeps_each_new_choice(guest_browser):
    for choice in ("square", "own shape", "square"):
        guest_browser.get("/choose/" + choice)
        assert guest_browser.get("/page").text == choice


def test_an_answer_that_changes_nothing_does_not_bring_back_an_earlier_choice(guest_browser):
    guest_browser.get("/choose/square")
    guest_browser.get("/page")

    assert "Set-Cookie" not in guest_browser.get("/page").headers


@pytest.mark.parametrize("on, pressed", [(True, "true"), (False, "false")])
def test_the_button_tells_a_screen_reader_what_it_is_and_whether_it_is_on(on, pressed):
    pages = jinja2.Environment(loader=jinja2.FileSystemLoader(os.path.join(os.path.dirname(cps.__file__), "templates")))
    pages.filters.update(dict.fromkeys(["get_cover_srcset", "get_series_srcset", "media_kind", "last_modified", "cache_timestamp"], str))
    pages.globals.update(_=str, csrf_token=lambda: "a token", square_covers=lambda: on)

    page = pages.from_string("{% import 'image.html' as image %}{{ image.square_covers_button() }}").render()

    button = dict(re.findall(r'([a-z-]+)="([^"]*)"', re.search("<button(.*?)>", page).group(1)))
    assert (button["type"], button["aria-label"], button["aria-pressed"]) == ("button", "Square covers", pressed)
    assert ("active" in button["class"].split()) is on
    # a page without a form has no other token, and the choice of a guest isn't kept without one
    assert '<input type="hidden" name="csrf_token" value="a token">' in page


def pages_with_covers():
    root = os.path.join(os.path.dirname(cps.__file__), "themes")
    for path in sorted(glob.glob(os.path.join(root, "*", "templates", "*.html"))):
        with open(path) as f:
            page = f.read()
        if "image.book_cover(" in page:
            yield pytest.param(page, id=os.path.relpath(path, root))


@pytest.mark.parametrize("page", pages_with_covers())
def test_each_page_with_covers_has_the_button_on_a_phone_too(page):
    rows = re.findall(r'<div class="filterheader[^"]*', page)

    assert rows and len(rows) == page.count("image.square_covers_button()"), "Expected the button in each row"
    assert not any(" d-none" in row for row in rows), "Expected the row to show on a phone"


@pytest.mark.parametrize("theme", [theme["identifier"] for theme in themes.get_available_themes()])
def test_each_theme_has_the_switch_and_names_it_on_the_page(theme):
    folder = os.path.join(os.path.dirname(cps.__file__), "themes", theme, "templates")
    with open(os.path.join(folder, "config_view_edit.html")) as f:
        settings = f.read()
    with open(os.path.join(folder, "layout.html")) as f:
        body = re.search(r"<body class=\"(.*?)\"[ >]", f.read()).group(1)

    box = re.findall(r'<input type="checkbox" name="config_square_covers"(.*?)>\n', settings)
    assert len(box) == 1 and 'aria-describedby="square_covers_help"' in box[0]
    assert settings.count('id="square_covers_help"') == 1, "Expected the box to say who it is for"
    for on in (True, False):
        names = cps.app.jinja_env.from_string(body).render(square_covers=lambda: on, page="index")
        assert ("square-covers" in names.split()) is on
