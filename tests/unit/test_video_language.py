"""Unit tests for the language a downloaded video's book takes."""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from babel import Locale
from flask import g
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import cps

cps.cli_param.gd_path = os.devnull

from cps import app, db, editbooks, helper
from cps.constants import BookMeta
from cps.services.worker import STAT_FAIL, STAT_FINISH_SUCCESS
from cps.tasks import download

VIDEO = "https://example.org/watch?v=lesson"


@pytest.mark.parametrize("reported, code", [
    ("fr", "fra"), ("en", "eng"), ("ht", "hat"),  # ISO 639-1
    ("en-US", "eng"), ("fr-FR", "fra"), ("zh-Hans", "zho"),  # BCP 47: the language comes first
    ("pt_BR", "por"),  # a locale
    ("fra", "fra"), ("fre", "fra"), ("ENG", "eng"),  # ISO 639-2, either code of a language
    ("iw", "heb"), ("in", "ind"), ("ji", "yid"), ("jw", "jav"), ("mo", "ron"),  # codes ISO 639-1 has replaced
    ("und", ""), ("zxx", ""), ("mul", ""), ("mis", ""),  # not one language
    ("xx", ""), ("qaa", ""),  # no such language: qaa is kept for private use
    ("", ""), (None, ""), (["fr", "en"], ""),
])
def test_reported_language_becomes_the_code_a_book_takes(reported, code):
    assert download.book_language(reported) == code


def line(language, url=VIDEO):
    return json.dumps({"original_url": url, "language": language}) + "\n"


def video_line(language, url=VIDEO):
    return json.dumps({"original_url": url, "video_language": language}) + "\n"


@pytest.mark.parametrize("text, language", [
    (line("fr-FR"), "fr-FR"),
    (line("en") + line("fr-FR"), "fr-FR"),  # the last download
    (line("fr-FR") + line("en", VIDEO + "2"), "fr-FR"),  # lb downloads both: one address holds the other
    (line("en", VIDEO + "2"), None),
    (line("fr-FR") + '{"original_url": "https://exam', "fr-FR"),  # a line cut short
    ("", None),
])
def test_record_of_the_video_is_read(tmp_path, text, language):
    file = tmp_path / "record.json"
    file.write_text(text)
    with open(file) as record_file:
        assert download.read_video_record(record_file, VIDEO).get("language") == language


def options_from_lb_wrapper(tmp_path, monkeypatch, **env):
    """The options `lb-wrapper dl` gives lb for yt-dlp, in a folder with a space in its path."""
    scripts = tmp_path / "Calibre-Web scripts"
    scripts.mkdir()
    lb = "#!/bin/bash\nprintf '%s\\0' \"$VIDEO_RECORD_CONF\" \"$@\" > \"$GIVEN\"\n"
    for name, text in {"lb": lb, "yt-dlp": "#!/bin/bash\n", "yt-dlp-updater": "#!/bin/bash\n"}.items():
        (scripts / name).write_text(text)
        (scripts / name).chmod(0o755)
    for name in ("lb-wrapper", "yt-dlp-record.conf"):
        shutil.copy(Path(__file__).parents[2] / "scripts" / name, scripts)
    env = {"PATH": f"{scripts}:{os.environ['PATH']}", "GIVEN": str(tmp_path / "given"),
           "XKLB_LOG_FILE": str(tmp_path / "xklb.log"), "TMP_DOWNLOADS_DIR": str(tmp_path / "downloads"), **env}
    # lb-wrapper says at the end that the download failed, since this lb saves no video
    subprocess.run([str(scripts / "lb-wrapper"), "dl", VIDEO], env=env, capture_output=True, timeout=60)

    conf, *given = (tmp_path / "given").read_text().split("\0")
    monkeypatch.setenv("VIDEO_RECORD_CONF", conf)
    options = [option for option in given if option.startswith(("-o", "--config-locations="))]
    # lb gives yt-dlp what argparse takes for an unknown option, and searches for the rest
    parser = argparse.ArgumentParser()
    parser.add_argument("search", nargs="*")
    return parser.parse_known_intermixed_args(options)[1]


