"""The progress of a download, the slow message and the place in the queue. Most of the lines are what library 4.3.7 and
yt-dlp 2026.12.12 printed for films served by a test site."""
import json
import os
import re
import select
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import cps

cps.cli_param.gd_path = os.devnull

from flask import Flask
from flask_babel import Babel

from cps import tasks_status
from cps.services.worker import (CalibreTask, STAT_CANCELLED, STAT_FAIL, STAT_FINISH_SUCCESS, STAT_STARTED,
                                 STAT_WAITING, QueuedTask)
from cps.tasks import download

REPO = Path(__file__).resolve().parents[2]
URL = "https://example.org/lesson"

ONE_FILE = "[file sizes] []"
# 151027 and 71741 bytes, in films of 8 seconds: the picture is 151.027 / (151.027 + 71.741) = 67.795 % of the video
APART = '[file sizes] [{"format_id": "picture", "tbr": 151.027}, {"format_id": "sound", "tbr": 71.741}]'
PICTURE = """\
downloading   0.7%  Unknown B/s 1024 bytes
downloading  42.7%    6.32MiB/s 64512 bytes
downloading 100.0%    8.30MiB/s 151027 bytes
downloading 100.0% 3.62MiB/s 151027 bytes
"""
SOUND = """\
downloading   1.4%  469.00KiB/s 1024 bytes
downloading  44.2%    7.46MiB/s 31744 bytes
downloading 100.0%    1.82MiB/s 71741 bytes
downloading 100.0% 1.20MiB/s 71741 bytes
"""
SUBTITLES = "downloading 100.0%    1.29KiB/s 53 bytes\ndownloading 100.0% 1.11KiB/s 53 bytes\n"
PICTURE_THERE = "downloading 100.0% Unknown B/s None bytes\n"


def shown(*lines):
    """The percentages the Tasks page shows, one for each line about the progress"""
    progress, percentages = download.VideoProgress(), []
    for line in "\n".join(lines).split("\n"):
        progress.read(line)
        if line.startswith("downloading"):
            percentages.append(int(min(0.99, progress.done) * 100))
    return percentages


