"""scripts/lb-wrapper run with a stand-in for lb, and the download task run with
a stand-in for the script."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
# With an id as long as those of YouTube
URL = "https://example.org/watch?v=lessonVideo"
# A name with a space, inside a folder with the name of Calibre-Web's uploads
DOWNLOADS = "calibre_web/all downloads"
SITE, UPLOADER = "Youtube", "calibre_web"
FORMAT = ("--format=bv*[height>0][ext~='^(mp4|webm|mkv)$']+ba/b[height>0][ext~='^(mp4|webm|mkv)$']"
          "/bv*[ext~='^(mp4|webm|mkv)$']+ba/b[ext~='^(mp4|webm|mkv)$']/bv*+ba/b")
COMBINED = "--format=b[height>0][ext~='^(mp4|webm|mkv)$']/b[ext~='^(mp4|webm|mkv)$']/" + FORMAT.removeprefix("--format=")
SORT = "--format-sort=lang,res:{},vcodec:h264,+hasaud,acodec:aac"
PICTURE = "Lesson_[1]_140.40k_[lessonVideo].f135.mp4"
THUMBNAIL = "Lesson_[1]_140.40k_[lessonVideo].webp"
VIDEO = "Lesson_[1]_140.40k_[lessonVideo].mp4"
SUBTITLES = "Lesson_[1]_140.40k_[lessonVideo].fr.srt"
FRAMES = "Lesson_[1]_140.40k_[lessonVideo] frames"
ANOTHER = "Another lesson_2.10k_[another].mp4"
# Another site's video whose page has the same name
SAME_ID = "Welcome_20.00_[lessonVideo].mp4"
ARCHIVE = "https://web.archive.org/web/0id_/http://wayback-fakeurl.archive.org/yt/"
COPY = "Old lesson_[lessonVideo].webm"

# The stand-in does what library 4.3.6 does where the script depends on it.
# `lb download --include URL` takes the rows whose path or webpath holds URL, or
# is URL with --exact. Of these it tries the videos not yet downloaded whose
# count of tries is under --download-retries (2 unless given) and whose last try
# is older than --retry-delay (14 days unless given), both counted in whole
# seconds. It also takes, on the same terms, a downloaded video whose subtitles
# failed, and loses its row.
# With no row to take it says "No media found" and ends with code 2.
# Each try of the requested video plays the next word of FAKE_LB_OUTCOMES:
#   file     the video comes with its subtitles, named as OUTTMPL names them
#   part     the picture, the thumbnail and a folder come, not the video
#   earlier  the same under another name, as the number of views changes
#   copy     the picture comes, and the video from a web archive: its row has the
#            archive's address and details, and the requested row is removed
#   backup   as part, while a backup links the finished videos of the folder
#   thumbnail  the thumbnail comes alone
#   nothing  nothing comes
#   upload   nothing comes, while a book is uploaded to Calibre-Web
#   final    the site's answer is final: library removes the row
#   mistaken  as part, but library takes a thumbnail that isn't there for a final
#            answer, and removes the row
#   lost     the thumbnail comes, and the row names a file that is not there
#   a number lb itself ends with that code
# With an -o option that has no id, the names have none.
# A failed try leaves its error on the row, which a later success keeps, and puts
# the row's number in place of the video's id. What comes carries the site's
# date, as with yt-dlp's --mtime.
FAKE_LB = """#!{python}
import json, os, sqlite3, sys

box = os.environ["FAKE_LB_BOX"]
args = sys.argv[1:]
with open(os.path.join(box, "calls"), "a") as calls:
    calls.write(json.dumps(args) + "\\n")
if args[0] != "download":
    sys.exit(0)


def option(name, default):
    return next((arg.split("=", 1)[1] for arg in args if arg.startswith(name + "=")), default)


