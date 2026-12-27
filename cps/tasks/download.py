import json
import os
import re
import select
import sqlite3
import sys
from tempfile import NamedTemporaryFile
from datetime import datetime
from flask_babel import lazy_gettext as N_, gettext as _
from datetime import timezone
from flask import g
from markupsafe import escape, Markup
from sqlalchemy import func
from cps import app, isoLanguages, ub

from cps.constants import XKLB_DB_FILE, EXTENSIONS_VIDEO, LB_WRAPPER
from cps.file_helper import get_temp_dir
from cps.services.worker import CalibreTask, STAT_FINISH_SUCCESS, STAT_FAIL, STAT_STARTED, STAT_WAITING
from cps.subproc_wrapper import process_open
from .. import logger
from time import sleep
from urllib.parse import urlsplit

log = logger.create()

VIDEO_EXTENSIONS = tuple("." + ext for ext in EXTENSIONS_VIDEO)
# Two-letter codes ISO 639-1 has replaced, which sites still send
REPLACED_LANGUAGE_CODES = {"iw": "he", "in": "id", "ji": "yi", "jw": "jv", "mo": "ro"}
# ISO 639-2's codes for no language, several, one without a code, or one not known
NO_LANGUAGE_CODES = ("zxx", "mul", "mis", "und")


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


