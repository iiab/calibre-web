"""Unit tests for the author, publisher and date a downloaded video's book takes."""

import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

import cps

cps.cli_param.gd_path = os.devnull

from cps import db, editbooks, media_metadata
from cps.constants import BookMeta
from cps.tasks import download

VIDEO = "https://example.org/watch?v=lesson"


@pytest.mark.parametrize("record, author", [
    ({"uploader": "Lekol / Jaden_2: Sid", "uploader_id": "@jaden"}, "Lekol / Jaden_2: Sid"),
    # the names of whoever is seen or heard in the video are not its author's
    ({"uploader": "A teacher", "channel": "Lessons", "artists": ["A singer"], "creators": ["A", "B"]}, "A teacher"),
    ({"uploader": None, "channel": "Lessons", "uploader_id": "@lessons"}, "Lessons"),
    ({"uploader_id": "@lessons"}, "@lessons"),
    ({"uploader_id": 12345}, "12345"),
    ({"uploader": "Science | A | B"}, "Science \uff5c A \uff5c B"),  # Calibre-Web shows a plain | as a comma
    ({"uploader": "Tom & Jerry"}, "Tom \uff06 Jerry"),  # and takes a plain & for the start of another author
    ({"uploader": "unknown"}, ""),
    ({"uploader": "www.example.org:8080", "webpage_url_domain": "example.org:8080"}, ""),
    ({"uploader": None}, ""),
    ({}, ""),
])
def test_author_is_who_published_the_video(record, author):
    assert download.video_author(record) == author


YOUTUBE = "https://www.youtube.com/watch?v=aYAGB11YrSs"
OWN = {"original_url": YOUTUBE, "uploader": "Tom & Jerry_1", "extractor_key": "Youtube", "upload_date": "20261201"}
COPY = {"original_url": "https://web.archive.org/web/20261210000000/" + YOUTUBE, "uploader": "Tom and Jerry",
        "extractor_key": "YoutubeWebArchive", "upload_date": "20261130"}
# yt-dlp knows no name for this archive, and gives its address as the uploader
OTHER_COPY = {"original_url": "https://ghostarchive.org/varchive/aYAGB11YrSs", "uploader": "ghostarchive.org",
              "extractor_key": "Generic", "webpage_url_domain": "ghostarchive.org"}


@pytest.mark.parametrize("records, author, publisher, date", [
    # YouTube refused the video, and lb took a copy
    ([COPY], "Tom and Jerry", "Youtube", "2026-11-30"),
    ([OTHER_COPY], "", "Youtube", ""),
    # what YouTube says comes first, whichever line does
    ([OWN, COPY], "Tom \uff06 Jerry_1", "Youtube", "2026-12-01"),
    ([COPY, OWN], "Tom \uff06 Jerry_1", "Youtube", "2026-12-01"),
    # a copy of another video
    ([{**COPY, "original_url": COPY["original_url"][:-1] + "x"}], "", "", ""),
])
def test_copy_from_an_archive_says_what_youtube_does_not(records, author, publisher, date):
    record = download.read_video_record([json.dumps(record) + "\n" for record in records], YOUTUBE)
    assert (download.video_author(record), download.video_publisher(record), download.video_date(record)) == (author, publisher, date)


@pytest.mark.parametrize("site, domain, publisher", [
    ("Youtube", "youtube.com", "Youtube"),
    ("Generic", "www.example.org", "example.org"),
    ("HTML5MediaEmbed", "lessons.example.org:8080", "lessons.example.org"),
    ("Generic", "lise:secret@example.org", "example.org"),
    ("Generic", None, ""),
    (None, None, ""),
])
def test_publisher_is_the_site(site, domain, publisher):
    assert download.video_publisher({"extractor_key": site, "webpage_url_domain": domain}) == publisher


@pytest.mark.parametrize("record, date", [
    ({"upload_date": "20261201"}, "2026-12-01"),
    ({"upload_date": "20261201", "release_date": "20261224"}, "2026-12-24"),
    ({"upload_date": None}, ""),
    ({}, ""),
])
def test_date_is_the_day_the_video_came_out(record, date):
    assert download.video_date(record) == date