number, unit = option("--retry-delay", "14 days").split()
delay = int(number) * {{"second": 1, "seconds": 1, "days": 86400}}[unit]
retries = int(option("--download-retries", 2))
# This clock moves on by the script's pauses alone
now = sum(map(int, open(os.path.join(box, "clock"))))
url = args[args.index("--include") + 1]
like = url if "--exact" in args else "%" + url + "%"
con = sqlite3.connect(os.environ["XKLB_DB_FILE"])
taken = con.execute(
    "SELECT rowid, time_downloaded FROM media WHERE (path LIKE ? OR webpath LIKE ?) AND download_attempts < ?"
    " AND ((time_downloaded = 0 AND path LIKE 'http%' AND time_modified + ? < ?)"
    " OR (time_downloaded > 0 AND path NOT LIKE 'http%' AND time_subtitle_downloaded = 0 AND time_subtitle_modified + ? < ?))",
    (like, like, retries, delay, now, delay, now),
).fetchall()
if not taken:
    print("No media found")
    sys.exit(2)
code = 0
for rowid, downloaded in taken:
    if downloaded:
        con.execute("DELETE FROM media WHERE rowid = ?", (rowid,))
        continue
    tries = os.path.join(box, "tries")
    tried = int(open(tries).read()) if os.path.exists(tries) else 0
    open(tries, "w").write(str(tried + 1))
    outcomes = os.environ["FAKE_LB_OUTCOMES"].split()
    outcome = outcomes[min(tried, len(outcomes) - 1)]
    folder = os.path.join(os.path.realpath(os.environ["TMP_DOWNLOADS_DIR"]), "{site}", "{uploader}")
    os.makedirs(folder, exist_ok=True)

    def own(name):
        template = [arg for arg in args if arg.startswith("-o")][-1]
        return name if "%(id" in template else name.replace("_[1]_140.40k_[lessonVideo]", "")

    video = os.path.join(folder, own("{video}"))

    def write(*names):
        for name in map(own, names):
            open(os.path.join(folder, name), "w").close()
            os.utime(os.path.join(folder, name), (1e9, 1e9))

    con.execute("UPDATE media SET download_attempts = download_attempts + 1, time_modified = ? WHERE rowid = ?", (now, rowid))
    if outcome == "file":
        write("{video}", "{subtitles}")
        con.execute("UPDATE media SET path = ?, time_downloaded = ? WHERE rowid = ?", (video, now, rowid))
    elif outcome == "lost":
        write("{thumbnail}")
        con.execute("UPDATE media SET path = ?, time_downloaded = ? WHERE rowid = ?", (video, now, rowid))
    elif outcome == "final":
        con.execute("DELETE FROM media WHERE rowid = ?", (rowid,))
    elif outcome == "copy":
        write("{picture}")
        archived = os.path.join(folder, "..", "..", "YoutubeWebArchive", "{uploader}")
        os.makedirs(archived, exist_ok=True)
        video = os.path.realpath(os.path.join(archived, "{copy}"))
        write(video)
        con.execute("DELETE FROM media WHERE rowid = ?", (rowid,))
        con.execute("INSERT INTO media (path, webpath, title, time_downloaded) VALUES (?, ?, 'Old lesson', ?)", (video, "{archive}" + url[-11:], now))
    elif outcome in ("part", "mistaken", "earlier", "backup", "thumbnail", "nothing", "upload"):
        con.execute("UPDATE media SET error = 'ERROR: refused', extractor_id = rowid WHERE rowid = ?", (rowid,))
        if outcome == "backup":
            for number, finished in enumerate(("{another}", "{same_id}")):
                os.link(os.path.join(folder, finished), os.path.join(box, "backup" + str(number)))
        if outcome in ("part", "backup", "thumbnail"):
            write("{thumbnail}")
        if outcome in ("part", "mistaken", "backup"):
            write("{picture}")
            os.makedirs(os.path.join(folder, own("{frames}")), exist_ok=True)
        if outcome == "mistaken":
            con.execute("DELETE FROM media WHERE rowid = ?", (rowid,))
        if outcome == "earlier":
            write(*(name.replace("140.40k", "139.90k") for name in ("{picture}", "{thumbnail}")))
        if outcome == "upload":
            write(os.path.join(folder, "..", "..", "calibre_web", "book"))
    else:
        code = int(outcome)
