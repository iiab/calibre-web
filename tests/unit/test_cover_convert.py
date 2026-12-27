import os
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import cps

cps.cli_param.gd_path = os.devnull

from cps import media_cover, schedule
from cps.services.worker import STAT_CANCELLED, STAT_ENDED, STAT_FINISH_SUCCESS
from cps.tasks import cover_convert

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                  reason="needs ffmpeg and ffprobe")

LONG_AGO = "2024-05-01 10:00:00+00:00"

# Calibre's own tables for books and their files, with the trigger Calibre runs when a book changes
TABLES = """
CREATE TABLE books (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL DEFAULT 'Unknown' COLLATE NOCASE,
    sort TEXT COLLATE NOCASE, timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    pubdate TIMESTAMP DEFAULT CURRENT_TIMESTAMP, series_index REAL NOT NULL DEFAULT 1.0,
    author_sort TEXT COLLATE NOCASE, isbn TEXT DEFAULT "" COLLATE NOCASE, lccn TEXT DEFAULT "" COLLATE NOCASE,
    path TEXT NOT NULL DEFAULT "", flags INTEGER NOT NULL DEFAULT 1, uuid TEXT, has_cover BOOL DEFAULT 0,
    last_modified TIMESTAMP NOT NULL DEFAULT "2000-01-01 00:00:00+00:00");
CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
    uncompressed_size INTEGER NOT NULL, name TEXT NOT NULL, UNIQUE(book, format));
CREATE TRIGGER books_update_trg AFTER UPDATE ON books BEGIN
    UPDATE books SET sort=title_sort(NEW.title) WHERE id=NEW.id AND OLD.title <> NEW.title; END;
"""


def make(arguments, target):
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y"] + arguments + [str(target)],
                   check=True, stdin=subprocess.DEVNULL)
    return str(target)


def picture(target, size, written_as=()):
    return make(["-f", "lavfi", "-i", "testsrc2=size={}".format(size), "-frames:v", "1"] + list(written_as), target)


def film(target):
    return make(["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-t", "2", "-c:v", "mpeg4", "-f", "mp4"],
                target)


def shape(file_path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=codec_name,width,height", "-of", "csv=p=0", str(file_path)],
                         capture_output=True, text=True, check=True).stdout.strip().split(",")
    return out[0], int(out[1]), int(out[2])


def content(file_path):
    with open(file_path, "rb") as f:
        return f.read()


def jpeg_that_says(height, width, kind=0xc0, before=b""):
    """The opening of a JPEG file whose picture has this size: the mark of a JPEG, an application block,
    whatever comes before, then the frame header (kind c0 for a plain JPEG, c2 for a progressive one)"""
    return (b"\xff\xd8" + b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + before
            + b"\xff" + bytes([kind]) + b"\x00\x11\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big")
            + b"\x03" + b"\x00" * 9)


def item(has_cover, *files):
    """A library item as the task sees it: whether it says it has a cover, and its files"""
    return SimpleNamespace(has_cover=has_cover,
                           data=[SimpleNamespace(name=name, format=extension.upper()) for name, extension in files])


def library(tmp_path, *rows):
    """A Calibre library with a folder for each item. rows: (title, has_cover, formats)"""
    folder = tmp_path / "library"
    folder.mkdir()
    with sqlite3.connect(folder / "metadata.db") as conn:
        conn.executescript(TABLES)
        for number, (title, has_cover, formats) in enumerate(rows, 1):
            conn.execute("INSERT INTO books (id, title, path, has_cover, last_modified) VALUES (?, ?, ?, ?, ?)",
                         (number, title, title, has_cover, LONG_AGO))
            for extension in formats:
                conn.execute("INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, ?, 1, ?)",
                             (number, extension.upper(), title))
            (folder / title).mkdir()
    return folder


def session_of(folder):
    """A session on the library as Calibre-Web opens it: attached under the name calibre"""
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def attach(connection, record):
        connection.create_function("title_sort", 1, lambda title: title)
        connection.execute("ATTACH DATABASE '{}' AS calibre".format(folder / "metadata.db"))
    return sessionmaker(bind=engine)()


def stored(folder):
    """What the library's database holds for each item, read by another connection"""
    with sqlite3.connect(folder / "metadata.db") as conn:
        return {number: (has_cover, last_modified) for number, has_cover, last_modified
                in conn.execute("SELECT id, has_cover, last_modified FROM books")}


def warnings_of(monkeypatch):
    """What the task writes to the log as a warning, from here on"""
    written = []
    monkeypatch.setattr(cover_convert, "log", SimpleNamespace(
        warning=lambda text, *values: written.append(text % values), debug=lambda *a: None, info=lambda *a: None))
    return written


