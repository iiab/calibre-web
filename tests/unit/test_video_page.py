"""The page of a video: which file it plays, the subtitles it offers, and who gets the bare file."""
import inspect
import json
import os
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
from babel import Locale
from flask import Flask
from werkzeug.exceptions import NotFound

import cps

cps.cli_param.gd_path = os.devnull

from cps import video_page, web

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                  reason="needs ffmpeg and ffprobe")
ENGLISH, FRENCH = Locale("en"), Locale("fr")


def srt(*lines):
    return "".join("{0}\n00:00:0{0},000 --> 00:00:0{0},900\n{1}\n\n".format(number, line)
                   for number, line in enumerate(lines, 1))


def vtt(*lines):
    return "WEBVTT\n\n" + "".join("00:0{0}.000 --> 00:0{0}.900\n{1}\n\n".format(number, line)
                                  for number, line in enumerate(lines, 1))


def same(written, expected):
    return written.decode().strip() == expected.strip()


made = {}


def film(target, subtitles=(), picture=True):
    """A film of four seconds. subtitles: for each its text, and the language of its track"""
    target.parent.mkdir(parents=True, exist_ok=True)
    wanted = target.suffix, tuple(subtitles), picture
    if wanted not in made:
        subtitle_codec, video_codec, sound_codec = {
            ".mp4": ("mov_text", "mpeg4", "aac"), ".mkv": ("srt", "mpeg4", "aac"), ".webm": ("webvtt", "libvpx", "libopus"),
        }[target.suffix]
        inputs = [["-f", "lavfi", "-i", "sine=duration=4"]]
        if picture:
            inputs.append(["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=5:duration=4"])
        tags = []
        for number, (text, language) in enumerate(subtitles):
            source = target.with_suffix(".{}.source".format(number))
            source.write_text(text, encoding="utf-8")
            inputs.append(["-f", "srt", "-i", str(source)])
            tags += ["-metadata:s:s:{}".format(number), "language=" + language]
        maps = [part for number in range(len(inputs)) for part in ("-map", str(number))]
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y"] + sum(inputs, []) + maps + tags +
                       ["-c:v", video_codec, "-c:a", sound_codec, "-c:s", subtitle_codec, str(target)], check=True)
        made[wanted] = target.read_bytes()
        for source in target.parent.glob("*.source"):
            source.unlink()
    target.write_bytes(made[wanted])
    return str(target)


@pytest.fixture(autouse=True)
def patience(monkeypatch):
    """A machine that runs many tests at once can be slower than any that shows a video"""
    monkeypatch.setattr(video_page, "TIME_LIMIT", 60)


@pytest.fixture
def lesson(tmp_path):
    return tmp_path / "Lesson (1)" / "Lesson.mp4"


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    """An ffprobe that runs the given lines of shell, beside an ffmpeg that is never there"""
    folder = tmp_path / "bin"

    def write(lines):
        folder.mkdir(exist_ok=True)
        program = folder / "ffprobe"
        program.write_text("#!/bin/sh\n" + lines)
        program.chmod(0o755)
        monkeypatch.setenv("FFMPEG_PATH", str(folder / "ffmpeg"))
    return write


def shown(video, locale=ENGLISH):
    return [(track["label"], track["srclang"]) for track in video_page.shown(str(video), locale)["tracks"]]


# ---------------------------------------------------------------- which file

@pytest.mark.parametrize("files, found", [
    (["Lesson.mp4", "Lesson.webm", "cover.jpg"], "Lesson.mp4"),
    (["lesson.MP4", "Other.mp4"], "lesson.MP4"),            # as a system that ignores capitals wrote it
    (["Another name.mp4", "Lesson.webm"], "Another name.mp4"),   # the only one of this kind
    (["One.mp4", "Two.mp4"], None),
    (["Lesson.mp4.part"], None),
])
def test_a_video_is_found_by_its_name_or_alone_in_its_folder(tmp_path, files, found):
    for name in files:
        (tmp_path / name).write_bytes(b"")
    assert video_page.find_file(str(tmp_path), "Lesson", "mp4") == (found and str(tmp_path / found))


def test_a_folder_that_is_gone_holds_no_video(tmp_path):
    assert video_page.find_file(str(tmp_path / "gone"), "Lesson", "mp4") is None


# ---------------------------------------------------------------- which subtitles

