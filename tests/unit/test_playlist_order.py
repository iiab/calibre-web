import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import cps

cps.cli_param.gd_path = os.devnull

from cps.services.worker import STAT_CANCELLED, STAT_FAIL, STAT_FINISH_SUCCESS
from cps.tasks import download, metadata_extract

COURSE = "https://www.youtube.com/playlist?list=PL1"
OTHER = "https://www.youtube.com/playlist?list=PL2"
LIMIT = 3


def url(name):
    return f"https://www.youtube.com/watch?v={name}"


class Site:
    """Stands in for lb-wrapper, and writes to a real download database by the rules of xklb"""
    def __init__(self, database):
        self.database = database
        self.playlists = {}     # address: names of its videos
        self.pages = []         # addresses of `playlists` that lb lists without calling them a playlist
        self.videos = {}        # name: (views, days since upload), or None for a video the site refuses
        self.stored_as = {}     # address: the address its playlist is stored under, or None for one without an id
        self.refused = []       # addresses that cannot be listed
        self.ids = {}           # name: its id, where that is not in its address
        self.shorts = []        # names that a channel or a playlist of Shorts lists at an address of their own, without a length
        self.private = []       # names listed without a length because nobody can see them
        self.listed = []        # what lb-wrapper was asked for
        self.keeps_texts = False
        self.gives_ids_again = False    # as a database made with sqlite-utils 3 does
        self.worker = SimpleNamespace(tasks=[])

    def lb_wrapper(self, task, args):
        address = args[2]
        self.listed.append(address)
        with sqlite3.connect(self.database) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS playlists (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE)")
            conn.execute(f"CREATE TABLE IF NOT EXISTS media (id INTEGER PRIMARY KEY {'' if self.gives_ids_again else 'AUTOINCREMENT'}, playlists_id INTEGER, "
                         "duration INTEGER, time_uploaded INTEGER, path TEXT, UNIQUE (playlists_id, path))")
            if address in self.refused:
                return None
            if not conn.execute("SELECT 1 FROM pragma_table_info('media') WHERE name = 'webpath'").fetchone():
                for column in ("webpath TEXT", "extractor_id TEXT", "view_count INTEGER"):
                    conn.execute(f"ALTER TABLE media ADD COLUMN {column}")
            if address in self.playlists:
                if address not in self.pages:
                    task.is_playlist = True
                    task.shelf_title = "Course"
                stored_as = self.stored_as.get(address, address)
                for name in self.playlists[address]:
                    # the listing ends at a video the playlist holds already
                    if conn.execute("SELECT 1 FROM media JOIN playlists ON playlists.id = playlists_id WHERE playlists.path = ? "
                                    "AND ? IN (media.path, webpath)", (stored_as, url(name))).fetchone():
                        break
                    if stored_as:
                        conn.execute("INSERT OR IGNORE INTO playlists (path) VALUES (?)", (stored_as,))
                    self.add(conn, name, stored_as)
            else:
                self.add(conn, address.split("v=")[1], None)
        return object()

    def add(self, conn, name, playlist):
        # a video that is listed already keeps its row, and the row its place
        address = f"https://www.youtube.com/shorts/{name}" if playlist and name in self.shorts else url(name)
        length = None if playlist and name in self.shorts + self.private else 60
        if not conn.execute("SELECT 1 FROM media WHERE path = ?", (address,)).fetchone():
            views, days = self.videos[name] or (None, None)
            uploaded = None if days is None or playlist in self.pages else datetime.now(timezone.utc) - timedelta(days=days, hours=1)
            row = conn.execute("INSERT INTO media (path, webpath, duration, extractor_id, view_count, time_uploaded) VALUES (?, ?, ?, ?, ?, ?)",
                               (address, address, length, self.ids.get(name, name), views, uploaded and int(uploaded.timestamp())))
            if self.keeps_texts:
                conn.execute("CREATE TABLE IF NOT EXISTS captions (media_id INTEGER, text TEXT)")
                conn.execute("INSERT INTO captions VALUES (?, ?)", (row.lastrowid, name))
        if playlist:
            conn.execute("UPDATE media SET playlists_id = (SELECT id FROM playlists WHERE path = ?) WHERE path = ?", (playlist, address))

    def request(self, address):
        """The videos the request sends to the download queue, in order"""
        before = len(self.worker.tasks)
        task = metadata_extract.TaskMetadataExtract("", address, "Admin")
        task.run(self.worker)
        assert task.error is None
        assert task.stat == (STAT_FAIL if address in self.refused else STAT_FINISH_SUCCESS)
        return [item.task.media_url.split("v=")[1] for item in self.worker.tasks[before:]]

    def download(self):
        """The waiting downloads end, each with its file in the library"""
        with sqlite3.connect(self.database) as conn:
            for item in self.worker.tasks:
                item.task.stat = STAT_FINISH_SUCCESS
                conn.execute("UPDATE media SET path = ?, webpath = path || '&timestamp=1' WHERE path = ?",
                             ("/library/" + item.task.media_url.split("v=")[1], item.task.media_url))

    def pending(self):
        with sqlite3.connect(self.database) as conn:
            return [name for name, in conn.execute("SELECT extractor_id FROM media WHERE path LIKE 'http%' ORDER BY id")]


