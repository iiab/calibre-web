# -*- coding: utf-8 -*-

#  This file is part of the Calibre-Web (https://github.com/janeczku/calibre-web)
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with this program. If not, see <http://www.gnu.org/licenses/>.

"""Covers of videos and pictures.
Calibre keeps a book's cover in cover.jpg, as a JPEG. FFmpeg makes that file here, in a process
of its own, from a picture (a downloaded thumbnail, an uploaded image) or from a frame of a video.
A cover is never larger than its source, and MAX_HEIGHT pixels high at most.
"""

import math
import os
import shutil
import signal
import subprocess
import time

try:
    import resource
except ImportError:     # Windows
    resource = None

from . import logger

log = logger.create()

MAX_HEIGHT = 480    # pixels
MAX_PIXELS = 120 * 1000 * 1000    # a larger picture is not decoded
# bytes of memory FFmpeg gets, where the system can hold it to them (Linux): enough for the 108 megapixel
# photo of a phone, whichever way it was held. A picture or a frame that needs more is not decoded: it
# would take the memory of a small machine
MAX_MEMORY = 512 * 1024 * 1024
TIME_LIMIT = 30     # seconds FFmpeg gets for one cover, all its tries together
QUALITY = '4'       # FFmpeg's JPEG scale, from 2 (best) to 31
DARK = 48           # a frame this bright or less on average is passed over (video scale, black is 16)

PICTURE_SCALE = "scale=-1:'min({},ih)'".format(MAX_HEIGHT)
# JPEG has no transparency: a picture is laid on white, once scaled down to spare memory
ON_WHITE = PICTURE_SCALE + ',split[ground][picture];[ground]drawbox=c=white@1:replace=1:t=fill[ground];' \
                           '[ground][picture]overlay=format=auto'
# the pixels of a video are not always square: its frame is drawn as a player shows it, and a file
# that claims pixels of an absurd shape does not get a cover of an absurd width
VIDEO_SCALE = "scale='round(iw*clip(sar,0.4,2.5)*min({0},ih)/ih)':'min({0},ih)',setsar=1".format(MAX_HEIGHT)
NOT_DARK = ',format=yuv420p,signalstats,metadata=mode=select:key=lavfi.signalstats.YAVG' \
           ':value={}:function=greater'.format(DARK)

# key frames a second apart at least: some files hold nothing else, and some mark every frame as one
SPREAD = "select='key*(isnan(prev_selected_t)+gte(t-prev_selected_t,1))',"
# this filter takes frames in threes and drops one or two that are left over: a short clip with one or two
# key frames has too few to choose from, and its opening card would win
THREE_AT_LEAST = ',shuffleframes=0 1 2'

# Each try: the options before the input, the filters, and whether the input is piped.
# A piped picture is read by its content alone, whatever its name and extension say
PICTURE = ([], ON_WHITE, True)
# FFmpeg reads a drawing (SVG) by its name only, so nothing else is read that way
DRAWING = (['-f', 'svg_pipe'], ON_WHITE, False)
# a video is read when its content is MP4 or Matroska (MKV, WebM), the formats Calibre-Web takes. A file
# of another format under one of their names gets no cover
AS_VIDEO = ['-format_whitelist', 'mov,matroska']
VIDEO_TRIES = (
    # the most typical of the key frames of the first 30 seconds, thirty of them at most. Only those reach
    # the decoder, since a small machine takes too long for every frame of a large VP9 video. FFmpeg
    # before 7.0 can't do that, and goes on to the next try
    (AS_VIDEO + ['-discard', 'nokey', '-bsf:v', 'noise=drop=not(key)', '-t', '30'],
     SPREAD + VIDEO_SCALE + NOT_DARK + THREE_AT_LEAST + ',thumbnail=n=30', False),
    # a video with fewer than three key frames that are not dark: the most typical frame of its first
    # 20 seconds, taking one a second
    (AS_VIDEO + ['-t', '20'], 'fps=1,' + VIDEO_SCALE + NOT_DARK + ',thumbnail=n=20', False),
    # a video that is dark throughout: the most typical of the same frames, dark or not
    (AS_VIDEO + ['-t', '20'], 'fps=1,' + VIDEO_SCALE + ',thumbnail=n=20', False),
    # failing that its first picture, dark or not, which is all a sound file with cover art holds
    (AS_VIDEO, VIDEO_SCALE, False),
)