con.commit()
sys.exit(code)
"""


@pytest.fixture
def wrapper(tmp_path):
    """Runs lb-wrapper and returns its exit code, lb's argument lists and the log."""
    scripts = tmp_path / "scripts"
    tools = tmp_path / "bin"
    scripts.mkdir()
    tools.mkdir()
    shutil.copy(REPO / "scripts" / "lb-wrapper", scripts / "lb-wrapper")
    (tools / "lb").write_text(FAKE_LB.format(
        python=sys.executable, site=SITE, uploader=UPLOADER, another=ANOTHER, same_id=SAME_ID, frames=FRAMES,
        video=VIDEO, picture=PICTURE, thumbnail=THUMBNAIL, subtitles=SUBTITLES, archive=ARCHIVE, copy=COPY))
    (tmp_path / "clock").write_text(f"{int(time.time())}\n")
    (tools / "sleep").write_text('#!/bin/sh\necho "$1" >> "$FAKE_LB_BOX/clock"\n')
    (tools / "yt-dlp").write_text("#!/bin/sh\n")
    (scripts / "yt-dlp-updater").write_text("#!/bin/sh\n")
    for script in (*scripts.iterdir(), *tools.iterdir()):
        script.chmod(0o755)
    con = sqlite3.connect(tmp_path / "xklb.db")
    con.execute(
        "CREATE TABLE media (path TEXT, webpath TEXT, extractor_id TEXT, title TEXT, time_uploaded INT, error TEXT, download_attempts INT DEFAULT 0,"
        " time_modified INT DEFAULT 0, time_downloaded INT DEFAULT 0, time_subtitle_downloaded INT, time_subtitle_modified INT)"
    )
    con.execute("INSERT INTO media (path, webpath, extractor_id, title, time_uploaded) VALUES (?, ?, 'lessonVideo', 'Lesson', 1696464000)", (URL, URL))
    con.commit()
    con.close()

    def run(outcomes, command="dl", url=URL, **settings):
        own = ("VIDEO_RESOLUTION", "YT_DLP_EXTRA_OPTIONS", "XKLB_EXTRACTOR_CONFIG")
        env = {
            **{name: value for name, value in os.environ.items() if name not in own},
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "FAKE_LB_BOX": str(tmp_path),
            "FAKE_LB_OUTCOMES": outcomes,
            "XKLB_DB_FILE": str(tmp_path / "xklb.db"),
            "XKLB_LOG_FILE": str(tmp_path / "xklb log.txt"),
            "TMP_DOWNLOADS_DIR": str(tmp_path / DOWNLOADS),
            **settings,
        }
        done = subprocess.run([scripts / "lb-wrapper", command, url], env=env, capture_output=True, text=True, timeout=60)
        assert "Traceback" not in done.stderr
        calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
        return done.returncode, calls, (tmp_path / "xklb log.txt").read_text()

    return run


def rows(tmp_path, sql, *values):
    with sqlite3.connect(tmp_path / "xklb.db") as con:
        return con.execute(sql, values).fetchall()


def format_options(call):
    return [arg for arg in call if arg.startswith(("--format", "--merge-output-format"))]


def test_formats_are_sorted(wrapper):
    code, calls, log = wrapper("file")

    assert code == 0
    assert len(calls) == 1
    assert format_options(calls[0]) == [FORMAT, SORT.format(480), "--merge-output-format=mp4"]
    # -vv makes library print the progress the Tasks page shows
    assert {"-vv", "--subs", "--video", "--write-thumbnail"} <= set(calls[0])


def picture(name, width, height, codec="avc1.4D401E", **more):
    return {"format_id": name, "width": width, "height": height, "vcodec": codec, "acodec": "none", "ext": "mp4", **more}