@pytest.fixture
def site(tmp_path, monkeypatch):
    made = Site(str(tmp_path / "xklb-metadata.db"))
    monkeypatch.setattr(metadata_extract, "XKLB_DB_FILE", made.database)
    monkeypatch.setattr(download, "XKLB_DB_FILE", made.database)
    monkeypatch.setattr(download, "get_temp_dir", lambda: str(tmp_path))
    monkeypatch.setattr(metadata_extract, "MAX_VIDEOS_PER_DOWNLOAD", LIMIT)
    monkeypatch.setattr(metadata_extract, "_", lambda text, **values: text % values)
    monkeypatch.setattr(metadata_extract.TaskMetadataExtract, "_execute_subprocess",
                        lambda task, args: made.lb_wrapper(task, args))
    monkeypatch.setattr(metadata_extract.TaskMetadataExtract, "_create_shelf", lambda task, conn: None)
    monkeypatch.setattr(metadata_extract.WorkerThread, "add",
                        lambda user, task: made.worker.tasks.append(SimpleNamespace(task=task)))
    # the last lesson has the most views per day
    made.playlists[COURSE] = ["lesson-1", "lesson-2", "lesson-3"]
    made.videos.update({"lesson-1": (10, 10), "lesson-2": (500, 10), "lesson-3": (9000, 10)})
    # views per day: a 10, b 50, c 5, d 300
    made.playlists[OTHER] = ["a", "b", "c", "d"]
    made.videos.update({"a": (100, 10), "b": (1000, 20), "c": (2000, 400), "d": (600, 2)})
    return made


def test_playlist_within_the_limit_keeps_its_order(site):
    assert site.request(COURSE) == ["lesson-1", "lesson-2", "lesson-3"]
    assert site.listed == [COURSE]


def test_longer_playlist_keeps_the_most_watched_per_day(site):
    assert site.request(OTHER) == ["d", "b", "a"]
    assert site.listed == [OTHER]


def test_page_with_many_videos_keeps_to_the_limit(site):
    site.pages.append(OTHER)
    assert site.request(OTHER) == ["c", "b", "d"]  # the most watched, since a page gives no days


def test_refused_video_of_a_longer_playlist_comes_last(site):
    site.videos["d"] = None
    assert site.request(OTHER) == ["b", "a", "c"]


def test_video_dated_in_the_future_comes_before_a_refused_one(site):
    site.videos.update({"c": (2000, -3), "d": None})
    assert site.request(OTHER) == ["c", "b", "a"]


def test_shorts_come_in_like_other_videos(site):
    site.playlists[COURSE] = ["short-1", "lesson-1", "short-2"]
    site.videos.update({"short-1": None, "short-2": None})
    site.shorts = ["short-1", "short-2"]
    assert site.request(COURSE) == ["short-1", "lesson-1", "short-2"]
    assert [item.task.duration for item in site.worker.tasks] == ["unknown", "00:01:00", "unknown"]
    assert site.pending() == ["short-1", "lesson-1", "short-2"]


@pytest.mark.parametrize("videos, length", [
    (["lesson-1", "lesson-2"], "00:02:00"),
    (["lesson-1", "short-1"], "00:01:00 without the Shorts"),
    (["short-1", "short-2"], "unknown"),
])
def test_row_says_how_long_the_videos_are(site, videos, length):
    site.playlists[COURSE] = videos
    site.shorts = ["short-1", "short-2"]
    site.videos.update({"short-1": None, "short-2": None})
    task = metadata_extract.TaskMetadataExtract("", COURSE, "Admin")
    task.run(site.worker)
    assert f"Number of Videos: 2/2<br>Total Duration: {length}<br><br>Shelf Title:" in task.message