def cover_path(file_path):
    """Where the cover of an uploaded file waits until the book is saved"""
    return os.path.splitext(file_path)[0] + '.cover.jpg'


def _whole_jpeg(file_path):
    try:
        with open(file_path, 'rb') as f:
            start = f.read(3)
            f.seek(-2, os.SEEK_END)
            return start == b'\xff\xd8\xff' and f.read(2) == b'\xff\xd9'
    except OSError:
        return False


def _remove(file_path):
    if os.path.lexists(file_path):
        os.remove(file_path)


def _stop(process):
    """End FFmpeg, and whatever a wrapper around it started"""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (AttributeError, OSError):
        process.kill()
    process.wait()
    process.stderr.close()


def _bound(process):
    """Hold FFmpeg to its memory, and to its time on the processors should nobody be left to stop it.
    A limit that is lower already stays as it is. A wrapper named by FFMPEG_PATH passes both on to FFmpeg
    when it runs FFmpeg in its own place (exec)."""
    if not hasattr(resource, 'prlimit'):
        return
    # a drawing (SVG) is rendered on every processor at once: the time is counted on each of them
    seconds = math.ceil(TIME_LIMIT * (os.cpu_count() or 1))
    for which, most in ((resource.RLIMIT_DATA, MAX_MEMORY), (resource.RLIMIT_CPU, seconds)):
        try:
            now = resource.prlimit(process.pid, which)
            # no limit reads as a negative number, or as one larger than any limit
            held = tuple(most if limit < 0 or limit > most else limit for limit in now)
            if held != now:
                resource.prlimit(process.pid, which, held)
        except (OSError, ValueError):
            # it has ended already, or the system allows no such change
            pass


def _ffmpeg(source_options, source, filters, target, limit, piped):
    """Write one picture of source to target as a JPEG. Returns None, or why there is no JPEG."""
    command = [os.getenv('FFMPEG_PATH', 'ffmpeg'), '-nostdin', '-loglevel', 'error', '-threads', '1',
               '-max_pixels', str(MAX_PIXELS)]
    command += source_options
    command += ['-i', 'pipe:0' if piped else source, '-frames:v', '1', '-vf', filters,
                '-filter_threads', '1', '-threads', '1', '-q:v', QUALITY,
                '-f', 'image2', '-update', '1', '-y', target]
    reason = None
    try:
        _remove(target)
        with open(source if piped else os.devnull, 'rb') as stdin:
            process = subprocess.Popen(command, stdin=stdin, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, start_new_session=True)
        try:
            _bound(process)
            errors = process.communicate(timeout=limit)[1]
        except subprocess.TimeoutExpired:
            _stop(process)
            reason = 'ffmpeg was stopped, out of time'
        except BaseException:
            # whatever else happens, FFmpeg does not stay behind, nor a part of its picture
            _stop(process)
            _remove(target)
            raise
        else:
            if process.returncode != 0 or not _whole_jpeg(target):
                # FFmpeg names the cause first, and ends on a line that says little
                lines = errors.decode(errors='replace').strip().splitlines()
                reason = lines[0][:200] if lines else 'ffmpeg wrote no picture'
                if process.returncode < 0:
                    ended = 'ffmpeg was ended by signal {}'.format(-process.returncode)
                    reason = '{}: {}'.format(ended, reason) if lines else ended
        if reason is not None:
            _remove(target)
    except OSError as e:
        reason = str(e)
    return reason