@pytest.mark.parametrize("lines, percentages", [
    ((ONE_FILE, PICTURE), [0, 42, 99, 99]),
    # 0.427 * 67.795 = 28.9, then 67.795 + 0.442 * 32.205 = 82.0
    ((APART, PICTURE, SOUND), [0, 28, 67, 67, 68, 82, 99, 99]),
    # the sizes in bytes come first: 900 and 100
    (('[file sizes] [{"format_id": "1", "filesize": 900, "tbr": 5}, {"format_id": "2", "filesize": 100, "tbr": 5}]',
      PICTURE, SOUND), [0, 38, 90, 90, 90, 94, 99, 99]),
    # the sound comes without its bitrate, as in most videos in pieces: 128 of 128 + 1152 is a tenth
    (('[file sizes] [{"format_id": "1", "tbr": 1152}, {"format_id": "2"}]', PICTURE, SOUND),
     [0, 38, 90, 90, 90, 94, 99, 99]),
    # nothing is known of them: each counts for half
    (('[file sizes] [{"format_id": "1"}, {"format_id": "2"}]', PICTURE, SOUND), [0, 21, 50, 50, 50, 72, 99, 99]),
    # one size alone can't be compared with the other
    (('[file sizes] [{"format_id": "1", "filesize": 900}, {"format_id": "2"}]', PICTURE, SOUND),
     [0, 21, 50, 50, 50, 72, 99, 99]),
    # library 4.3.6 and later fetch the subtitles after the video, and yt-dlp gives the sizes again
    ((APART, PICTURE, SOUND, SUBTITLES, APART), [0, 28, 67, 67, 68, 82, 99, 99, 99, 99]),
    ((ONE_FILE, PICTURE, SUBTITLES, ONE_FILE), [0, 42, 99, 99, 99, 99]),
    # library 4.3.4 and earlier fetch them first
    ((SUBTITLES, APART, PICTURE, SOUND), [0, 0, 0, 28, 67, 67, 68, 82, 99, 99]),
    # the sound was refused after the picture had come: the second try begins with the sound
    ((APART, PICTURE, APART, PICTURE_THERE, SOUND), [0, 28, 67, 67, 67, 68, 82, 99, 99]),
    # a third try asks for another format, from its beginning
    ((APART, PICTURE, ONE_FILE, PICTURE), [0, 28, 67, 67, 0, 42, 99, 99]),
    # in a video that comes in pieces, yt-dlp guesses the size again at each piece
    ((ONE_FILE, "downloading  65.2%   80.67KiB/s 243648 bytes\ndownloading  50.0%   80.67KiB/s 243648 bytes\n"
                "downloading  70.0%   80.67KiB/s 300000 bytes"), [65, 65, 70]),
    # a connection that broke, on a site that only sends a file from its beginning
    ((ONE_FILE, "downloading  40.0%    1.00MiB/s 400000 bytes\ndownloading   0.1%    1.00MiB/s 1024 bytes\n"
                "downloading  41.0%    1.00MiB/s 410000 bytes"), [40, 40, 41]),
    # the same in the picture: what comes next is still the picture. 0.5 * 67.795 = 33.9
    ((APART, "downloading  40.0%    1.00MiB/s 60000 bytes\ndownloading   0.7%    1.00MiB/s 1024 bytes\n"
             "downloading  50.0%    1.00MiB/s 75500 bytes\ndownloading 100.0%    1.00MiB/s 151027 bytes", SOUND),
     [27, 27, 33, 67, 68, 82, 99, 99]),
    # pieces without a size: yt-dlp takes the first line's bytes for all there is
    ((APART, "downloading 100.0%  Unknown B/s 1024 bytes\ndownloading  50.0%    1.00MiB/s 3072 bytes\n"
             "downloading  38.9%    1.00MiB/s 7168 bytes\ndownloading 100.0%    1.00MiB/s 151027 bytes", SOUND),
     [67, 33, 33, 67, 68, 82, 99, 99]),
    # the site gives no size
    ((ONE_FILE, "downloading   0.0%    7.43MiB/s 223858 bytes\ndownloading 100.0% 1.96MiB/s 223858 bytes"), [0, 99]),
    # a title that looks like the sizes, in a line about something else
    ((ONE_FILE, "2026-12-26 11:20:15 - [Info] Downloaded to [file sizes] [1]", PICTURE), [0, 42, 99, 99]),
    # lines without a percentage or without the bytes are left out
    ((ONE_FILE, "downloading   N/A%    1.00MiB/s 1024 bytes\ndownloading None None None bytes\ndownloading\n"
                "downloading  50.0%"), [0, 0, 0, 0]),
])
def test_bar_follows_the_bytes_of_the_video(lines, percentages):
    assert shown(*lines) == percentages


@pytest.fixture
def rows(tmp_path, monkeypatch):
    """Run a download with a stand-in for lb-wrapper that prints each text at its second, and note what the row says:
    (second, progress, message). The clock moves only when the task waits, so a busy machine changes nothing"""
    clock = SimpleNamespace(now=datetime.now(timezone.utc))
    monkeypatch.setattr(download, "get_temp_dir", lambda: str(tmp_path))
    monkeypatch.setattr(download, "XKLB_DB_FILE", str(tmp_path / "xklb.db"))
    monkeypatch.setattr(download, "datetime", SimpleNamespace(now=lambda tz=None: clock.now))
    monkeypatch.setattr(download.TaskDownload, "was_cancelled", lambda self: True)  # it ends when the script does

    def run(texts, end):
        texts, begin, noted = list(texts), clock.now, []
        task = download.TaskDownload("Download", URL, "Admin", None, 60, "not_live")
        reader, writer = os.pipe()

        def second():
            return (clock.now - begin).total_seconds()

        def note():
            row = (int(task.progress * 100), re.sub("<.*?>", "", str(task.message or task.error)))
            if not noted or noted[-1][1:] != row:
                noted.append((int(second()), *row))

        def look(files, *others):
            if files != [script.stdout]:  # a download another test left running
                return select.select(files, *others)
            note()
            if texts and texts[0][0] <= second():
                os.write(writer, texts.pop(0)[1].encode())
                return files, [], []
            clock.now += timedelta(seconds=others[-1])
            return [], [], []

        with open(reader) as output, open(writer, "w"):
            script = SimpleNamespace(stdout=output, poll=lambda: 0 if second() >= end else None, wait=lambda: 0)
            with monkeypatch.context() as patch:
                patch.setattr(download, "process_open", lambda *args, **kwargs: script)
                patch.setattr(download, "select", SimpleNamespace(select=look))
                task.run(None)
        note()
        return noted

    return run