def sound(name, codec="mp4a.40.2", **more):
    return {"format_id": name, "vcodec": "none", "acodec": codec, "ext": "m4a", **more}


def both(name, width, height, *codec, **more):
    return picture(name, width, height, *codec, **{"acodec": "mp4a.40.2", **more})


FRENCH = {"language": "fr", "language_preference": 10}
DUBBED = {"language": "en", "language_preference": 5}

# What a site offers, the format of the first two tries, and that of the third
OFFERS = {
    "480p in two codecs": (
        [both("18", 640, 360), picture("134", 640, 360), picture("244", 854, 480, "vp9", tbr=900),
         picture("135", 854, 480, tbr=700), picture("136", 1280, 720), sound("251", "opus", tbr=160), sound("140", tbr=128)],
        "135+140", "18"),
    "upright": (
        [both("18", 360, 640), picture("134", 360, 640), picture("135", 480, 854), picture("136", 720, 1280), sound("140")],
        "135+140", "18"),
    "nothing above 360p, with a dub in the combined format": (
        [both("18", 640, 360, language="en", language_preference=-1), picture("134", 640, 360),
         sound("140-0", tbr=130, **DUBBED), sound("140-1", tbr=128, **FRENCH)],
        "134+140-1", "18"),
    "the original sound in Opus, a dub in AAC": (
        [both("18", 640, 360, language="en", language_preference=-1), picture("135", 854, 480),
         sound("140-0", **DUBBED), sound("251-1", "opus", **FRENCH)],
        "135+251-1", "18"),
    "480p in VP9 alone, 720p in H.264": (
        [both("18", 640, 360), picture("244", 854, 480, "vp9"), picture("136", 1280, 720), sound("140")],
        "244+140", "18"),
    "only larger ones": (
        [both("hd", 1920, 1080), both("sd", 720, 576)],
        "sd", "sd"),
    "only larger ones, and a sound file listed as a video of no size": (
        [both("sound", 0, 0, ext="mp3"), both("hd", 1920, 1080), both("sd", 720, 576)],
        "sd", "sd"),
    "only larger ones, and one that does not say its size": (
        [both("unknown", None, None), both("hd", 1920, 1080), both("sd", 720, 576)],
        "sd", "sd"),
    "one that does not say its size": (
        [both("unknown", None, None)],
        "unknown", "unknown"),
    "a smaller Ogg file, as on the Internet Archive": (
        [both("0", 532, 300, None, acodec=None, ext="ogv"), both("1", 1280, 720, None, acodec=None)],
        "1", "1"),
    "an MP4 that does not say its size, and an Ogg file": (
        [both("0", 532, 300, ext="ogv"), both("1", None, None)],
        "1", "1"),
    "an Ogg file alone": (
        [both("0", 532, 300, ext="ogv")],
        "0", "0"),
    "picture and sound always apart": (
        [picture("134", 640, 360), picture("135", 854, 480), sound("140")],
        "135+140", "135+140"),
    "an Ogg file with its sound, picture and sound of the other kinds apart": (
        [both("0", 532, 300, ext="ogv"), picture("135", 854, 480), sound("140")],
        "135+140", "135+140"),
}


def taken(call, formats):
    yt_dlp = pytest.importorskip("yt_dlp")
    options = yt_dlp.parse_options(format_options(call)).ydl_opts
    video = {"id": "lesson", "title": "Lesson", "extractor": "school", "webpage_url": "https://example.org/lesson",
             "formats": [{"url": f"https://example.org/{offered['format_id']}", **offered} for offered in formats]}
    with yt_dlp.YoutubeDL({**options, "quiet": True, "simulate": True}) as ydl:
        return ydl.process_ie_result(video, download=False)["format_id"]


@pytest.mark.parametrize("offer", OFFERS)
def test_format_yt_dlp_takes(wrapper, offer):
    formats, first, third = OFFERS[offer]
    code, calls, log = wrapper("part part file")

    assert [taken(call, formats) for call in calls] == [first, first, third]


