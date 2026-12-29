import json
import math
import os
import re
import select
import sqlite3
import subprocess
import sys
from contextlib import closing
from tempfile import NamedTemporaryFile
from datetime import datetime
from flask_babel import get_locale, lazy_gettext as N_, gettext as _, LazyString
from datetime import timezone
from flask import g
from markupsafe import escape, Markup
from cps import app, config, db, isoLanguages, ub

from cps.constants import XKLB_DB_FILE, EXTENSIONS_VIDEO, LB_WRAPPER
from cps.file_helper import get_temp_dir
from cps.services.worker import STAT_FINISH_SUCCESS, STAT_FAIL, STAT_STARTED, STAT_WAITING, TaskMarkup
from cps.subproc_wrapper import process_open
from cps.tasks.process_task import ProcessTask
from .. import logger
from urllib.parse import urlsplit

log = logger.create()

SLOW_AFTER = 120  # seconds without a line from lb-wrapper
VIDEO_EXTENSIONS = tuple("." + ext for ext in EXTENSIONS_VIDEO)
DB_TIMEOUT = 30  # seconds to wait while another program holds the download database, as lb does
# Two-letter codes ISO 639-1 has replaced, which sites still send
REPLACED_LANGUAGE_CODES = {"iw": "he", "in": "id", "ji": "yi", "jw": "jv", "mo": "ro"}
# ISO 639-2's codes for no language, several, one without a code, or one not known
NO_LANGUAGE_CODES = ("zxx", "mul", "mis", "und")
# Where lb finds a copy of a video YouTube refuses, as in scripts/lb-wrapper
ARCHIVES = ("https://web.archive.org/", "https://ghostarchive.org/", "https://preservetube.com/")


def lb_wrapper_env():
    """In a virtual environment, put its bin folder first on PATH, so lb-wrapper
    uses the lb and yt-dlp installed with Calibre-Web from requirements.txt."""
    env = os.environ.copy()
    path = env.get("PATH") or os.defpath
    if sys.prefix != sys.base_prefix:
        path = os.pathsep.join([os.path.dirname(sys.executable), path])
    env["PATH"] = path
    return env


def find_downloaded_video(book_path):
    return next((os.path.join(book_path, name) for name in os.listdir(book_path)
                 if name.lower().endswith(VIDEO_EXTENSIONS)), None)


def book_id_in_path(path):
    """A book's folder ends with its id, and an edited title or author renames the rest of it"""
    book_id = re.search(r"\((\d+)\)$", os.path.dirname(path))
    return int(book_id.group(1)) if book_id else None


