import os
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import time

import pytest

try:
    import resource
except ImportError:     # Windows
    resource = None

import cps

cps.cli_param.gd_path = os.devnull

from cps import constants, media_cover, media_metadata, uploader

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                  reason="needs ffmpeg and ffprobe")


def writes_vp9():
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        return False
    listed = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return " libvpx-vp9 " in listed


needs_vp9 = pytest.mark.skipif(not writes_vp9(), reason="needs ffmpeg with the libvpx-vp9 encoder")
holds_memory = pytest.mark.skipif(not hasattr(resource, "prlimit"), reason="needs a system that limits a process")

# what a stand-in for ffmpeg writes: the smallest file that starts and ends as a JPEG does
WRITE_A_JPEG = r"""printf '\377\330\377\340stand-in\377\331' > "$target" """


def make(arguments, target):
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y"] + arguments + [str(target)],
                   check=True, stdin=subprocess.DEVNULL)
    return str(target)


def picture(target, size, source="testsrc2="):
    return make(["-f", "lavfi", "-i", "{}size={}".format(source, size), "-frames:v", "1"], target)


def video(target, size, seconds, key_frame_every=25, filters="", written_as=("-c:v", "mpeg4", "-f", "mp4")):
    """A test film with a key frame every key_frame_every frames and nowhere else"""
    return make(["-f", "lavfi", "-i", "testsrc2=size={}:rate=25{}".format(size, filters), "-t", str(seconds),
                 "-g", str(key_frame_every), "-sc_threshold", "1000000000"] + list(written_as), target)


BLACK_FROM_9_TO_12 = ",drawbox=c=black:t=fill:enable='between(t,9,12)'"


def sound(target):
    return make(["-f", "lavfi", "-i", "sine=frequency=330", "-t", "3", "-c:a", "aac", "-f", "mp4"], target)


def shape(file_path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=codec_name,width,height", "-of", "csv=p=0", file_path],
                         capture_output=True, text=True, check=True).stdout.strip().split(",")
    return out[0], int(out[1]), int(out[2])


def pixel_shape(file_path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=sample_aspect_ratio", "-of", "csv=p=0", file_path],
                         capture_output=True, text=True, check=True).stdout.strip()
    return out


def colour(file_path, x, y):
    out = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", file_path, "-frames:v", "1",
                          "-vf", "crop=2:2:{}:{},format=rgb24".format(x, y), "-f", "rawvideo", "pipe:1"],
                         capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
    return tuple(out[:3])


def brightness(file_path):
    """From 0 for a black picture to 255 for a white one"""
    out = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", file_path, "-frames:v", "1",
                          "-vf", "scale=1:1,format=gray", "-f", "rawvideo", "pipe:1"],
                         capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
    return out[0]


def exif_orientation(file_path):
    """The orientation a JPEG's EXIF block asks for, or None when it asks for none"""
    with open(file_path, "rb") as f:
        data = f.read()
    at = data.find(b"Exif\x00\x00")
    if at < 0:
        return None
    tiff = data[at + 6:]
    order = ">" if tiff[:2] == b"MM" else "<"
    first = struct.unpack(order + "I", tiff[4:8])[0]
    for n in range(struct.unpack(order + "H", tiff[first:first + 2])[0]):
        tag, _, _, value = struct.unpack(order + "HHIH", tiff[first + 2 + 12 * n:first + 12 + 12 * n])
        if tag == 0x0112:
            return value
    return None


def ended(pid):
    """Whether a process is gone, only waits for its parent to take note (Z), or is being cleared away (X)"""
    try:
        with open("/proc/{}/stat".format(pid)) as f:
            return f.read().rsplit(")", 1)[1].split()[0] in "ZX"
    except OSError:
        return True


def stand_in(tmp_path, monkeypatch, script):
    """A program run in ffmpeg's place: it notes each call's arguments, then runs the script,
    where $target is the file ffmpeg was asked to write"""
    calls = tmp_path / "calls"
    program = tmp_path / "stand-in-ffmpeg"
    program.write_text('#!/bin/sh\necho "$@" >> "{}"\nfor target; do :; done\n{}\n'.format(calls, script))
    program.chmod(0o755)
    monkeypatch.setenv("FFMPEG_PATH", str(program))
    return calls


def warnings(monkeypatch):
    lines = []
    monkeypatch.setattr(media_cover.log, "warning", lambda text, *values: lines.append(text % values))
    return lines


def downloads_database(tmp_path, monkeypatch, film_name=None, captions=True, caption_lines=0):
    """The download tool's database, with one downloaded video when film_name is given"""
    database = tmp_path / "xklb-metadata.db"
    folder = tmp_path / "calibre-web" / "Youtube" / "Some_Channel"
    folder.mkdir(parents=True)
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, extractor_id TEXT, path TEXT, webpath TEXT,"
                     " title TEXT, time_uploaded INTEGER)")
        if captions:
            conn.execute("CREATE TABLE captions (media_id INTEGER, text TEXT)")
        if film_name:
            conn.execute("INSERT INTO media (extractor_id, path, webpath, title, time_uploaded) VALUES (?, ?, ?, ?, ?)",
                         ("abc", str(folder / (film_name + ".mp4")), "https://example.org/watch?v=abc",
                          "A lesson", 1696464000))
        for number in range(caption_lines):
            conn.execute("INSERT INTO captions VALUES (1, ?)", ("line {}".format(number),))
    monkeypatch.setattr(media_metadata, "XKLB_DB_FILE", str(database))
    return folder


# Pictures and thumbnails

@needs_ffmpeg
def test_a_thumbnail_becomes_a_jpeg_480_pixels_high(tmp_path):
    thumbnail = picture(tmp_path / "lesson [abc].png", "1280x720")

    cover = media_cover.for_thumbnail(thumbnail, str(tmp_path / "upload"))

    assert cover == str(tmp_path / "upload.cover.jpg")
    # 1280 x 480 / 720 is 853.3
    assert shape(cover) == ("mjpeg", 853, 480)
    assert not os.path.exists(thumbnail)