def test_each_kind_of_file_calibre_web_takes_comes_before_another(wrapper):
    import cps

    cps.cli_param.gd_path = os.devnull

    from cps.constants import EXTENSIONS_VIDEO

    code, calls, log = wrapper("file")

    for kind in EXTENSIONS_VIDEO:
        assert taken(calls[0], [both("ogg", 532, 300, ext="ogv"), both(kind, 1280, 720, ext=kind)]) == kind


def test_picture_size_is_one_setting(wrapper):
    code, calls, log = wrapper("file", VIDEO_RESOLUTION="720")

    assert format_options(calls[0]) == [FORMAT, SORT.format(720), "--merge-output-format=mp4"]
    assert "VIDEO_RESOLUTION" not in log


def test_empty_picture_size_is_the_default(wrapper):
    code, calls, log = wrapper("file", VIDEO_RESOLUTION="")

    assert format_options(calls[0]) == [FORMAT, SORT.format(480), "--merge-output-format=mp4"]
    assert "VIDEO_RESOLUTION" not in log


@pytest.mark.parametrize("size", ["720p", "0", "-1", "1080 --format=best", " "])
def test_picture_size_that_is_not_a_number(wrapper, size):
    code, calls, log = wrapper("file", VIDEO_RESOLUTION=size)

    assert code == 0
    assert format_options(calls[0]) == [FORMAT, SORT.format(480), "--merge-output-format=mp4"]
    assert "VIDEO_RESOLUTION must be a number" in log


def test_operator_options_come_after_the_sort(wrapper):
    code, calls, log = wrapper("file", YT_DLP_EXTRA_OPTIONS="--format-sort=res:720 --merge-output-format=mkv")

    # yt-dlp sorts by the last --format-sort first, and keeps the last container
    assert format_options(calls[0]) == [FORMAT, SORT.format(480), "--merge-output-format=mp4", "--format-sort=res:720", "--merge-output-format=mkv"]


def test_video_that_stopped_midway_is_tried_again(wrapper):
    code, calls, log = wrapper("part file")

    assert code == 0
    assert len(calls) == 2
    assert format_options(calls[1]) == format_options(calls[0])


def test_video_refused_after_its_thumbnail_is_tried_again(wrapper):
    code, calls, log = wrapper("thumbnail file")

    assert code == 0
    assert len(calls) == 2


def test_third_try_takes_picture_and_sound_together(wrapper):
    code, calls, log = wrapper("part part file")

    assert code == 0
    assert len(calls) == 3
    assert format_options(calls[1]) == format_options(calls[0])
    assert format_options(calls[2]) == [*format_options(calls[0]), COMBINED]
    assert f"Trying again with {COMBINED}." in log


def test_operator_options_come_last_on_every_try(wrapper):
    code, calls, log = wrapper("part part file", YT_DLP_EXTRA_OPTIONS="--format=bestaudio --limit-rate=1M")

    assert len(calls) == 3
    assert [call[-2:] for call in calls] == [["--format=bestaudio", "--limit-rate=1M"]] * 3


@pytest.mark.parametrize("outcomes, tries", [("file", 1), ("part part file", 3)])
def test_video_added_several_times_is_downloaded(wrapper, tmp_path, outcomes, tries):
    # library counts a try each time a video already in the database is added
    # again, as each request for its playlist does
    rows(tmp_path, "UPDATE media SET download_attempts = 3")

    code, calls, log = wrapper(outcomes)

    assert code == 0
    assert len(calls) == tries


@pytest.fixture
def folder(tmp_path):
    """The folder the video goes to, with what earlier requests left there."""
    folder = tmp_path / DOWNLOADS / SITE / UPLOADER
    folder.mkdir(parents=True)
    for name in EARLIER:
        (folder / name).touch()
    return folder


EARLIER = {
    ANOTHER,
    SAME_ID,
    # the same video, from a request that failed
    "Lesson_[1]_138.70k_[lessonVideo].f135.mp4",
}