def counted_ffmpeg(tmp_path, monkeypatch):
    """FFmpeg itself, behind a program that notes each time it is started"""
    starts = tmp_path / "starts"
    program = tmp_path / "counted-ffmpeg"
    program.write_text('#!/bin/sh\necho started >> "{}"\nexec "{}" "$@"\n'.format(starts, shutil.which("ffmpeg")))
    program.chmod(0o755)
    monkeypatch.setenv("FFMPEG_PATH", str(program))
    return starts


# Which covers are converted

def test_a_jpeg_says_how_high_its_picture_is(tmp_path):
    plain = tmp_path / "plain"
    plain.write_bytes(jpeg_that_says(360, 640))
    progressive = tmp_path / "progressive"
    progressive.write_bytes(jpeg_that_says(2400, 1600, kind=0xc2))
    # a long block of notes and a few filling bytes come first
    late = tmp_path / "late"
    late.write_bytes(jpeg_that_says(480, 853, before=b"\xff\xe1\xff\xff" + b"\x00" * 65533 + b"\xff\xff\xff\xfe\x00\x04ab"))

    # five hundred filling bytes
    filled = tmp_path / "filled"
    filled.write_bytes(jpeg_that_says(600, 800, before=b"\xff" * 500))

    assert cover_convert.jpeg_height(str(plain)) == 360
    assert cover_convert.jpeg_height(str(progressive)) == 2400
    assert cover_convert.jpeg_height(str(late)) == 480
    assert cover_convert.jpeg_height(str(filled)) == 600


def test_a_file_that_is_no_jpeg_says_no_height(tmp_path):
    for name, data in (("webp", b"RIFF\x00\x00\x00\x00WEBPVP8 "), ("empty", b""), ("two bytes of one", b"\xff\xd8")):
        (tmp_path / name).write_bytes(data)
        assert cover_convert.jpeg_height(str(tmp_path / name)) is None
    assert cover_convert.jpeg_height(str(tmp_path / "missing")) is None


def test_a_jpeg_whose_height_cannot_be_read_says_zero(tmp_path):
    for name, data in (("cut", b"\xff\xd8\xff\xc0\x00"),
                       # a table of codes, where a frame header would be
                       ("table", b"\xff\xd8\xff\xc4\x00\x05\x01\x02\x03\xff\xd9"),
                       ("data", b"\xff\xd8\xff\xda\x00\x08\x01\x02\x03\x04\x05\x06"),
                       # bytes that belong to no block, before the frame header
                       ("stray", jpeg_that_says(1500, 1000, before=b"\x00\x01\x02")),
                       ("a block of no length", jpeg_that_says(1500, 1000, before=b"\xff\xe1\x00\x00")),
                       # filling bytes that go on and on: a file is read a thousand steps far, no further
                       ("filling", jpeg_that_says(1500, 1000, before=b"\xff" * 5000)),
                       # a height given further on in the file
                       ("height later", jpeg_that_says(0, 1000))):
        (tmp_path / name).write_bytes(data)
        assert cover_convert.jpeg_height(str(tmp_path / name)) == 0


def test_a_cover_in_another_format_or_copied_whole_from_the_items_own_picture_is_one_to_convert(tmp_path):
    def stored(name, data):
        (tmp_path / name).write_bytes(data)
        return str(tmp_path / name)
    photo = stored("photo.jpg", jpeg_that_says(3000, 4000))
    low = stored("low.jpg", jpeg_that_says(480, 3840))
    higher = stored("higher.jpg", jpeg_that_says(481, 640))

    # in another format, whatever the item holds
    assert cover_convert.to_convert(stored("webp", b"RIFF\x00\x00\x00\x00WEBPVP8 "), [])
    # the item's own photo, copied whole
    assert cover_convert.to_convert(stored("copy", jpeg_that_says(3000, 4000)), [low, photo])
    assert cover_convert.to_convert(stored("a pixel higher", jpeg_that_says(481, 640)), [higher])
    # a copy that is as high as a cover is made, or less
    assert not cover_convert.to_convert(stored("low copy", jpeg_that_says(480, 3840)), [low])
    # as many bytes as the photo, and another picture
    assert not cover_convert.to_convert(stored("other", jpeg_that_says(3000, 4001)), [photo])
    # a JPEG that is no copy of anything the item holds: a cover somebody chose
    assert not cover_convert.to_convert(stored("poster", jpeg_that_says(1500, 1000)), [photo])
    assert not cover_convert.to_convert(stored("poster of a video", jpeg_that_says(1500, 1000)), [])
    # a JPEG that does not say its height where it is looked for: left alone too
    assert not cover_convert.to_convert(stored("stray", jpeg_that_says(1500, 1000, before=b"\x00\x01\x02")), [])


