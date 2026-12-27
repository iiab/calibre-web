import os
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import cps

cps.cli_param.gd_path = os.devnull

from cps.services.worker import STAT_FAIL, STAT_FINISH_SUCCESS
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

YT_DLP = """
import sys
calls, days, options = sys.argv[1:4]
with open(calls, "a") as f:
    print("yt-dlp", *sys.argv[sys.argv.index("--") + 1:], file=f)
with open(options, "w") as f:
    print(*sys.argv[4:], sep="\\n", file=f)
print("WARNING: " + "x" * 200000, file=sys.stderr)
print(open(days).read(), end="")
sys.exit(int(open(days + ".status").read()))
"""


def url(name):
    return f"https://www.youtube.com/watch?v={name}"


def day(days):
    return int((datetime.now(timezone.utc) - timedelta(days=days, hours=1)).timestamp())


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A channel, behind stand-ins for lb-wrapper and yt-dlp that are real programs"""
    calls, media, days, options = (tmp_path / name for name in ("calls.txt", "media.txt", "days.txt", "options.txt"))
    database = tmp_path / "xklb-metadata.db"
    programs = tmp_path / "bin"
    programs.mkdir()
    for name, text, args in (("lb-wrapper", LB_WRAPPER, (calls, database, media)), ("yt-dlp", YT_DLP, (calls, days, options))):
        (tmp_path / f"{name}.py").write_text(text)
        (programs / name).write_text("#!/bin/sh\nexec '{}' '{}' {} \"$@\"\n".format(
            sys.executable, tmp_path / f"{name}.py", " ".join(f"'{arg}'" for arg in args)))
        (programs / name).chmod(0o755)
    monkeypatch.setattr(metadata_extract, "lb_wrapper_env",
                        lambda: {**os.environ, "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}"})
    monkeypatch.setattr(metadata_extract, "LB_WRAPPER", str(programs / "lb-wrapper"))
    monkeypatch.setattr(metadata_extract, "XKLB_DB_FILE", str(database))
    monkeypatch.setattr(metadata_extract, "MAX_VIDEOS_PER_DOWNLOAD", LIMIT)
    monkeypatch.setattr(metadata_extract, "_", lambda text, **values: text % values)
    monkeypatch.setattr(metadata_extract.TaskMetadataExtract, "_create_shelf", lambda *args: None)
    queued = []
    monkeypatch.setattr(metadata_extract.WorkerThread, "add", lambda user, task: queued.append(task))

    def has(videos, status=0, lists=None, days_status=0):
        """Each video as (name, views, the day xklb stores, the line yt-dlp prints). `lists` names the list a video is
        in, when that isn't the address asked for"""
        media.write_text("".join(f"{name}|{views or ''}|{stored or ''}|{(lists or {}).get(name, '')}\n"
                                 for name, views, stored, _ in videos))
        days.write_text("".join(f"{line}\n" for _, _, _, line in videos if line is not None))
        (tmp_path / "media.txt.status").write_text(str(status))
        (tmp_path / "days.txt.status").write_text(str(days_status))

    def request(address=CHANNEL):
        """Run the task as the queue does. One that never ends fails its test instead of holding up the others"""
        task = metadata_extract.TaskMetadataExtract("", address, "Admin")
        thread = threading.Thread(target=task.start, args=(SimpleNamespace(tasks=[]),), daemon=True)
        thread.start()
        thread.join(30)
        assert not thread.is_alive(), "the task never ended"
        return task

    return SimpleNamespace(has=has, request=request, calls=lambda: calls.read_text().splitlines(), database=database,
                           options=lambda: options.read_text().splitlines(),
                           queued=lambda: [task.media_url.split("v=")[1] for task in queued])


def video(name, views, days):
    """A video as YouTube lists it: xklb stores no day, yt-dlp prints one"""
    return name, views, None, f"{day(days)} {url(name)}"


def test_long_listing_ends(site):
    site.has([video("a", 100, 10)])
    task = site.request()
    assert (task.stat, task.error) == (STAT_FINISH_SUCCESS, None)
    assert site.queued() == ["a"]


def test_channel_gives_its_shelf_its_own_name(site):
    site.has([video("a", 100, 10)])
    assert site.request().shelf_title == "School"


def test_first_error_of_a_listing_is_the_one_shown(site):
    site.has([video("a", 100, 10)], status=1)
    task = site.request()
    assert task.stat == STAT_FAIL
    assert task.error.endswith("failed: The last page did not come")