def names(folder):
    return {path.name for path in folder.iterdir()}


def test_files_of_an_earlier_request_are_no_sign_of_this_one(wrapper, folder):
    code, calls, log = wrapper("nothing")

    assert code == 1
    assert len(calls) == 1
    assert names(folder) == EARLIER


def test_upload_is_no_sign_of_the_download(wrapper, tmp_path):
    # Calibre-Web keeps uploads in calibre_web in the temporary folder, which
    # is the download folder in IIAB
    uploads = tmp_path / DOWNLOADS / "calibre_web"
    uploads.mkdir(parents=True)

    code, calls, log = wrapper("upload")

    assert code == 1
    assert names(uploads) == {"book"}
    assert len(calls) == 1


@pytest.mark.parametrize("outcomes, left", [
    ("file", set()),
    ("part file", {THUMBNAIL}),
    ("part part file", {THUMBNAIL}),
    ("earlier file", set()),
    ("earlier part file", {THUMBNAIL}),
])
def test_video_that_came_keeps_no_part_of_a_failed_try(wrapper, folder, outcomes, left):
    code, calls, log = wrapper(outcomes)

    assert code == 0
    # Calibre-Web makes the cover from the picture named like the video
    assert names(folder) - {FRAMES} == EARLIER | {VIDEO, SUBTITLES} | left


def test_other_videos_are_kept_when_a_backup_moves_their_change_time(wrapper, folder):
    code, calls, log = wrapper("backup file")

    assert code == 0
    assert names(folder) - {FRAMES} == EARLIER | {VIDEO, SUBTITLES, THUMBNAIL}


def test_names_without_an_id(wrapper, folder):
    code, calls, log = wrapper("backup file", YT_DLP_EXTRA_OPTIONS="'-oa folder/%(title)s.%(ext)s'")

    assert code == 0
    assert names(folder) - {"Lesson frames"} == EARLIER | {"Lesson.mp4", "Lesson.fr.srt", "Lesson.webp"}


def test_download_folder_behind_a_link(wrapper, tmp_path):
    # library writes the folder's real path on the row
    (tmp_path / "disk").mkdir()
    (tmp_path / DOWNLOADS).parent.mkdir()
    (tmp_path / DOWNLOADS).symlink_to(tmp_path / "disk")

    code, calls, log = wrapper("part file")

    assert code == 0
    assert names(tmp_path / "disk" / SITE / UPLOADER) == {VIDEO, SUBTITLES, THUMBNAIL, FRAMES}


@pytest.mark.parametrize("outcomes", ["part", "earlier part", "part final", "part 3", "thumbnail", "backup part"])
def test_video_that_did_not_come_leaves_no_file(wrapper, folder, outcomes):
    code, calls, log = wrapper(outcomes)

    assert code != 0
    assert names(folder) - {FRAMES} == EARLIER


def test_copy_from_a_web_archive_is_taken(wrapper, tmp_path, folder):
    # library adds this column the first time a download fails
    rows(tmp_path, "ALTER TABLE media DROP COLUMN error")

    code, calls, log = wrapper("copy")

    copy = tmp_path / DOWNLOADS / "YoutubeWebArchive" / UPLOADER / COPY
    assert code == 0
    assert len(calls) == 1
    assert copy.is_file()
    # The download task finds the video by the requested address
    assert rows(tmp_path, "SELECT path, webpath, title, time_uploaded FROM media") == [(str(copy), URL, "Lesson", 1696464000)]
    assert f"Its copy at {ARCHIVE}lessonVideo was taken." in log
    assert names(folder) == EARLIER


def test_copy_from_a_web_archive_at_the_second_try(wrapper, tmp_path, folder):
    code, calls, log = wrapper("part copy")

    assert code == 0
    assert len(calls) == 2
    assert names(tmp_path / DOWNLOADS / "YoutubeWebArchive" / UPLOADER) == {COPY}
    assert names(folder) - {FRAMES} == EARLIER