# One item

@needs_ffmpeg
def test_a_thumbnail_stored_as_it_came_becomes_a_small_jpeg(tmp_path):
    cover = picture(tmp_path / "cover.jpg", "1280x720", ("-f", "webp"))
    lesson = item(1, ("lesson", "mp4"))

    assert cover_convert.put_right(lesson, str(tmp_path))

    assert shape(cover) == ("mjpeg", 853, 480)
    assert os.listdir(tmp_path) == ["cover.jpg"]
    # and it is left alone from then on
    assert not cover_convert.put_right(lesson, str(tmp_path))


@needs_ffmpeg
def test_a_small_picture_in_another_format_becomes_a_jpeg_even_when_it_grows(tmp_path):
    cover = make(["-f", "lavfi", "-i", "color=c=red:size=400x300", "-frames:v", "1", "-f", "image2", "-c:v", "png"],
                 tmp_path / "cover.jpg")
    before = os.path.getsize(cover)

    assert cover_convert.put_right(item(1, ("poster", "png")), str(tmp_path))

    assert shape(cover) == ("mjpeg", 400, 300)
    assert os.path.getsize(cover) > before


@needs_ffmpeg
def test_a_drawing_stored_as_it_came_becomes_a_jpeg(tmp_path):
    cover = tmp_path / "cover.jpg"
    cover.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100">'
                     '<rect width="200" height="100" fill="blue"/></svg>')

    assert cover_convert.put_right(item(1, ("drawing", "svg")), str(tmp_path))

    assert shape(cover) == ("mjpeg", 200, 100)
    assert os.listdir(tmp_path) == ["cover.jpg"]


@needs_ffmpeg
def test_a_photo_copied_whole_as_its_own_cover_becomes_a_small_jpeg(tmp_path):
    source = picture(tmp_path / "photo.jpg", "1600x1200", ("-f", "image2"))
    cover = shutil.copyfile(source, tmp_path / "cover.jpg")
    before = content(source)
    photo = item(1, ("photo", "jpg"))

    assert cover_convert.put_right(photo, str(tmp_path))

    assert shape(cover) == ("mjpeg", 640, 480)
    assert content(source) == before
    assert sorted(os.listdir(tmp_path)) == ["cover.jpg", "photo.jpg"]
    # and it is left alone from then on
    assert not cover_convert.put_right(photo, str(tmp_path))


@needs_ffmpeg
def test_a_copy_480_pixels_high_or_less_is_left_as_it_is(tmp_path, monkeypatch):
    starts = counted_ffmpeg(tmp_path, monkeypatch)
    folder = tmp_path / "item"
    folder.mkdir()
    source = picture(folder / "panorama.jpg", "3840x480", ("-f", "image2"))
    cover = shutil.copyfile(source, folder / "cover.jpg")
    before = content(cover)

    assert not cover_convert.put_right(item(1, ("panorama", "jpg")), str(folder))

    assert content(cover) == before
    assert not starts.exists()


@needs_ffmpeg
def test_a_cover_somebody_chose_is_left_as_it_is(tmp_path, monkeypatch):
    starts = counted_ffmpeg(tmp_path, monkeypatch)
    folder = tmp_path / "item"
    folder.mkdir()
    film(folder / "film.mp4")
    picture(folder / "photo.jpg", "1600x1200", ("-f", "image2"))
    # a poster of 1000 by 1500 pixels: a JPEG, and not one of the item's own files
    poster = picture(folder / "cover.jpg", "1000x1500", ("-f", "image2"))
    before = content(poster)

    assert not cover_convert.put_right(item(1, ("film", "mp4")), str(folder))
    assert not cover_convert.put_right(item(1, ("photo", "jpg")), str(folder))
    assert not cover_convert.put_right(item(1, ("film", "mp4"), ("photo", "jpg")), str(folder))

    assert content(poster) == before
    assert not starts.exists()


def test_what_a_pass_that_was_cut_short_left_beside_a_cover_is_removed(tmp_path):
    (tmp_path / "cover.jpg").write_bytes(jpeg_that_says(360, 640))
    (tmp_path / "cover.cover.jpg").write_bytes(b"half a picture")
    lesson = item(1, ("lesson", "mp4"))

    assert not cover_convert.put_right(lesson, str(tmp_path))

    assert os.listdir(tmp_path) == ["cover.jpg"]
    assert content(tmp_path / "cover.jpg") == jpeg_that_says(360, 640)


