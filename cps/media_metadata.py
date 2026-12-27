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


"""What Calibre-Web records for an uploaded video or picture: its title, author, dates, description and cover."""

import datetime
import os
from contextlib import closing
import sqlite3
from markupsafe import Markup

from . import logger, media_cover
from .constants import BookMeta, XKLB_DB_FILE

log = logger.create()


def video_metadata(tmp_file_path, original_file_name, original_file_extension, no_cover=False):
    upload_name = original_file_name + original_file_extension
    if '[' in original_file_name and ']' in original_file_name:
        video_id = original_file_name.split('[')[-1].split(']')[0]
        video_url = None
        if os.path.isfile(XKLB_DB_FILE):
            with closing(sqlite3.connect(XKLB_DB_FILE)) as conn:
                conn.row_factory = sqlite3.Row
                c = conn.cursor()
                # 2024-02-17: Dedup Design Evolving... https://github.com/iiab/calibre-web/pull/125
                c.execute("SELECT * FROM media WHERE extractor_id=? AND path LIKE ?", (video_id, f'%{original_file_name}%'))
                row = c.fetchone()
                if row is not None:
                    video_url = row['webpath']
                    title = row['title']
                    # lb-wrapper's folders: the site, then who published the video there, if the site says so
                    folders = row['path'].partition('/calibre-web/')[2].replace('_', ' ').split('/')[:-1]
                    publisher, author = folders[:2] if len(folders) > 1 else ('', 'Unknown')
                    # example of time_uploaded: 1696464000
                    pubdate = row['time_uploaded']
                    pubdate = datetime.datetime.fromtimestamp(pubdate).strftime('%Y-%m-%d %H:%M:%S') if pubdate else ''
                    # find cover file
                    video_stem = os.path.splitext(os.path.basename(row['path']))[0]
                    cover_file_path = None
                    thumbnail_dir = os.path.dirname(row['path'])
                    if os.path.isdir(thumbnail_dir):
                        for file in os.listdir(thumbnail_dir):
                            # 2024-05-30: YouTube (via yt_dlp and xklb) delivers WebP thumbnails by default, and occasionally also JPG thumbnails.
                            # Vimeo seems to deliver JPG thumbnails every time.
                            # FYI yt_dlp uses YouTube and Vimeo "extractors" -- among ~1810 websites it can scrape:
                            # https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md
                            # https://github.com/yt-dlp/yt-dlp/tree/master/yt_dlp/extractor
                            if file.lower().endswith(('.webp', '.jpg', '.png', '.gif')) and os.path.splitext(file)[0] == video_stem:
                                cover_file_path = os.path.join(thumbnail_dir, file)
                                break
                    c.execute("SELECT * FROM captions WHERE media_id=?", (row['id'],))
                    row = c.fetchone()
                    # The address goes between single quotes, and saving the book turns an escaped quote back into a plain one
                    video_link = Markup("<a href='{0}' target='_blank'>{1}</a>").format(video_url.replace("'", "%27"), video_url)
                    description = f"{row['text']}<br><br>Original Internet URL: {video_link}" if row is not None else ''
                    # FFmpeg may take a while: the reading of the download database ends first
                    c.close()
                    if no_cover:
                        cover_file_path = None
                    elif cover_file_path is None:
                        log.warning('Cannot find thumbnail file, using a frame from the video')
                        cover_file_path = media_cover.for_video(tmp_file_path, upload_name)
                    else:
                        cover_file_path = media_cover.for_thumbnail(cover_file_path, tmp_file_path)
                    meta = BookMeta(
                        file_path=tmp_file_path,
                        extension=original_file_extension,
                        title=title,
                        author=author,
                        cover=cover_file_path,
                        description=description,
                        tags='',
                        series="",
                        series_id="",
                        languages="",
                        publisher=publisher,
                        pubdate=pubdate,
                        identifiers=[])
                    return meta
        else:
            log.warning('Cannot find the xklb database, using default metadata')
    return image_metadata(tmp_file_path, original_file_name, original_file_extension,
                          None if no_cover else media_cover.for_video(tmp_file_path, upload_name))


def image_metadata(tmp_file_path, original_file_name, original_file_extension, cover):
    meta = BookMeta(
        file_path=tmp_file_path,
        extension=original_file_extension,
        title=original_file_name,
        author='Unknown',
        cover=cover,
        description='',
        tags='',
        series="",
        series_id="",
        languages="",
        publisher="",
        pubdate="",
        identifiers=[])
    return meta