@pytest.mark.parametrize("address", [ARCHIVE + "anotherOneo", "https://example.net/lessonVideo"])
def test_another_video_is_not_taken_for_the_copy(wrapper, tmp_path, address):
    book = tmp_path / "another.webm"
    book.touch()
    rows(tmp_path, "INSERT INTO media (path, webpath) VALUES (?, ?)", str(book), address)

    code, calls, log = wrapper("final")

    assert code == 1
    assert rows(tmp_path, "SELECT webpath FROM media") == [(address,)]


def test_video_that_came_after_a_failed_try_keeps_no_error(wrapper, tmp_path):
    other = "https://example.org/watch?v=another"
    rows(tmp_path, "INSERT INTO media (path, webpath, error) VALUES (?, ?, 'its own')", other, other)

    code, calls, log = wrapper("part file")

    assert rows(tmp_path, "SELECT error FROM media ORDER BY rowid") == [(None,), ("its own",)]


def test_nothing_came_after_three_tries(wrapper, tmp_path):
    code, calls, log = wrapper("part")

    assert code == 1
    assert len(calls) == 3
    assert "No media found" not in log
    assert f"No video was downloaded from {URL}" in log
    # the Tasks page reads the error from the row
    assert rows(tmp_path, "SELECT path, error FROM media") == [(URL, "ERROR: refused")]


def test_nothing_of_the_video_came(wrapper):
    code, calls, log = wrapper("nothing")

    assert code == 1
    assert len(calls) == 1
    assert f"No video was downloaded from {URL}" in log


def test_final_answer_is_not_tried_again(wrapper):
    code, calls, log = wrapper("final")

    assert code == 1
    assert len(calls) == 1
    assert f"No video was downloaded from {URL}" in log


@pytest.mark.parametrize("outcomes, tries", [("mistaken file", 2), ("part mistaken file", 3), ("mistaken mistaken file", 3)])
def test_video_without_its_large_thumbnail_is_tried_again(wrapper, tmp_path, outcomes, tries):
    code, calls, log = wrapper(outcomes)

    assert code == 0
    assert len(calls) == tries
    # its row is the one of before the first try, with the file that came
    assert rows(tmp_path, "SELECT webpath, extractor_id, title, time_uploaded FROM media") == [(URL, "lessonVideo", "Lesson", 1696464000)]
    assert [os.path.basename(path) for path, in rows(tmp_path, "SELECT path FROM media")] == [VIDEO]


def test_video_without_its_large_thumbnail_that_never_comes(wrapper, folder):
    code, calls, log = wrapper("mistaken")

    assert code == 1
    assert len(calls) == 3
    assert f"No video was downloaded from {URL}" in log


def test_final_answer_at_the_second_try(wrapper):
    code, calls, log = wrapper("part final")

    assert code == 1
    assert len(calls) == 2


def test_video_recorded_without_its_file(wrapper):
    code, calls, log = wrapper("lost")

    assert code == 1
    assert len(calls) == 1


def test_lb_that_fails_is_not_run_again(wrapper):
    code, calls, log = wrapper("3")

    assert code == 3
    assert len(calls) == 1


def test_lb_that_fails_at_the_second_try(wrapper):
    code, calls, log = wrapper("part 3")

    assert code == 3
    assert len(calls) == 2


def test_only_a_download_is_tried_again(wrapper, tmp_path):
    code, calls, log = wrapper("part", command="tubeadd")

    assert code == 0
    assert len(calls) == 1
    assert (tmp_path / DOWNLOADS).is_dir()


def test_video_the_database_does_not_hold(wrapper):
    code, calls, log = wrapper("part", url="https://example.org/watch?v=another")

    assert code == 2
    assert len(calls) == 1


