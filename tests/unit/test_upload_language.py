"""The language a book takes on upload when its user shows only books in one language."""
import os
from types import SimpleNamespace

import pytest
from babel import Locale
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import cps

cps.cli_param.gd_path = os.devnull

from cps import app, db, editbooks


@pytest.fixture
def library(monkeypatch):
    """An empty library, in memory."""
    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {"calibre": None}})
    db.Base.metadata.create_all(engine)
    with Session(engine) as session:
        monkeypatch.setattr(editbooks, "calibre_db", SimpleNamespace(session=session))
        monkeypatch.setattr(editbooks, "get_locale", lambda: Locale.parse("en"))
        yield session
    engine.dispose()


def upload(library, monkeypatch, language, shown):
    """The languages of a new book whose file names `language`, from a user who shows only books in `shown`."""
    monkeypatch.setattr(editbooks, "current_user", SimpleNamespace(filter_language=lambda: shown))
    book = db.Books("A book", "", "", None, None, "1", None, "", None, None, [])
    library.add(book)
    with app.test_request_context():
        editbooks.edit_book_languages(language, book, upload_mode=True, invalid=[])
    library.commit()
    library.expire_all()
    return [row.lang_code for row in book.languages]


def languages_in(library):
    return [row.lang_code for row in library.query(db.Languages).order_by(db.Languages.lang_code)]


def test_upload_takes_the_shown_language_when_no_book_has_it(library, monkeypatch):
    assert upload(library, monkeypatch, "eng", shown="deu") == ["deu"]
    assert languages_in(library) == ["deu"]


def test_upload_takes_the_shown_language_a_book_has(library, monkeypatch):
    upload(library, monkeypatch, "deu", shown="all")

    assert upload(library, monkeypatch, "eng", shown="deu") == ["deu"]
    assert languages_in(library) == ["deu"]


def test_upload_takes_the_shown_language_a_book_has_without_a_known_name(library, monkeypatch):
    library.add(db.Languages("qaa"))

    assert upload(library, monkeypatch, "fra", shown="qaa") == ["qaa"]


@pytest.mark.parametrize("shown", ["all", "eng"])
def test_upload_keeps_its_language_when_its_user_shows_it(library, monkeypatch, shown):
    assert upload(library, monkeypatch, "eng", shown=shown) == ["eng"]


@pytest.mark.parametrize("language", ["", ",", "xx"], ids=["none", "a comma", "no language"])
@pytest.mark.parametrize("shown, languages", [("deu", ["deu"]), ("all", []), ("en_", []), ("", []), (None, [])])
def test_upload_without_a_language_takes_the_shown_one(library, monkeypatch, language, shown, languages):
    assert upload(library, monkeypatch, language, shown=shown) == languages
    assert languages_in(library) == languages


def test_upload_in_several_languages_keeps_them(library, monkeypatch):
    assert sorted(upload(library, monkeypatch, "eng,fra", shown="deu")) == ["eng", "fra"]


def test_upload_keeps_its_language_when_the_shown_one_is_no_language(library, monkeypatch):
    upload(library, monkeypatch, "eng", shown="all")

    assert upload(library, monkeypatch, "deu", shown="en_") == ["deu"]
    assert languages_in(library) == ["deu", "eng"]
