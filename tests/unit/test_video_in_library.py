import os
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import cps

cps.cli_param.gd_path = os.devnull

from cps import constants, ub
from cps.services.worker import STAT_FINISH_SUCCESS
from cps.tasks import download, metadata_extract

VIDEO = "https://www.youtube.com/watch?v=abc"
PLAYLIST = "https://www.youtube.com/playlist?list=PL1"


@pytest.fixture
def session(tmp_path, monkeypatch):
    """The users and shelves database, with the Guest account"""
    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    ub.Base.metadata.create_all(engine)
    new_session = sessionmaker(bind=engine)
    monkeypatch.setattr(ub, "init_db_thread", new_session)
    with new_session() as opened:
        opened.add(ub.User(name="Guest", email="no@email", role=constants.ROLE_ANONYMOUS, password=""))
        opened.commit()
        yield opened


@pytest.fixture
def downloads(tmp_path, monkeypatch):
    """The download database, with one video that is book 7 of the library and is requested again"""
    file = tmp_path / "Channel" / "A lesson (7)" / "A lesson - Channel.mp4"
    other = tmp_path / "Channel" / "Another (8)" / "Another - Channel.mp4"
    for video in (file, other):
        video.parent.mkdir(parents=True)
        video.write_bytes(b"video")
    database = str(tmp_path / "xklb-metadata.db")
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, path TEXT UNIQUE, webpath TEXT, size INTEGER)")
        conn.execute("INSERT INTO media (path, webpath, size) VALUES (?, ?, 5)", (str(file), VIDEO + "&timestamp=1798231350"))
        conn.execute("INSERT INTO media (path) VALUES (?)", (VIDEO,))
        # another video whose address begins the same way
        conn.execute("INSERT INTO media (path, webpath, size) VALUES (?, ?, 5)", (str(other), VIDEO + "d&timestamp=1798231350"))
    books = {7: SimpleNamespace(id=7, title="A <lesson>", path="Channel/A lesson (7)",
                                data=[SimpleNamespace(name="A lesson - Channel", format="MP4")]),
             8: SimpleNamespace(id=8, title="Another", path="Channel/Another (8)",
                                data=[SimpleNamespace(name="Another - Channel", format="MP4")])}
    for module in (download, metadata_extract):
        monkeypatch.setattr(module, "XKLB_DB_FILE", database)
    monkeypatch.setattr(download.config, "config_calibre_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(download.db, "CalibreDB", lambda app: SimpleNamespace(get_book=lambda i: books.get(i)))
    return SimpleNamespace(database=database, books=books, file=file)


def pending(database):
    with sqlite3.connect(database) as conn:
        return [path for path, in conn.execute("SELECT path FROM media WHERE path LIKE 'http%'")]


def test_video_in_the_library_is_linked_and_shelved_once(session, downloads, monkeypatch):
    shelf = ub.Shelf(name="Course", is_public=1, user_id=1)
    session.add(shelf)
    session.flush()
    shelf.books.append(ub.BookShelf(shelf=shelf.id, book_id=3, order=4))
    session.commit()

    def lb_wrapper(*args, **kwargs):
        raise AssertionError("the video was downloaded again")
    monkeypatch.setattr(download, "process_open", lb_wrapper)

    for _ in range(2):
        task = download.TaskDownload("", VIDEO, "Admin", shelf.id, "60", None)
        task.run(None)
        assert task.stat == STAT_FINISH_SUCCESS
        assert task.error is None
        assert '<a href="book/7">A &lt;lesson&gt;</a>' in task.message

    assert [(row.book_id, row.order) for row in session.query(ub.BookShelf)] == [(3, 4), (7, 5)]
    assert pending(downloads.database) == []


def test_video_is_found_under_its_edited_title_and_author(session, downloads, tmp_path):
    book = downloads.books[7]
    book.path, book.data[0].name = "Teacher/Lesson one (7)", "Lesson one - Teacher"
    (tmp_path / "Teacher").mkdir()
    downloads.file.parent.rename(tmp_path / book.path)
    (tmp_path / book.path / downloads.file.name).rename(tmp_path / book.path / "Lesson one - Teacher.mp4")

    assert download.TaskDownload("", VIDEO, "Admin", None, "60", None)._already_in_library()


@pytest.mark.parametrize("change", ["book deleted", "file deleted", "another file in its place"])
def test_video_that_left_the_library_is_downloaded_again(session, downloads, change):
    if change == "book deleted":
        downloads.books.clear()
    elif change == "file deleted":
        downloads.file.unlink()
    else:
        downloads.file.write_bytes(b"another video")

    assert not download.TaskDownload("", VIDEO, "Admin", None, "60", None)._already_in_library()
    assert pending(downloads.database) == [VIDEO]


def request_shelf(downloads, url, title):
    task = metadata_extract.TaskMetadataExtract("", url, "Admin")
    task.shelf_title = title
    with sqlite3.connect(downloads.database) as conn:
        task._create_shelf(conn)
        assert not conn.in_transaction
    return task.shelf_id, task.shelf_title


def test_repeated_playlist_takes_its_shelf(session, downloads):
    first = request_shelf(downloads, PLAYLIST, "Course")
    other = request_shelf(downloads, PLAYLIST + "2", "Course")

    assert first == (first[0], "Course")
    assert other == (other[0], "Course (2)")
    assert request_shelf(downloads, PLAYLIST, "Course") == first


def test_renamed_shelf_stays_the_playlists_own(session, downloads):
    shelf_id, _ = request_shelf(downloads, PLAYLIST, "Course")
    session.query(ub.Shelf).one().name = "Science"
    session.commit()

    assert request_shelf(downloads, PLAYLIST, "Course") == (shelf_id, "Science")


def test_shelf_made_private_is_left_alone(session, downloads):
    shelf_id, _ = request_shelf(downloads, PLAYLIST, "Course")
    session.query(ub.Shelf).one().is_public = 0
    session.commit()

    assert request_shelf(downloads, PLAYLIST, "Course") == (shelf_id + 1, "Course")


def test_deleted_shelf_is_not_mistaken_for_the_next_one(session, downloads):
    shelf_id, _ = request_shelf(downloads, PLAYLIST, "Course")
    session.query(ub.Shelf).delete()
    session.add(ub.Shelf(name="My favourites", is_public=0, user_id=1))
    session.commit()
    assert session.query(ub.Shelf).one().id == shelf_id

    assert request_shelf(downloads, PLAYLIST, "Course") == (shelf_id + 1, "Course")


def test_item_named_after_shorts_stays_known(downloads):
    item = "/library/A/Sewing shorts (8)/film.mp4"
    listed = "https://www.youtube.com/shorts/x"
    with sqlite3.connect(downloads.database) as conn:
        conn.executemany("INSERT INTO media (path) VALUES (?)", [(item,), (listed,)])
        metadata_extract.TaskMetadataExtract("", PLAYLIST, "Admin")._remove_shorts_from_db(conn)
        left = [path for path, in conn.execute("SELECT path FROM media")]
    assert item in left
    assert listed not in left