@needs_ffmpeg
def test_a_cover_ffmpeg_cannot_read_stays_as_it_is(tmp_path):
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"a format of tomorrow")
    film(tmp_path / "lesson.mp4")
    lesson = item(1, ("lesson", "mp4"))

    assert not cover_convert.put_right(lesson, str(tmp_path))

    # a browser may show what FFmpeg cannot read: the cover is not replaced by a frame of the video
    assert cover.read_bytes() == b"a format of tomorrow"
    assert lesson.has_cover == 1
    assert sorted(os.listdir(tmp_path)) == ["cover.jpg", "lesson.mp4"]


@needs_ffmpeg
def test_a_video_whose_cover_was_never_written_gets_one_of_its_frames(tmp_path):
    film(tmp_path / "lesson.mp4")
    lesson = item(1, ("lesson", "mp4"))

    assert cover_convert.put_right(lesson, str(tmp_path))

    assert lesson.has_cover == 1
    assert shape(tmp_path / "cover.jpg") == ("mjpeg", 640, 360)
    assert sorted(os.listdir(tmp_path)) == ["cover.jpg", "lesson.mp4"]


@needs_ffmpeg
def test_a_cover_that_was_never_written_comes_from_the_video_before_the_picture(tmp_path):
    film(tmp_path / "lesson.mp4")
    picture(tmp_path / "still.png", "400x300")
    lesson = item(1, ("still", "png"), ("lesson", "mp4"))

    assert cover_convert.put_right(lesson, str(tmp_path))

    # the film is 640 by 360, the still 400 by 300
    assert shape(tmp_path / "cover.jpg") == ("mjpeg", 640, 360)
    assert sorted(os.listdir(tmp_path)) == ["cover.jpg", "lesson.mp4", "still.png"]


@needs_ffmpeg
def test_a_picture_whose_cover_was_never_written_gets_one(tmp_path):
    source = picture(tmp_path / "poster.png", "1280x720")
    before = content(source)
    poster = item(1, ("poster", "png"))

    assert cover_convert.put_right(poster, str(tmp_path))

    assert poster.has_cover == 1
    assert shape(tmp_path / "cover.jpg") == ("mjpeg", 853, 480)
    assert content(source) == before
    assert sorted(os.listdir(tmp_path)) == ["cover.jpg", "poster.png"]


@needs_ffmpeg
def test_a_file_with_sound_only_keeps_saying_what_it_said(tmp_path):
    folder = tmp_path / "item"
    folder.mkdir()
    make(["-f", "lavfi", "-i", "sine=frequency=330", "-t", "2", "-c:a", "aac", "-f", "mp4"], folder / "talk.mp4")
    talk = item(1, ("talk", "mp4"))

    assert not cover_convert.put_right(talk, str(folder))

    assert talk.has_cover == 1
    assert os.listdir(folder) == ["talk.mp4"]


@pytest.mark.parametrize("ending", ["echo 'No space left on device' >&2; exit 1", "kill -9 $$", "exit 127"])
def test_an_item_ffmpeg_fails_on_keeps_saying_what_it_said(tmp_path, monkeypatch, ending):
    failing = tmp_path / "failing-ffmpeg"
    failing.write_text("#!/bin/sh\n{}\n".format(ending))
    failing.chmod(0o755)
    monkeypatch.setenv("FFMPEG_PATH", str(failing))
    folder = tmp_path / "item"
    folder.mkdir()
    (folder / "lesson.mp4").write_bytes(b"a video")
    (folder / "poster.png").write_bytes(b"a picture")
    lesson = item(1, ("lesson", "mp4"), ("poster", "png"))

    assert not cover_convert.put_right(lesson, str(folder))

    assert lesson.has_cover == 1
    assert sorted(os.listdir(folder)) == ["lesson.mp4", "poster.png"]


@needs_ffmpeg
def test_a_cover_that_cannot_be_put_in_place_leaves_nothing_behind(tmp_path):
    film(tmp_path / "lesson.mp4")
    (tmp_path / "cover.jpg").mkdir()

    with pytest.raises(OSError):
        media_cover.frame(str(tmp_path / "lesson.mp4"), str(tmp_path / "cover.jpg"))

    assert sorted(os.listdir(tmp_path)) == ["cover.jpg", "lesson.mp4"]
    assert os.listdir(tmp_path / "cover.jpg") == []


