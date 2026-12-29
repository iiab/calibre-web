import os
import sqlite3
from types import SimpleNamespace

import pytest
from flask import Flask
from flask_babel import Babel
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import cps

cps.cli_param.gd_path = os.devnull

from cps import constants, editbooks, ub
from cps.services.worker import STAT_FINISH_SUCCESS
from cps.tasks import download, metadata_extract
from cps.tasks_status import task_text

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
    books = {7: SimpleNamespace(id=7, title="A <lesson>", path="Channel/A lesson (7)", languages=[SimpleNamespace(lang_code="deu")],
                                data=[SimpleNamespace(name="A lesson - Channel", format="MP4")]),
             8: SimpleNamespace(id=8, title="Another", path="Channel/Another (8)", languages=[],
                                data=[SimpleNamespace(name="Another - Channel", format="MP4")])}
    for module in (download, metadata_extract):
        monkeypatch.setattr(module, "XKLB_DB_FILE", database)
    monkeypatch.setattr(download.config, "config_calibre_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(download.db, "CalibreDB", lambda app: SimpleNamespace(get_book=lambda i: books.get(i)))
    return SimpleNamespace(database=database, books=books, file=file)


def read(message, locale):
    """A task's message as the Tasks page shows it to someone who reads this language"""
    page = Flask("page")
    Babel(page, default_translation_directories=os.path.join(constants.BASE_DIR, "cps/translations"), locale_selector=lambda: locale)
    with page.test_request_context():
        return task_text(message)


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
        assert read(task.message, "en").endswith('<a href="book/7">A &lt;lesson&gt;</a><br>Language: German')

    assert [(row.book_id, row.order) for row in session.query(ub.BookShelf)] == [(3, 4), (7, 5)]
    assert pending(downloads.database) == []


@pytest.mark.parametrize("languages, locale, named", [
    (["fra"], "en", "Language: French"),
    (["fra"], "fr", "Langue : Français"),
    (["eng", "fra"], "de", "Sprache: Englisch, Französisch"),
    (["qaa"], "en", "Language: qaa"),  # a code without a name
    ([], "en", "Language: None"),
    ([], "de", "Sprache: Keine"),
])
def test_message_names_the_language_of_the_book_in_its_readers_words(languages, locale, named):
    link = download.url_link(VIDEO)
    message = download.book_message("Successfully downloaded {} to", link, 7, "A <lesson>", languages)
    assert read(message, locale) == f'Successfully downloaded {link} to <br><br><a href="book/7">A &lt;lesson&gt;</a><br>{named}'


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


class Course:
    """Requests of one playlist, with stand-ins for lb and for the import, and its shelf"""
    def __init__(self, session, downloads, library):
        self.session, self.downloads, self.library = session, downloads, library
        self.shelf_id = None
        self.refused = []       # lessons whose download fails
        self.fetched = []       # lessons that lb downloaded
        self.subtitles = b""    # what lb adds to a file after it noted the size
        self.queue = []

    def lb_wrapper(self, args, **kwargs):
        lesson = args[2].split("v=")[1]
        with sqlite3.connect(self.downloads.database) as conn:
            if lesson in self.refused:
                conn.execute("UPDATE media SET error = 'Refused' WHERE path = ?", (args[2],))
            else:
                self.fetched.append(lesson)
                file = self.library.parent / f"{lesson}.mp4"
                file.write_bytes(b"video")
                conn.execute("UPDATE media SET path = ?, size = ? WHERE path = ?", (str(file), file.stat().st_size, args[2]))
                file.write_bytes(b"video" + self.subtitles)
        return SimpleNamespace(poll=lambda: 0, wait=lambda: 0)

    def import_file(self, file, **reported):
        lesson, book_id = os.path.basename(file)[:-4], max(self.downloads.books) + 1
        path = f"Teacher/{lesson} ({book_id})"
        (self.library / path).mkdir(parents=True)
        os.rename(file, self.library / path / f"{lesson}.mp4")
        self.downloads.books[book_id] = SimpleNamespace(id=book_id, title=lesson, path=path, languages=[], data=[SimpleNamespace(name=lesson, format="MP4")])
        return book_id, lesson, str(self.library / path), []

    def request(self, *lessons):
        self.shelf_id, _ = request_shelf(self.downloads, PLAYLIST, "Course")
        task = metadata_extract.TaskMetadataExtract("", PLAYLIST, "Admin")
        task.shelf_id = self.shelf_id
        urls = [f"https://www.youtube.com/watch?v={lesson}" for lesson in lessons]
        with sqlite3.connect(self.downloads.database) as conn:
            conn.executemany("INSERT OR IGNORE INTO media (path, webpath) VALUES (?, ?)", [(url, url) for url in urls])
        task._add_download_tasks_to_worker({url: {"duration": 60, "live_status": None} for url in urls})

    def download(self):
        while self.queue:
            self.queue.pop(0).run(None)

    def rows(self):
        self.session.expire_all()
        return self.session.query(ub.BookShelf).filter(ub.BookShelf.shelf == self.shelf_id).order_by(ub.BookShelf.order, ub.BookShelf.id).all()

    def shelf(self):
        return [self.downloads.books[row.book_id].title for row in self.rows()]

    def arrange(self, *titles, orders=None):
        """What people do on the shelf's page: these books stay on it, in this order"""
        shelf = self.session.query(ub.Shelf).filter(ub.Shelf.id == self.shelf_id).one()
        shelf.books.delete()
        ids = {book.title: book_id for book_id, book in self.downloads.books.items()}
        for order, title in zip(orders or range(1, len(titles) + 1), titles):
            shelf.books.append(ub.BookShelf(book_id=ids[title], order=order))
        self.session.commit()


@pytest.fixture
def course(session, downloads, tmp_path, monkeypatch):
    library = tmp_path / "library"
    library.mkdir()
    with sqlite3.connect(downloads.database) as conn:
        conn.execute("ALTER TABLE media ADD COLUMN error TEXT")
    made = Course(session, downloads, library)
    monkeypatch.setattr(download.config, "config_calibre_dir", str(library), raising=False)
    monkeypatch.setattr(download, "process_open", made.lb_wrapper)
    monkeypatch.setattr(download, "get_temp_dir", lambda: str(tmp_path))
    monkeypatch.setattr(editbooks, "move_mediafile", made.import_file)
    monkeypatch.setattr(metadata_extract, "_", lambda text, **values: text % values)
    monkeypatch.setattr(metadata_extract.WorkerThread, "add", lambda user, task: made.queue.append(task))
    return made


@pytest.mark.parametrize("failed", [["1"], ["2"], ["3"], ["1", "2"], ["2", "3"]], ids=" and ".join)
def test_lesson_that_failed_takes_its_place_when_it_is_requested_again(course, failed):
    course.refused = failed
    course.request("1", "2", "3")
    course.download()
    assert course.shelf() == [lesson for lesson in ("1", "2", "3") if lesson not in failed]

    course.refused = []
    course.request("1", "2", "3")
    course.download()
    assert course.shelf() == ["1", "2", "3"]


def test_lessons_the_author_adds_take_their_place(course):
    course.request("1", "2", "3")
    course.download()
    course.request("introduction", "1", "1b", "1c", "2", "3", "4")
    course.download()
    assert course.shelf() == ["introduction", "1", "1b", "1c", "2", "3", "4"]


def test_playlist_requested_again_while_its_lessons_wait(course):
    course.request("1", "3")
    course.request("1", "2", "3", "4")
    course.download()
    assert course.shelf() == ["1", "2", "3", "4"]
    assert course.fetched == ["1", "3", "2", "4"]


@pytest.mark.parametrize("failed, arranged, expected", [
    ("1", ["Another", "2", "3", "4"], ["Another", "1", "2", "3", "4"]),
    ("3", ["1", "2", "4", "Another"], ["1", "2", "3", "4", "Another"]),
    ("3", ["Another", "4", "1", "2"], ["Another", "4", "1", "2", "3"]),
], ids=["a book put first", "a book put last", "a lesson moved to the front"])
def test_shelf_keeps_what_people_arranged(course, failed, arranged, expected):
    course.refused = [failed]
    course.request("1", "2", "3", "4")
    course.download()
    course.arrange(*arranged)

    course.refused = []
    course.request("1", "2", "3", "4")
    course.download()
    assert course.shelf() == expected


def test_lesson_goes_next_to_the_nearest_one_on_the_shelf(course):
    course.refused = ["2"]
    course.request("1", "2", "3")
    course.download()
    course.request("1", "2", "2b", "3")
    course.download()
    assert course.shelf() == ["1", "2b", "3"]


def test_lesson_taken_off_the_shelf_comes_back_in_its_place(course):
    course.request("1", "2", "3")
    course.download()
    course.arrange("1", "3")
    course.request("1", "2", "2b", "3")
    course.download()
    assert course.shelf() == ["1", "2", "2b", "3"]


@pytest.mark.parametrize("orders", [(5, 5, 5), (0, 0, 7), (10, 50, 51)], ids=["all the same", "a repeat", "a gap"])
def test_lesson_takes_its_place_whatever_the_numbers_of_the_shelf(course, orders):
    course.refused = ["2"]
    course.request("1", "2", "3", "4")
    course.download()
    course.arrange("1", "3", "4", orders=orders)

    course.refused = []
    course.request("1", "2", "3", "4")
    course.download()
    assert course.shelf() == ["1", "2", "3", "4"]


def test_video_goes_on_the_shelf_when_the_playlists_order_cannot_be_read(course, monkeypatch):
    course.request("1", "2")
    monkeypatch.setattr(download, "XKLB_DB_FILE", str(course.library))  # a folder, which sqlite cannot open
    session = ub.init_db_thread()
    for task, book_id in zip(course.queue, (7, 8)):
        task._add_to_shelf(session, book_id)
    session.close()
    assert [row.book_id for row in course.rows()] == [7, 8]


def test_video_is_found_when_lb_noted_its_size_before_the_subtitles(course):
    course.subtitles = b"subtitles"
    course.request("1")
    course.download()
    course.request("1")
    course.download()
    assert course.fetched == ["1"]


@pytest.fixture
def busy(downloads, monkeypatch):
    """Another program that writes to the download database for longer than anyone waits"""
    for module in (metadata_extract, download):
        monkeypatch.setattr(module, "DB_TIMEOUT", 0.1)
    other = sqlite3.connect(downloads.database, isolation_level=None)
    yield SimpleNamespace(take=lambda: other.execute("BEGIN IMMEDIATE"), leave=lambda: other.execute("ROLLBACK"))
    other.close()


@pytest.mark.parametrize("earlier", [[], [PLAYLIST + "2"]], ids=["the first playlist of all", "a later playlist"])
def test_playlist_has_its_shelf_when_the_download_database_is_busy(session, downloads, busy, earlier):
    for url in earlier:
        request_shelf(downloads, url, "Another course")
    task = metadata_extract.TaskMetadataExtract("", PLAYLIST, "Admin")
    task.shelf_title = "Course"
    busy.take()
    with sqlite3.connect(downloads.database, timeout=0.1) as conn:
        task._create_shelf(conn)
        assert not conn.in_transaction
    busy.leave()

    shelf = session.query(ub.Shelf).filter(ub.Shelf.name == "Course").one()
    assert (task.shelf_id, task.shelf_title) == (shelf.id, "Course")


def test_video_in_the_library_is_not_downloaded_again_when_the_download_database_is_busy(session, downloads, busy):
    busy.take()
    assert download.TaskDownload("", VIDEO, "Admin", None, "60", None)._already_in_library()
    busy.leave()
