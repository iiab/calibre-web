import os
import sys
import threading
from types import SimpleNamespace

import pytest

import cps

cps.cli_param.gd_path = os.devnull

from cps.services.worker import STAT_FAIL, STAT_FINISH_SUCCESS
from cps.tasks import metadata_extract

CHANNEL = "https://www.youtube.com/@school"
VIDEO = "https://www.youtube.com/watch?v=a"

# Lists one video, in tables like those of xklb, and says as much as xklb does with -vv for a long channel
LB_WRAPPER = """
import os, sqlite3, sys
database, status, url = sys.argv[1:4]
conn = sqlite3.connect(database)
if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'media'").fetchone():
    # the video is looked up by itself after the listing
    if os.path.exists(database + ".refused"):
        sys.exit("ERROR: [youtube] a: Sign in to confirm your age")
    sys.exit()
print("Downloading webpage", file=sys.stderr, flush=True)
for title in ("School", "School - Videos", "School - Live"):
    print("[download] Downloading playlist: " + title, flush=True)
conn.execute("CREATE TABLE playlists (id INTEGER PRIMARY KEY, path TEXT UNIQUE)")
conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, playlists_id INTEGER, time_uploaded INTEGER, duration INTEGER, "
             "path TEXT, webpath TEXT, extractor_id TEXT, view_count INTEGER)")
conn.execute("INSERT INTO media (time_uploaded, duration, path, webpath, extractor_id, view_count) VALUES (1, 60, ?, ?, 'a', 9)", (url, url))
conn.commit()
for number in range(1500):
    if number == 700:  # a line that was cut inside a character
        sys.stderr.buffer.write(b"Extra media data caf\\xc3\\n")
    print(f"[download] Downloading item {number} of N/A", flush=True)
    print("playlists.add2 0.0397\\n" + "Extra media data " * 15, file=sys.stderr, flush=True)
print("ERROR: [youtube:tab] page 58: The last page did not come", file=sys.stderr)
print("ERROR: a second one", file=sys.stderr)
sys.exit(int(status))
"""


@pytest.fixture
def request_channel(tmp_path, monkeypatch):
    """Run the task as the queue does, behind a stand-in for lb-wrapper that is a real program"""
    queued = []
    program = tmp_path / "lb-wrapper"
    monkeypatch.setattr(metadata_extract, "LB_WRAPPER", str(program))
    monkeypatch.setattr(metadata_extract, "XKLB_DB_FILE", str(tmp_path / "xklb-metadata.db"))
    monkeypatch.setattr(metadata_extract, "_", lambda text, **values: text % values)
    monkeypatch.setattr(metadata_extract.TaskMetadataExtract, "_create_shelf", lambda *args: None)
    monkeypatch.setattr(metadata_extract.WorkerThread, "add", lambda user, task: queued.append(task.media_url))

    def request(status=0):
        (tmp_path / "lb-wrapper.py").write_text(LB_WRAPPER)
        program.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{tmp_path}/lb-wrapper.py' '{tmp_path}/xklb-metadata.db' {status} '{VIDEO}'\n")
        program.chmod(0o755)
        task = metadata_extract.TaskMetadataExtract("", CHANNEL, "Admin")
        thread = threading.Thread(target=task.start, args=(SimpleNamespace(tasks=[]),), daemon=True)
        thread.start()
        thread.join(30)  # one that never ends fails its test instead of holding up the others
        assert not thread.is_alive(), "the task never ended"
        return task, queued

    return request


def test_long_listing_ends(request_channel):
    task, queued = request_channel()
    assert (task.stat, task.error) == (STAT_FINISH_SUCCESS, None)
    assert queued == [VIDEO]


def test_channel_gives_its_shelf_its_own_name(request_channel):
    task, _ = request_channel()
    assert (task.is_playlist, task.shelf_title) == (True, "School")


def test_first_error_of_a_listing_is_the_one_shown(request_channel):
    task, queued = request_channel(status=1)
    assert task.stat == STAT_FAIL
    assert task.error.endswith("failed: The last page did not come")
    assert queued == []


def test_error_of_a_video_is_not_hidden_by_one_of_the_listing(request_channel, tmp_path, monkeypatch):
    # a playlist over the limit has each of its videos looked up
    monkeypatch.setattr(metadata_extract, "MAX_VIDEOS_PER_DOWNLOAD", 0)
    (tmp_path / "xklb-metadata.db.refused").touch()
    task, queued = request_channel()
    assert task.stat == STAT_FAIL
    assert task.error.endswith("failed: Sign in to confirm your age")
    assert queued == []
