import os
import re
from datetime import datetime
from types import SimpleNamespace

import jinja2
import pytest

import cps

cps.cli_param.gd_path = os.devnull

from cps import app, db
from cps.media_kind import media_kind

HERE = os.path.dirname(cps.__file__)


def item(*formats):
    return SimpleNamespace(data=[SimpleNamespace(format=name) for name in formats])


@pytest.mark.parametrize("formats, kind", [
    (("MP4",), "video"),
    (("WEBM",), "video"),
    (("MKV",), "video"),
    (("MP3",), "audio"),
    (("M4B",), "audio"),
    (("JPG",), "image"),
    (("SVG",), "image"),
    (("EPUB",), "book"),
    (("PDF",), "book"),
    (("TXT",), "book"),
    ((), "book"),
    # an item that holds files of several kinds takes the first of video, audio, image
    (("EPUB", "MP4"), "video"),     # a book that comes with a video
    (("MP4", "PDF"), "video"),      # a lesson with its handout
    (("PNG", "MP3"), "audio"),
    (("PDF", "PNG"), "image"),
    (("MP3", "MP4", "JPG", "EPUB"), "video"),
])
def test_an_item_has_one_kind(formats, kind):
    assert media_kind(item(*formats)) == kind


def test_templates_can_ask_for_the_kind():
    template = app.jinja_env.from_string("kind-{{ book|media_kind }}")

    assert template.render(book=item("MP4", "PDF")) == "kind-video"
    assert template.render(book=item("EPUB")) == "kind-book"


def test_a_row_of_the_library_has_its_kind():
    when = datetime(2026, 1, 1)
    lesson = db.Books("Lesson", "Lesson", "Unknown", when, when, "1.0", when, "Unknown/Lesson (1)", 1, [], [])
    assert media_kind(lesson) == "book"

    lesson.data.append(db.Data(1, "PDF", 1000, "Lesson - Unknown"))
    assert media_kind(lesson) == "book"
    lesson.data.append(db.Data(1, "MP4", 1000, "Lesson - Unknown"))
    assert media_kind(lesson) == "video"


def rendered_cover(book, square_covers=False):
    """The cover macro, rendered as a list page renders it, with stand-ins for what the application gives it"""
    pages = jinja2.Environment(loader=jinja2.FileSystemLoader(os.path.join(HERE, "templates")))
    pages.filters.update(media_kind=media_kind, get_cover_srcset=lambda book: f"/cover/{book.id}/sm 1x",
                         last_modified=lambda book: "0", get_series_srcset=lambda series: "",
                         cache_timestamp=lambda period: "0")
    pages.globals["url_for"] = lambda endpoint, book_id=0, resolution="og", **_: f"/cover/{book_id}/{resolution}"
    pages.globals["square_covers"] = lambda: square_covers
    return pages.from_string("{% import 'image.html' as image %}{{ image.book_cover(book) }}").render(book=book)


@pytest.mark.parametrize("formats, kind", [(("MP4",), "video"), (("OGG",), "audio"), (("PNG",), "image"),
                                           (("EPUB",), "book")])
def test_the_cover_macro_writes_the_kind_on_the_picture(formats, kind):
    book = item(*formats)
    book.title, book.id = "A title", 1

    classes = re.search(r'<img\s+class="([^"]*)"', rendered_cover(book)).group(1).split()

    assert "kind-" + kind in classes
    assert [name for name in classes if name.startswith("kind-")] == ["kind-" + kind]
    # the class the theme's own stylesheet draws a cover by is still there
    assert "bs5-cover-image" in classes


@pytest.mark.parametrize("theme, script", [("standard", True), ("caliblur", False)])
def test_the_list_pages_link_the_stylesheet_after_the_themes_own(theme, script):
    with open(os.path.join(HERE, "themes", theme, "templates", "layout.html")) as f:
        layout = f.read()
    sheets = re.findall(r"<link href=\"\{\{ url_for\('static', filename='css/([^']+)'\) \}\}\" rel=\"stylesheet\"", layout)

    # after each stylesheet that draws the tiles, so its rules come after theirs
    assert sheets.count("media-covers.css") == 1
    for theirs in ("style.css", "standard.css", "caliBlur.css", "caliBlur_override.css"):
        assert theirs not in sheets or sheets.index(theirs) < sheets.index("media-covers.css")
    # the script lays the standard theme's grid out again; caliBlur's tiles keep one size
    assert ("filename='js/media-covers.js'" in layout) is script