def test_slow_message_shows_only_while_no_bytes_come(rows):
    noted = rows([
        (300, "[file sizes] []\n"),  # lb-wrapper updated yt-dlp first
        (301, "downloading   1.0%    1.00MiB/s 1000 bytes\n"),
        (420, "downloading   2.0%    1.00MiB/s 2000 bytes\n"),
        (700, "downloading  50.0%    1.00MiB/s 50000 bytes\n"),
        (701, "downloading 100.0%    1.00MiB/s 100000 bytes\n"),
    ], end=1200)  # FFmpeg puts picture and sound together

    assert [(second, progress, "taking longer" in message) for second, progress, message in noted] == [
        (0, 0, False), (301, 1, False), (420, 2, False), (540, 2, True), (700, 50, False), (701, 99, False)]


def test_slow_message_goes_when_the_script_ends(rows):
    noted = rows([(1, "[file sizes] []\ndownloading  37.0%    1.00MiB/s 1000 bytes\n")], end=200)

    assert [(second, "taking longer" in message) for second, _, message in noted] == [(0, False), (1, False), (121, True), (200, False)]


def test_lines_that_come_together_are_all_read_at_once(rows):
    """Read one at each turn, they would hold up lb and the download with it"""
    together = "".join(f"downloading  {percent}.0%    1.00MiB/s {percent}000 bytes\n" for percent in range(10, 80))
    noted = rows([(1, "[file sizes] []\n" + together + "downloading  90.0%    1.00MiB/s 90"), (3, "000 bytes\n")], end=5)

    assert [(second, progress) for second, progress, _ in noted] == [(0, 0), (1, 79), (3, 90)]


def test_megabytes_show_when_the_site_gives_no_size(rows):
    noted = rows([
        (1, "[file sizes] []\ndownloading   0.0%    1.00MiB/s 500000 bytes\n"),
        (2, "downloading   0.0%    1.00MiB/s 2600000 bytes\n"),
        (3, "downloading   0.0%    1.00MiB/s 3100000 bytes\n"),
        (4, "downloading 100.0% 1.00MiB/s 3100000 bytes\n"),
    ], end=5)

    assert noted[1:] == [
        (2, 0, f"Downloading {URL}... 2 MB so far"),
        (3, 0, f"Downloading {URL}... 3 MB so far"),
        (4, 99, f"Downloading {URL}..."),
    ]


def test_error_leaves_out_the_line_about_the_sizes(rows, tmp_path, monkeypatch):
    monkeypatch.setattr(download.TaskDownload, "was_cancelled", lambda self: False)
    with sqlite3.connect(tmp_path / "xklb.db") as conn:
        conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, path TEXT, webpath TEXT, error TEXT, size INT)")
        conn.execute("CREATE TABLE captions (media_id INTEGER)")
        conn.execute("INSERT INTO media (path, webpath, error) VALUES (?, ?, ?)", (URL, URL, """\
[info] lesson: Downloading 1 format(s): picture+sound
[info] Writing '[file sizes] %(requested_formats.:.{format_id,filesize,tbr})j' to: /dev/stderr
[info] There are no video thumbnails to download"""))

    assert rows([], end=1)[-1][2] == f"""{URL} failed to download: [info] lesson: Downloading 1 format(s): picture+sound
[info] There are no video thumbnails to download"""


