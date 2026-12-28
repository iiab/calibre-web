"""The pages for videos, audio, images and books, and the names in the sidebar."""
import os
from types import SimpleNamespace

import pytest
from flask import Flask, url_for
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import cps

cps.cli_param.gd_path = os.devnull

from cps import app, constants, db, render_template, ub, web

# each item, its files, and the pages that list it
ITEMS = [
    ("A lesson", ["MP4"], ["videos"]),
    ("A lesson with its handout", ["MP4", "PDF"], ["videos", "books"]),
    ("A lesson in two video files", ["WEBM", "MKV"], ["videos"]),
    ("A talk", ["MP3"], ["audios"]),
    ("A talking book", ["M4B", "EPUB"], ["audios", "books"]),
    ("A song on film", ["OGG", "WEBM"], ["audios", "videos"]),
    ("A map", ["PNG"], ["images"]),
    ("A drawing", ["svg"], ["images"]),
    ("A novel", ["EPUB"], ["books"]),
    ("A book in an old format", ["LRF"], ["books"]),
    ("A record without a file", [], ["books"]),
]


def listed_on(page):
    return sorted(title for title, _, pages in ITEMS if page in pages)


@pytest.fixture
def user(monkeypatch):
    """Somebody who sees every item, and the random row above a list."""
    user = SimpleNamespace(id=1, is_anonymous=False, denied=[""],
                           role_admin=lambda: False, filter_language=lambda: "all",
                           list_denied_tags=lambda: user.denied, list_allowed_tags=lambda: [""],
                           show_detail_random=lambda: True, set_view_property=lambda *stored: None)
    for module in (db, web, render_template):
        monkeypatch.setattr(module, "current_user", user)
    return user


@pytest.fixture
def library(monkeypatch, user):
    """The items above in a library in memory, with the page a browser asks for given back as it is rendered."""
    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {"calibre": None}})
    db.Base.metadata.create_all(engine)
    ub.Base.metadata.create_all(engine)
    config = SimpleNamespace(config_read_column=0, config_restricted_column=0, config_books_per_page=60,
                             config_random_books=60, db_configured=False)
    with Session(engine) as session:
        for title, formats, _ in ITEMS:
            book = db.Books(title, title, "", None, None, "1", None, "", None, None, [])
            book.data = [db.Data(None, name, 1000, title) for name in formats]
            session.add(book)
        session.commit()
        calibre_db = type("Library", (db.CalibreDB,), {"config": config, "session": session})()
        monkeypatch.setattr(web, "calibre_db", calibre_db)
        monkeypatch.setattr(web, "config", config)
        monkeypatch.setattr(render_template, "config", config)
        monkeypatch.setattr(ub, "session", session)
        monkeypatch.setattr(web, "_", lambda text, **values: text % values if values else text)
        monkeypatch.setattr(render_template, "_", str)
        monkeypatch.setattr(web, "render_title_template", lambda template, **values: SimpleNamespace(**values))
        yield session
    engine.dispose()


def titles(entries):
    return sorted(entry.Books.title for entry in entries)


def ask_for(page, order="old", number=1):
    return web.render_books_list(page, order, 1, number)


@pytest.mark.parametrize("page, title", [
    ("videos", "Videos"), ("audios", "Audio"), ("images", "Images"), ("books", "Books"),
])
def test_a_page_lists_the_items_that_hold_its_kind(library, page, title):
    shown = ask_for(page)

    assert (shown.title, shown.page) == (title, page)
    assert titles(shown.entries) == listed_on(page)
    assert shown.pagination.total_count == len(listed_on(page))
    # and nothing of another kind in the random row above it
    assert titles(shown.random) == listed_on(page)


def test_the_first_page_lists_everything(library):
    shown = ask_for("newest")

    assert shown.title == "All Media"
    assert titles(shown.entries) == sorted(title for title, _, _ in ITEMS)


def test_a_page_leaves_out_what_the_user_may_not_see(library, user):
    lesson = library.query(db.Books).filter(db.Books.title == "A lesson").one()
    lesson.tags.append(db.Tags("Teachers"))
    library.commit()
    user.denied = ["Teachers"]

    shown = ask_for("videos")

    assert titles(shown.entries) == titles(shown.random) == ["A lesson in two video files",
                                                             "A lesson with its handout", "A song on film"]


def test_a_page_comes_in_the_order_and_part_asked_for(library):
    web.config.config_books_per_page = 3

    first, second = ask_for("videos", "zyx"), ask_for("videos", "zyx", 2)

    assert [entry.Books.title for entry in first.entries] == [
        "A song on film", "A lesson with its handout", "A lesson in two video files"]
    assert [entry.Books.title for entry in second.entries] == ["A lesson"]


def test_a_page_without_items_is_empty(library):
    library.query(db.Data).filter(db.Data.format.in_(["PNG", "SVG"])).delete()
    library.commit()

    shown = ask_for("images")

    assert (shown.entries, shown.random) == ([], [])


def test_the_random_row_stays_off_for_who_turned_it_off(library, user):
    user.show_detail_random = lambda: False

    assert not isinstance(ask_for("videos").random, list)


def test_each_name_in_the_sidebar_opens_its_page(library):
    with app.test_request_context():
        sidebar, _ = render_template.get_sidebar_config({"content": None})
    site = Flask("site")
    site.register_blueprint(web.web)

    with site.test_request_context():
        links = [url_for(entry["link"], data=entry["page"], sort_param="abc") for entry in sidebar[1:5]]
    opened = [site.url_map.bind("localhost").match(link) for link in links]

    assert links == ["/videos/abc", "/audios/abc", "/images/abc", "/books/abc"]
    assert [(name, asked["data"], asked["sort_param"]) for name, asked in opened] == [
        ("web.books_list", page, "abc") for page in ("videos", "audios", "images", "books")]


def test_only_the_books_page_is_named_books(library):
    with app.test_request_context():
        sidebar, _ = render_template.get_sidebar_config({"content": None})

    assert [(entry["text"], entry["page"]) for entry in sidebar[:5]] == [
        ("All Media", "newest"), ("Videos", "videos"), ("Audio", "audios"), ("Images", "images"), ("Books", "books")]
    assert [entry["text"] for entry in sidebar if "Book" in entry["text"]] == ["Books"]
    # these five are always shown, so the settings offer no box to hide them
    assert not any(entry["config_show"] for entry in sidebar if entry["visibility"] == constants.SIDEBAR_RECENT)