def format_duration(seconds):
    """Seconds as HH:MM:SS, with the hours counted past 24."""
    minutes, seconds = divmod(int(float(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


class VideoProgress:
    """How much of a video has come, from 0 to 1, read from lb-wrapper's lines. A picture and a sound that come apart are
    two files: yt-dlp gives the size of each before the first, then xklb says how much of each has come"""

    def __init__(self):
        self.done = 0
        self.shares = []  # what part of the video each file is
        self._expect_first_file()

    def _expect_first_file(self):
        self.file = -1
        self.whole = True  # the last line said 100 %
        self.bytes = math.inf  # what the last line said has come of its file

    def read(self, line):
        sizes = re.match(r"\[file sizes\] (\[.*\])$", line)
        if sizes:
            files = json.loads(sizes[1]) or [{}]  # none are listed when it is one file
            sizes = [file.get("filesize") for file in files]
            if not all(sizes):
                sizes = [file.get("tbr") or 128 for file in files]  # a sound often comes without its bitrate
            self.shares = [size / sum(sizes) for size in sizes]
            self._expect_first_file()
            return
        progress = re.match(r"downloading\s+([\d.]+)%.*\s(\d+|None) bytes$", line)
        if not progress or not self.shares:
            return
        part = float(progress[1]) / 100
        came = math.inf if progress[2] == "None" else int(progress[2])  # None: all of it was there already
        # Fewer bytes than before begin the next file once this one is whole. Until then its download began again
        if came == math.inf or self.whole and came < self.bytes:
            if self.file < 0:
                self.done = 0  # a new try counts again, from what is there already
            self.file = min(self.file + 1, len(self.shares) - 1)  # subtitles after the last file add nothing
        elif self.whole and part < 1:
            self.done = 0  # 100 % was a guess, of a file whose size the site does not give
        self.whole = part == 1
        self.bytes = came
        self.done = max(self.done, sum(self.shares[:self.file]) + self.shares[self.file] * part)


def read_video_record(record_file, media_url):
    """What the site reports about the video at this address, from the lines yt-dlp wrote to this file before and after
    each download (scripts/yt-dlp-record.conf). lb may have downloaded other videos too: every listed one whose address
    holds this one. A copy from a web archive says what YouTube itself did not. Empty when there is no line for the video."""
    video_record, copy_record = {}, {}
    for line in record_file:
        try:
            record = json.loads(line)
        except ValueError as error:
            log.warning("A line on a downloaded video can't be read: %s", error)
            continue
        address = record.get("original_url") or ""
        if address == media_url:
            video_record.update(record)
        # An archive's address ends with the video's id on YouTube, 11 characters
        elif address.startswith(ARCHIVES) and address[-11:] in media_url:
            copy_record.update(record, extractor_key="Youtube")
    return {**copy_record, **video_record}


def book_language(language):
    """A language as a site reports it ("fr", "en-US", "fre"), as the ISO 639-3 code a book takes, or "" """
    tag = str(language or "").lower().replace("_", "-").split("-")[0]
    code = isoLanguages.get_lang3(REPLACED_LANGUAGE_CODES.get(tag, tag))
    return code if code not in NO_LANGUAGE_CODES and isoLanguages.get(part3=code) else ""


def video_author(record):
    """Who published the video on its site, spelled as there, or "" where the site names nobody"""
    name = str(record.get("uploader") or record.get("channel") or record.get("uploader_id") or "")
    # For a page it has no name for, yt-dlp may give the address as the uploader
    if name.lower() == "unknown" or name.removeprefix("www.") == record.get("webpage_url_domain"):
        return ""
    # the full-width signs, since Calibre-Web shows a plain | as a comma and takes a plain & for the start of another author
    return name.replace("|", "\uff5c").replace("&", "\uff06")


def video_publisher(record):
    """The site by yt-dlp's name for it, such as "Youtube", or by its address where yt-dlp has no name for it"""
    site = record.get("extractor_key")
    if site and site not in ("Generic", "HTML5MediaEmbed"):
        return str(site)
    address = urlsplit("//{}".format(record.get("webpage_url_domain") or ""))
    return (address.hostname or "").removeprefix("www.")


def video_date(record):
    """The day the video came out, "20261201" in the record, as "2026-12-01", or "" """
    day = str(record.get("release_date") or record.get("upload_date") or "")
    return "{}-{}-{}".format(day[:4], day[4:6], day[6:]) if day else ""


def bring_waiting_back(conn):
    """Give the videos that waited while a request was listed their address again (_set_waiting_aside in metadata_extract.py)"""
    if not has_videos(conn) or not conn.execute("SELECT 1 FROM media WHERE path LIKE 'waiting:%'").fetchone():
        return
    # A video the request lists as well has a row of its own by now
    conn.execute("DELETE FROM media WHERE path LIKE 'waiting:%' AND substr(path, 9) IN (SELECT path FROM media)")
    conn.execute("UPDATE media SET path = substr(path, 9), webpath = substr(webpath, 9) WHERE path LIKE 'waiting:%'")
    conn.commit()


def bring_waiting_back_or_log(media_url):
    """The same before a download, which lb finds by its address, or after a listing that failed. A busy database or a full
    disk goes to the log, and the task keeps its own message"""
    if not os.path.isfile(XKLB_DB_FILE):
        return
    try:
        with closing(sqlite3.connect(XKLB_DB_FILE, timeout=DB_TIMEOUT)) as conn:
            bring_waiting_back(conn)
    except sqlite3.Error as db_error:
        log.error("The videos set aside could not be brought back for %s: %s", media_url, db_error)


def has_videos(conn):
    # xklb adds this column with the first video it lists
    return "webpath" in [column[1] for column in conn.execute("PRAGMA table_info(media)")]


class TaskDownload(ProcessTask):
    def __init__(self, task_message, media_url, current_user_name, shelf_id, duration, live_status, playlist=None):
        super(TaskDownload, self).__init__(task_message)
        self.message = task_message
        self.media_url = media_url
        self.media_url_link = url_link(media_url)
        self.current_user_name = current_user_name
        self.shelf_id = shelf_id
        self.playlist = playlist or [media_url]  # the addresses of all the videos of the request, in their order
        self.duration = format_duration(duration) if duration else "unknown"
        self.live_status = live_status
        self.start_time = self.end_time = datetime.now(timezone.utc)
        self.stat = STAT_WAITING
        self.progress = 0

    def _set_failure(self, message):
        self.error = message
        self.message = None

    def run(self, worker_thread):
        """Run the download task"""
        self.worker_thread = worker_thread
        self.end_time = datetime.now(timezone.utc)
        self.stat = STAT_STARTED
        self.progress = 0

        if self.media_url:
            bring_waiting_back_or_log(self.media_url)
            if self._already_in_library():
                self.end_time = datetime.now(timezone.utc)
                self.progress = 1.0
                self.stat = STAT_FINISH_SUCCESS
                return

            subprocess_args = [LB_WRAPPER, "dl", self.media_url]
            log.info("Subprocess args: %s", subprocess_args)

            record_file = NamedTemporaryFile("r", suffix=".json", dir=get_temp_dir())

            # Execute the download process using process_open
            try:
                # Nothing reads the script's error output here, and a pipe that fills up
                # would stop the script.
                p = process_open(subprocess_args, env={**lb_wrapper_env(), "VIDEO_RECORD": record_file.name}, serr=subprocess.DEVNULL, newlines=True,
                                 new_session=True)
                self.stop_on_cancel(p)

                downloading = Markup("Downloading {}...").format(self.media_url_link)
                if self.live_status == "was_live":
                    downloading += f" (formerly live video, length/duration {self.duration})"
                self.message = downloading
                progress = VideoProgress()
                rest = b""
                last_output = None  # lb-wrapper first updates yt-dlp, and says nothing meanwhile

                # lb-wrapper may try up to three times: read on until it ends
                while p.poll() is None:
                    self.end_time = datetime.now(timezone.utc)
                    if not select.select([p.stdout], [], [], 0.1)[0]:
                        if last_output and self.progress < 0.99 and (self.end_time - last_output).total_seconds() >= SLOW_AFTER:
                            self.message = Markup("{} is taking longer than expected. It could be a stuck download due to unavailable fragments (<a href='https://github.com/yt-dlp/yt-dlp/issues/2137' target='_blank'>yt-dlp/yt-dlp#2137</a>) and/or an error in xklb's media_check. Please wait as we keep trying. See <a href='https://github.com/iiab/calibre-web/pull/223' target='_blank'>#223</a> for more info.").format(self.media_url_link)
                        continue
                    # All there is, since readline() would keep the lines after the first from select()
                    output = os.read(p.stdout.fileno(), 65536)
                    if not output:
                        break
                    last_output = self.end_time
                    self.message = downloading
                    *lines, rest = (rest + output).split(b"\n")
                    for line in lines:
                        progress.read(line.decode(errors="replace"))
                    # 2024-01-10: 99% (a bit arbitrary) is explained here...
                    # https://github.com/iiab/calibre-web/pull/88#issuecomment-1885916421
                    self.progress = min(0.99, progress.done)
                    if not progress.done and 1e6 <= progress.bytes < math.inf:  # of an unknown size
                        self.message = downloading + f" {progress.bytes // 1000000} MB so far"
                p.wait()
                self.refuse_cancel()  # from here on the video goes into the library
                self.message = downloading
                if self.was_cancelled():
                    return

                # Database operations
                with sqlite3.connect(XKLB_DB_FILE, timeout=DB_TIMEOUT) as conn:
                    try:
                        requested_file_row = conn.execute(
                            "SELECT path FROM media WHERE webpath = ? AND path NOT LIKE 'http%'",
                            (self.media_url,),
                        ).fetchone()
                        requested_file = requested_file_row[0] if requested_file_row else None

                        # Abort if there is not a path
                        if not requested_file or not os.path.isfile(requested_file):
                            log.info("No path found in the database")
                            error = conn.execute(
                                "SELECT error, webpath FROM media WHERE webpath = ?",
                                (self.media_url,),
                            ).fetchone()
                            # lb may take what yt-dlp says about the record for a part of the error
                            reason = re.sub(r"(?m)^\[info\] Writing .*\n?", "", error[0] or "").strip() if error else ""
                            if reason:
                                log.error("[xklb] An error occurred while trying to download %s: %s", error[1], reason)
                                self._set_failure(f"{error[1]} failed to download: {reason}")
                            else:
                                log.error("%s failed to download: No path or error found in the database (likely the video failed due to unavailable fragments?)", self.media_url)
                                self._set_failure(Markup("{} failed to download: No downloaded file was recorded in the database.").format(self.media_url_link))
                            media_row = conn.execute(
                                "SELECT id FROM media WHERE webpath = ?",
                                (self.media_url,),
                            ).fetchone()
                            if media_row:
                                conn.execute("DELETE FROM media WHERE id = ?", (media_row[0],))
                            return
                    except sqlite3.Error as db_error:
                        log.error("An error occurred while trying to connect to the database: %s", db_error)
                        self._set_failure(Markup("{} failed to download: {}").format(self.media_url_link, db_error))
                        return

                    self.message = self.message + "\n" + f"Almost done..."
                    video_record = read_video_record(record_file, self.media_url)
                    # The downloaded files can be in another language than the video: a dubbed one
                    language = (book_language(video_record.get("language"))
                                or book_language(video_record.get("video_language")))
                    reported = {"author": video_author(video_record), "publisher": video_publisher(video_record),
                                "pubdate": video_date(video_record)} if video_record else {}
                    book_id, book_title, new_video_path, filed_under = self._add_to_library(requested_file, languages=language, **reported)
                    self.message = book_message("Successfully downloaded {} to", self.media_url_link, book_id, book_title, filed_under)
                    new_video_path = find_downloaded_video(new_video_path)
                    if not new_video_path:
                        self._set_failure(Markup("{} failed to download: Calibre-Web did not receive a video file.").format(self.media_url_link))
                        return
                    # 2024-02-17: Dedup Design Evolving... https://github.com/iiab/calibre-web/pull/125
                    # The size too, since lb can note it before it adds the subtitles, and _downloaded_book compares it
                    conn.execute("UPDATE media SET path = ?, size = ? WHERE webpath = ?",
                                 (new_video_path, os.path.getsize(new_video_path), self.media_url))
                    conn.execute("UPDATE media SET webpath = ? WHERE path = ?", (f"{self.media_url}&timestamp={int(datetime.now().timestamp())}", new_video_path))
                    self.progress = 1.0

                conn.close()

            except Exception as e:
                log.error("An error occurred during the subprocess execution: %s", e)
                try:
                    error = self.read_error_from_database()
                except sqlite3.Error as db_error:
                    error = db_error
                self._set_failure(Markup("{} failed to download: {}").format(self.media_url_link, error or e))

            finally:
                record_file.close()  # deletes it
                self.end_time = datetime.now(timezone.utc)
                if self.progress == 1.0:
                    self.stat = STAT_FINISH_SUCCESS
                    log.info("Download task for %s completed successfully", self.media_url)
                else:
                    self.stat = STAT_FAIL

        else:
            log.info("No media URL provided - skipping download task")

    def _already_in_library(self):
        """Link the book of a video downloaded earlier, on the playlist's shelf too, while the library holds its file"""
        book = None
        try:
            with closing(sqlite3.connect(XKLB_DB_FILE, timeout=DB_TIMEOUT)) as conn:
                book = self._downloaded_book(conn)
                if book:
                    conn.execute("DELETE FROM media WHERE path = ?", (self.media_url,))  # listed for this request
                    conn.commit()
        except Exception as e:
            # A row that could not be deleted is forgotten by the next listing, so a book that was found still counts
            log.error("The download database failed while %s was looked for in the library: %s", self.media_url, e)
        if book is None:
            return False
        ub_session = ub.init_db_thread()
        try:
            self._add_to_shelf(ub_session, book[0])
        finally:
            ub_session.close()
        self.message = book_message("{} is already in the library as", self.media_url_link, *book)
        log.info("%s is already in the library as book %s", self.media_url, book[0])
        return True

    def _downloaded_book(self, conn):
        """The id, title and languages of the book that holds this video's file, by the row an earlier download left"""
        rows = conn.execute(
            "SELECT path, size FROM media WHERE instr(webpath, ? || '&timestamp=') = 1 AND path NOT LIKE 'http%' ORDER BY id DESC",
            (self.media_url,),
        ).fetchall()
        with app.app_context():
            for path, size in rows:
                book_id = book_id_in_path(path)
                book = db.CalibreDB(app).get_book(book_id) if book_id else None
                for data in book.data if book else ():
                    file = os.path.join(config.config_calibre_dir, book.path, f"{data.name}.{data.format.lower()}")
                    if os.path.isfile(file) and os.path.getsize(file) == size:
                        return book.id, book.title, [language.lang_code for language in book.languages]
        return None

    def _places_in_playlist(self):
        """The place in the playlist of each book that holds one of its videos, by the rows their downloads left"""
        try:
            with closing(sqlite3.connect(XKLB_DB_FILE, timeout=DB_TIMEOUT)) as conn:
                rows = conn.execute("SELECT path, webpath FROM media WHERE webpath LIKE '%&timestamp=%' AND path NOT LIKE 'http%'").fetchall()
        except sqlite3.Error as db_error:
            log.error("The order of the playlist of %s is not known: %s", self.media_url, db_error)
            return {}
        places = {url: place for place, url in enumerate(self.playlist)}
        downloaded = [(path, webpath.rpartition("&timestamp=")[0]) for path, webpath in rows]
        return {book_id_in_path(path): places[url] for path, url in downloaded if url in places}

    def _add_to_shelf(self, ub_session, book_id):
        """Add the book to the playlist's shelf, unless it is there already"""
        if self.shelf_id is None:
            return
        # The book is in the library by now: a shelf that is gone or busy does not undo the download
        try:
            places = self._places_in_playlist()
            shelf = ub_session.query(ub.Shelf).filter(ub.Shelf.id == self.shelf_id).one()
            on_shelf = ub_session.query(ub.BookShelf).filter(ub.BookShelf.shelf == shelf.id).order_by(ub.BookShelf.order, ub.BookShelf.id).all()
            if book_id in [row.book_id for row in on_shelf]:
                return
            # What is on the shelf keeps its order, which people can change. A video goes right after the nearest one
            # before it in the playlist that is on the shelf, else right before the nearest one after it, else at the
            # end. The order of a playlist over the limit is the one it is downloaded in, most views per day first.
            own_place = self.playlist.index(self.media_url)
            found = [(places[row.book_id], index) for index, row in enumerate(on_shelf) if row.book_id in places]
            before = [place for place in found if place[0] < own_place]
            after = [place for place in found if place[0] > own_place]
            index = max(before)[1] + 1 if before else min(after)[1] if after else len(on_shelf)
            order = (on_shelf[index - 1].order or 0) + 1 if index else 1
            shelf.books.append(ub.BookShelf(shelf=shelf.id, book_id=book_id, order=order))
            for next_order, row in enumerate(on_shelf[index:], order + 1):
                row.order = next_order
            shelf.last_modified = datetime.now(timezone.utc)
            ub_session.commit()
        except Exception as e:
            ub_session.rollback()
            log.error("Book %s was not added to shelf %s: %s", book_id, self.shelf_id, e)

    def _add_to_library(self, requested_file, **reported):
        """Add the downloaded file to the library, and to the playlist's shelf, as the user who asked for it"""
        from cps.editbooks import move_mediafile  # editbooks imports this module
        ub_session = ub.init_db_thread()
        try:
            user = task_user(ub_session, self.current_user_name)
            with app.test_request_context():
                g._login_user = user  # the upload code reads current_user
                g.media_task = True
                book_id, book_title, book_path, filed_under = move_mediafile(requested_file, **reported)
            self._add_to_shelf(ub_session, book_id)
        finally:
            ub_session.close()
        return book_id, book_title, book_path, filed_under

    def read_error_from_database(self):
        """Read the error from the database"""
        with sqlite3.connect(XKLB_DB_FILE, timeout=DB_TIMEOUT) as conn:
            error_row = conn.execute(
                "SELECT error FROM media WHERE webpath = ?",
                (self.media_url,),
            ).fetchone()
        conn.close()
        return error_row[0] if error_row else None

    @property
    def name(self):
        return N_("Download")

    def __str__(self):
        return f"Download task for {self.media_url}"


def url_link(url):
    """The address as a link that opens in a new tab, or as text when it is not a web address"""
    if re.match(r"https?://", url, re.IGNORECASE):
        return Markup('<a href="{0}" target="_blank">{0}</a>').format(url)
    return escape(url)


def book_message(text, media_url_link, book_id, book_title, languages):
    """What the Tasks page says of a video in the library. It names the language of the book, in the words of whoever reads
    it, since a user who shows only books in another one doesn't find it"""
    def message():
        names = isoLanguages.get_language_names(get_locale())
        filed_under = ", ".join(names.get(code, code) for code in languages) or _("None")
        # A link relative to the Tasks page, which sits at the top of Calibre-Web's address
        return Markup(text + ' <br><br><a href="book/{}">{}</a><br>{}').format(
            media_url_link, book_id, book_title, _("Language: %(name)s", name=filed_under))
    return TaskMarkup(LazyString(message))


def guest_user(ub_session):
    from cps.constants import ROLE_ANONYMOUS
    return ub_session.query(ub.User).filter(ub.User.role.op('&')(ROLE_ANONYMOUS) == ROLE_ANONYMOUS).first()


def task_user(ub_session, user_name):
    """The user who asked for the task, or Guest if that account was renamed or deleted since"""
    return ub_session.query(ub.User).filter(ub.User.name == user_name).first() or guest_user(ub_session)