def test_an_item_the_machine_had_no_time_to_read_keeps_saying_what_it_said(tmp_path, monkeypatch):
    slow = tmp_path / "slow-ffmpeg"
    slow.write_text("#!/bin/sh\nsleep 20\n")
    slow.chmod(0o755)
    monkeypatch.setenv("FFMPEG_PATH", str(slow))
    monkeypatch.setattr(media_cover, "TIME_LIMIT", 1)
    folder = tmp_path / "item"
    folder.mkdir()
    (folder / "lesson.mp4").write_bytes(b"a video")
    lesson = item(1, ("lesson", "mp4"))

    assert not cover_convert.put_right(lesson, str(folder))

    assert lesson.has_cover == 1
    assert os.listdir(folder) == ["lesson.mp4"]


def test_an_item_whose_file_is_not_there_keeps_saying_what_it_said(tmp_path):
    gone = item(1, ("lesson", "mp4"))

    assert not cover_convert.put_right(gone, str(tmp_path))

    assert gone.has_cover == 1
    assert os.listdir(tmp_path) == []


def test_an_item_whose_folder_cannot_be_seen_keeps_saying_what_it_said(tmp_path):
    away = item(1, ("lesson", "mp4"))

    assert not cover_convert.put_right(away, str(tmp_path / "not-mounted" / "lesson"))

    assert away.has_cover == 1


@needs_ffmpeg
def test_an_item_that_says_it_has_no_cover_is_left_alone(tmp_path, monkeypatch):
    folder = tmp_path / "item"
    folder.mkdir()
    film(folder / "lesson.mp4")
    left_over = picture(folder / "cover.jpg", "1280x720", ("-f", "webp"))
    before = content(left_over)
    (folder / "cover.cover.jpg").write_bytes(b"somebody's file")
    starts = counted_ffmpeg(tmp_path, monkeypatch)
    lesson = item(0, ("lesson", "mp4"))

    assert not cover_convert.put_right(lesson, str(folder))

    assert lesson.has_cover == 0
    assert content(left_over) == before
    assert content(folder / "cover.cover.jpg") == b"somebody's file"
    assert not starts.exists()


@needs_ffmpeg
def test_a_video_without_cover_file_that_says_it_has_none_gets_none(tmp_path):
    film(tmp_path / "lesson.mp4")
    lesson = item(0, ("lesson", "mp4"))

    assert not cover_convert.put_right(lesson, str(tmp_path))

    assert os.listdir(tmp_path) == ["lesson.mp4"]


def during_ffmpeg(monkeypatch, happens):
    """Something that happens while FFmpeg makes the small picture"""
    real = media_cover._make

    def make_then(*arguments):
        reason = real(*arguments)
        happens()
        return reason
    monkeypatch.setattr(media_cover, "_make", make_then)


@needs_ffmpeg
@pytest.mark.parametrize("had_one", [True, False])
def test_a_cover_somebody_gives_the_item_in_the_meantime_stays(tmp_path, monkeypatch, had_one):
    film(tmp_path / "lesson.mp4")
    picture(tmp_path / "still.png", "400x300")
    if had_one:
        picture(tmp_path / "cover.jpg", "1280x720", ("-f", "webp"))
    during_ffmpeg(monkeypatch, lambda: (tmp_path / "cover.jpg").write_bytes(b"chosen by hand"))

    assert not cover_convert.put_right(item(1, ("lesson", "mp4"), ("still", "png")), str(tmp_path))

    assert content(tmp_path / "cover.jpg") == b"chosen by hand"
    assert sorted(os.listdir(tmp_path)) == ["cover.jpg", "lesson.mp4", "still.png"]


@needs_ffmpeg
def test_a_converted_cover_keeps_its_rights(tmp_path):
    cover = picture(tmp_path / "cover.jpg", "1280x720", ("-f", "webp"))
    os.chmod(cover, 0o664)

    assert cover_convert.put_right(item(1, ("lesson", "mp4")), str(tmp_path))

    assert os.stat(cover).st_mode & 0o777 == 0o664


# The whole library

@needs_ffmpeg
def test_a_cover_whose_date_cannot_be_saved_is_converted_at_the_next_run(tmp_path, monkeypatch):
    folder = library(tmp_path, ("lesson", 1, ["mp4"]))
    cover = picture(folder / "lesson" / "cover.jpg", "1280x720", ("-f", "webp"))
    before = content(cover)
    warnings_of(monkeypatch)
    session = session_of(folder)
    save = session.commit
    monkeypatch.setattr(session, "commit", lambda: (_ for _ in ()).throw(OSError("database is locked")))

    assert cover_convert.convert_library(session, str(folder)) == []
    assert content(cover) == before and stored(folder) == {1: (1, LONG_AGO)}

    monkeypatch.setattr(session, "commit", save)
    assert cover_convert.convert_library(session, str(folder)) == [1]
    assert shape(cover) == ("mjpeg", 853, 480)


