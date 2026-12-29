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

"""What the page of a video needs: the video's file, and its subtitles as WebVTT, the one format browsers show.

Subtitles are read from the video itself (yt-dlp puts them there), and from the .vtt and .srt files beside it.
FFmpeg lists and converts them, in a process of its own. What it made is kept in memory while Calibre-Web runs."""

import codecs
import json
import math
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
from collections import namedtuple

import chardet  # dependency of requests
from flask import send_from_directory

from . import isoLanguages, logger, media_cover

log = logger.create()

# what FFmpeg calls the subtitles that are text. The others are pictures, which can't become WebVTT
TEXT_CODECS = ('mov_text', 'subrip', 'webvtt', 'ass', 'ssa', 'text')
SUBTITLE_FILES = ('.vtt', '.srt')
MAX_SIZE = 2 * 1024 * 1024  # bytes of one subtitle, many times those of a long film
TIME_LIMIT = 50  # seconds for FFmpeg, which reads an MKV or WebM video to its end for one subtitle

# has_picture: False for a sound file with a video's extension. subtitles: a list of Subtitle
Content = namedtuple('Content', 'has_picture subtitles')
# key: the number of the stream in the video, or the name of the file beside it. language: ISO 639-3, or ''
Subtitle = namedtuple('Subtitle', 'key language title')
# until: when a result is made anew
Kept = namedtuple('Kept', 'result until')


class Unreadable(Exception):
    """FFmpeg could not do it"""


class Busy(Exception):
    """As many visitors as may wait for FFmpeg do so already. The page asks again."""


class Results:
    """The last results of FFmpeg. It runs once for all who want the same, such as a class that opens one video,
    and one at a time. What it could not do is None, and is tried again after ten minutes."""

    def __init__(self, most):
        self._most = most
        self._kept = {}
        self._turn = threading.Lock()

    def get(self, wanted, make):
        """The result of make(), which runs FFmpeg. wanted: the file, and all that tells this result from others"""
        kept = self._find(wanted)
        if kept is None:
            if not _places.acquire(blocking=False):
                raise Busy
            try:
                with self._turn:
                    # the visitor before this one may have wanted the same
                    kept = self._find(wanted) or self._make(wanted, make)
            finally:
                _places.release()
        return kept.result

    def _find(self, wanted):
        kept = self._kept.get(wanted)
        return kept if kept and time.monotonic() < kept.until else None

    def _make(self, wanted, make):
        try:
            kept = Kept(make(), math.inf)
        except (LookupError, OSError, Unreadable) as e:
            log.warning('The subtitles of %s cannot be read: %s', wanted[0], e)
            kept = Kept(None, time.monotonic() + 600)
        self._kept.pop(wanted, None)
        self._kept[wanted] = kept
        if len(self._kept) > self._most:
            del self._kept[next(iter(self._kept))]
        return kept


_contents = Results(256)
_texts = Results(8)
# who may wait for either: each holds one of the few threads that answer everyone, 5 on a machine with one processor
_places = threading.Semaphore(3)


def find_file(folder, name, extension):
    """The path of the video named name in a book's folder, or None. Upper and lower case may differ from what
    the library says, and so may the name when the folder holds one video of this extension."""
    if not os.path.isdir(folder):
        return None
    files = [file for file in os.listdir(folder)
             if os.path.splitext(file)[1].lower() == '.' + extension and os.path.isfile(os.path.join(folder, file))]
    named = [file for file in files if file.lower() == (name + '.' + extension).lower()]
    if named or len(files) == 1:
        return os.path.join(folder, (named or files)[0])
    return None


def send_file(video):
    """The video itself, whole or the part the browser asks for"""
    folder, name = os.path.split(video)
    extension = os.path.splitext(name)[1][1:].lower()
    response = send_from_directory(folder, name, mimetype=mimetypes.guess_type(name)[0] or 'video/' + extension)
    # Stop nginx from buffering the whole video into its own temp files while it plays
    response.headers['X-Accel-Buffering'] = 'no'
    return response


def _version(path):
    """What changes when a file is written again or replaced"""
    now = os.stat(path)
    return now.st_ino, now.st_size, now.st_mtime_ns


def _run(command, given=None):
    """What a command writes, held to the memory of a cover's FFmpeg"""
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL if given is None else subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        raise Unreadable(e) from e
    with process:
        try:
            media_cover.bound(process)
            written, errors = process.communicate(given, timeout=TIME_LIMIT)
        except subprocess.TimeoutExpired as e:
            raise Unreadable('stopped after {} seconds'.format(TIME_LIMIT)) from e
        finally:
            if process.returncode is None:
                media_cover.stop(process)
    if process.returncode != 0:
        lines = errors.decode(errors='replace').strip().splitlines()
        raise Unreadable(lines[0][:200] if lines else 'ended with code {}'.format(process.returncode))
    return written


def _ffprobe():
    """The ffprobe that came with the FFmpeg in use"""
    beside = os.path.join(os.path.dirname(os.getenv('FFMPEG_PATH', '')), 'ffprobe')
    return shutil.which(beside) or 'ffprobe'


def _language(tag):
    """The ISO 639-3 code of a language tag such as en, fre or pt-BR, '' when it names no language"""
    code = isoLanguages.get_lang3(tag.replace('_', '-').split('-')[0].lower())
    known = isoLanguages.get(part3=code) if len(code) == 3 else None
    return code if known and code not in ('mis', 'mul', 'und', 'zxx') else ''


