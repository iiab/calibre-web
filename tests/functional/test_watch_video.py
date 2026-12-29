"""Watch a video feature tests."""

import shutil
import subprocess
import time

import pytest
from pytest_bdd import (
    given,
    scenario,
    then,
    when,
)

from tests.functional.conftest import login_if_not_logged_in, visit_website

VIDEO = "document.getElementById('video')"


def wait_for(browser, script, seconds=20):
    """What a script gives once that is something, or the last nothing it gave"""
    end = time.monotonic() + seconds
    while not (result := browser.evaluate_script(script)) and time.monotonic() < end:
        time.sleep(0.2)
    return result


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@scenario("watch_video.feature", "Turn on the subtitles of a video")
def test_turn_on_the_subtitles_of_a_video():
    """Turn on the subtitles of a video"""


@given("Calibre-Web is running and I am logged in as admin")
def _(browser, step_context):
    """Calibre-Web is running and I am logged in as admin"""
    visit_website(browser, step_context)
    login_if_not_logged_in(browser, "Admin", "changeme")


@when("I upload a video with subtitles and open it at its third second")
def _(browser, tmp_path, step_context):
    """I upload a video with subtitles and open it at its third second"""
    words = tmp_path / "words.srt"
    words.write_text("1\n00:00:00,000 --> 00:00:20,000\nBonjou tout moun\n", encoding="utf-8")
    video = tmp_path / "A lesson with subtitles.webm"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:duration=20",
                    "-i", str(words), "-map", "0", "-map", "1", "-c:v", "libvpx", "-g", "10", "-c:s", "webvtt",
                    "-metadata:s:s:0", "language=hat", str(video)], check=True)
    browser.fill("btn-upload", str(video))
    assert browser.find_by_id("title").value == "A lesson with subtitles", "Expected to see the video's title"
    step_context["page"] = browser.url.replace("/admin/book/", "/book/")
    browser.visit(step_context["page"])
    browser.visit(browser.find_by_id("watchbtn").first["href"] + "#t=3")


@then("it plays from its third second")
def _(browser):
    """it plays from its third second"""
    assert wait_for(browser, f"{VIDEO}.currentTime >= 3"), "Expected the video to start at its third second"
    assert browser.evaluate_script(f"{VIDEO}.videoWidth") == 320, "Expected to see the picture"
    # yt-dlp needs the extension to know what the page plays
    assert browser.find_by_id("video").first["src"].endswith(".webm#t=3"), "Expected the address to name the video's format"
    assert not browser.find_by_id("unplayable").first.visible, "Expected no message about a video that can't be played"


@then("its subtitles show once I turn them on")
def _(browser):
    """its subtitles show once I turn them on"""
    assert wait_for(browser, f"{VIDEO}.textTracks.length") == 1, "Expected the player to offer the subtitles"
    track = f"{VIDEO}.textTracks[0]"
    assert browser.evaluate_script(f"[{track}.language, {track}.mode]") == ["ht", "disabled"], (
        "Expected the subtitles to wait until they are turned on"
    )
    browser.execute_script(f"{track}.mode = 'showing'")
    shown = f"{track}.activeCues && {track}.activeCues.length && {track}.activeCues[0].text"
    assert wait_for(browser, shown) == "Bonjou tout moun", "Expected to see the subtitles"


@then("the way back leads to the video in the library")
def _(browser, step_context):
    """the way back leads to the video in the library"""
    browser.find_by_id("back-button").first.click()
    assert browser.is_element_present_by_id("watchbtn", wait_time=10), "Expected to see the video's own page"
    assert browser.url == step_context["page"]