@needs_ffmpeg
def test_only_items_of_videos_and_pictures_alone_are_gone_through(tmp_path):
    folder = library(tmp_path, ("lesson", 1, ["mp4"]), ("novel", 1, ["epub"]), ("course", 1, ["epub", "mp4"]),
                     ("hidden", 0, ["mp4"]), ("poster", 1, ["png"]), ("clip and stills", 1, ["webm", "jpg"]),
                     ("on paper", 1, []))
    for title in ("lesson", "novel", "course", "hidden", "poster", "clip and stills", "on paper"):
        picture(folder / title / "cover.jpg", "1280x720", ("-f", "webp"))
    kept = content(folder / "novel" / "cover.jpg")

    assert cover_convert.items(session_of(folder)) == [1, 5, 6]
    changed = cover_convert.convert_library(session_of(folder), str(folder))

    assert changed == [1, 5, 6]
    for title in ("lesson", "poster", "clip and stills"):
        assert shape(folder / title / "cover.jpg") == ("mjpeg", 853, 480)
    # a book's cover is its own matter, with a video beside it or not, and so are the cover of a record
    # without files and a cover the item does not use
    for title in ("novel", "course", "hidden", "on paper"):
        assert content(folder / title / "cover.jpg") == kept
    # each changed item is saved with a new date, which is part of its cover's address
    now = stored(folder)
    for number in (1, 5, 6):
        assert now[number][0] == 1 and now[number][1] != LONG_AGO
    for number in (2, 3, 4, 7):
        assert now[number][1] == LONG_AGO


@needs_ffmpeg
def test_a_second_run_changes_nothing_and_does_not_start_ffmpeg(tmp_path, monkeypatch):
    folder = library(tmp_path, ("lesson", 1, ["mp4"]), ("poster", 1, ["png"]), ("wide", 1, ["jpg"]))
    picture(folder / "lesson" / "cover.jpg", "1280x720", ("-f", "webp"))
    picture(folder / "poster" / "poster.png", "640x360")
    shutil.copyfile(picture(folder / "wide" / "wide.jpg", "4000x500", ("-f", "image2")), folder / "wide" / "cover.jpg")

    assert cover_convert.convert_library(session_of(folder), str(folder)) == [1, 2, 3]
    after_one = stored(folder)

    starts = counted_ffmpeg(tmp_path, monkeypatch)
    assert cover_convert.convert_library(session_of(folder), str(folder)) == []

    assert stored(folder) == after_one
    assert not starts.exists()


@needs_ffmpeg
def test_an_item_no_cover_can_be_made_for_is_tried_at_each_run_and_its_record_stays(tmp_path, monkeypatch):
    folder = library(tmp_path, ("talk", 1, ["mp4"]))
    make(["-f", "lavfi", "-i", "sine=frequency=330", "-t", "2", "-c:a", "aac", "-f", "mp4"],
         folder / "talk" / "talk.mp4")
    starts = counted_ffmpeg(tmp_path, monkeypatch)

    assert cover_convert.convert_library(session_of(folder), str(folder)) == []
    first = len(starts.read_text().splitlines())
    assert cover_convert.convert_library(session_of(folder), str(folder)) == []

    assert first > 0 and len(starts.read_text().splitlines()) == 2 * first
    assert stored(folder) == {1: (1, LONG_AGO)}
    assert os.listdir(folder / "talk") == ["talk.mp4"]


def test_one_item_that_fails_does_not_keep_the_next_from_its_turn(tmp_path, monkeypatch):
    folder = library(tmp_path, ("one", 1, ["mp4"]), ("two", 1, ["mp4"]), ("three", 1, ["mp4"]))

    def put_right(book, where, ready):
        if book.id == 2:
            raise OSError("the disk is not well")
        ready()
        return True
    monkeypatch.setattr(cover_convert, "put_right", put_right)
    warnings = warnings_of(monkeypatch)
    shares = []

    changed = cover_convert.convert_library(session_of(folder), str(folder), progress=shares.append)

    assert changed == [1, 3]
    assert warnings == ["The cover of item 2 stays as it is: the disk is not well"]
    now = stored(folder)
    assert now[1][1] != LONG_AGO and now[3][1] != LONG_AGO and now[2][1] == LONG_AGO
    assert shares == [1 / 3, 2 / 3, 1]


