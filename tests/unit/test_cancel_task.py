"""Cancel in the Tasks view, with stand-ins for lb-wrapper and yt-dlp that are real programs."""
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from signal import SIGKILL
from types import SimpleNamespace

import pytest

import cps

cps.cli_param.gd_path = os.devnull

from flask import Flask, g
from flask_babel import Babel
from werkzeug.exceptions import HTTPException

from cps import admin, app, config, tasks_status
from cps.services import worker
from cps.services.worker import (
    STAT_CANCELLED,
    STAT_ENDED,
    STAT_FINISH_SUCCESS,
    STAT_STARTED,
    STAT_WAITING,
)
from cps.tasks import download, metadata_extract, process_task

REPO = Path(__file__).resolve().parents[2]
COURSE = "https://www.youtube.com/playlist?list=course"

# Starts a program that starts another one, as lb-wrapper starts lb and lb starts ffmpeg. The last one holds on for a
# while when it is asked to end, as ffmpeg does to close its file.
FAMILY = """
echo $$ >> '{box}/pids'
bash -c 'echo $$ >> "{box}/pids"; bash "{box}/last" & wait' &
{says}
wait
touch '{box}/finished'
"""
LAST = "trap 'sleep 0.7; exit' TERM; echo $$ >> '{box}/pids'; sleep 30 & wait\n"
SAYS_PROGRESS = "echo '[file sizes] []'; echo 'downloading  12.0%    1.00MiB/s 120000 bytes'"
SAYS_PLAYLIST = "echo '[download] Downloading playlist: Course'"

# lb-wrapper tubeadd, for a playlist of four videos
LIST_COURSE = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute("CREATE TABLE IF NOT EXISTS playlists (id INTEGER PRIMARY KEY, path TEXT, extractor_key TEXT)")
conn.execute("CREATE TABLE IF NOT EXISTS media (id INTEGER PRIMARY KEY, playlists_id INTEGER, time_uploaded INTEGER, "
             "duration INTEGER, path TEXT, webpath TEXT, extractor_id TEXT, view_count INTEGER)")
conn.execute("INSERT INTO playlists VALUES (1, ?, 'ydl_Youtube')", (sys.argv[2],))
for number in range(1, 5):
    url = f"https://www.youtube.com/watch?v=lesson-{number}"
    conn.execute("INSERT INTO media (playlists_id, duration, path, webpath, extractor_id, view_count) "
                 "VALUES (1, 60, ?, ?, ?, ?)", (url, url, f"lesson-{number}", 100 - number))
conn.commit()
print("[download] Downloading playlist: Course")
"""


def wait_until(true, seconds=10):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.02)


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A folder of stand-ins, and a queue of tasks of its own"""
    monkeypatch.setattr(worker.WorkerThread, "_instance", None)
    programs = tmp_path / "bin"
    programs.mkdir()
    for module in (download, metadata_extract):
        monkeypatch.setattr(module, "LB_WRAPPER", str(programs / "lb-wrapper"))
        monkeypatch.setattr(module, "XKLB_DB_FILE", str(tmp_path / "xklb.db"))
        monkeypatch.setattr(module, "lb_wrapper_env",
                            lambda: {**os.environ, "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}"})
    monkeypatch.setattr(download, "get_temp_dir", lambda: str(tmp_path))
    monkeypatch.setattr(metadata_extract, "_", lambda text, **values: text % values)
    shelves, library = [], []
    monkeypatch.setattr(metadata_extract.TaskMetadataExtract, "_create_shelf", lambda *args: shelves.append(args))
    monkeypatch.setattr(download.TaskDownload, "_add_to_library",
                        lambda task, file, **about: library.append(file) or (1, "Lesson", str(tmp_path)))
    (tmp_path / "last").write_text(LAST.format(box=tmp_path))
    (tmp_path / "list.py").write_text(LIST_COURSE)

    def program(name, script):
        (programs / name).write_text("#!/bin/bash\n" + script)
        (programs / name).chmod(0o755)

    def family(name, says):
        program(name, FAMILY.format(box=tmp_path, says=says))

    def running():
        """The stand-ins that run, once all three have started"""
        pids = (tmp_path / "pids").read_text().split() if (tmp_path / "pids").exists() else []
        alive = []
        for pid in pids:
            try:
                with open(f"/proc/{pid}/stat") as stat_file:
                    state = stat_file.read().rsplit(")", 1)[1].split()[0]
                if state not in "ZX":
                    alive.append(pid)
            except OSError:
                pass
        return alive if len(pids) == 3 else None

    yield SimpleNamespace(path=tmp_path, program=program, family=family, running=running, shelves=shelves,
                          library=library)
    for pid in running() or ():
        os.kill(int(pid), SIGKILL)