def _list(video):
    """The Content of the video itself"""
    command = [_ffprobe(), '-v', 'error'] + media_cover.AS_VIDEO + [
        '-show_entries', 'stream=index,codec_type,codec_name:stream_tags=language,title,handler_name'
                         ':stream_disposition=attached_pic', '-of', 'json', video]
    try:
        streams = json.loads(_run(command))['streams']
    except (KeyError, ValueError) as e:
        raise Unreadable(e) from e
    subtitles = []
    for stream in streams:
        if stream.get('codec_type') == 'subtitle' and stream.get('codec_name') in TEXT_CODECS:
            tags = {key.lower(): value for key, value in stream.get('tags', {}).items()}
            # an MP4 holds the name of a track there, or this word when it was given none
            handler = tags.get('handler_name', '')
            title = tags.get('title') or ('' if handler == 'SubtitleHandler' else handler)
            subtitles.append(Subtitle(str(stream['index']), _language(tags.get('language', '')), title.strip()))
    has_picture = any(stream.get('codec_type') == 'video' and not stream['disposition']['attached_pic']
                      for stream in streams)
    return Content(has_picture, subtitles)


def _beside(video):
    """The subtitle files in the video's folder, which holds the files of one item only. Lesson.fr.srt is in French."""
    folder = os.path.dirname(video)
    for file in sorted(os.listdir(folder)):
        name, extension = os.path.splitext(file)
        # a name from an old Windows disk can hold bytes that are no text, and so has no address
        if (extension.lower() in SUBTITLE_FILES and os.path.isfile(os.path.join(folder, file))
                and file == file.encode(errors='ignore').decode()):
            language = _language(os.path.splitext(name)[1][1:])
            # a name can end in many ways that are the code of some language. One with a code of two letters is meant
            if len(isoLanguages.get_part1_or_part3(language)) != 2:
                language = ''
            yield Subtitle(file, language, name)


def content(video):
    """What a video and the files beside it hold. One FFmpeg can't read may still play, so it has a picture."""
    held = _contents.get((video, _version(video)), lambda: _list(video)) or Content(True, [])
    return Content(held.has_picture, held.subtitles + list(_beside(video)))


def shown(video, locale):
    """What the page asks for: whether the video has a picture, and a text track for each of its subtitles"""
    held = content(video)
    return {'has_picture': held.has_picture,
            'tracks': [{'key': subtitle.key, 'label': label,
                        'srclang': isoLanguages.get_part1_or_part3(subtitle.language) if subtitle.language else 'und'}
                       for subtitle, label in zip(held.subtitles, _labels(held.subtitles, locale))]}


def _labels(subtitles, locale):
    """What the menu of the player calls each subtitle: its language, then its title where two would look the same"""
    names = isoLanguages.get_language_names(locale) or {}
    plain = [names.get(subtitle.language) or subtitle.title for subtitle in subtitles]
    result = []
    for position, (label, subtitle) in enumerate(zip(plain, subtitles), 1):
        if plain.count(label) > 1 and subtitle.title not in ('', label):
            label = '{} ({})'.format(label, subtitle.title)
        if not label or label in result:
            label = '{} {}'.format(label, position).strip()
        result.append(label)
    return result


def _charset(raw):
    """The character set of a text that isn't UTF-8. The start is enough to tell, and a large file takes minutes."""
    start = raw[:50000]
    words = re.sub(rb'<[^>]*>', b'', start)
    if b'\0' not in start and len(re.findall(rb'[A-Za-z]', words)) > len(re.findall(rb'[\x80-\xff]', words)):
        # the few accents of a text in French or Spanish tell chardet too little, which can take them for Russian
        return 'cp1252'
    return chardet.detect(start)['encoding'] or 'cp1252'


def _text(path):
    """A subtitle file as UTF-8, since many an .srt was saved in the character set of an old Windows"""
    with open(path, 'rb') as f:
        raw = f.read(MAX_SIZE)
    try:
        # unlike raw.decode(), this takes a large file that was cut in the middle of a letter
        return codecs.getincrementaldecoder('utf-8-sig')().decode(raw).encode()
    except UnicodeDecodeError:
        return raw.decode(_charset(raw), 'replace').encode()


def _convert(path, key):
    """One subtitle as WebVTT"""
    command = [os.getenv('FFMPEG_PATH', 'ffmpeg'), '-nostdin', '-loglevel', 'error', '-threads', '1']
    given = None
    if path.lower().endswith(SUBTITLE_FILES):
        given = _text(path)
        if given.startswith(b'WEBVTT'):
            return given
        command += ['-f', 'srt', '-i', 'pipe:0']
    else:
        command += media_cover.AS_VIDEO + ['-i', path, '-map', '0:' + key]
    return _run(command + ['-f', 'webvtt', '-fs', str(MAX_SIZE), 'pipe:1'], given)


def subtitle_file(video, key):
    """The file that holds the subtitle a page asks for, or None when the video has no such subtitle"""
    if any(key == subtitle.key for subtitle in content(video).subtitles):
        return os.path.join(os.path.dirname(video), key) if key.lower().endswith(SUBTITLE_FILES) else video
    return None


def etag(path):
    """Changes with the file, so a browser that has a subtitle is told to keep it until then"""
    return '-'.join('{:x}'.format(number) for number in _version(path))


def webvtt(path, key):
    """A subtitle as WebVTT, or None when it cannot be made"""
    return _texts.get((path, _version(path), key), lambda: _convert(path, key))