@pytest.mark.parametrize("listed, requested", [
    (["a", "b", "short-1", "short-2"], ["a", "b", "short-1"]),
    (["a", "b", "c", "short-1"], ["a", "b", "c"]),
    (["short-1", "a", "b", "c", "d"], ["d", "c", "b"]),
    (["short-1", "short-2", "a", "short-3"], ["a", "short-1", "short-2"]),
])
def test_shorts_take_the_places_that_the_videos_leave(site, caplog, listed, requested):
    site.playlists[OTHER] = listed
    site.shorts = ["short-1", "short-2", "short-3"]
    site.videos.update({"a": (10, 10), "b": (20, 10), "c": (30, 10), "d": (40, 10), "short-1": None, "short-2": None, "short-3": None})
    assert site.request(OTHER) == requested
    assert "No views per day" not in caplog.text


@pytest.mark.parametrize("videos, note", [
    (["a", "b", "c", "d", "short-1", "short-2"], "<br>Videos left out: 1 (over the limit of 3)<br>Shorts left out: 2 (over the limit of 3)<br><br>Shelf"),
    (["a", "b", "short-1", "short-2"], " without the Shorts<br>Shorts left out: 1 (over the limit of 3)<br><br>Shelf"),
    (["a", "b", "short-1"], " without the Shorts<br><br>Shelf"),
    (["a", "b", "c", "d"], "<br>Videos left out: 1 (over the limit of 3)<br><br>Shelf"),
])
def test_row_says_what_the_limit_leaves_out(site, videos, note):
    site.playlists[OTHER] = videos
    site.shorts = ["short-1", "short-2"]
    site.videos.update({"short-1": None, "short-2": None})
    task = metadata_extract.TaskMetadataExtract("", OTHER, "Admin")
    task.run(site.worker)
    assert task.message.split("Total Duration: ")[1][len("00:00:00"):].startswith(note)


def test_private_video_stays_out(site):
    site.playlists[COURSE] = ["short-1", "gone", "lesson-1"]
    site.shorts, site.private = ["short-1"], ["gone"]
    site.videos.update({"short-1": None, "gone": None})
    task = metadata_extract.TaskMetadataExtract("", COURSE, "Admin")
    task.run(site.worker)
    assert [item.task.media_url for item in site.worker.tasks] == [url("short-1"), url("lesson-1")]
    assert task.unavailable == [url("gone")]


def test_short_that_waits_is_asked_for_once(site):
    site.shorts = ["lesson-3"]
    assert site.request(url("lesson-3")) == ["lesson-3"]
    assert site.request(COURSE) == ["lesson-1", "lesson-2", "lesson-3"]
    assert site.pending() == ["lesson-1", "lesson-2", "lesson-3"]


def test_videos_over_the_limit_stay_out_of_the_next_playlist(site):
    site.request(OTHER)
    site.download()
    assert site.pending() == ["c"]

    assert site.request(COURSE) == ["lesson-1", "lesson-2", "lesson-3"]


def test_cancelled_video_takes_its_place_in_its_playlist(site):
    assert site.request(url("lesson-3")) == ["lesson-3"]
    site.worker.tasks[0].task.stat = STAT_CANCELLED

    assert site.request(COURSE) == ["lesson-1", "lesson-2", "lesson-3"]


def test_playlist_leaves_alone_what_waits_for_another_request(site):
    site.playlists[OTHER] = ["lesson-3", "a", "lesson-2"]
    assert site.request(OTHER) == ["lesson-3", "a", "lesson-2"]

    # lesson-2 and lesson-3 are on both lists, and a only waits
    assert site.request(COURSE) == ["lesson-1", "lesson-2", "lesson-3"]
    assert site.pending() == ["a", "lesson-1", "lesson-2", "lesson-3"]


@pytest.mark.parametrize("stored_as", [None, COURSE + "&own"], ids=["without an id", "under another address"])
def test_playlist_is_listed_whole_while_its_videos_wait(site, stored_as):
    site.stored_as[COURSE] = stored_as
    assert site.request(COURSE) == ["lesson-1", "lesson-2", "lesson-3"]
    assert site.request(COURSE) == ["lesson-1", "lesson-2", "lesson-3"]
    assert site.pending() == ["lesson-1", "lesson-2", "lesson-3"]


def test_single_video_leaves_alone_what_waits_for_another_request(site):
    site.request(COURSE)
    assert site.request(url("a")) == ["a"]
    assert site.pending() == ["lesson-1", "lesson-2", "lesson-3", "a"]


def test_request_that_cannot_be_listed_leaves_alone_what_waits(site):
    site.request(COURSE)
    site.refused.append(OTHER)
    assert site.request(OTHER) == []
    assert site.pending() == ["lesson-1", "lesson-2", "lesson-3"]