@needs_ffmpeg
@pytest.mark.parametrize("extension", [".mp4", ".mkv", ".webm"])
def test_the_subtitles_in_a_video_are_named_in_the_readers_language(lesson, extension):
    video = film(lesson.with_suffix(extension), [(srt("Hello"), "eng"), (srt("Bonjour"), "fra")])

    assert shown(video) == [("English", "en"), ("French", "fr")]
    assert shown(video, FRENCH) == [("anglais", "en"), ("Français", "fr")]


@needs_ffmpeg
@pytest.mark.parametrize("extension", [".mp4", ".mkv", ".webm"])
def test_each_subtitle_comes_as_webvtt(lesson, extension):
    video = film(lesson.with_suffix(extension), [(srt("Hello", "Bye"), "eng"), (srt("Leçon", "Ayiti"), "fra")])

    english, french = [track["key"] for track in video_page.shown(video, ENGLISH)["tracks"]]

    for key, lines in ((english, ("Hello", "Bye")), (french, ("Leçon", "Ayiti"))):
        file = video_page.subtitle_file(video, key)
        text = video_page.webvtt(file, key).decode()
        assert text.startswith("WEBVTT\n")
        assert [line for line in text.splitlines() if line in ("Hello", "Bye", "Leçon", "Ayiti")] == list(lines)


@needs_ffmpeg
@pytest.mark.parametrize("extension", [".mp4", ".mkv", ".webm"])
def test_a_subtitle_without_a_language_is_named_by_its_place(lesson, extension):
    """An MP4 then holds the word SubtitleHandler, which means nothing to a reader"""
    assert shown(film(lesson.with_suffix(extension), [(srt("Hello"), "und")])) == [("1", "und")]


@needs_ffmpeg
def test_a_video_without_subtitles_offers_none(lesson):
    assert video_page.shown(film(lesson), ENGLISH) == {"has_picture": True, "tracks": []}


@needs_ffmpeg
def test_a_sound_file_with_the_name_of_a_video_has_no_picture(lesson):
    assert video_page.shown(film(lesson, picture=False), ENGLISH)["has_picture"] is False


def test_only_subtitles_that_are_text_are_offered(lesson, stand_in):
    def stream(index, kind, codec, picture=0, **tags):
        return {"index": index, "codec_type": kind, "codec_name": codec, "tags": tags,
                "disposition": {"attached_pic": picture}}
    streams = [stream(0, "audio", "aac", language="eng"), stream(1, "video", "mjpeg", 1),
               stream(2, "subtitle", "hdmv_pgs_subtitle", language="eng"), stream(3, "subtitle", "ass", language="spa"),
               stream(4, "data", "bin_data", language="eng"), {"index": 5, "codec_type": "attachment", "disposition": {"attached_pic": 0}}]
    stand_in("echo '{}'\n".format(json.dumps({"streams": streams})))
    lesson.parent.mkdir()
    lesson.write_bytes(b"film")

    held = video_page.content(str(lesson))

    assert [(subtitle.key, subtitle.language) for subtitle in held.subtitles] == [("3", "spa")]
    # the cover art of a sound file is no picture of a video
    assert held.has_picture is False


@pytest.mark.parametrize("subtitles, expected", [
    # the language alone, since the title says the same thing again
    ([("eng", "English")], ["English"]),
    # two of one language are told apart by their titles, or by their place
    ([("eng", "English"), ("eng", "For the deaf")], ["English", "English (For the deaf)"]),
    ([("fra", ""), ("fra", ""), ("fra", "")], ["French", "French 2", "French 3"]),
    ([("fra", "Forced"), ("fra", "Forced")], ["French (Forced)", "French (Forced) 2"]),
    # no language: the title, or the place
    ([("", "Kreyòl ak Fransè"), ("", "")], ["Kreyòl ak Fransè", "2"]),
])
def test_no_two_subtitles_have_the_same_name(subtitles, expected):
    subtitles = [video_page.Subtitle(str(number), *subtitle) for number, subtitle in enumerate(subtitles)]
    assert video_page._labels(subtitles, ENGLISH) == expected


@pytest.mark.parametrize("tag, language", [
    ("eng", "eng"), ("en", "eng"), ("en-US", "eng"), ("pt_BR", "por"), ("fre", "fra"), ("ht", "hat"), ("HT", "hat"),
    ("und", ""), ("zxx", ""), ("mul", ""), ("", ""), ("x", ""), ("xx", ""), ("English", ""),
])
def test_a_language_tag_is_read_in_all_its_forms(tag, language):
    assert video_page._language(tag) == language


# ---------------------------------------------------------------- files beside the video

