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


"""Covers of videos and pictures that were stored as they came.

A library filled before covers were made as small JPEGs holds cover.jpg files in other formats
(WebP thumbnails, PNG, GIF and SVG pictures), photos copied whole as their own cover, and videos
whose cover was never written. When Calibre-Web starts, this task goes through the items that
hold video or picture files and nothing else, and puts each of those covers right. Any other
JPEG cover is left as it is, whatever its size: it may be one somebody chose. An item's record
changes in one way, the date of its last change when its cover was written, and a cover that
cannot be made is tried again at the next start.
"""

import filecmp
import os
import threading
from datetime import datetime, timezone

from flask_babel import lazy_gettext as N_
from sqlalchemy import func

from cps import app, config, constants, db, helper, logger, media_cover
from cps.services.worker import CalibreTask, WorkerThread, STAT_CANCELLED, STAT_ENDED

log = logger.create()

KINDS = constants.EXTENSIONS_VIDEO | constants.EXTENSIONS_IMAGE


def jpeg_height(file_path):
    """How many pixels high a JPEG file says its picture is: None when the file is no JPEG, 0 when it
    is one and its height cannot be read"""
    try:
        with open(file_path, 'rb') as f:
            if f.read(3) != b'\xff\xd8\xff':
                return None
            f.seek(2)
            for _ in range(1000):
                if f.read(1) != b'\xff':
                    break
                marker = f.read(1)
                if marker == b'\xff':
                    # a filling byte: the mark of the block comes after it
                    f.seek(-1, os.SEEK_CUR)
                    continue
                if not marker or marker[0] in (0xd9, 0xda):
                    # the end of the file, or the picture's own data: no size came first
                    break
                if marker[0] == 0x01 or 0xd0 <= marker[0] <= 0xd8:
                    continue
                length = int.from_bytes(f.read(2), 'big')
                if 0xc0 <= marker[0] <= 0xcf and marker[0] not in (0xc4, 0xc8, 0xcc):
                    frame = f.read(3)
                    return int.from_bytes(frame[1:3], 'big') if len(frame) == 3 else 0
                f.seek(length - 2, os.SEEK_CUR)
            return 0
    except OSError:
        return None


def files_of(book, folder, kinds):
    """The files of an item that are of these kinds, and are there"""
    paths = [os.path.join(folder, '{}.{}'.format(data.name, data.format.lower()))
             for data in book.data if data.format.lower() in kinds]
    return [path for path in paths if os.path.isfile(path)]


def copy_of(cover, pictures):
    """Whether the cover is one of these pictures, byte for byte"""
    return any(os.path.getsize(picture) == os.path.getsize(cover) and filecmp.cmp(picture, cover, shallow=False)
               for picture in pictures)


def to_convert(cover, pictures):
    """Whether a stored cover is in another format than JPEG, or is one of the item's own pictures
    copied whole, and higher than a cover is made. A JPEG that does not say its height is left alone."""
    height = jpeg_height(cover)
    return height is None or (height > media_cover.MAX_HEIGHT and copy_of(cover, pictures))


def put_right(book, folder, ready=lambda: None):
    """Put the cover of one item right. ready() is called just before its file is written. Returns whether
    the item changed."""
    cover = os.path.join(folder, 'cover.jpg')
    if not book.has_cover:
        return False
    # what a pass that was cut short may have left beside the cover
    left = media_cover.cover_path(cover)
    if os.path.lexists(left):
        os.remove(left)
    pictures = files_of(book, folder, constants.EXTENSIONS_IMAGE)
    if os.path.isfile(cover):
        if not to_convert(cover, pictures):
            return False
        reason = media_cover.convert(cover, cover, ready)
        if reason is not None:
            # a format this FFmpeg does not read may still be one a browser shows: the cover stays
            log.debug('The cover %s stays as it is: %s', cover, reason)
        return reason is None
    # the item says it has a cover and the file is missing: one is made from its video, else its picture
    sources = [(media_cover.frame, video) for video in files_of(book, folder, constants.EXTENSIONS_VIDEO)]
    sources += [(media_cover.convert, picture) for picture in pictures]
    # no picture this time (sound alone, a busy machine, files that are not there): the item stays as it is
    # (nor is a cover replaced that somebody gave the item in the meantime)
    return any(not os.path.lexists(cover) and make(source, cover, ready) is None for make, source in sources)