def _make(tries, source, target):
    """Run the tries in turn until one writes the cover. Returns None, or why the last one failed."""
    end = time.monotonic() + TIME_LIMIT
    reason = None
    for position, (source_options, filters, piped) in enumerate(tries):
        # each later try keeps a sixth of the time for itself
        later = len(tries) - position - 1
        limit = max(end - time.monotonic() - later * TIME_LIMIT / 6, 1)
        reason = _ffmpeg(source_options, source, filters, target, limit, piped)
        if reason is None:
            return None
        log.debug('No cover from %s, try %s: %s', source, position + 1, reason)
    return reason


def _picture_try(picture):
    """How a picture is read: a file that opens as markup is a drawing, any other goes through the pipe"""
    try:
        with open(picture, 'rb') as f:
            start = f.read(64)
    except OSError:
        start = b''
    return (DRAWING,) if start.lstrip(b'\xef\xbb\xbf \t\r\n').startswith(b'<') else (PICTURE,)


def for_picture(picture, name=None):
    """The cover of an uploaded picture: a small JPEG, or the picture itself when it cannot be converted.
    name is what the log calls the picture, when its path says little."""
    target = cover_path(picture)
    reason = _make(_picture_try(picture), picture, target)
    if reason is not None:
        log.warning('The cover of %s is the picture as uploaded: %s', name or picture, reason)
        shutil.copyfile(picture, target)
    return target


def for_thumbnail(thumbnail, video):
    """The cover of a downloaded video: its thumbnail as a small JPEG, or the thumbnail itself when it
    cannot be converted"""
    target = cover_path(video)
    reason = _make(_picture_try(thumbnail), thumbnail, target)
    if reason is not None:
        log.warning('The thumbnail %s is kept as downloaded: %s', thumbnail, reason)
        return thumbnail
    try:
        os.remove(thumbnail)
    except OSError as e:
        log.warning('The thumbnail %s stays beside its video: %s', thumbnail, e)
    return target


def available():
    """Whether FFmpeg can be started"""
    return shutil.which(os.getenv('FFMPEG_PATH', 'ffmpeg')) is not None


def _state(file_path):
    """What changes when a file is written again or replaced: None when there is no file"""
    try:
        now = os.stat(file_path)
    except OSError:
        return None
    return now.st_ino, now.st_size, now.st_mtime_ns


def _write(tries, source, target, ready):
    """Run the tries, and put the JPEG at target once it is whole and ready() has been called. Returns None,
    or why none was made and target is as it was. A JPEG that cannot be put there is removed, and the error
    raised."""
    made = cover_path(target)
    before = _state(target)
    reason = _make(tries, source, made)
    if reason is None:
        try:
            if before is not None:
                # whoever could write the cover still can, where the system lets that be said
                try:
                    old = os.stat(target)
                    shutil.copymode(target, made)
                    os.chown(made, old.st_uid, old.st_gid)
                except (AttributeError, OSError):
                    pass
            with open(made, 'rb+') as f:
                # on the disk before it takes the place of the cover, should the power go
                os.fsync(f.fileno())
            ready()
            if _state(target) != before:
                return 'it was changed while its small copy was made'
            os.replace(made, target)
        finally:
            _remove(made)
    return reason


def convert(picture, target, ready=lambda: None):
    """Write picture to target as a small JPEG. The target may be the picture itself, rewritten in place.
    Returns None, or why the target is as it was."""
    return _write(_picture_try(picture), picture, target, ready)


def frame(video, target, ready=lambda: None):
    """Write a frame of video to target as a small JPEG. Returns None, or why there is none."""
    return _write(VIDEO_TRIES, video, target, ready)


def for_video(video, name=None):
    """The cover of a video that has no thumbnail: one of its frames, or None when none can be read.
    name is what the log calls the video, when its path says little."""
    target = cover_path(video)
    reason = _make(VIDEO_TRIES, video, target)
    if reason is not None:
        log.warning('No cover could be made from %s: %s', name or video, reason)
        return None
    return target
