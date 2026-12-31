import os
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import cps

cps.cli_param.gd_path = os.devnull

from cps.services.worker import STAT_FINISH_SUCCESS
from cps.tasks import metadata_extract

CHANNEL = "https://www.youtube.com/@school"
LIMIT = 2

# Lists what media.txt holds, in tables like those of xklb, and says as much as xklb does with -vv
LB_WRAPPER = """
import sqlite3, sys
calls, database, media = sys.argv[1:4]
with open(calls, "a") as f:
    print("lb-wrapper", *sys.argv[4:], file=f)
print("[youtube:tab] Extracting URL: " + sys.argv[5], flush=True)
print("Downloading webpage", file=sys.stderr, flush=True)
rows = [line.rstrip("\\n").split("|") for line in open(media)]
for title in ("School", "School - Videos", "School - Live"):
    print("[download] Downloading playlist: " + title, flush=True)
conn = sqlite3.connect(database)
conn.execute("CREATE TABLE playlists (id INTEGER PRIMARY KEY, path TEXT UNIQUE, extractor_key TEXT, time_uploaded INTEGER)")
conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY AUTOINCREMENT, playlists_id INTEGER, time_uploaded INTEGER, "
             "duration INTEGER, path TEXT, webpath TEXT, extractor_id TEXT, view_count INTEGER)")
for name, views, day, playlist in rows:
    url = "https://www.youtube.com/watch?v=" + name
    playlist = playlist or sys.argv[5]
    conn.execute("INSERT OR IGNORE INTO playlists (path, extractor_key) VALUES (?, ?)",
                 (playlist, "ydl_Youtube" if "youtube" in playlist else "ydl_TwitchVod"))
    playlist = conn.execute("SELECT id FROM playlists WHERE path = ?", (playlist,)).fetchone()[0]
    conn.execute("INSERT INTO media (playlists_id, time_uploaded, duration, path, webpath, extractor_id, view_count) "
                 "VALUES (?, ?, 60, ?, ?, ?, ?)", (playlist, day or None, url, url, name, views or None))
conn.commit()
for number in range(1500):
    if number == 700:  # a line that was cut inside a character
        sys.stderr.buffer.write(b"Extra media data caf\\xc3\\n")
    print(f"[download] Downloading item {number} of N/A", flush=True)
    print("playlists.add2 0.0397\\n" + "Extra media data " * 15, file=sys.stderr, flush=True)
print("ERROR: [youtube:tab] page 58: The last page did not come", file=sys.stderr)
print("ERROR: a second one", file=sys.stderr)
sys.exit(int(open(media + ".status").read()))
"""

def url(name):
    return f"https://www.youtube.com/watch?v={name}"


def day(days):
    return int((datetime.now(timezone.utc) - timedelta(days=days, hours=1)).timestamp())


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A channel, behind a stand-in for lb-wrapper that is a real program"""
    calls, media, database, program = (tmp_path / name for name in ("calls.txt", "media.txt", "xklb-metadata.db", "lb-wrapper"))
    (tmp_path / "lb-wrapper.py").write_text(LB_WRAPPER)
    program.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{tmp_path}/lb-wrapper.py' '{calls}' '{database}' '{media}' \"$@\"\n")
    program.chmod(0o755)
    monkeypatch.setattr(metadata_extract, "LB_WRAPPER", str(program))
    monkeypatch.setattr(metadata_extract, "XKLB_DB_FILE", str(database))
    monkeypatch.setattr(metadata_extract, "MAX_VIDEOS_PER_DOWNLOAD", LIMIT)
    monkeypatch.setattr(metadata_extract, "_", lambda text, **values: text % values)
    monkeypatch.setattr(metadata_extract.TaskMetadataExtract, "_create_shelf", lambda *args: None)
    queued = []
    monkeypatch.setattr(metadata_extract.WorkerThread, "add", lambda user, task: queued.append(task))

    def has(videos):
        """Each video as (name, views, the day xklb stores)"""
        media.write_text("".join(f"{name}|{views or ''}|{stored or ''}|\n" for name, views, stored in videos))
        (tmp_path / "media.txt.status").write_text("0")

    def request(address=CHANNEL):
        """Run the task as the queue does. One that never ends fails its test instead of holding up the others"""
        task = metadata_extract.TaskMetadataExtract("", address, "Admin")
        thread = threading.Thread(target=task.start, args=(SimpleNamespace(tasks=[]),), daemon=True)
        thread.start()
        thread.join(30)
        assert not thread.is_alive(), "the task never ended"
        return task

    return SimpleNamespace(has=has, request=request, calls=lambda: calls.read_text().splitlines(), database=database,
                           queued=lambda: [task.media_url.split("v=")[1] for task in queued])


def video(name, views, days):
    """A video as library 4.4.1 lists it, with the approximate day YouTube gives"""
    return name, views, day(days)


def test_most_watched_per_day_come_from_one_listing(site):
    # views per day: a 10, b 50, c 5, d 300
    site.has([video("a", 100, 10), video("b", 1000, 20), video("c", 2000, 400), video("d", 600, 2)])
    assert site.request().stat == STAT_FINISH_SUCCESS
    assert site.queued() == ["d", "b"]
    assert site.calls() == [f"lb-wrapper tubeadd {CHANNEL}"]


@pytest.mark.parametrize("without", [("x", None, day(5)), ("x", 9000, None)], ids=["views", "day"])
def test_video_without_views_or_day_comes_after_the_others(site, without):
    site.has([without, video("a", 100, 10), video("b", 1000, 20)])
    task = site.request()
    assert (task.stat, task.error) == (STAT_FINISH_SUCCESS, None)
    assert site.queued() == ["b", "a"]


def test_most_watched_come_first_without_any_day(site):
    site.has([("a", 100, None), ("b", None, None), ("c", 300, None), ("d", 200, None)])
    task = site.request()
    assert (task.stat, task.error) == (STAT_FINISH_SUCCESS, None)
    assert site.queued() == ["c", "d"]


def test_list_keeps_its_order_without_days_or_views(site):
    site.has([(name, None, None) for name in "abcd"])
    assert site.request().stat == STAT_FINISH_SUCCESS
    assert site.queued() == ["a", "b"]


def test_single_video_is_listed_once(site):
    site.has([video("abc", 100, 10)])
    with open(site.database.parent / "lb-wrapper.py") as f:
        program = f.read()
    (site.database.parent / "lb-wrapper.py").write_text(program.replace("[download] Downloading playlist: ", "[info] "))
    task = site.request(url("abc"))
    assert (task.stat, task.is_playlist) == (STAT_FINISH_SUCCESS, None)
    assert site.calls() == [f"lb-wrapper tubeadd {url('abc')}"]