def items(session, after=0):
    """The ids of the items that say they have a cover and hold video or picture files, and nothing else,
    from the one that follows this id"""
    another_kind = ~func.lower(db.Data.format).in_(KINDS)
    query = session.query(db.Books.id).filter(db.Books.id > after).filter(db.Books.has_cover == 1) \
        .filter(db.Books.data.any()).filter(~db.Books.data.any(another_kind)).order_by(db.Books.id)
    return [row[0] for row in query]


def convert_library(session, library, stopped=lambda: False, progress=lambda share: None, after=0,
                    reached=lambda book_id: None):
    """Go through the library, from the item that follows the id after. Returns the ids of the items that
    changed."""
    changed = []
    ids = items(session, after)
    for position, book_id in enumerate(ids):
        if stopped():
            break
        try:
            # read when its turn comes: the item may have been renamed or deleted since the pass began
            book = session.query(db.Books).filter(db.Books.id == book_id).first()

            def date():
                # a new address for the cover, saved before the cover is written: a library that is locked or
                # read-only keeps both as they were, and an item cut short here is gone through again
                book.last_modified = datetime.now(timezone.utc)
                session.commit()
            if book is not None and put_right(book, os.path.join(library, book.path), date):
                changed.append(book_id)
        except Exception as ex:
            session.rollback()
            log.warning('The cover of item %s stays as it is: %s', book_id, ex)
        reached(book_id)
        progress((position + 1) / len(ids))
    return changed


class TaskConvertCovers(CalibreTask):
    def __init__(self, task_message=N_('Convert the covers of videos and pictures'), after=0):
        super(TaskConvertCovers, self).__init__(task_message)
        self.reached = after    # the id of the last item gone through
        self.changed = []
        self.gives_way = False

    def run(self, worker_thread):
        try:
            # without FFmpeg nothing can be made, and nothing is concluded about any item
            if not config.config_use_google_drive and media_cover.available():
                with app.app_context():
                    calibre_db = db.CalibreDB(app)
                    if calibre_db.session:
                        calibre_db.create_functions(config)
                        self.changed = convert_library(calibre_db.session, config.get_book_path(),
                                                       self.stopped, self.set_progress, self.reached, self.set_reached)
                if self.changed:
                    log.info('The covers of %s videos and pictures were put right', len(self.changed))
                    if config.schedule_generate_book_covers:
                        # one task makes the resized copies again of every cover older than its item's new date
                        helper.update_thumbnail_cache()
        except Exception as ex:
            log.error('The covers of videos and pictures could not be gone through: %s', ex)
            self._handleError(str(ex))
            return
        if self.stat not in (STAT_CANCELLED, STAT_ENDED):
            self._handleSuccess()
            if self.gives_way:
                # the rest comes after the tasks that wait
                WorkerThread.add(None, TaskConvertCovers(after=self.reached), hidden=True)

    def stopped(self):
        """Cancelled, ended, another task waits, or Calibre-Web is closing: the pass ends with the item in hand"""
        self.gives_way = not WorkerThread.get_instance().queue.empty()
        return self.gives_way or self.stat in (STAT_CANCELLED, STAT_ENDED) or not threading.main_thread().is_alive()

    def set_reached(self, book_id):
        self.reached = book_id

    def set_progress(self, share):
        self.progress = share

    @property
    def name(self):
        return N_('Convert covers')

    def __str__(self):
        return 'Convert the covers of videos and pictures'

    @property
    def is_cancellable(self):
        return True