@needs_ffmpeg
def test_the_files_beside_a_video_are_offered_too(lesson):
    video = film(lesson, [(srt("Hello"), "eng")])
    folder = lesson.parent
    (folder / "Lesson.ht.srt").write_text(srt("Bonjou tout moun"), encoding="utf-8")
    (folder / "Lesson.fr-FR.VTT").write_text(vtt("Bonjour"), encoding="utf-8")
    (folder / "Notes.mkv.srt").write_text(srt("Notes"), encoding="utf-8")      # mkv is the code of a language too
    (folder / "metadata.opf").write_text("")

    assert shown(video) == [("English", "en"), ("French", "fr"), ("Creole; Haitian", "ht"), ("Notes.mkv", "und")]
    for key, expected in (("Lesson.ht.srt", vtt("Bonjou tout moun")), ("Lesson.fr-FR.VTT", vtt("Bonjour"))):
        assert same(video_page.webvtt(video_page.subtitle_file(video, key), key), expected)


@needs_ffmpeg
@pytest.mark.parametrize("encoding, line", [
    ("utf-8", "Voici la leçon à la ligne une"), ("utf-8-sig", "Où êtes-vous allés cet été ?"),
    ("utf-16", "Voilà l'élève à côté de la fenêtre"), ("cp1252", "Voici la leçon à la ligne une"), ("cp1252", "Ça va ?"),
    ("cp1252", "El niño comió en la montaña"), ("cp1251", "<i>Мы идём</i> сегодня в школу"),
])
@pytest.mark.parametrize("name, wrap", [("Lesson.srt", srt), ("Lesson.vtt", vtt)])
def test_a_subtitle_file_may_come_from_an_old_windows(tmp_path, encoding, line, name, wrap):
    file = tmp_path / name
    file.write_bytes(wrap(*[line] * 9).replace("\n", "\r\n").encode(encoding))

    text = video_page.webvtt(str(file), name).decode()

    assert text.startswith("WEBVTT")
    assert text.splitlines().count(line) == 9


def test_what_has_no_address_or_is_no_file_is_not_offered(lesson):
    video = film(lesson) if shutil.which("ffmpeg") else str(lesson)
    (lesson.parent / "Lesson.fr.srt").write_text(srt("Bonjour"))
    (lesson.parent / "Folder.srt").mkdir()
    (lesson.parent / "Gone.srt").symlink_to(lesson.parent / "nowhere.srt")
    # as an old Windows disk holds it
    with open(os.path.join(os.fsencode(lesson.parent), b"Le\xe7on.srt"), "w") as f:
        f.write(srt("Bonjour"))

    assert shown(video) == [("French", "fr")]


@needs_ffmpeg
def test_a_large_file_is_cut_between_two_letters(tmp_path, monkeypatch):
    lesson = tmp_path / "Lesson.fr.srt"
    lesson.write_text(srt("Leçon de février") * 2, encoding="utf-8")
    # one byte into the ç of the second time
    monkeypatch.setattr(video_page, "MAX_SIZE", lesson.read_bytes().rindex("ç".encode()) + 1)

    assert "Leçon de février" in video_page.webvtt(str(lesson), lesson.name).decode()