@needs_ffmpeg
def test_a_webp_thumbnail_becomes_a_jpeg(tmp_path):
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    if "libwebp" not in encoders:
        pytest.skip("this ffmpeg cannot write the WebP picture the test starts from")
    thumbnail = picture(tmp_path / "lesson.webp", "1280x720")

    cover = media_cover.for_thumbnail(thumbnail, str(tmp_path / "upload"))

    assert shape(cover) == ("mjpeg", 853, 480)


@needs_ffmpeg
def test_a_moving_gif_gives_a_still_jpeg(tmp_path):
    moving = make(["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=5", "-t", "1"], tmp_path / "moving.gif")

    assert shape(media_cover.for_picture(moving)) == ("mjpeg", 320, 240)


@needs_ffmpeg
def test_a_small_picture_keeps_its_size_to_the_pixel(tmp_path):
    odd = picture(tmp_path / "odd.png", "642x362,format=rgb24,crop=641:361")

    assert shape(media_cover.for_picture(odd)) == ("mjpeg", 641, 361)


@needs_ffmpeg
def test_a_picture_is_read_by_its_content_not_by_its_name(tmp_path):
    png = picture(tmp_path / "lesson.png", "640x360")
    misnamed = str(tmp_path / "50%d off [abc].jpg")
    os.rename(png, misnamed)

    cover = media_cover.for_thumbnail(misnamed, str(tmp_path / "upload"))

    assert cover == str(tmp_path / "upload.cover.jpg")
    assert shape(cover) == ("mjpeg", 640, 360)


@needs_ffmpeg
def test_a_transparent_picture_is_laid_on_white(tmp_path):
    drawing = picture(tmp_path / "drawing.png", "400x300,format=rgba", source="color=c=black@0.0:")

    cover = media_cover.for_picture(drawing)

    assert shape(cover) == ("mjpeg", 400, 300)
    assert min(colour(cover, 10, 10)) >= 250


@needs_ffmpeg
def test_a_photo_taken_sideways_comes_out_upright(tmp_path):
    # red, with a blue square in the corner that is stored first
    photo = picture(tmp_path / "photo.jpg", "640x360,drawbox=x=0:y=0:w=120:h=120:c=blue:t=fill", source="color=c=red:")
    with open(photo, "rb") as f:
        data = f.read()
    # an EXIF block with one entry, Orientation (0x0112) = 6: turn a quarter clockwise to show,
    # which brings the corner stored first to the top right
    exif = b"Exif\x00\x00MM\x00\x2a" + struct.pack(">IH", 8, 1) + struct.pack(">HHIHH", 0x0112, 3, 1, 6, 0) \
        + struct.pack(">I", 0)
    with open(photo, "wb") as f:
        f.write(data[:2] + b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif + data[2:])

    cover = media_cover.for_picture(photo)

    # shown upright the photo is 360 x 640, so 270 x 480 once 480 high, and its square 90 wide
    assert shape(cover) == ("mjpeg", 270, 480)
    red, _, blue = colour(cover, 240, 20)
    assert blue > 150 and red < 100
    red, _, blue = colour(cover, 20, 20)
    assert red > 150 and blue < 100
    # and the cover does not ask to be turned again
    assert exif_orientation(cover) in (None, 1)


@needs_ffmpeg
def test_an_uploaded_picture_keeps_its_file_and_gets_a_small_cover(tmp_path):
    photo = picture(tmp_path / "photo.png", "1280x720")
    with open(photo, "rb") as f:
        before = f.read()

    meta = uploader.process(photo, "photo", ".png", None)

    assert meta.cover == str(tmp_path / "photo.cover.jpg")
    assert shape(meta.cover) == ("mjpeg", 853, 480)
    with open(photo, "rb") as f:
        assert f.read() == before


@needs_ffmpeg
def test_a_picture_ffmpeg_cannot_read_is_kept_as_it_is(tmp_path, monkeypatch):
    lines = warnings(monkeypatch)
    drawing = tmp_path / "drawing.png"
    drawing.write_bytes(b"not a picture")

    cover = media_cover.for_picture(str(drawing))

    assert cover == str(tmp_path / "drawing.cover.jpg")
    with open(cover, "rb") as f:
        assert f.read() == b"not a picture"
    assert len(lines) == 1 and str(drawing) in lines[0]


def test_the_log_names_the_upload_and_gives_the_first_thing_ffmpeg_said(tmp_path, monkeypatch):
    stand_in(tmp_path, monkeypatch, 'echo "the cause" >&2\necho "a closing line" >&2\nexit 1')
    lines = warnings(monkeypatch)
    # an upload waits under a name that says nothing
    photo = tmp_path / "0d9a6f0c"
    photo.write_bytes(b"a picture")
    film = tmp_path / "5b1e77aa"
    film.write_bytes(b"")

    media_cover.for_picture(str(photo), "holiday.png")
    media_cover.for_video(str(film), "lesson.mp4")

    assert len(lines) == 2
    assert "holiday.png" in lines[0] and lines[0].endswith(": the cause")
    assert "lesson.mp4" in lines[1] and lines[1].endswith(": the cause")


@needs_ffmpeg
def test_a_text_that_names_another_file_is_not_read_as_that_file(tmp_path, monkeypatch):
    video(tmp_path / "other.mp4", "640x360", 1)
    listing = tmp_path / "upload"
    listing.write_text("ffconcat version 1.0\nfile other.mp4\n")
    lines = warnings(monkeypatch)

    cover = media_cover.for_picture(str(listing))

    with open(cover, "rb") as f:
        assert f.read() == listing.read_bytes()
    assert len(lines) == 1


# a list (DASH) that gives one video file as its only content
LISTING = """<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" profiles="urn:mpeg:dash:profile:full:2011" type="static"
     mediaPresentationDuration="PT1S" minBufferTime="PT1S">
 <Period><AdaptationSet mimeType="video/mp4">
  <Representation id="1" bandwidth="1000" width="640" height="360" codecs="mp4v.20.9">
   <BaseURL>{}</BaseURL><SegmentBase/></Representation></AdaptationSet></Period></MPD>
"""