@pytest.mark.parametrize("video, language", [
    ({"title": "A lesson", "id": "abc", "language": "fr-FR"}, "fr-FR"),
    ({"title": "A lesson: why?", "id": "abc", "language": None}, None),
    ({"title": '100% "$HOME" %(id)s ~', "id": "abc", "language": "ht"}, "ht"),
    ({"title": "A" * 300, "id": "b" * 100, "language": "zh-Hans-CN"}, "zh-Hans-CN"),  # the longest name
])
def test_yt_dlp_writes_the_record_in_the_file_the_download_task_names(tmp_path, monkeypatch, video, language):
    yt_dlp = pytest.importorskip("yt_dlp")
    file = tmp_path / "record.json"
    file.touch()
    options = yt_dlp.parse_options(options_from_lb_wrapper(tmp_path, monkeypatch, VIDEO_RECORD=str(file))).ydl_opts
    asked_for = {"original_url": VIDEO, "extractor_key": "Youtube", "webpage_url_domain": "youtube.com",
                 "uploader": "A channel", "channel": "A channel", "uploader_id": "@channel", "upload_date": "20261201",
                 "release_date": "20261202"}
    video = {"ext": "webm", "view_count": 999999, "url": VIDEO + "/film.webm", "http_headers": {"Cookie": "secret"}, **asked_for, **video}
    monkeypatch.setenv("VIDEO_RECORD", str(file))
    with open(file) as record_file:
        with yt_dlp.YoutubeDL({**options, "quiet": True}) as ydl:
            ydl.run_all_pps("pre_process", dict(video))
            ydl.run_all_pps("after_move", {**video, "filepath": ydl.prepare_filename(video)})
        record = download.read_video_record(record_file, VIDEO)

    assert record == {"video_language": language, "language": language, **asked_for}
    assert os.listdir(tmp_path / "downloads") == []


PICTURE = {"format_id": "picture", "url": VIDEO + "/picture.mp4", "ext": "mp4", "vcodec": "h264", "acodec": "none"}
SOUND = {"format_id": "sound", "url": VIDEO + "/sound.m4a", "ext": "m4a", "vcodec": "none", "acodec": "aac"}
FILM = {"format_id": "film", "url": VIDEO + "/film.mp4", "ext": "mp4", "vcodec": "h264", "acodec": "aac"}


@pytest.mark.parametrize("formats, video_language, language", [
    ([PICTURE, SOUND], "fr", None),  # the site gives the language of the video only
    ([PICTURE, {**SOUND, "language": "ht"}], "fr", "ht"),  # dubbed
    ([PICTURE, {**SOUND, "language": "ht"}], None, "ht"),
    ([PICTURE, SOUND], None, None),
    ([FILM], "fr", "fr"),  # yt-dlp leaves the video's
    ([{**FILM, "language": None}], "fr", None),
])
def test_yt_dlp_records_the_language_of_the_video_and_its_files(tmp_path, monkeypatch, formats, video_language, language):
    yt_dlp = pytest.importorskip("yt_dlp")
    file = tmp_path / "record.json"
    file.touch()
    options = yt_dlp.parse_options(options_from_lb_wrapper(tmp_path, monkeypatch, VIDEO_RECORD=str(file))).ydl_opts
    monkeypatch.setenv("VIDEO_RECORD", str(file))
    video = {"id": "abc", "title": "A lesson", "extractor": "generic", "extractor_key": "Generic",
             "original_url": VIDEO, "language": video_language, "formats": formats}
    with yt_dlp.YoutubeDL({**options, "format": "bv+ba/b", "quiet": True}) as ydl:
        monkeypatch.setattr(ydl, "process_info", lambda chosen: ydl.run_all_pps("after_move", chosen))  # no download
        ydl.process_ie_result(video)

    with open(file) as record_file:
        record = download.read_video_record(record_file, VIDEO)
    assert (record["video_language"], record["language"]) == (video_language, language)