def test_an_item_deleted_since_the_run_began_is_passed_over(tmp_path, monkeypatch):
    folder = library(tmp_path, ("one", 1, ["mp4"]), ("two", 1, ["mp4"]), ("three", 1, ["mp4"]))
    seen = []

    def put_right(book, where, ready):
        seen.append(book.id)
        if book.id == 1:
            with sqlite3.connect(folder / "metadata.db") as conn:
                conn.execute("DELETE FROM books WHERE id = 2")
        return False
    monkeypatch.setattr(cover_convert, "put_right", put_right)
    warnings = warnings_of(monkeypatch)

    assert cover_convert.convert_library(session_of(folder), str(folder)) == []
    assert seen == [1, 3]
    # which is no fault, and is not written down as one
    assert warnings == []


def test_a_run_that_is_stopped_goes_no_further(tmp_path, monkeypatch):
    folder = library(tmp_path, ("one", 1, ["mp4"]), ("two", 1, ["mp4"]), ("three", 1, ["mp4"]))
    seen = []
    monkeypatch.setattr(cover_convert, "put_right", lambda book, where, ready: seen.append(book.id))

    cover_convert.convert_library(session_of(folder), str(folder), stopped=lambda: len(seen) == 1)

    assert seen == [1]


# The task

def task_with(monkeypatch, changed=(), drive=False, ffmpeg=True, session=True, resized_copies=True):
    """The task, with what it stands on replaced: settings, the library, FFmpeg, the cache of resized copies"""
    calls = SimpleNamespace(library=[], renewed=0, stop_asked=None, during=lambda: None)
    settings = SimpleNamespace(config_use_google_drive=drive, schedule_generate_book_covers=resized_copies,
                               get_book_path=lambda: "/the/library")
    opened = SimpleNamespace(session="the session" if session else None, create_functions=lambda config: None)

    def convert_library(session, library, stopped, progress, after, reached):
        calls.after = after
        calls.library.append((session, library))
        calls.stop_asked = stopped
        calls.during()
        progress(1)
        return list(changed)

    def renew():
        calls.renewed += 1
    monkeypatch.setattr(cover_convert, "config", settings)
    monkeypatch.setattr(cover_convert, "db", SimpleNamespace(CalibreDB=lambda app: opened))
    monkeypatch.setattr(cover_convert.media_cover, "available", lambda: ffmpeg)
    monkeypatch.setattr(cover_convert, "convert_library", convert_library)
    monkeypatch.setattr(cover_convert, "helper", SimpleNamespace(update_thumbnail_cache=renew))
    calls.waiting, calls.added = [], []
    monkeypatch.setattr(cover_convert, "WorkerThread", SimpleNamespace(
        get_instance=lambda: SimpleNamespace(queue=SimpleNamespace(empty=lambda: not calls.waiting)),
        add=lambda user, task, hidden=False: calls.added.append((user, task, hidden))))
    return cover_convert.TaskConvertCovers(), calls


def test_the_task_goes_through_the_library_and_renews_the_resized_copies(monkeypatch):
    task, calls = task_with(monkeypatch, changed=[3, 5])

    task.run(None)

    assert calls.library == [("the session", "/the/library")]
    assert task.stat == STAT_FINISH_SUCCESS and task.progress == 1
    # one task makes the resized copies again
    assert calls.renewed == 1
    # it stops when it is asked to
    assert task.is_cancellable and not calls.stop_asked()
    task.stat = STAT_ENDED
    assert calls.stop_asked()


def test_the_pass_ends_with_the_item_in_hand_when_calibre_web_closes(monkeypatch):
    task, calls = task_with(monkeypatch)
    task.run(None)
    assert not calls.stop_asked()

    # the server has stopped: the thread it ran in is over, and the worker is finishing its task
    monkeypatch.setattr(cover_convert.threading, "main_thread", lambda: SimpleNamespace(is_alive=lambda: False))

    assert calls.stop_asked()


@pytest.mark.parametrize("stop", [STAT_CANCELLED, STAT_ENDED])
def test_a_pass_that_was_stopped_is_not_shown_as_finished(monkeypatch, stop):
    task, calls = task_with(monkeypatch, changed=[3])
    calls.during = lambda: setattr(task, "stat", stop)

    task.run(None)

    assert task.stat == stop
    # the resized copies of what it did change are renewed all the same
    assert calls.renewed == 1