@pytest.fixture
def authors(monkeypatch):
    """A library that has the author Jean-Paul."""
    engine = create_engine("sqlite://")
    event.listen(engine, "connect", lambda connection, _: connection.create_function("lower", 1, db.lcase))
    db.Authors.__table__.create(engine)
    monkeypatch.setattr(editbooks.helper, "get_sorted_author", lambda name: name)
    with Session(engine) as session:
        session.add(db.Authors("Jean-Paul", "Jean-Paul"))
        session.commit()
        yield session


@pytest.mark.parametrize("name, in_library", [
    ("Jean_Paul", ["Jean-Paul", "Jean_Paul"]),
    ("Jean%", ["Jean%", "Jean-Paul"]),
    ("jean-paul", ["jean-paul"]),  # the same author, who takes the new spelling
])
def test_author_with_another_sign_in_the_name_is_another_author(authors, monkeypatch, name, in_library):
    book_authors = []
    editbooks.add_objects(book_authors, db.Authors, authors, "author", [name])
    assert [author.name for author in book_authors] == [name]
    assert sorted(author.name for author in authors.query(db.Authors)) == in_library


def test_new_book_is_filed_under_its_own_author(authors, monkeypatch):
    monkeypatch.setattr(editbooks, "calibre_db", SimpleNamespace(session=authors, check_exists_book=lambda *args: None))
    monkeypatch.setattr(editbooks, "prepare_authors", lambda names, *args: [names])
    monkeypatch.setattr(editbooks, "config", SimpleNamespace(get_book_path=lambda: "", config_use_google_drive=False))
    monkeypatch.setattr(editbooks, "_", lambda text: text)
    sort, names, author = editbooks.prepare_authors_on_upload("A lesson", "Jean_Paul")
    assert (sort, names, author.name) == ("Jean_Paul", ["Jean_Paul"], "Jean_Paul")


@pytest.mark.parametrize("record, handed_over", [
    ({"uploader": "Lekol / Jaden_2: Sid", "extractor_key": "Vimeo", "upload_date": "20261201"},
     {"author": "Lekol / Jaden_2: Sid", "publisher": "Vimeo", "pubdate": "2026-12-01"}),
    ({"extractor_key": "Generic", "webpage_url_domain": "example.org"},
     {"author": "", "publisher": "example.org", "pubdate": ""}),
    (None, {}),  # no line for the video: the book keeps what the file gave
])
def test_download_hands_over_what_the_record_names(tmp_path, monkeypatch, record, handed_over):
    film = tmp_path / "lesson_[lesson].mp4"
    film.write_bytes(b"film")
    database = tmp_path / "xklb-metadata.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE media (path TEXT, webpath TEXT, size INT)")
        conn.execute("INSERT INTO media VALUES (?, ?, NULL)", (str(film), VIDEO))
    conn.close()
    handed = {}

    def lb_wrapper(command, env, **kwargs):
        Path(env["VIDEO_RECORD"]).write_text(json.dumps({"original_url": VIDEO, **record}) if record else "")
        return SimpleNamespace(poll=lambda: 0, wait=lambda: 0)

    def add_to_library(self, requested_file, **reported):
        handed.update(reported)
        return 7, "A lesson", str(tmp_path), []

    monkeypatch.setattr(download, "XKLB_DB_FILE", str(database))
    monkeypatch.setattr(download, "get_temp_dir", lambda: str(tmp_path))
    monkeypatch.setattr(download, "process_open", lb_wrapper)
    monkeypatch.setattr(download.TaskDownload, "_add_to_library", add_to_library)
    download.TaskDownload("Downloading", VIDEO, "lise", None, 8, "not_live").run(None)

    assert handed == {"languages": "", **handed_over}


@pytest.mark.parametrize("reported, author", [
    ({"author": "Lekol Jaden"}, "Lekol Jaden"),
    ({"author": ""}, "Unknown"),  # the site names nobody, and its address is in the folder's name
    ({}, "www.example.org"),
])
def test_book_is_by_whom_the_site_names(tmp_path, monkeypatch, authors, reported, author):
    film = tmp_path / "lesson.mp4"
    film.write_bytes(b"film")
    meta = BookMeta(file_path=str(film), extension=".mp4", title="A lesson", author="www.example.org", cover=None,
                    description="", tags="", series="", series_id="", languages="", publisher="", pubdate="", identifiers=[])

    class BookReached(Exception):
        pass

    def create_book_on_upload(modify_date, meta):
        raise BookReached(editbooks.prepare_authors(meta.author, ""))

    authors.connection().connection.connection.create_function("uuid4", 0, lambda: "")
    monkeypatch.setattr(editbooks, "calibre_db", SimpleNamespace(session=authors, create_functions=lambda config: None))
    monkeypatch.setattr(editbooks, "file_handling_on_upload", lambda requested_file: (meta, None))
    monkeypatch.setattr(editbooks, "create_book_on_upload", create_book_on_upload)
    monkeypatch.setattr(editbooks, "_", lambda text: text)
    with pytest.raises(BookReached) as reached:
        editbooks.move_mediafile(str(film), **reported)
    assert reached.value.args == ([author],)