@pytest.mark.parametrize("admin", [True, False])
def test_waiting_rows_say_how_many_tasks_are_ahead(monkeypatch, admin):
    class Task(CalibreTask):
        name = "Upload"
        is_cancellable = False

    def queued(number, user, stat):
        task = Task("A lesson")
        task.stat = stat
        return QueuedTask(number, user, None, task, False)

    queue = [queued(1, "ann", STAT_FINISH_SUCCESS), queued(2, "ann", STAT_FAIL), queued(3, "ann", STAT_STARTED),
             queued(4, "ann", STAT_WAITING), queued(5, "bob", STAT_WAITING), queued(6, "ann", STAT_CANCELLED),
             queued(7, "ann", STAT_WAITING)]
    monkeypatch.setattr(tasks_status, "current_user", SimpleNamespace(name="ann", role_admin=lambda: admin))
    app = Flask(__name__)
    Babel(app)
    with app.test_request_context():
        rows = [row["status"] for row in tasks_status.render_task_status(queue)]

    bob = ["Waiting, 2 tasks ahead"] if admin else []
    assert rows == ["Finished", "Failed", "Started", "Waiting, 1 task ahead", *bob, "Cancelled", "Waiting, 3 tasks ahead"]


def test_task_with_none_ahead_only_waits(monkeypatch):
    monkeypatch.setattr(tasks_status, "current_user", SimpleNamespace(name="ann", role_admin=lambda: True))
    task = download.TaskDownload("Downloading", URL, "ann", None, 60, None)
    app = Flask(__name__)
    Babel(app)
    with app.test_request_context():
        assert tasks_status.render_task_status([QueuedTask(1, "ann", None, task, False)])[0]["status"] == "Waiting"


@pytest.fixture
def lb_wrapper(tmp_path):
    """scripts/lb-wrapper with a stand-in for lb, which hands yt-dlp the options it does not know, as lb does"""
    for name in ("lb-wrapper", "yt-dlp-file-sizes.conf"):
        (tmp_path / "scripts").mkdir(exist_ok=True)
        (tmp_path / "scripts" / name).write_text((REPO / "scripts" / name).read_text())
    (tmp_path / "scripts" / "yt-dlp-updater").write_text("#!/bin/sh\n")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "yt-dlp").write_text("#!/bin/sh\necho 2026.12.12\n")
    (tmp_path / "bin" / "lb").write_text(f"""#!{sys.executable}
import sys
import yt_dlp

options = [arg for arg in sys.argv if arg.startswith(("--config-locations=", "--format=", "--format-sort="))]
sys.exit(yt_dlp.main(options + ["--ignore-config", "--load-info-json={tmp_path}/info.json", "--skip-download", "--no-cache-dir"]))
""")
    for program in ("scripts/lb-wrapper", "scripts/yt-dlp-updater", "bin/yt-dlp", "bin/lb"):
        (tmp_path / program).chmod(0o755)

    def lines(formats):
        (tmp_path / "info.json").write_text(json.dumps({
            "id": "lesson", "title": "A lesson", "extractor": "test", "extractor_key": "Test", "formats": formats}))
        env = {**os.environ, "PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "XKLB_DB_FILE": str(tmp_path / "xklb.db"),
               "XKLB_LOG_FILE": str(tmp_path / "log"), "TMP_DOWNLOADS_DIR": str(tmp_path / "downloads")}
        sqlite3.connect(tmp_path / "xklb.db").execute("CREATE TABLE media (path TEXT, webpath TEXT)")
        return subprocess.run([tmp_path / "scripts" / "lb-wrapper", "dl", URL], env=env, capture_output=True, text=True).stdout.splitlines()

    return lines


def picture_or_sound(name, picture, **known):
    return {"format_id": name, "url": f"http://127.0.0.1:9/{name}", "ext": "mp4" if picture else "m4a", "height": 480 if picture else None,
            "vcodec": "avc1" if picture else "none", "acodec": "none" if picture else "mp4a", **known}


@pytest.mark.parametrize("formats, sizes", [
    ([picture_or_sound("135", True, filesize=9000, tbr=300), picture_or_sound("140", False, filesize=3000, tbr=100)], [0.75, 0.25]),
    ([picture_or_sound("135", True, tbr=300), picture_or_sound("140", False, tbr=100)], [0.75, 0.25]),
    ([picture_or_sound("135", True), picture_or_sound("140", False)], [0.5, 0.5]),
    ([{**picture_or_sound("18", True, filesize=9000), "acodec": "mp4a"}], [1]),
])
def test_yt_dlp_gives_the_sizes_through_lb_wrapper(lb_wrapper, formats, sizes):
    pytest.importorskip("yt_dlp")
    progress = download.VideoProgress()
    for line in lb_wrapper(formats):
        progress.read(line)

    assert progress.shares == sizes