def test_first_request_of_all_cannot_be_listed(site):
    site.refused.append(OTHER)
    assert site.request(OTHER) == []
    assert site.request(COURSE) == ["lesson-1", "lesson-2", "lesson-3"]


def test_request_that_stopped_halfway_leaves_alone_what_waits(site, monkeypatch):
    site.request(COURSE)
    with monkeypatch.context() as broken:
        broken.setattr(metadata_extract.TaskMetadataExtract, "_give_shorts_a_video_address", lambda *args: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            site.request(OTHER)
    assert site.pending()[:3] == ["lesson-1", "lesson-2", "lesson-3"]


def test_request_waits_for_a_busy_database(site, monkeypatch):
    site.request(COURSE)
    listed = site.lb_wrapper

    def then_busy(task, args):
        done = listed(task, args)
        other = sqlite3.connect(site.database, check_same_thread=False, isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        threading.Timer(6, other.close).start()  # longer than the 5 seconds sqlite3 waits by itself
        return done

    monkeypatch.setattr(site, "lb_wrapper", then_busy)
    assert site.request(url("a")) == ["a"]
    assert site.pending() == ["lesson-1", "lesson-2", "lesson-3", "a"]


def test_video_whose_address_does_not_hold_its_id(site):
    site.ids["a"] = "97"
    assert site.request(url("a")) == ["a"]


def test_texts_go_with_their_video(site):
    site.request(OTHER)
    with sqlite3.connect(site.database) as conn:
        conn.execute("CREATE TABLE captions (media_id INTEGER, text TEXT)")
        conn.execute("INSERT INTO captions SELECT id, extractor_id FROM media")
    site.download()

    site.request(COURSE)
    with sqlite3.connect(site.database) as conn:
        assert [text for text, in conn.execute("SELECT text FROM captions ORDER BY text")] == ["a", "b", "d"]


def test_new_video_with_the_id_of_a_forgotten_one_has_only_its_own_text(site):
    site.keeps_texts = site.gives_ids_again = True
    site.request(OTHER)
    for item in site.worker.tasks:
        item.task.stat = STAT_CANCELLED

    site.request(COURSE)
    with sqlite3.connect(site.database) as conn:
        texts = conn.execute("SELECT extractor_id, text FROM media JOIN captions ON media_id = media.id ORDER BY media.id").fetchall()
    assert texts == [("lesson-1", "lesson-1"), ("lesson-2", "lesson-2"), ("lesson-3", "lesson-3")]


@pytest.fixture
def busy(site, monkeypatch):
    """Another program that takes the download database, and keeps it longer than anyone waits"""
    for module in (metadata_extract, download):
        monkeypatch.setattr(module, "DB_TIMEOUT", 0.1)
    other = sqlite3.connect(site.database, isolation_level=None)
    yield SimpleNamespace(take=lambda: other.execute("BEGIN IMMEDIATE"), leave=lambda: other.execute("ROLLBACK"))
    other.close()


def test_download_finds_its_video_after_a_listing_that_met_a_busy_database(site, busy, monkeypatch):
    site.request(COURSE)
    fetch = metadata_extract.TaskMetadataExtract._fetch_requested_urls

    def then_busy(task, conn):
        found = fetch(task, conn)
        busy.take()
        return found

    monkeypatch.setattr(metadata_extract.TaskMetadataExtract, "_fetch_requested_urls", then_busy)
    assert site.request(url("a")) == ["a"]
    busy.leave()
    assert site.pending() == ["a"]

    monkeypatch.setattr(download, "process_open", lambda *args, **kwargs: 1 / 0)  # lb would start here
    site.worker.tasks[0].task.run(site.worker)
    assert site.pending() == ["lesson-1", "lesson-2", "lesson-3", "a"]


@pytest.mark.parametrize("trouble", ["is busy", "cannot be opened"])
def test_request_keeps_the_message_of_its_site_when_the_database(site, busy, monkeypatch, trouble):
    site.request(COURSE)

    def cannot_open(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    def refuse(task, args):
        task._set_failure("The site refuses")
        if trouble == "is busy":
            busy.take()
        else:
            monkeypatch.setattr(sqlite3, "connect", cannot_open)

    monkeypatch.setattr(site, "lb_wrapper", refuse)
    task = metadata_extract.TaskMetadataExtract("", OTHER, "Admin")
    task.run(site.worker)
    assert (task.error, task.stat) == ("The site refuses", STAT_FAIL)