def new_download(name="lesson"):
    return download.TaskDownload("Download", f"https://example.org/{name}", "ann", None, 60, "not_live")


def add(task, user="ann"):
    worker.WorkerThread.add(user, task)
    return task


def cancel(task, user=None):
    worker.WorkerThread.get_instance().end_task(str(task.id), user)


def queue_is_done():
    return worker.WorkerThread.get_instance().queue.unfinished_tasks == 0


def statuses():
    return [item.task.stat for item in worker.WorkerThread.get_instance().tasks]


def test_cancel_ends_every_program_of_a_download(box):
    box.family("first", SAYS_PROGRESS)
    box.program("lb-wrapper", f"""[[ $2 == *lesson ]] && exec '{box.path}/bin/first'
for pid in $(cat '{box.path}/pids'); do
    stat="/proc/$pid/stat"
    if [ -r "$stat" ] && state=$(awk -F') ' '{{print $2}}' "$stat" | cut -d' ' -f1) &&
       [ "$state" != Z ] && [ "$state" != X ]; then
        touch '{box.path}/met'
    fi
done
touch '{box.path}/followed'
""")
    task = add(new_download())
    add(new_download("following"))
    wait_until(lambda: box.running() and task.progress > 0)

    cancel(task)

    assert task.stat == STAT_CANCELLED
    wait_until(queue_is_done)
    assert (task.stat, task.error, task.progress) == (STAT_CANCELLED, None, 0.12)
    assert not (box.path / "finished").exists() and box.library == []
    # the last program took its time to end, and the next download waited for it
    assert (box.path / "followed").exists() and not (box.path / "met").exists()


def test_program_that_misses_the_first_call_is_asked_again(box, monkeypatch):
    monkeypatch.setattr(process_task, "sleep", lambda seconds: time.sleep(seconds / 10))
    (box.path / "last").write_text(
        f"trap 'echo >> \"{box.path}/calls\"; [ $(wc -l < \"{box.path}/calls\") -gt 1 ] && exit' TERM\n"
        f"echo $$ >> '{box.path}/pids'; while true; do sleep 0.05; done\n")
    box.family("lb-wrapper", SAYS_PROGRESS)
    task = add(new_download())
    wait_until(lambda: box.running())

    cancel(task)

    wait_until(queue_is_done)
    assert box.running() == []


def test_cancel_does_not_leave_the_stuck_message(box):
    box.family("lb-wrapper", SAYS_PROGRESS)
    task = add(new_download())
    wait_until(lambda: box.running())
    task.message = "It could be a stuck download. Please wait as we keep trying."

    cancel(task)

    wait_until(queue_is_done)
    assert task.message.startswith("Downloading ")


def test_waiting_download_never_starts(box):
    box.program("lb-wrapper", f"echo \"$2\" >> '{box.path}/asked'; sleep 0.5\n")
    _first, waiting, _last = add(new_download("first")), add(new_download("waiting")), add(new_download("last"))
    cancel(waiting)
    wait_until(queue_is_done)

    assert waiting.stat == STAT_CANCELLED
    assert (box.path / "asked").read_text().split() == ["https://example.org/first", "https://example.org/last"]


def test_download_cancelled_as_it_starts(box):
    box.family("lb-wrapper", SAYS_PROGRESS)
    task = new_download()
    task.cancel()
    task.start(None)  # the queue looked at the task just before

    assert (task.stat, box.library) == (STAT_CANCELLED, [])
    assert not (box.path / "finished").exists()