def test_the_character_set_is_told_from_the_start_of_a_file(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(video_page.chardet, "detect", lambda raw: seen.append(len(raw)) or {"encoding": "EUC-TW"})
    file = tmp_path / "Lesson.srt"
    file.write_bytes(srt("\xe9" * 200000).encode("latin-1"))

    # chardet knows this one, Python doesn't
    assert video_page.webvtt(str(file), "Lesson.srt") is None
    assert seen == [50000]


@needs_ffmpeg
def test_only_the_subtitles_of_the_video_can_be_asked_for(lesson):
    video = film(lesson, [(srt("Hello"), "eng")])
    (lesson.parent.parent / "Other.srt").write_text(srt("Other"))
    (lesson.parent / "metadata.opf").write_text("private")

    for key in ("0", "1", "3", "-1", "metadata.opf", "../Other.srt", str(lesson.parent.parent / "Other.srt"), ""):
        assert video_page.subtitle_file(video, key) is None


# ---------------------------------------------------------------- what can go wrong

@needs_ffmpeg
def test_a_video_that_cannot_be_read_still_has_its_page(lesson):
    lesson.parent.mkdir()
    lesson.write_bytes(b"not a video" * 50)
    assert video_page.shown(str(lesson), ENGLISH) == {"has_picture": True, "tracks": []}


@needs_ffmpeg
def test_a_list_of_other_files_is_not_followed(lesson):
    """FFmpeg opens the files such a list names, whatever the list itself is called"""
    other = film(lesson.with_name("other.mkv"), [(srt("Hello"), "eng")])
    lesson.write_text("ffconcat version 1.0\nfile 'other.mkv'\n")

    assert b"Hello" in video_page.webvtt(other, "2")
    assert video_page.content(str(lesson)).subtitles == []
    assert video_page.webvtt(str(lesson), "2") is None


def test_ffmpeg_that_is_missing_leaves_the_video(lesson, monkeypatch, tmp_path):
    monkeypatch.setenv("FFMPEG_PATH", str(tmp_path / "ffmpeg"))
    monkeypatch.setenv("PATH", str(tmp_path))
    lesson.parent.mkdir()
    lesson.write_bytes(b"film")
    (lesson.parent / "Lesson.fr.vtt").write_text(vtt("Bonjour"))

    assert shown(lesson) == [("French", "fr")]
    assert same(video_page.webvtt(str(lesson.parent / "Lesson.fr.vtt"), "Lesson.fr.vtt"), vtt("Bonjour"))
    assert video_page.webvtt(str(lesson), "2") is None


def test_ffprobe_is_stopped_when_it_takes_too_long(lesson, stand_in, monkeypatch, tmp_path):
    monkeypatch.setattr(video_page, "TIME_LIMIT", 0.3)
    stand_in("echo $$ > {}\nexec sleep 20\n".format(tmp_path / "pid"))
    lesson.parent.mkdir()
    lesson.write_bytes(b"film")

    begun = time.monotonic()
    assert video_page.shown(str(lesson), ENGLISH) == {"has_picture": True, "tracks": []}

    assert time.monotonic() - begun < 5
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


def test_a_failure_is_tried_again_later_and_a_success_is_kept(lesson, stand_in, monkeypatch, tmp_path):
    now = [1000.0]
    monkeypatch.setattr(video_page, "time", SimpleNamespace(monotonic=lambda: now[0]))
    lesson.parent.mkdir()
    lesson.write_bytes(b"film")
    runs = tmp_path / "runs"
    answer = {"streams": [{"index": 2, "codec_type": "subtitle", "codec_name": "mov_text", "disposition": {"attached_pic": 0},
                           "tags": {"language": "eng"}}]}
    stand_in("echo run >> {0}\n[ $(wc -l < {0}) -gt 1 ] || exit 1\necho '{1}'\n".format(runs, json.dumps(answer)))

    seen = []
    for seconds in (0, 0, 599, 2, 100000):
        now[0] += seconds
        seen.append((shown(lesson), len(runs.read_text().splitlines())))

    assert seen == [([], 1), ([], 1), ([], 1), ([("English", "en")], 2), ([("English", "en")], 2)]


def test_a_class_that_opens_one_video_starts_ffmpeg_once(lesson, stand_in, tmp_path):
    lesson.parent.mkdir()
    lesson.write_bytes(b"film")
    runs = tmp_path / "runs"
    stand_in("echo run >> {}\nsleep 0.3\necho '{}'\n".format(runs, json.dumps({"streams": []})))

    seen = []

    def watch():
        while True:
            try:
                return seen.append(video_page.content(str(lesson)))
            except video_page.Busy:
                # the page asks again
                time.sleep(0.05)

    pupils = [threading.Thread(target=watch) for _ in range(12)]
    for pupil in pupils:
        pupil.start()
    for pupil in pupils:
        pupil.join()

    assert runs.read_text().splitlines() == ["run"]
    assert seen == [video_page.Content(False, [])] * 12


def test_only_a_few_visitors_wait_for_ffmpeg():
    """Each of them holds a thread that could answer someone else, whatever they wait for"""
    results, others = video_page.Results(8), video_page.Results(8)
    assert results.get(("other film",), lambda: "kept") == "kept"
    done, runs, got = threading.Event(), [], []

    def make():
        runs.append("run")
        done.wait(20)
        return "made"

    waiting = [threading.Thread(target=lambda: got.append(results.get(("film",), make))) for _ in range(3)]
    for visitor in waiting:
        visitor.start()
    end = time.monotonic() + 10
    while video_page._places._value and time.monotonic() < end:
        time.sleep(0.01)

    with pytest.raises(video_page.Busy):
        results.get(("film",), make)
    with pytest.raises(video_page.Busy):
        others.get(("film",), make)
    # what is there already is given at once
    assert results.get(("other film",), make) == "kept"

    done.set()
    for visitor in waiting:
        visitor.join()
    assert (got, runs) == (["made"] * 3, ["run"])
    assert results.get(("third film",), lambda: "free again") == "free again"


def test_the_oldest_result_makes_room():
    results, runs = video_page.Results(2), []
    for film_name in ("a", "b", "b", "c", "b", "a"):
        results.get((film_name,), lambda: runs.append(film_name) or film_name)
    assert runs == ["a", "b", "c", "a"]


@needs_ffmpeg
def test_a_video_that_is_replaced_shows_its_new_subtitles(lesson):
    video = film(lesson, [(srt("Hello"), "eng")])
    before = video_page.etag(video), shown(video), video_page.webvtt(video, "2")

    film(lesson, [(srt("Bonjour"), "fra")])

    assert before[1] == [("English", "en")]
    assert b"Hello" in before[2]
    assert shown(video) == [("French", "fr")]
    assert b"Bonjour" in video_page.webvtt(video, "2")
    assert video_page.etag(video) != before[0]


# ---------------------------------------------------------------- what a visitor gets

BROWSER = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"}
PLAYER = {"Accept": "video/webm,video/ogg,video/*;q=0.9,application/ogg;q=0.7,audio/*;q=0.6,*/*;q=0.5"}


@pytest.fixture
def site(tmp_path, monkeypatch):
    """Item 1 of a library is a lesson, item 2 is one this visitor may not see, item 3 has lost its file"""
    film(tmp_path / "Author" / "Lesson (1)" / "Lesson - Author.mp4", [(srt("Hello"), "eng")])
    film(tmp_path / "Author" / "Lesson (2)" / "Lesson - Author.mp4", [(srt("Hello"), "eng")])
    data = SimpleNamespace(name="Lesson - Author", format="MP4")
    books = {number: SimpleNamespace(id=number, title="Lesson", path="Author/Lesson ({})".format(number), data=[data])
             for number in (1, 3)}
    config = SimpleNamespace(config_use_google_drive=False, get_book_path=lambda: str(tmp_path))
    library = SimpleNamespace(get_filtered_book=books.get, order_authors=lambda books, combined: [],
                              get_book_format=lambda number, name: data if name in ("MP4", "EPUB") else None)
    monkeypatch.setattr(web, "calibre_db", library)
    monkeypatch.setattr(web, "config", config)
    monkeypatch.setattr(web, "current_user", SimpleNamespace(is_authenticated=False, name="Guest"))
    monkeypatch.setattr(web, "get_locale", lambda: ENGLISH)
    monkeypatch.setattr(web, "_", str)
    monkeypatch.setattr(web, "flash", lambda *message, **options: None)
    monkeypatch.setattr(web, "render_title_template", lambda template, **values: json.dumps(
        [template, values["title"], values["videoformat"]]))
    app = Flask("site")
    app.register_blueprint(web.web)

    def ask(view, *asked, **headers):
        with app.test_request_context(headers=headers.get("headers")):
            return inspect.unwrap(getattr(web, view))(*asked)
    ask.app = app
    ask.config = config
    ask.file = tmp_path / "Author" / "Lesson (1)" / "Lesson - Author.mp4"
    return ask


def body(response):
    response.direct_passthrough = False
    return response.get_data()


@needs_ffmpeg
def test_a_browser_gets_the_page_before_ffmpeg_has_looked(site, monkeypatch):
    monkeypatch.setattr(video_page, "_run", lambda *asked: pytest.fail("FFmpeg can take many seconds"))
    response = site("read_book", 1, "mp4", headers=BROWSER)

    assert json.loads(body(response)) == ["watch.html", "Lesson", "mp4"]
    assert response.vary.as_set() == {"accept"}


@needs_ffmpeg
def test_the_page_then_asks_which_subtitles_there_are(site):
    site.file.with_name("Leçon 1.fr.srt").write_text(srt("Bonjour"))

    listed = json.loads(body(site("video_subtitles", 1, "mp4")))

    assert listed == {"has_picture": True, "tracks": [
        {"label": "English", "srclang": "en", "src": "/subtitles/1/mp4/2"},
        {"label": "French", "srclang": "fr", "src": "/subtitles/1/mp4/Le%C3%A7on%201.fr.srt"}]}


@needs_ffmpeg
@pytest.mark.parametrize("asked", [(1, "webm"), (1, "epub"), (2, "mp4"), (3, "mp4")])
def test_only_a_video_this_visitor_may_see_lists_its_subtitles(site, asked):
    with pytest.raises(NotFound):
        site("video_subtitles", *asked)


@needs_ffmpeg
@pytest.mark.parametrize("view, asked", [("read_book", (1, "mp4")), ("serve_book", (1, "mp4", "None")),
                                         ("serve_book", (1, "MP4", "None"))])
@pytest.mark.parametrize("headers", [PLAYER, {"Accept": "*/*"}, {}])
def test_a_player_gets_the_bare_file(site, view, asked, headers):
    whole = site(view, *asked, headers=headers)
    part = site(view, *asked, headers=dict(headers, Range="bytes=100-199"))

    film_itself = site.file.read_bytes()
    assert (whole.status_code, whole.mimetype, body(whole)) == (200, "video/mp4", film_itself)
    assert (part.status_code, body(part)) == (206, film_itself[100:200])
    assert part.headers["Content-Range"] == "bytes 100-199/{}".format(len(film_itself))
    assert whole.headers["X-Accel-Buffering"] == "no"


@needs_ffmpeg
def test_the_address_of_the_player_gives_the_file_to_a_browser_too(site):
    assert body(site("serve_book", 1, "mp4", "None", headers=BROWSER)) == site.file.read_bytes()


@needs_ffmpeg
def test_a_browser_asks_for_a_subtitle_once(site):
    first = site("video_subtitle", 1, "mp4", "2")
    again = site("video_subtitle", 1, "mp4", "2", headers={"If-None-Match": first.headers["ETag"]})

    assert (first.status_code, first.mimetype) == (200, "text/vtt")
    assert same(body(first), vtt("Hello"))
    assert int(first.headers["Content-Length"]) == len(body(first))
    assert first.headers["Cache-Control"] == "private, no-cache"
    assert (again.status_code, body(again)) == (304, b"")


@needs_ffmpeg
@pytest.mark.parametrize("asked", [(1, "mp4", "0"), (1, "mp4", "9"), (1, "webm", "2"), (1, "epub", "2"), (2, "mp4", "2"), (3, "mp4", "2")])
def test_nothing_else_is_given_as_a_subtitle(site, asked):
    with pytest.raises(NotFound):
        site("video_subtitle", *asked)


@needs_ffmpeg
@pytest.mark.parametrize("address, asked", [("/subtitles/1/mp4", ("video_subtitles", 1, "mp4")),
                                            ("/subtitles/1/mp4/2", ("video_subtitle", 1, "mp4", "2"))])
def test_the_page_is_told_to_ask_again_when_enough_others_wait(site, monkeypatch, address, asked):
    monkeypatch.setattr(video_page, "_places", threading.Semaphore(0))
    with pytest.raises(video_page.Busy) as busy:
        site(*asked)
    with site.app.test_request_context(address):
        response = site.app.make_response(site.app.handle_user_exception(busy.value))
    assert (response.status_code, response.headers["Retry-After"]) == (503, "3")


@needs_ffmpeg
def test_a_book_or_a_library_on_google_drive_has_no_subtitles(site):
    site.file.with_name("Lesson.srt").write_text(srt("Hello"))
    site.file.with_suffix(".epub").write_bytes(b"book")

    assert b"Hello" in body(site("video_subtitle", 1, "mp4", "Lesson.srt"))
    with pytest.raises(NotFound):
        site("video_subtitle", 1, "epub", "Lesson.srt")
    site.config.config_use_google_drive = True
    with pytest.raises(NotFound):
        site("video_subtitle", 1, "mp4", "Lesson.srt")
    with pytest.raises(NotFound):
        site("video_subtitles", 1, "mp4")


@needs_ffmpeg
def test_a_subtitle_that_cannot_be_made_is_not_found(site, monkeypatch):
    monkeypatch.setattr(video_page, "webvtt", lambda *asked: None)
    with pytest.raises(NotFound):
        site("video_subtitle", 1, "mp4", "2")


@needs_ffmpeg
@pytest.mark.parametrize("number", [2, 3])
def test_a_video_that_is_hidden_or_lost_leads_home(site, number):
    for headers in (BROWSER, PLAYER):
        response = site("read_book", number, "mp4", headers=headers)
        assert (response.status_code, response.headers["Location"]) == (302, "/")


@needs_ffmpeg
def test_the_bare_file_of_a_lost_video_is_not_found(site):
    with pytest.raises(NotFound):
        site("serve_book", 3, "mp4", "None")
    assert site("serve_book", 2, "mp4", "None") == "File not in Database"