def test_the_task_gives_way_to_one_that_waits_and_comes_back_after_it(monkeypatch):
    task, calls = task_with(monkeypatch, changed=[3])
    task.set_reached(41)
    calls.during = lambda: calls.waiting.append("a download") or task.set_reached(43) or calls.stop_asked()

    task.run(None)

    assert calls.after == 41

    assert calls.stop_asked()
    assert task.stat == STAT_FINISH_SUCCESS
    (user, rest, hidden), = calls.added
    assert isinstance(rest, cover_convert.TaskConvertCovers) and (user, hidden) == (None, True)
    # it goes on from the last item this one went through
    assert rest.reached == 43


def test_a_run_goes_on_from_the_item_it_is_given(tmp_path, monkeypatch):
    folder = library(tmp_path, ("one", 1, ["mp4"]), ("two", 1, ["mp4"]), ("three", 1, ["mp4"]), ("four", 1, ["mp4"]))
    seen, reached = [], []
    monkeypatch.setattr(cover_convert, "put_right", lambda book, where, ready: seen.append(book.id))

    cover_convert.convert_library(session_of(folder), str(folder), stopped=lambda: len(seen) == 2, after=1,
                                  reached=reached.append)

    assert seen == [2, 3]
    assert reached == [2, 3]


def test_the_worker_is_there_before_the_tasks_of_the_start(monkeypatch):
    # they start at the same moment, and each would make a worker where there is none
    order = []
    monkeypatch.setattr(schedule, "WorkerThread", SimpleNamespace(get_instance=lambda: order.append("worker")))
    monkeypatch.setattr(schedule, "BackgroundScheduler", lambda: SimpleNamespace(
        schedule_tasks_immediately=lambda tasks: order.extend(name for _, name, _ in tasks)))
    monkeypatch.setattr(schedule, "config", SimpleNamespace(schedule_start_time=4, schedule_duration=10))
    monkeypatch.setattr(schedule.constants, "APP_MODE", "production")

    schedule.register_startup_tasks()

    assert order == ["worker", "delete temp", "convert covers"]


def test_the_task_that_is_cancelled_while_another_waits_does_not_come_back(monkeypatch):
    task, calls = task_with(monkeypatch, changed=[3])

    def cancel():
        calls.waiting.append("a download")
        task.stat = STAT_CANCELLED
        calls.stop_asked()
    calls.during = cancel

    task.run(None)

    assert calls.added == []


def test_the_task_leaves_the_resized_copies_alone_when_nothing_changed_or_none_are_kept(monkeypatch):
    task, calls = task_with(monkeypatch, changed=[])
    task.run(None)
    assert calls.renewed == 0

    task, calls = task_with(monkeypatch, changed=[3], resized_copies=False)
    task.run(None)
    assert calls.renewed == 0


@pytest.mark.parametrize("missing", ["drive", "ffmpeg", "session"])
def test_the_task_does_nothing_without_a_local_library_or_ffmpeg(monkeypatch, missing):
    task, calls = task_with(monkeypatch, changed=[3], drive=missing == "drive", ffmpeg=missing != "ffmpeg",
                            session=missing != "session")

    task.run(None)

    assert calls.library == []
    assert task.stat == STAT_FINISH_SUCCESS


def test_ffmpeg_is_looked_for_where_it_is_run_from(tmp_path, monkeypatch):
    monkeypatch.setenv("FFMPEG_PATH", str(tmp_path / "no-such-ffmpeg"))
    assert not media_cover.available()

    program = tmp_path / "ffmpeg-here"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    monkeypatch.setenv("FFMPEG_PATH", str(program))
    assert media_cover.available()


@pytest.mark.parametrize("mode", ["production", "test"])
def test_the_covers_are_gone_through_when_calibre_web_starts(monkeypatch, mode):
    asked = []

    class Scheduler:
        def schedule_tasks_immediately(self, tasks, user=None):
            asked.extend(tasks)
    monkeypatch.setattr(schedule, "BackgroundScheduler", Scheduler)
    monkeypatch.setattr(schedule, "config", SimpleNamespace(schedule_start_time=4, schedule_duration=10))
    # in whatever mode Calibre-Web runs, and whatever else it starts with
    monkeypatch.setattr(schedule.constants, "APP_MODE", mode)
    monkeypatch.setattr(schedule, "should_task_be_running", lambda start, duration: False)
    monkeypatch.setattr(schedule, "get_scheduled_tasks", lambda reconnect=True: [])

    schedule.register_startup_tasks()

    found = [(make_task(), hidden) for make_task, label, hidden in asked if label == "convert covers"]
    assert len(found) == 1
    assert isinstance(found[0][0], cover_convert.TaskConvertCovers) and found[0][1] is True