def test_most_watched_per_day_come_from_one_listing(site):
    # views per day: a 10, b 50, c 5, d 300
    site.has([video("a", 100, 10), video("b", 1000, 20), video("c", 2000, 400), video("d", 600, 2)])
    assert site.request().stat == STAT_FINISH_SUCCESS
    assert site.queued() == ["d", "b"]
    assert site.calls() == [f"lb-wrapper tubeadd {CHANNEL}", f"yt-dlp {CHANNEL}"]


def test_days_that_xklb_stores_are_kept(site):
    site.has([("a", 100, day(10), f"{day(1)} {url('a')}"), ("b", 1000, day(20), f"{day(900)} {url('b')}"),
              ("c", 10, day(10), None)])
    site.request()
    assert site.queued() == ["b", "a"]
    assert site.calls() == [f"lb-wrapper tubeadd {CHANNEL}"]


def test_only_a_missing_day_is_added(site):
    site.has([("a", 100, day(10), f"{day(1)} {url('a')}"), video("b", 1000, 20), video("c", 10, 10)])
    site.request()
    assert site.queued() == ["b", "a"]


@pytest.mark.parametrize("without", [
    ("x", None, None, f"{day(5)} {url('x')}"), ("x", 9000, None, f"NA {url('x')}"), ("x", 9000, None, None),
], ids=["views", "day", "line"])
def test_video_without_views_or_day_comes_after_the_others(site, without):
    site.has([without, video("a", 100, 10), video("b", 1000, 20)])
    task = site.request()
    assert (task.stat, task.error) == (STAT_FINISH_SUCCESS, None)
    assert site.queued() == ["b", "a"]
    with sqlite3.connect(site.database) as conn:
        stored = conn.execute("SELECT time_uploaded FROM media WHERE extractor_id = 'x'").fetchone()[0]
    assert stored is None or isinstance(stored, int)


def test_most_watched_come_first_without_any_day(site):
    site.has([(name, views, None, None) for name, views in (("a", 100), ("b", None), ("c", 300), ("d", 200))],
             days_status=1)
    task = site.request()
    assert (task.stat, task.error) == (STAT_FINISH_SUCCESS, None)
    assert site.queued() == ["c", "d"]


def test_list_keeps_its_order_without_days_or_views(site):
    site.has([(name, None, None, None) for name in "abcd"])
    assert site.request().stat == STAT_FINISH_SUCCESS
    assert site.queued() == ["a", "b"]


def test_playlists_of_a_channel_are_listed_themselves(site):
    lists = [f"https://www.youtube.com/playlist?list=PL{name}" for name in "xy"]
    site.has([video("a", 100, 10), video("b", 1000, 20), video("c", 600, 2)],
             lists={"a": lists[1], "b": lists[0], "c": lists[1]})
    site.request(f"{CHANNEL}/playlists")
    assert site.queued() == ["c", "b"]
    assert site.calls() == [f"lb-wrapper tubeadd {CHANNEL}/playlists", "yt-dlp " + " ".join(lists)]


def test_other_sites_are_listed_once(site):
    site.has([("a", 100, None, None), ("b", 200, None, None), ("c", 300, None, None)])
    site.request("https://www.twitch.tv/school/videos")
    assert site.queued() == ["c", "b"]
    assert site.calls() == ["lb-wrapper tubeadd https://www.twitch.tv/school/videos"]


def test_yt_dlp_is_asked_for_the_days_of_a_list(site):
    yt_dlp = pytest.importorskip("yt_dlp")
    site.has([video(name, 100, 10) for name in "abc"])
    site.request()
    _, options, addresses, settings = yt_dlp.parse_options(site.options())
    assert options.ignoreconfig and settings["extract_flat"] == "in_playlist"
    assert settings["extractor_args"] == {"youtubetab": {"approximate_date": [""]}}
    assert addresses == [CHANNEL]
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        line, = (ydl.evaluate_outtmpl(template, {"timestamp": 1500000000.0, "webpage_url": url("a")})
                 for template in settings["forceprint"]["video"])
    assert line == f"1500000000 {url('a')}"


def test_address_with_a_space(site):
    site.has([video("c", 50, 10), video("a b", 100, 10), video("d", 10, 10)])
    site.request()
    assert site.queued() == ["a b", "c"]


def test_single_video_is_listed_once(site):
    site.has([video("abc", 100, 10)])
    with open(site.database.parent / "lb-wrapper.py") as f:
        program = f.read()
    (site.database.parent / "lb-wrapper.py").write_text(program.replace("[download] Downloading playlist: ", "[info] "))
    task = site.request(url("abc"))
    assert (task.stat, task.is_playlist) == (STAT_FINISH_SUCCESS, None)
    assert site.calls() == [f"lb-wrapper tubeadd {url('abc')}"]