@needs_ffmpeg
def test_a_video_is_read_as_a_video_file_and_not_as_a_list_of_other_files(tmp_path):
    other = video(tmp_path / "other.mp4", "640x360", 1)
    listing = tmp_path / "upload"
    listing.write_text(LISTING.format(other))

    assert media_cover.for_video(str(listing)) is None
    assert not os.path.exists(tmp_path / "upload.cover.jpg")


WRITTEN_AS = {"mp4": ("-c:v", "mpeg4", "-f", "mp4"), "mkv": ("-c:v", "mpeg4", "-f", "matroska"),
              "webm": ("-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-f", "webm")}


@needs_vp9
def test_a_video_of_each_format_calibre_web_takes_gets_a_cover(tmp_path):
    for extension in sorted(constants.EXTENSIONS_VIDEO):
        film = video(tmp_path / ("film." + extension), "320x240", 2, written_as=WRITTEN_AS[extension])

        assert shape(media_cover.for_video(film)) == ("mjpeg", 320, 240)


@needs_ffmpeg
def test_a_thumbnail_ffmpeg_cannot_read_is_kept_as_it_is(tmp_path, monkeypatch):
    lines = warnings(monkeypatch)
    thumbnail = tmp_path / "lesson.webp"
    thumbnail.write_bytes(b"not a picture")

    cover = media_cover.for_thumbnail(str(thumbnail), str(tmp_path / "upload"))

    assert cover == str(thumbnail)
    assert thumbnail.read_bytes() == b"not a picture"
    assert not os.path.exists(tmp_path / "upload.cover.jpg")
    assert len(lines) == 1 and str(thumbnail) in lines[0]


def test_a_drawing_is_read_by_its_name_and_any_other_picture_through_the_pipe(tmp_path, monkeypatch):
    calls = stand_in(tmp_path, monkeypatch, WRITE_A_JPEG)
    drawing = tmp_path / "lesson.webp"      # a drawing whatever its name says
    drawing.write_text('\n<?xml version="1.0"?>\n<svg/>')
    photo = tmp_path / "photo.svg"          # named as a drawing, and not one
    photo.write_bytes(b"\x89PNG\r\n\x1a\n")

    media_cover.for_thumbnail(str(drawing), str(tmp_path / "upload"))
    media_cover.for_picture(str(photo))

    lines = calls.read_text().splitlines()
    assert len(lines) == 2
    # by its name a file is read as a drawing and as nothing else
    assert " -f svg_pipe -i {} ".format(drawing) in lines[0] and "pipe:0" not in lines[0]
    assert " -i pipe:0 " in lines[1] and "svg_pipe" not in lines[1]


def test_a_drawing_may_open_with_a_byte_order_mark_and_blank_lines(tmp_path, monkeypatch):
    calls = stand_in(tmp_path, monkeypatch, WRITE_A_JPEG)
    drawing = tmp_path / "drawing"
    drawing.write_bytes(b"\xef\xbb\xbf\r\n\r\n\t  <svg/>")

    media_cover.for_picture(str(drawing))

    assert " -f svg_pipe -i {} ".format(drawing) in calls.read_text().splitlines()[0]


@needs_ffmpeg
def test_the_log_gives_the_cause_of_a_picture_that_cannot_be_read(tmp_path, monkeypatch):
    lines = warnings(monkeypatch)
    whole = picture(tmp_path / "whole.png", "640x360")
    cut = tmp_path / "cut"
    with open(whole, "rb") as f:
        cut.write_bytes(f.read()[:400])
    broken = tmp_path / "broken"
    broken.write_text("<svg><rect")

    media_cover.for_picture(str(cut), "cut.png")
    media_cover.for_picture(str(broken), "broken.svg")

    assert len(lines) == 2
    # each file went to one reader, and the warning is that reader's
    assert "cut.png" in lines[0] and "svg" not in lines[0].split(": ", 1)[1].lower()
    assert "broken.svg" in lines[1] and "svg" in lines[1].split(": ", 1)[1].lower()


@needs_ffmpeg
@holds_memory
def test_a_picture_that_needs_more_memory_than_ffmpeg_gets_is_kept_as_it_is(tmp_path, monkeypatch):
    # 160 megabytes: enough to start ffmpeg and decode 320x240 pixels, not the 192 megabytes that
    # 8000x8000 pixels of three bytes each take
    monkeypatch.setattr(media_cover, "MAX_MEMORY", 160 * 1024 * 1024)
    lines = warnings(monkeypatch)
    small = picture(tmp_path / "small.png", "320x240")
    large = picture(tmp_path / "large.png", "8000x8000", source="color=c=red:")

    assert shape(media_cover.for_picture(small)) == ("mjpeg", 320, 240)
    cover = media_cover.for_picture(large)

    with open(cover, "rb") as f, open(large, "rb") as g:
        assert f.read() == g.read()
    assert len(lines) == 1


@needs_ffmpeg
def test_a_picture_of_too_many_pixels_is_kept_as_it_is(tmp_path, monkeypatch):
    monkeypatch.setattr(media_cover, "MAX_PIXELS", 320 * 240)
    lines = warnings(monkeypatch)
    small = picture(tmp_path / "small.png", "320x240")
    large = picture(tmp_path / "large.png", "322x240")

    assert shape(media_cover.for_picture(small)) == ("mjpeg", 320, 240)
    cover = media_cover.for_picture(large)

    with open(cover, "rb") as f, open(large, "rb") as g:
        assert f.read() == g.read()
    assert len(lines) == 1


def limits(monkeypatch, now=(-1, -1), refused=None):
    """Stands in for the system: each limit reads as now, and each one set is noted"""
    held = []

    def prlimit(pid, what, new=None):
        if new is None:
            return now
        if what == refused:
            raise PermissionError("not here")
        held.append((pid, what, new))

    monkeypatch.setattr(media_cover.resource, "prlimit", prlimit)
    return held