def format_duration(seconds):
    """Seconds as HH:MM:SS, with the hours counted past 24."""
    minutes, seconds = divmod(int(float(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def read_video_record(record_file, media_url):
    """What the site reports about the video at this address, from the lines yt-dlp wrote to this file before and after
    each download (scripts/yt-dlp-record.conf). lb may have downloaded other videos too: every listed one whose address
    holds this one. Empty when there is no line for the video."""
    video_record = {}
    for line in record_file:
        try:
            record = json.loads(line)
        except ValueError as error:
            log.warning("A line on a downloaded video can't be read: %s", error)
            continue
        if record.get("original_url") == media_url:
            video_record.update(record)
    return video_record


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
    return name.replace("|", "\uff5c")  # the full-width one, since Calibre-Web shows a plain one as a comma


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


class TaskDownload(CalibreTask):
    def __init__(self, task_message, media_url, current_user_name, shelf_id, duration, live_status):
        super(TaskDownload, self).__init__(task_message)
        self.message = task_message
        self.media_url = media_url
        self.media_url_link = url_link(media_url)
        self.current_user_name = current_user_name
        self.shelf_id = shelf_id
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
            subprocess_args = [LB_WRAPPER, "dl", self.media_url]
            log.info("Subprocess args: %s", subprocess_args)

            record_file = NamedTemporaryFile("r", suffix=".json", dir=get_temp_dir())

            # Execute the download process using process_open
            try:
                p = process_open(subprocess_args, env={**lb_wrapper_env(), "VIDEO_RECORD": record_file.name}, newlines=True)

                # Define the patterns for the subprocess output
                # Equivalent Regex's: https://github.com/iiab/calibre-web/blob/8684ffb491244e15ab927dfb390114240e483eb3/scripts/lb-wrapper#L59-L60
                pattern_progress = r"^downloading"
                pattern_success = r"\[{}\]:".format(self.media_url)

                complete_progress_cycle = 0

                last_progress_time = datetime.now(timezone.utc)
                timeout = 120  # seconds

                self.message = Markup("Downloading {}...").format(self.media_url_link)
                if self.live_status == "was_live":
                    self.message += f" (formerly live video, length/duration {self.duration})"
                while p.poll() is None:
                    self.end_time = datetime.now(timezone.utc)
                    # Check if there's data available to read
                    rlist, _, _ = select.select([p.stdout], [], [], 0.1)
                    if rlist:
                        line = p.stdout.readline()
                        if line:
                            if re.search(pattern_success, line) or complete_progress_cycle == 4:
                                # 2024-01-10: 99% (a bit arbitrary) is explained here...
                                # https://github.com/iiab/calibre-web/pull/88#issuecomment-1885916421
                                self.progress = 0.99
                                break
                            elif re.search(pattern_progress, line):
                                percentage = int(re.search(r'\d+', line).group())
                                if percentage < 100:
                                    self.progress = min(0.99, (complete_progress_cycle + (percentage / 100)) / 4)
                                if percentage == 100:
                                    complete_progress_cycle += 1
                                    last_progress_time = datetime.now(timezone.utc)
                    else:
                        elapsed_time = (datetime.now(timezone.utc) - last_progress_time).total_seconds()
                        if elapsed_time >= timeout:
                            self.message = Markup("{} is taking longer than expected. It could be a stuck download due to unavailable fragments (<a href='https://github.com/yt-dlp/yt-dlp/issues/2137' target='_blank'>yt-dlp/yt-dlp#2137</a>) and/or an error in xklb's media_check. Please wait as we keep trying. See <a href='https://github.com/iiab/calibre-web/pull/223' target='_blank'>#223</a> for more info.").format(self.media_url_link)
                    sleep(0.1)

                p.wait()

                # Database operations
                with sqlite3.connect(XKLB_DB_FILE) as conn:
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
                                conn.execute("DELETE FROM captions WHERE media_id = ?", (media_row[0],))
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
                    book_id, book_title, new_video_path = self._add_to_library(requested_file, languages=language, **reported)
                    # A link relative to the Tasks page, which sits at the top of Calibre-Web's address
                    file_downloaded = Markup('<a href="book/{}">{}</a>').format(book_id, book_title)
                    self.message = Markup("Successfully downloaded {} to <br><br>{}").format(self.media_url_link, file_downloaded)
                    new_video_path = find_downloaded_video(new_video_path)
                    if not new_video_path:
                        self._set_failure(Markup("{} failed to download: Calibre-Web did not receive a video file.").format(self.media_url_link))
                        return
                    # 2024-02-17: Dedup Design Evolving... https://github.com/iiab/calibre-web/pull/125
                    conn.execute("UPDATE media SET path = ? WHERE webpath = ?", (new_video_path, self.media_url))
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

    def _add_to_library(self, requested_file, **reported):
        """Add the downloaded file to the library, and to the playlist's shelf, as the user who asked for it"""
        from cps.editbooks import move_mediafile  # editbooks imports this module
        ub_session = ub.init_db_thread()
        try:
            user = task_user(ub_session, self.current_user_name)
            with app.test_request_context():
                g._login_user = user  # the upload code reads current_user
                g.media_task = True
                book_id, book_title, book_path = move_mediafile(requested_file, **reported)
            if self.shelf_id is not None:
                # The book is in the library by now: a shelf that is gone or busy does not undo the download
                try:
                    shelf = ub_session.query(ub.Shelf).filter(ub.Shelf.id == self.shelf_id).one()
                    max_order = ub_session.query(func.max(ub.BookShelf.order)).filter(ub.BookShelf.shelf == shelf.id).scalar()
                    shelf.books.append(ub.BookShelf(shelf=shelf.id, book_id=book_id, order=(max_order or 0) + 1))
                    shelf.last_modified = datetime.now(timezone.utc)
                    ub_session.commit()
                except Exception as e:
                    ub_session.rollback()
                    log.error("Book %s was not added to shelf %s: %s", book_id, self.shelf_id, e)
        finally:
            ub_session.close()
        return book_id, book_title, book_path

    def read_error_from_database(self):
        """Read the error from the database"""
        with sqlite3.connect(XKLB_DB_FILE) as conn:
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

    @property
    def is_cancellable(self):
        return True


def url_link(url):
    """The address as a link that opens in a new tab, or as text when it is not a web address"""
    if re.match(r"https?://", url, re.IGNORECASE):
        return Markup('<a href="{0}" target="_blank">{0}</a>').format(url)
    return escape(url)


def guest_user(ub_session):
    from cps.constants import ROLE_ANONYMOUS
    return ub_session.query(ub.User).filter(ub.User.role.op('&')(ROLE_ANONYMOUS) == ROLE_ANONYMOUS).first()


def task_user(ub_session, user_name):
    """The user who asked for the task, or Guest if that account was renamed or deleted since"""
    return ub_session.query(ub.User).filter(ub.User.name == user_name).first() or guest_user(ub_session)