def test_lb_wrapper_asks_for_no_record_when_no_file_is_named(tmp_path, monkeypatch):
    assert [option[:2] for option in options_from_lb_wrapper(tmp_path, monkeypatch)] == ["-o"]


def xklb_database(tmp_path, monkeypatch, columns, *rows):
    """A download database whose media table has these columns and rows."""
    db_file = tmp_path / "xklb-metadata.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE media ({})".format(", ".join(columns)))
        conn.executemany("INSERT INTO media VALUES ({})".format(", ".join("?" * len(columns))), rows)
    conn.close()
    monkeypatch.setattr(download, "XKLB_DB_FILE", str(db_file))
    return db_file


@pytest.mark.parametrize("text, code", [
    (line("fr-FR"), "fra"),
    (line(None), ""),  # the site reports none
    (json.dumps({"original_url": VIDEO}), ""),
    ("", ""),  # no record
    (video_line("fr") + line(None), "fra"),  # the site gives the language of the video only
    (video_line("fr") + line("und"), "fra"),
    (video_line("fr") + line("ht"), "hat"),  # dubbed
    (video_line("fr") + video_line("fr") + line(None), "fra"),  # the first try failed
    (line("en") + video_line("fr") + line(None), "fra"),  # downloaded again
    (video_line("fr") + line("ht") + video_line("fr"), "hat"),  # lb then fetches the subtitles
    (video_line("fr") + line("en", VIDEO + "2") + line(None), "fra"),  # another video of the playlist
    (video_line("fr") + '{"original_url": "https://exam', "fra"),  # the second line cut short
])
def test_book_takes_the_language_in_the_record_of_the_video(tmp_path, monkeypatch, text, code):
    film = tmp_path / "downloads" / "A lesson_1.20k_[lesson].mp4"
    book = tmp_path / "library" / "A lesson (7)"
    for folder in (film.parent, book):
        folder.mkdir(parents=True)
    film.write_bytes(b"film")
    (book / "A lesson.mp4").write_bytes(b"film")
    monkeypatch.setattr(download, "get_temp_dir", lambda: str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()
    db_file = xklb_database(tmp_path, monkeypatch, ["path", "webpath", "language", "size"], (VIDEO, VIDEO, None, None))
    handed = []

    def downloaded(args, env, **kwargs):
        assert env["PATH"].endswith(os.environ["PATH"])  # where lb-wrapper finds lb
        Path(env["VIDEO_RECORD"]).write_text(text)
        # library records the tags of the file's streams as its language: here an English subtitle track
        with sqlite3.connect(db_file) as conn:
            conn.execute("UPDATE media SET path = ?, language = 'eng' WHERE path = ?", (str(film), VIDEO))
        conn.close()
        return SimpleNamespace(poll=lambda: 0, wait=lambda: 0)

    def add_to_library(self, requested_file, **reported):
        handed.append((requested_file, reported["languages"]))
        return 7, "A lesson", str(book), [code] if code else []

    monkeypatch.setattr(download, "process_open", downloaded)
    monkeypatch.setattr(download.TaskDownload, "_add_to_library", add_to_library)
    monkeypatch.setattr(download, "book_message", lambda text, link, *book: book)
    task = download.TaskDownload("Downloading", VIDEO, "lise", None, 8, "not_live")
    task.run(None)

    assert handed == [(str(film), code)]
    assert task.message == (7, "A lesson", [code] if code else [])
    assert os.listdir(tmp_path / "temp") == []
    assert task.stat == STAT_FINISH_SUCCESS


def test_failed_download_leaves_no_file(tmp_path, monkeypatch):
    monkeypatch.setattr(download, "get_temp_dir", lambda: str(tmp_path / "temp"))
    monkeypatch.setattr(download, "XKLB_DB_FILE", str(tmp_path / "xklb.db"))
    (tmp_path / "temp").mkdir()

    def refused(args, env, **kwargs):
        assert os.path.isfile(env["VIDEO_RECORD"])
        raise OSError("no lb-wrapper")

    monkeypatch.setattr(download, "process_open", refused)
    monkeypatch.setattr(download.TaskDownload, "read_error_from_database", lambda self: None)
    task = download.TaskDownload("Downloading", VIDEO, "lise", None, 8, "not_live")
    task.run(None)

    assert task.stat == STAT_FAIL
    assert os.listdir(tmp_path / "temp") == []


WRITING = """[info] Writing '{"original_url": %(original_url|null)j, "video_language": %(language|null)j}' to: /tmp/record.json"""


@pytest.mark.parametrize("error, shown", [
    ("Unable to download format 0. Skipping...\n" + WRITING, "Unable to download format 0. Skipping..."),
    (WRITING + "\n" + WRITING, "No downloaded file was recorded in the database."),
    (None, "No downloaded file was recorded in the database."),
])
def test_failed_download_shows_no_word_of_the_record(tmp_path, monkeypatch, error, shown):
    db_file = xklb_database(tmp_path, monkeypatch, ["id", "path", "webpath", "error"], (1, VIDEO, VIDEO, error))
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE captions (media_id)")
    conn.close()
    monkeypatch.setattr(download, "get_temp_dir", lambda: str(tmp_path))
    monkeypatch.setattr(download, "process_open", lambda *args, **kwargs: SimpleNamespace(poll=lambda: 0, wait=lambda: 0))
    task = download.TaskDownload("Downloading", VIDEO, "lise", None, 8, "not_live")
    task.run(None)

    assert task.stat == STAT_FAIL
    assert task.error.endswith("failed to download: " + shown)


def test_download_task_adds_the_book_with_its_language(monkeypatch):
    seen = {}

    def move_mediafile(requested_file, **reported):
        seen.update(file=requested_file, reported=reported, media_task=g.get("media_task"))
        return 7, "A lesson", "/library/A lesson (7)", ["fra"]

    monkeypatch.setattr(download.ub, "init_db_thread", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(download, "task_user", lambda ub_session, name: SimpleNamespace(name=name))
    monkeypatch.setattr(editbooks, "move_mediafile", move_mediafile)
    task = download.TaskDownload("Downloading", VIDEO, "lise", None, 8, "not_live")

    assert task._add_to_library("/downloads/lesson.mp4", languages="fra") == (7, "A lesson", "/library/A lesson (7)", ["fra"])
    assert seen == {"file": "/downloads/lesson.mp4", "reported": {"languages": "fra"}, "media_task": True}


class BookReached(Exception):
    pass


def language_of_new_book(tmp_path, monkeypatch, of_the_file, **reported):
    """The language a downloaded file's book is made with, the file's own metadata naming `of_the_file`."""
    film = tmp_path / "lesson.mp4"
    film.write_bytes(b"film")
    meta = BookMeta(file_path=str(film), extension=".mp4", title="A lesson", author="A channel", cover=None,
                    description="", tags="", series="", series_id="", languages=of_the_file, publisher="",
                    pubdate="", identifiers=[])
    made_with = []

    def create_book_on_upload(modify_date, meta):
        made_with.append(meta.languages)
        raise BookReached

    connection = SimpleNamespace(connection=SimpleNamespace(connection=SimpleNamespace(create_function=lambda *a: None)))
    monkeypatch.setattr(editbooks, "calibre_db", SimpleNamespace(
        create_functions=lambda config: None, session=SimpleNamespace(connection=lambda: connection)))
    monkeypatch.setattr(editbooks, "file_handling_on_upload", lambda requested_file: (meta, None))
    monkeypatch.setattr(editbooks, "create_book_on_upload", create_book_on_upload)
    with pytest.raises(BookReached):
        editbooks.move_mediafile(str(film), **reported)
    return made_with


@pytest.mark.parametrize("reported, shown, filed_under", [
    ("", "fra", ["fra"]), ("", "all", []), ("deu", "fra", ["deu"]), ("deu", "all", ["deu"]),
])
def test_download_says_what_its_book_is_filed_under(tmp_path, monkeypatch, reported, shown, filed_under):
    film = tmp_path / "lesson.mp4"
    film.write_bytes(b"film")
    meta = BookMeta(file_path=str(film), extension=".mp4", title="A lesson", author="A channel", cover=None,
                    description="", tags="", series="", series_id="", languages="", publisher="", pubdate="", identifiers=[])
    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {"calibre": None}})
    db.Base.metadata.create_all(engine)
    monkeypatch.setattr(download.ub, "init_db_thread", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(download, "task_user", lambda ub_session, name: SimpleNamespace(filter_language=lambda: shown))
    monkeypatch.setattr(editbooks, "file_handling_on_upload", lambda requested_file: (meta, None))
    monkeypatch.setattr(editbooks, "prepare_authors_on_upload", lambda title, author: (author, [author], db.Authors(author, author)))
    monkeypatch.setattr(editbooks, "config", SimpleNamespace(config_calibre_dir=str(tmp_path)))
    monkeypatch.setattr(editbooks, "move_coverfile", lambda meta, book: None)
    for name, result in {"get_valid_filename": "name", "update_dir_structure": None, "add_book_to_thumbnail_cache": None}.items():
        monkeypatch.setattr(helper, name, lambda *args, result=result, **kwargs: result)
    monkeypatch.setattr(editbooks, "get_locale", lambda: Locale.parse("en"))
    with Session(engine) as session:
        monkeypatch.setattr(editbooks, "calibre_db", SimpleNamespace(
            session=session, create_functions=lambda config: None, set_metadata_dirty=lambda book_id: None))
        task = download.TaskDownload("Downloading", VIDEO, "lise", None, 8, "not_live")
        assert task._add_to_library(str(film), languages=reported)[3] == filed_under
        assert [row.lang_code for row in session.query(db.Books).one().languages] == filed_under
    engine.dispose()


def test_downloaded_file_becomes_a_book_in_the_reported_language(tmp_path, monkeypatch):
    assert language_of_new_book(tmp_path, monkeypatch, "", languages="fra") == ["fra"]


def test_downloaded_file_keeps_its_own_language_when_none_is_reported(tmp_path, monkeypatch):
    assert language_of_new_book(tmp_path, monkeypatch, "deu") == ["deu"]
    assert language_of_new_book(tmp_path, monkeypatch, "deu", languages="") == ["deu"]


def add_languages(monkeypatch, languages, task):
    """The language codes a new book takes when its user shows only books in French."""
    added = []
    french = SimpleNamespace(lang_code="fra")
    query = SimpleNamespace(filter=lambda *args: query, first=lambda: french)
    monkeypatch.setattr(editbooks, "current_user", SimpleNamespace(filter_language=lambda: "fra"))
    monkeypatch.setattr(editbooks, "calibre_db", SimpleNamespace(session=SimpleNamespace(query=lambda *args: query)))
    monkeypatch.setattr(editbooks, "get_locale", lambda: Locale.parse("en"))
    monkeypatch.setattr(editbooks, "modify_database_object", lambda input_l, *args: added.append(input_l) or True)

    with app.test_request_context():
        if task:
            g.media_task = True
        assert editbooks.edit_book_languages(languages, SimpleNamespace(languages=[]), upload_mode=True, invalid=[])
    return added


def test_download_keeps_its_language_when_its_user_filters_by_another(monkeypatch):
    assert add_languages(monkeypatch, "eng", task=True) == [["eng"]]


def test_download_without_a_language_takes_the_one_its_user_filters_by(monkeypatch):
    assert add_languages(monkeypatch, "", task=True) == [["fra"]]


def test_upload_still_takes_the_language_its_user_filters_by(monkeypatch):
    assert add_languages(monkeypatch, "eng", task=False) == [["fra"]]