@holds_memory
@pytest.mark.parametrize("time_limit, processors, seconds", [(30, 4, 120), (30, None, 30), (2.5, 1, 3)])
def test_ffmpeg_is_held_to_512_megabytes_and_its_time_on_each_processor(tmp_path, monkeypatch, time_limit,
                                                                         processors, seconds):
    held = limits(monkeypatch)
    monkeypatch.setattr(media_cover, "TIME_LIMIT", time_limit)
    monkeypatch.setattr(media_cover.os, "cpu_count", lambda: processors)
    stand_in(tmp_path, monkeypatch, 'echo $$ > "{}"\n{}'.format(tmp_path / "pid", WRITE_A_JPEG))
    thumbnail = tmp_path / "lesson.webp"
    thumbnail.write_bytes(b"a picture")

    media_cover.for_thumbnail(str(thumbnail), str(tmp_path / "upload"))

    pid = int((tmp_path / "pid").read_text())
    assert held == [(pid, resource.RLIMIT_DATA, (536870912, 536870912)),
                    (pid, resource.RLIMIT_CPU, (seconds, seconds))]


@holds_memory
@pytest.mark.parametrize("limit, most", [("RLIMIT_DATA", 512 * 1024 * 1024), ("RLIMIT_CPU", 30)])
@pytest.mark.parametrize("now, then", [
    # no limit, as a negative number and as the largest there is
    (lambda most: (-1, -1), lambda most: (most, most)),
    (lambda most: (2 ** 64 - 1, 2 ** 64 - 1), lambda most: (most, most)),
    # a higher limit is brought down
    (lambda most: (2 * most, 4 * most), lambda most: (most, most)),
    # what is lower already is not raised
    (lambda most: (most // 4, -1), lambda most: (most // 4, most)),
    (lambda most: (most // 4, most // 2), lambda most: None),
], ids=["no limit", "no limit as the largest number", "higher", "lower with no ceiling", "lower with a ceiling"])
def test_a_limit_that_is_lower_already_stays_as_it_is(monkeypatch, limit, most, now, then):
    held = limits(monkeypatch, now(most))
    monkeypatch.setattr(media_cover.os, "cpu_count", lambda: 1)
    waiting = subprocess.Popen(["sleep", "5"])
    try:
        media_cover._bound(waiting)
    finally:
        waiting.kill()
        waiting.wait()

    set_to = [new for pid, what, new in held if what == getattr(resource, limit)]
    assert set_to == ([then(most)] if then(most) else [])


@holds_memory
def test_a_limit_the_system_refuses_does_not_keep_the_other_from_being_set(monkeypatch):
    held = limits(monkeypatch, refused=resource.RLIMIT_DATA)
    monkeypatch.setattr(media_cover.os, "cpu_count", lambda: 2)
    waiting = subprocess.Popen(["sleep", "5"])
    try:
        media_cover._bound(waiting)
    finally:
        waiting.kill()
        waiting.wait()

    assert held == [(waiting.pid, resource.RLIMIT_CPU, (60, 60))]


@holds_memory
def test_ffmpeg_left_alone_ends_once_its_time_on_the_processors_is_spent(monkeypatch):
    monkeypatch.setattr(media_cover, "TIME_LIMIT", 1)
    monkeypatch.setattr(media_cover.os, "cpu_count", lambda: 1)
    busy = subprocess.Popen(["sh", "-c", "while :; do :; done"])
    try:
        media_cover._bound(busy)

        assert busy.wait(timeout=30) == -signal.SIGKILL
    finally:
        busy.kill()
        busy.wait()


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_ffmpeg_does_not_stay_behind_when_something_else_goes_wrong(tmp_path, monkeypatch, error):
    started = []

    def fail(process):
        # once the program has written a part of its picture
        for _ in range(100):
            if (tmp_path / "photo.cover.jpg").exists():
                started.append(process.pid)
                break
            time.sleep(0.05)
        raise error("something else")

    monkeypatch.setattr(media_cover, "_bound", fail)
    # the program starts one of its own, as a wrapper around ffmpeg does
    stand_in(tmp_path, monkeypatch, 'sleep 30 &\necho $! > "{}"\nprintf half > "$target"\nwait'.format(tmp_path / "pid"))
    photo = tmp_path / "photo.png"
    photo.write_bytes(b"a picture")

    with pytest.raises(error):
        media_cover.for_picture(str(photo))

    assert len(started) == 1
    for pid in (started[0], int((tmp_path / "pid").read_text())):
        for _ in range(30):
            if ended(pid):
                break
            time.sleep(0.1)
        assert ended(pid)
    assert not (tmp_path / "photo.cover.jpg").exists()


@pytest.mark.parametrize("script, reason", [
    ("kill -9 $$", "ffmpeg was ended by signal 9"),
    ("echo 'Cannot allocate memory' >&2\nkill -9 $$", "ffmpeg was ended by signal 9: Cannot allocate memory"),
])
def test_the_log_names_the_signal_that_ended_ffmpeg(tmp_path, monkeypatch, script, reason):
    stand_in(tmp_path, monkeypatch, script)
    lines = warnings(monkeypatch)
    photo = tmp_path / "photo.png"
    photo.write_bytes(b"a picture")

    media_cover.for_picture(str(photo))

    assert len(lines) == 1 and lines[0].endswith(": " + reason)


@holds_memory
@pytest.mark.parametrize("refusal", [PermissionError, ProcessLookupError, ValueError])
def test_a_cover_is_made_where_the_system_refuses_to_hold_ffmpeg(tmp_path, monkeypatch, refusal):
    def refuse(pid, what, new=None):
        raise refusal("not here")

    monkeypatch.setattr(media_cover.resource, "prlimit", refuse)
    stand_in(tmp_path, monkeypatch, WRITE_A_JPEG)
    thumbnail = tmp_path / "lesson.webp"
    thumbnail.write_bytes(b"a picture")

    assert media_cover.for_thumbnail(str(thumbnail), str(tmp_path / "upload")) == str(tmp_path / "upload.cover.jpg")


def test_a_cover_is_made_on_a_system_without_such_limits(tmp_path, monkeypatch):
    # Windows has no resource module
    monkeypatch.setattr(media_cover, "resource", None)
    stand_in(tmp_path, monkeypatch, WRITE_A_JPEG)
    thumbnail = tmp_path / "lesson.webp"
    thumbnail.write_bytes(b"a picture")

    assert media_cover.for_thumbnail(str(thumbnail), str(tmp_path / "upload")) == str(tmp_path / "upload.cover.jpg")


def test_a_picture_that_takes_too_long_is_kept_as_it_is(tmp_path, monkeypatch):
    # the wait is in a program the stand-in starts, as when ffmpeg is run through a wrapper
    stand_in(tmp_path, monkeypatch, "sleep 20")
    monkeypatch.setattr(media_cover, "TIME_LIMIT", 2)
    lines = warnings(monkeypatch)
    photo = tmp_path / "photo.png"
    photo.write_bytes(b"a picture")

    start = time.monotonic()
    cover = media_cover.for_picture(str(photo))

    assert time.monotonic() - start < 8
    with open(cover, "rb") as f:
        assert f.read() == b"a picture"
    assert len(lines) == 1 and "stopped" in lines[0]


def test_what_a_wrapper_started_is_ended_with_it(tmp_path, monkeypatch):
    started = tmp_path / "started"
    stand_in(tmp_path, monkeypatch, 'sleep 30 &\necho $! >> "{}"\nwait'.format(started))
    monkeypatch.setattr(media_cover, "TIME_LIMIT", 3)
    film = tmp_path / "clip"
    film.write_bytes(b"")

    media_cover.for_video(str(film))

    # one for each of the four tries
    waits = [int(pid) for pid in started.read_text().split()]
    assert len(waits) == 4
    for pid in waits:
        for _ in range(30):
            if ended(pid):
                break
            time.sleep(0.1)
        assert ended(pid)


def test_how_ffmpeg_is_asked_for_a_picture_cover(tmp_path, monkeypatch):
    calls = stand_in(tmp_path, monkeypatch, WRITE_A_JPEG)
    thumbnail = tmp_path / "lesson.webp"
    thumbnail.write_bytes(b"a picture")

    media_cover.for_thumbnail(str(thumbnail), str(tmp_path / "upload"))

    line = calls.read_text().splitlines()[0]
    # one thread each for reading, filtering and writing, and no picture of more than 120 megapixels
    assert "-threads 1 -max_pixels 120000000 -i pipe:0 " in line
    assert " -filter_threads 1 -threads 1 " in line
    # scaled down before it is laid on white, which a large photo needs to stay light on memory
    assert " -vf scale=-1:'min(480,ih)',split[ground][picture];" in line
    assert " -q:v 4 " in line
    assert line.endswith(" -f image2 -update 1 -y {}".format(tmp_path / "upload.cover.jpg"))


# Videos

@needs_ffmpeg
def test_a_video_cover_is_never_larger_than_the_video(tmp_path):
    film = video(tmp_path / "small", "640x360", 15)

    cover = media_cover.for_video(film)

    assert cover == str(tmp_path / "small.cover.jpg")
    assert shape(cover) == ("mjpeg", 640, 360)


@needs_ffmpeg
def test_a_large_video_gets_a_cover_480_pixels_high(tmp_path):
    film = video(tmp_path / "large", "1280x720", 15)

    assert shape(media_cover.for_video(film)) == ("mjpeg", 853, 480)


@needs_ffmpeg
def test_a_short_video_that_opens_on_black_gets_a_frame_from_further_in(tmp_path):
    film = video(tmp_path / "short", "640x360", 8, filters=",fade=in:st=0:d=2")

    cover = media_cover.for_video(film)

    assert shape(cover) == ("mjpeg", 640, 360)
    # the test picture is of middling brightness, 127 of 255, and the opening frame is black
    assert brightness(cover) > 90


@needs_ffmpeg
def test_a_video_with_one_key_frame_that_opens_on_black_gets_a_frame_from_further_in(tmp_path):
    film = video(tmp_path / "onekey", "640x360", 20, key_frame_every=600, filters=",fade=in:st=0:d=2")

    cover = media_cover.for_video(film)

    assert shape(cover) == ("mjpeg", 640, 360)
    assert brightness(cover) > 90


@needs_ffmpeg
def test_a_video_gets_a_frame_from_outside_its_black_stretch(tmp_path):
    film = video(tmp_path / "film", "640x360", 14, filters=BLACK_FROM_9_TO_12)

    assert brightness(media_cover.for_video(film)) > 90


@needs_vp9
def test_a_vp9_video_gets_a_frame_from_outside_its_black_stretch(tmp_path):
    film = video(tmp_path / "film", "640x360", 14, filters=BLACK_FROM_9_TO_12,
                 written_as=("-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-f", "webm"))

    assert shape(film)[0] == "vp9"
    assert brightness(media_cover.for_video(film)) > 90


FADES_IN_OVER_4_SECONDS = ",fade=t=in:st=0:d=4"


@needs_ffmpeg
def test_a_matroska_video_that_fades_in_gets_a_frame_from_after_the_fade(tmp_path):
    film = video(tmp_path / "film", "640x360", 14, filters=FADES_IN_OVER_4_SECONDS,
                 written_as=("-c:v", "mpeg4", "-f", "matroska"))

    assert brightness(media_cover.for_video(film)) > 90


@needs_vp9
def test_a_vp9_video_that_fades_in_gets_a_frame_from_after_the_fade(tmp_path):
    film = video(tmp_path / "film", "640x360", 14, filters=FADES_IN_OVER_4_SECONDS,
                 written_as=("-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-f", "webm"))

    assert shape(film)[0] == "vp9"
    assert brightness(media_cover.for_video(film)) > 90


@needs_ffmpeg
def test_a_video_made_of_key_frames_alone_gets_a_frame_from_after_its_fade(tmp_path):
    film = video(tmp_path / "film", "640x360", 14, key_frame_every=1, filters=FADES_IN_OVER_4_SECONDS,
                 written_as=("-c:v", "mjpeg", "-q:v", "6", "-f", "matroska"))

    assert brightness(media_cover.for_video(film)) > 90


@needs_ffmpeg
def test_a_black_frame_of_a_ten_bit_video_is_passed_over(tmp_path):
    # two thirds of the film are black
    film = video(tmp_path / "film", "640x360", 6, key_frame_every=1,
                 filters=",drawbox=c=black:t=fill:enable='lt(t,4)'",
                 written_as=("-c:v", "ffv1", "-pix_fmt", "yuv420p10le", "-f", "matroska"))

    assert brightness(media_cover.for_video(film)) > 90


@needs_ffmpeg
def test_a_first_frame_unlike_the_rest_does_not_become_the_cover(tmp_path):
    # a red card for a second, then nine seconds of the test picture
    film = video(tmp_path / "film", "640x360", 10, filters=",drawbox=c=red:t=fill:enable='lt(t,1)'")

    red, green, blue = colour(media_cover.for_video(film), 600, 20)

    assert not (red > 180 and green < 70 and blue < 70)


@needs_ffmpeg
@pytest.mark.parametrize("key_frame_every", [600, 150], ids=["one key frame", "two key frames"])
def test_the_opening_card_of_a_short_clip_does_not_become_its_cover(tmp_path, key_frame_every):
    # a white card for a second, then eight seconds of the test picture
    film = video(tmp_path / "film", "640x360", 9, key_frame_every=key_frame_every,
                 filters=",drawbox=c=white:t=fill:enable='lt(t,1)'")

    assert brightness(media_cover.for_video(film)) < 200


@needs_ffmpeg
def test_only_the_first_thirty_seconds_of_a_video_are_looked_at(tmp_path):
    film = video(tmp_path / "film", "320x180", 36, filters=",drawbox=c=black:t=fill:enable='lt(t,31)'")

    # its first picture, black as it is: the bright end is past the part that is read
    assert brightness(media_cover.for_video(film)) < 40


@needs_ffmpeg
def test_the_second_try_looks_at_the_first_twenty_seconds(tmp_path):
    # one key frame, and it is black: the first try finds nothing
    film = video(tmp_path / "film", "320x180", 23, key_frame_every=600,
                 filters=",drawbox=c=black:t=fill:enable='lt(t,21)'")

    assert brightness(media_cover.for_video(film)) < 40


@needs_ffmpeg
def test_a_video_that_ends_on_black_gets_a_frame_from_before(tmp_path):
    film = video(tmp_path / "film", "640x360", 11, filters=",drawbox=c=black:t=fill:enable='gte(t,9.5)'")

    assert brightness(media_cover.for_video(film)) > 90


@needs_ffmpeg
def test_a_frame_that_is_nearly_black_is_passed_over(tmp_path):
    # four fifths of the film are nearly black, and a key frame comes every fifth of a second
    film = video(tmp_path / "film", "640x360", 4, key_frame_every=5,
                 filters=",drawbox=c=0x181818:t=fill:enable='lt(t,3.2)'")

    assert brightness(media_cover.for_video(film)) > 90


@needs_ffmpeg
def test_a_video_that_stays_dark_still_gets_a_frame(tmp_path):
    film = video(tmp_path / "night", "640x360", 3, filters=",drawbox=c=0x101010:t=fill")

    cover = media_cover.for_video(film)

    assert shape(cover) == ("mjpeg", 640, 360)
    assert brightness(cover) < 40


@needs_ffmpeg
@pytest.mark.parametrize("key_frame_every", [600, 25], ids=["one key frame", "one a second"])
def test_a_dark_video_that_opens_on_black_gets_a_frame_from_further_in(tmp_path, key_frame_every):
    # two seconds of black, then dark grey, as a screen recording in a dark theme may be
    film = video(tmp_path / "night", "640x360", 12, key_frame_every=key_frame_every,
                 filters=",drawbox=c=0x202020:t=fill,drawbox=c=black:t=fill:enable='lt(t,2)'")

    # the opening measures 0, and the grey after it 17
    assert 10 < brightness(media_cover.for_video(film)) < 40


@needs_vp9
def test_only_the_key_frames_of_a_vp9_video_are_decoded(tmp_path):
    # thirty seconds with a key frame every five
    film = video(tmp_path / "film", "640x360", 30, key_frame_every=125,
                 written_as=("-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-f", "webm"))
    before_the_input = media_cover.VIDEO_TRIES[0][0]

    decoded = subprocess.run(["ffmpeg", "-nostdin"] + before_the_input + ["-i", film, "-vf", "showinfo", "-f", "null", "-"],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL).stderr

    if "cannot be applied to input" in decoded:
        pytest.skip("needs ffmpeg 7.0 or newer")
    assert decoded.count(" pts_time:") == 6


@needs_ffmpeg
def test_a_video_with_pixels_that_are_not_square_is_drawn_as_a_player_shows_it(tmp_path):
    # 720x576 shown at 16:9, as on a DVD: 1024x576 on screen, so 853x480 once 480 high
    film = video(tmp_path / "dvd", "720x576", 2, written_as=("-c:v", "mpeg4", "-aspect", "16:9", "-f", "mp4"))

    cover = media_cover.for_video(film)

    assert shape(cover) == ("mjpeg", 853, 480)
    # and the cover's own pixels are square
    assert pixel_shape(cover) == "1:1"


@needs_ffmpeg
def test_a_video_that_claims_very_wide_pixels_gets_a_cover_of_sane_width(tmp_path):
    # pixels forty times as wide as high: two and a half times is the most that is kept
    film = video(tmp_path / "film", "320x240", 2, filters=",setsar=40/1")

    assert shape(media_cover.for_video(film)) == ("mjpeg", 800, 240)


@needs_ffmpeg
def test_a_video_that_claims_very_narrow_pixels_gets_a_cover_of_sane_width(tmp_path):
    # pixels forty times as high as wide: four tenths of the width is the least that is kept
    film = video(tmp_path / "film", "640x240", 2, filters=",setsar=1/40")

    assert shape(media_cover.for_video(film)) == ("mjpeg", 256, 240)


@needs_ffmpeg
def test_a_sound_file_with_cover_art_gets_the_art_as_cover(tmp_path):
    art = picture(tmp_path / "art.png", "500x500")
    song = make(["-f", "lavfi", "-i", "sine=frequency=330", "-i", art, "-map", "0:a", "-map", "1:v", "-t", "3",
                 "-c:a", "aac", "-c:v", "mjpeg", "-disposition:v:0", "attached_pic", "-f", "mp4"], tmp_path / "song")

    assert shape(media_cover.for_video(song)) == ("mjpeg", 480, 480)


@needs_ffmpeg
def test_a_file_with_sound_only_gets_no_cover(tmp_path, monkeypatch):
    lines = warnings(monkeypatch)
    film = sound(tmp_path / "talk")

    assert media_cover.for_video(film) is None
    assert not os.path.exists(tmp_path / "talk.cover.jpg")
    assert len(lines) == 1 and film in lines[0]


@needs_ffmpeg
def test_an_uploaded_video_with_no_picture_asks_for_the_generic_cover(tmp_path):
    film = sound(tmp_path / "talk")

    meta = uploader.process(film, "talk", ".mp4", None)

    assert meta.cover is None


@needs_ffmpeg
def test_an_uploaded_video_gets_its_frame_as_cover(tmp_path):
    film = video(tmp_path / "clip", "640x360", 15)

    meta = uploader.process(film, "clip", ".mp4", None)

    assert meta.cover == str(tmp_path / "clip.cover.jpg")
    assert shape(meta.cover) == ("mjpeg", 640, 360)


@needs_ffmpeg
def test_without_ffmpeg_a_picture_is_kept_and_a_video_has_no_cover(tmp_path, monkeypatch):
    photo = picture(tmp_path / "photo.png", "640x360")
    film = video(tmp_path / "clip", "640x360", 2)
    monkeypatch.setenv("FFMPEG_PATH", str(tmp_path / "no-such-ffmpeg"))

    cover = media_cover.for_picture(photo)

    with open(cover, "rb") as f, open(photo, "rb") as g:
        assert f.read() == g.read()
    assert media_cover.for_video(film) is None


def test_a_video_is_tried_four_ways_before_it_goes_without_cover(tmp_path, monkeypatch):
    calls = stand_in(tmp_path, monkeypatch, "exit 1")
    film = tmp_path / "clip"
    film.write_bytes(b"")

    assert media_cover.for_video(str(film)) is None

    lines = calls.read_text().splitlines()
    assert len(lines) == 4
    # as a player shows it, 480 pixels high at most
    size = "scale='round(iw*clip(sar,0.4,2.5)*min(480,ih)/ih)':'min(480,ih)',setsar=1"
    # a frame is passed over when its mean brightness is 48 or less, where black is 16 and white 235
    not_dark = ",format=yuv420p,signalstats,metadata=mode=select:key=lavfi.signalstats.YAVG:value=48:function=greater"
    # the most typical of the key frames of the first thirty seconds, a second apart at least, where there
    # are three of them. Only those reach the decoder
    spread = "select='key*(isnan(prev_selected_t)+gte(t-prev_selected_t,1))',"
    # read as MP4 or Matroska, and as nothing else
    limits = "-threads 1 -max_pixels 120000000 -format_whitelist mov,matroska "
    assert limits + "-discard nokey -bsf:v noise=drop=not(key) -t 30 -i {} ".format(film) in lines[0]
    assert " -vf {}{}{},shuffleframes=0 1 2,thumbnail=n=30 ".format(spread, size, not_dark) in lines[0]
    # then the most typical frame of the first twenty seconds, one a second
    assert limits + "-t 20 -i {} ".format(film) in lines[1]
    assert " -vf fps=1,{}{},thumbnail=n=20 ".format(size, not_dark) in lines[1]
    # then the same, dark or not
    assert limits + "-t 20 -i {} ".format(film) in lines[2]
    assert " -vf fps=1,{},thumbnail=n=20 ".format(size) in lines[2]
    # then the first picture
    assert limits + "-i {} ".format(film) in lines[3]
    assert " -vf {} ".format(size) in lines[3]
    for line in lines:
        assert " -filter_threads 1 -threads 1 -q:v 4 -f image2 -update 1 -y " in line


def test_the_tries_of_one_cover_share_one_time_limit(tmp_path, monkeypatch):
    calls = stand_in(tmp_path, monkeypatch, "sleep 20")
    monkeypatch.setattr(media_cover, "TIME_LIMIT", 3)
    film = tmp_path / "clip"
    film.write_bytes(b"")

    start = time.monotonic()
    cover = media_cover.for_video(str(film))

    assert cover is None
    assert time.monotonic() - start < 9
    # a try that is stopped does not take the later, cheaper ones with it
    assert len(calls.read_text().splitlines()) == 4


def test_a_slow_first_try_leaves_time_for_the_later_ones(tmp_path, monkeypatch):
    starts = tmp_path / "starts"
    # the first try never ends by itself, the later ones fail at once
    stand_in(tmp_path, monkeypatch,
             'date +%s.%N >> "{}"\ncase "$*" in *nokey*) sleep 30;; esac\nexit 1'.format(starts))
    monkeypatch.setattr(media_cover, "TIME_LIMIT", 6)
    film = tmp_path / "clip"
    film.write_bytes(b"")

    assert media_cover.for_video(str(film)) is None

    first, second, _, _ = [float(start) for start in starts.read_text().split()]
    # of the 6 seconds each later try keeps one, so the first is stopped after 3
    assert 2.5 < second - first < 4


@pytest.mark.parametrize("script", [
    WRITE_A_JPEG + "\nexit 1",                                  # a whole JPEG, but ffmpeg reports a failure
    r"""printf '\377\330\377\340cut short' > "$target" """,     # a JPEG that stops before its end
    'echo "another format" > "$target"',
    ":",                                                        # nothing written
])
def test_a_run_that_fails_leaves_no_cover_behind(tmp_path, monkeypatch, script):
    stand_in(tmp_path, monkeypatch, script)
    film = tmp_path / "clip"
    film.write_bytes(b"")
    thumbnail = tmp_path / "lesson.webp"
    thumbnail.write_bytes(b"a picture")
    # a cover file left there by an earlier run is not taken for a new one
    (tmp_path / "clip.cover.jpg").write_bytes(b"\xff\xd8\xff\xe0an old cover\xff\xd9")

    assert media_cover.for_video(str(film)) is None
    assert not os.path.exists(tmp_path / "clip.cover.jpg")

    assert media_cover.for_thumbnail(str(thumbnail), str(film)) == str(thumbnail)
    assert thumbnail.read_bytes() == b"a picture"
    assert not os.path.exists(tmp_path / "clip.cover.jpg")

    assert uploader.process(str(film), "clip", ".mp4", None).cover is None


# Downloads

@needs_ffmpeg
def test_a_downloaded_video_gets_its_thumbnail_as_a_small_jpeg(tmp_path, monkeypatch):
    folder = downloads_database(tmp_path, monkeypatch, "lesson [abc]")
    thumbnail = picture(folder / "lesson [abc].png", "1280x720")
    film = video(tmp_path / "upload", "640x360", 2)

    meta = uploader.process(film, "lesson [abc]", ".mp4", None)

    assert meta.title == "A lesson"
    assert meta.cover == str(tmp_path / "upload.cover.jpg")
    assert shape(meta.cover) == ("mjpeg", 853, 480)
    assert not os.path.exists(thumbnail)


@needs_ffmpeg
def test_a_downloaded_video_without_thumbnail_gets_a_frame(tmp_path, monkeypatch):
    downloads_database(tmp_path, monkeypatch, "lesson [abc]")
    film = video(tmp_path / "upload", "640x360", 2)

    meta = uploader.process(film, "lesson [abc]", ".mp4", None)

    assert meta.title == "A lesson"
    assert shape(meta.cover) == ("mjpeg", 640, 360)


def test_the_download_database_is_free_while_the_cover_is_made(tmp_path, monkeypatch):
    downloads_database(tmp_path, monkeypatch, "lesson [abc]", caption_lines=3)
    writer = tmp_path / "writer.py"
    writer.write_text("import sqlite3, sys\n"
                      "database = sqlite3.connect(sys.argv[1], timeout=0.5)\n"
                      "database.execute(\"INSERT INTO captions VALUES (2, 'a line')\")\n"
                      "database.commit()\n")
    wrote = tmp_path / "wrote"
    # in ffmpeg's place, a program that writes to the database
    stand_in(tmp_path, monkeypatch, '"{}" "{}" "{}" && echo yes > "{}"\n'.format(
        sys.executable, writer, tmp_path / "xklb-metadata.db", wrote) + WRITE_A_JPEG)
    film = tmp_path / "upload"
    film.write_bytes(b"")

    meta = uploader.process(str(film), "lesson [abc]", ".mp4", None)

    assert meta.title == "A lesson" and meta.description.startswith("line 0<br>")
    assert wrote.read_text() == "yes\n"


def test_a_file_added_to_a_book_that_has_a_cover_makes_none(tmp_path, monkeypatch):
    calls = stand_in(tmp_path, monkeypatch, WRITE_A_JPEG)
    folder = downloads_database(tmp_path, monkeypatch, "lesson [abc]")
    thumbnail = folder / "lesson [abc].webp"
    thumbnail.write_bytes(b"a picture")
    upload = tmp_path / "upload"
    upload.write_bytes(b"")

    assert uploader.process(str(upload), "clip", ".mp4", None, no_cover=True).cover is None
    assert uploader.process(str(upload), "photo", ".png", None, no_cover=True).cover is None
    downloaded = uploader.process(str(upload), "lesson [abc]", ".mp4", None, no_cover=True)

    assert downloaded.title == "A lesson" and downloaded.cover is None
    assert thumbnail.read_bytes() == b"a picture"
    assert not calls.exists()


def test_a_thumbnail_is_not_touched_when_the_database_cannot_be_read(tmp_path, monkeypatch):
    stand_in(tmp_path, monkeypatch, WRITE_A_JPEG)
    folder = downloads_database(tmp_path, monkeypatch, "lesson [abc]", captions=False)
    thumbnail = folder / "lesson [abc].webp"
    thumbnail.write_bytes(b"a picture")
    film = tmp_path / "upload"
    film.write_bytes(b"")

    meta = uploader.process(str(film), "lesson [abc]", ".mp4", None)

    assert meta.cover is None
    assert thumbnail.read_bytes() == b"a picture"
    assert not os.path.exists(tmp_path / "upload.cover.jpg")


@needs_ffmpeg
def test_an_uploaded_video_with_brackets_in_its_name_gets_a_frame(tmp_path, monkeypatch):
    downloads_database(tmp_path, monkeypatch)
    film = video(tmp_path / "upload", "640x360", 2)

    meta = uploader.process(film, "lesson [part 1]", ".mp4", None)

    assert meta.title == "lesson [part 1]"
    assert shape(meta.cover) == ("mjpeg", 640, 360)


@needs_ffmpeg
def test_an_uploaded_video_with_brackets_gets_a_frame_before_any_download(tmp_path, monkeypatch):
    monkeypatch.setattr(media_metadata, "XKLB_DB_FILE", str(tmp_path / "no-database-yet.db"))
    film = video(tmp_path / "upload", "640x360", 2)

    meta = uploader.process(film, "lesson [part 1]", ".mp4", None)

    assert meta.title == "lesson [part 1]"
    assert shape(meta.cover) == ("mjpeg", 640, 360)