@pytest.mark.parametrize("days", [3, 30])
def test_older_download_of_the_same_address_keeps_its_row(wrapper, tmp_path, days):
    # as the download task leaves a finished video whose subtitles were refused
    book = tmp_path / "Lesson.mp4"
    book.touch()
    then = int(time.time()) - days * 86400
    rows(
        tmp_path,
        "INSERT INTO media (path, webpath, download_attempts, time_downloaded, time_subtitle_downloaded, time_subtitle_modified)"
        " VALUES (?, ?, 1, ?, 0, ?)",
        str(book), f"{URL}&timestamp={then}", then, then,
    )

    code, calls, log = wrapper("part part file")

    assert code == 0
    assert len(calls) == 3
    assert rows(tmp_path, "SELECT path FROM media WHERE webpath LIKE '%timestamp%'") == [(str(book),)]


@pytest.fixture
def download(tmp_path, monkeypatch):
    """Runs the download task on a script and returns the task once the run ended, or None."""
    import cps

    cps.cli_param.gd_path = os.devnull

    from cps.tasks import download

    con = sqlite3.connect(tmp_path / "xklb.db")
    con.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, path TEXT, webpath TEXT, error TEXT, size INT)")
    con.commit()
    con.close()
    monkeypatch.setattr(download, "LB_WRAPPER", str(tmp_path / "lb-wrapper"))
    monkeypatch.setattr(download, "get_temp_dir", lambda: str(tmp_path))
    monkeypatch.setattr(download, "XKLB_DB_FILE", str(tmp_path / "xklb.db"))

    def run(script, seconds):
        (tmp_path / "lb-wrapper").write_text("#!/bin/sh\n" + script)
        (tmp_path / "lb-wrapper").chmod(0o755)
        task = download.TaskDownload("Download", URL, "admin", None, 60, "not_live")
        run.task = task
        thread = threading.Thread(target=task.run, args=(None,), daemon=True)
        thread.start()
        thread.join(timeout=seconds)
        return None if thread.is_alive() else task

    return run


# Four finished parts and one more line end the reading of the progress
PROGRESS_READ = "for part in 1 2 3 4; do echo 'downloading 100.0% 1.00MiB/s 1 bytes'; done\nsleep 1\necho 'a second try'\n"


def test_download_reads_what_the_script_writes_after_the_progress(download, tmp_path):
    """On either output, it is more than a pipe holds."""
    from cps.services.worker import STAT_FAIL

    task = download(
        PROGRESS_READ
        + f"'{sys.executable}' -c \"import sys; sys.stderr.write('e' * 200000); sys.stdout.write(('downloading 50.0%' + chr(10)) * 30000)\"\n"
        + f"touch '{tmp_path}/finished'\n",
        30,
    )

    assert task is not None
    assert (tmp_path / "finished").exists()
    # the database holds no video
    assert task.stat == STAT_FAIL


def test_download_ends_with_the_script(download):
    """Not with a program the script leaves running, which keeps its output open."""
    task = download(PROGRESS_READ + "sleep 30 &\nsleep 1\necho 'more'\nsleep 1\n", 10)

    assert task is not None


def test_download_counts_its_run_time_until_the_script_ends(download, monkeypatch):
    import select

    ends = []

    def look(*args):
        ends.append(download.task.end_time)
        return real_select(*args)

    real_select = select.select
    monkeypatch.setattr(select, "select", look)

    # the progress is read for a second, the rest takes three more
    assert download(PROGRESS_READ + "sleep 3\n", 20) is not None
    assert (ends[-1] - ends[0]).total_seconds() > 3


def test_download_waits_for_a_script_that_closed_its_output(download, monkeypatch, tmp_path):
    import select

    looks = []

    def look(*args):
        looks.append(args)
        return real_select(*args)

    real_select = select.select
    monkeypatch.setattr(select, "select", look)

    task = download(PROGRESS_READ + f"exec >&-\nsleep 2\ntouch '{tmp_path}/finished'\n", 10)

    assert task is not None
    assert (tmp_path / "finished").exists()
    # a closed output always looks ready to read
    assert len(looks) < 1000
