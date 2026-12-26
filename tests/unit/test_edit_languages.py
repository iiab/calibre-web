"""The languages of a book after an edit, on its own page or in the list of books."""
import inspect
import os
from types import SimpleNamespace

import pytest
from babel import Locale
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import cps

cps.cli_param.gd_path = os.devnull

from cps import app, db, editbooks


@pytest.mark.parametrize("typed, languages, wrong", [
    ("English", ["eng"], []),
    ("English, ", ["eng"], []),
    (" ,French", ["fra"], []),
    ("", [], []),
    ("germ", ["eng", "fra"], ["germ"]),
    ("English, foo", ["eng", "fra"], ["foo"]),
])
def test_languages_typed_for_a_book_in_english_and_french(monkeypatch, typed, languages, wrong):
    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {"calibre": None}})
    db.Base.metadata.create_all(engine)
    with Session(engine) as session:
        monkeypatch.setattr(editbooks, "calibre_db", SimpleNamespace(session=session))
        monkeypatch.setattr(editbooks, "get_locale", lambda: Locale.parse("en"))
        book = db.Books("A book", "", "", None, None, "1", None, "", None, None, [])
        book.languages = [db.Languages("eng"), db.Languages("fra")]
        session.add(book)
        session.flush()
        invalid = []

        editbooks.edit_book_languages(typed, book, invalid=invalid)
        session.commit()

        assert sorted(language.lang_code for language in book.languages) == languages
        assert invalid == wrong
    engine.dispose()


@pytest.mark.parametrize("typed, edits", [
    ("English, ", [("title", "A title"), ("languages", "English")]),
    (" , ", [("title", "A title")]),
])
def test_blank_languages_are_ignored_for_selected_books(monkeypatch, typed, edits):
    done = []
    monkeypatch.setattr(editbooks, "_", str)
    monkeypatch.setattr(editbooks, "edit_book_param",
                        lambda param, vals, multi: done.append((param, vals["value"])) or [{"success": True}])

    with app.test_request_context(json={"selections": ["1"], "title": "A title", "languages": typed}):
        inspect.unwrap(editbooks.edit_selected_books)()

    assert done == edits