def test_later_request_takes_nothing_back(tmp_path, monkeypatch):
    """yt-dlp puts picture and sound together, then lb asks the site again for the subtitles, and is told less."""
    yt_dlp = pytest.importorskip("yt_dlp")
    file = tmp_path / "record.json"
    file.touch()
    monkeypatch.setenv("VIDEO_RECORD", str(file))
    conf = Path(download.__file__).parents[2] / "scripts" / "yt-dlp-record.conf"
    options = yt_dlp.parse_options([f"--config-locations={conf}"]).ydl_opts
    formats = [{"format_id": "picture", "url": VIDEO + "/picture.mp4", "ext": "mp4", "vcodec": "h264", "acodec": "none"},
               {"format_id": "sound", "url": VIDEO + "/sound.m4a", "ext": "m4a", "vcodec": "none", "acodec": "aac"}]
    video = {"id": "abc", "title": "A lesson", "extractor": "vimeo", "extractor_key": "Vimeo", "original_url": VIDEO}
    told = {"uploader": "Lekol Jaden", "timestamp": 1796094000}  # 1 December 2026, 03:00 UTC
    with yt_dlp.YoutubeDL({**options, "format": "bv+ba", "quiet": True}) as ydl:
        monkeypatch.setattr(ydl, "process_info", lambda chosen: ydl.run_all_pps("after_move", chosen))  # no download
        ydl.process_ie_result({**video, **told, "formats": [dict(format) for format in formats]})
        ydl.process_ie_result({**video, "formats": [dict(format) for format in formats]}, download=False)

    with open(file) as record_file:
        record = download.read_video_record(record_file, VIDEO)
    assert (download.video_author(record), download.video_publisher(record), download.video_date(record)) == (
        "Lekol Jaden", "Vimeo", "2026-12-01")


@pytest.mark.parametrize("folders, uploaded, author, publisher, day", [
    ("calibre-web/Youtube/Lekol_Jaden", 1764590400, "Lekol Jaden", "Youtube", "2025-12-01"),  # as lb-wrapper lays them out
    ("calibre-web/Generic", 1764590400, "Unknown", "", "2025-12-01"),  # the site names nobody
    ("films", 1764590400, "Unknown", "", "2025-12-01"),
    ("calibre-web/Youtube/A channel", None, "A channel", "Youtube", ""),
])
def test_video_keeps_its_title_in_any_folder_and_without_a_date(
        tmp_path, monkeypatch, folders, uploaded, author, publisher, day):
    film = tmp_path / folders / "A lesson_1.20k_[abc].mp4"
    film.parent.mkdir(parents=True)
    film.write_bytes(b"film")
    film.with_suffix(".webp").write_bytes(b"picture")
    database = tmp_path / "xklb-metadata.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, path TEXT, webpath TEXT, extractor_id TEXT, title TEXT, time_uploaded INTEGER)")
        conn.execute("CREATE TABLE captions (media_id INTEGER, text TEXT)")
        conn.execute("INSERT INTO media VALUES (1, ?, ?, 'abc', 'A lesson: part 1', ?)", (str(film), VIDEO, uploaded))
        conn.execute("INSERT INTO captions VALUES (1, 'About this lesson')")
    conn.close()
    monkeypatch.setattr(media_metadata, "XKLB_DB_FILE", str(database))

    meta = media_metadata.video_metadata(str(film), "A lesson_1.20k_[abc]", ".mp4")

    assert (meta.title, meta.author, meta.publisher, meta.pubdate[:10]) == ("A lesson: part 1", author, publisher, day)
    assert meta.cover == str(film.with_suffix(".webp"))
    assert "About this lesson" in meta.description