def test_video_on_its_way_into_the_library_arrives(box, monkeypatch):
    video = box.path / "lesson.mp4"
    video.touch()
    with sqlite3.connect(box.path / "xklb.db") as conn:
        conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, path TEXT, webpath TEXT, error TEXT, size INT)")
        conn.execute("INSERT INTO media (path, webpath) VALUES (?, 'https://example.org/lesson')", (str(video),))
    box.program("lb-wrapper", "true\n")
    seen = []

    def add_to_library(task, file, **about):
        seen.append(task.is_cancellable)
        cancel(task)
        task.cancel()  # as its playlist's row does
        seen.append(task.stat)
        return 1, "Lesson", str(box.path)

    monkeypatch.setattr(download.TaskDownload, "_add_to_library", add_to_library)
    task = add(new_download())
    wait_until(queue_is_done)

    assert seen == [False, STAT_STARTED]
    assert (task.stat, task.error) == (STAT_FINISH_SUCCESS, None)


def test_update_of_yt_dlp_is_finished_first(box, monkeypatch):
    box.program("lb", f"touch '{box.path}/lb-ran'\n")
    box.program("yt-dlp", "true\n")
    box.program("yt-dlp-updater", f"touch '{box.path}/updating'\nsleep 1.5\ntouch '{box.path}/updated'\n")
    shutil.copy(REPO / "scripts" / "lb-wrapper", box.path / "bin" / "lb-wrapper")
    environment = {"XKLB_LOG_FILE": "xklb.log", "XKLB_DB_FILE": "xklb.db", "TMP_DOWNLOADS_DIR": "downloads"}
    environment = {**download.lb_wrapper_env(), **{name: str(box.path / file) for name, file in environment.items()}}
    monkeypatch.setattr(download, "lb_wrapper_env", lambda: environment)
    task = add(new_download())
    wait_until(lambda: (box.path / "updating").exists())

    cancel(task)
    assert task.stat == STAT_CANCELLED

    wait_until(queue_is_done)
    assert (box.path / "updated").exists()
    assert not (box.path / "lb-ran").exists()


def test_two_updates_never_run_side_by_side(box):
    box.program("lb", "true\n")
    box.program("yt-dlp", "true\n")
    box.program("yt-dlp-updater", f"echo starts >> '{box.path}/updates'\nsleep 1\necho ends >> '{box.path}/updates'\n")
    shutil.copy(REPO / "scripts" / "lb-wrapper", box.path / "bin" / "lb-wrapper")
    environment = {"XKLB_LOG_FILE": "xklb.log", "XKLB_DB_FILE": "xklb.db", "TMP_DOWNLOADS_DIR": "downloads"}
    environment = {**download.lb_wrapper_env(), **{name: str(box.path / file) for name, file in environment.items()}}

    wrappers = [subprocess.Popen([box.path / "bin" / "lb-wrapper", "tubeadd", COURSE], env=environment,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(2)]

    for wrapper in wrappers:
        wrapper.wait(timeout=20)
    assert (box.path / "updates").read_text().split() == ["starts", "ends"] * 2


def test_cancel_ends_a_listing(box):
    box.family("lb-wrapper", SAYS_PLAYLIST)
    task = add(metadata_extract.TaskMetadataExtract("", COURSE, "ann"))
    wait_until(lambda: box.running() and task.is_playlist)

    cancel(task)

    wait_until(queue_is_done)
    assert (task.stat, task.error, box.running()) == (STAT_CANCELLED, None, [])
    assert (statuses(), box.shelves) == ([STAT_CANCELLED], [])


def test_cancel_while_the_downloads_are_queued(box, monkeypatch):
    box.program("lb-wrapper", f"exec python3 '{box.path}/list.py' '{box.path}/xklb.db' \"$2\"\n")
    box.program("yt-dlp", "true\n")
    task = metadata_extract.TaskMetadataExtract("", COURSE, "ann")
    queued = []

    def queue(user, download_task):
        queued.append(download_task)
        if len(queued) == 2:
            task.cancel()

    monkeypatch.setattr(worker.WorkerThread, "add", queue)
    asked, ask = [], os.killpg
    monkeypatch.setattr(process_task.os, "killpg", lambda *args: asked.append(args) or ask(*args))
    task.start(None)

    assert task.stat == STAT_CANCELLED
    assert [download_task.stat for download_task in queued] == [STAT_CANCELLED] * 2
    assert task.dead
    # the listing has ended, and its number may be another program's by now
    assert not asked


def test_playlist_is_cancelled_at_once(box):
    listing = f"exec python3 '{box.path}/list.py' '{box.path}/xklb.db' \"$2\""
    box.family("download", SAYS_PROGRESS)
    # the first video ends at once, the second one goes on
    box.program("lb-wrapper", f"[ $1 = tubeadd ] && {listing}\n[[ $2 == *lesson-1 ]] && exit\nexec '{box.path}/bin/download'\n")
    box.program("yt-dlp", "true\n")
    task = add(metadata_extract.TaskMetadataExtract("", COURSE, "ann"))
    wait_until(lambda: box.running())
    other = add(new_download("another"))
    ended, running, *waiting = task.downloads
    assert (ended.dead, running.stat, [d.stat for d in waiting]) == (True, STAT_STARTED, [STAT_WAITING] * 2)
    as_ended = ended.stat
    assert row(task)["is_cancellable"]

    cancel(task)

    assert (task.stat, ended.stat) == (STAT_FINISH_SUCCESS, as_ended)
    assert [d.stat for d in (running, *waiting)] == [STAT_CANCELLED] * 3
    assert not row(task)["is_cancellable"]
    assert other.stat != STAT_CANCELLED
    cancel(other)


def row(task):
    """The task as the Tasks page gets it"""
    page = Flask("page")
    Babel(page)
    with page.test_request_context():
        g._login_user = SimpleNamespace(name="ann", role_admin=lambda: False)
        rows = tasks_status.render_task_status(worker.WorkerThread.get_instance().tasks)
    return next(row for row in rows if row["task_id"] == task.id)


@pytest.mark.parametrize("user, is_admin, cancelled", [("ann", False, True), ("bob", False, False), ("root", True, True)])
def test_users_cancel_their_own_tasks(box, monkeypatch, user, is_admin, cancelled):
    box.program("lb-wrapper", "sleep 2\n")
    monkeypatch.setattr(config, "config_allow_reverse_proxy_header_login", False, raising=False)
    first, task = add(new_download("first")), add(new_download())

    with app.test_request_context("/ajax/canceltask", method="POST", json={"task_id": str(task.id)}):
        g._login_user = SimpleNamespace(name=user, role_admin=lambda: is_admin, is_authenticated=True)
        try:
            admin.cancel_task()
        except HTTPException as error:
            pytest.fail(f"refused: {error}")

    assert (task.stat == STAT_CANCELLED) is cancelled
    cancel(first)
    cancel(task)


def test_nobody_is_the_system(box):
    box.program("lb-wrapper", "sleep 0.5\n")
    add(new_download("first"))
    task = add(new_download(), user=None)

    cancel(task, "System")

    assert task.stat == STAT_WAITING
    cancel(task)
    assert task.stat == STAT_CANCELLED


class Pass(worker.CalibreTask):
    """A task of another kind, which looks at its status from time to time"""
    is_cancellable = True
    name = "Pass"

    def run(self, worker_thread):
        wait_until(lambda: self.stat != STAT_STARTED or self.message == "end")
        if self.stat == STAT_STARTED:
            self._handleSuccess()


def test_process_check_ignores_a_name_cut_inside_a_letter(tmp_path, monkeypatch):
    (tmp_path / "stat").write_bytes(b"123 (bad\xff) S 1 999 1 0 -1")

    class Process:
        name = "123"
        path = str(tmp_path)

    class Scan:
        def __enter__(self):
            return iter([Process()])

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(process_task.os, "scandir", lambda path: Scan())

    assert process_task.ProcessTask._process_group_is_alive(999)


def test_other_tasks_end_as_before(box):
    first, second, third = (add(Pass("")) for _ in range(3))
    wait_until(lambda: first.stat == STAT_STARTED)
    cancel(third)
    cancel(first)
    assert (first.stat, third.stat) == (STAT_ENDED, STAT_CANCELLED)

    wait_until(lambda: second.stat == STAT_STARTED)
    assert row(second)["is_cancellable"]
    second.message = "end"
    wait_until(lambda: second.dead)
    # the question was still open on the page when the task finished
    cancel(second)
    assert second.stat == STAT_FINISH_SUCCESS
    assert not row(second)["is_cancellable"]
