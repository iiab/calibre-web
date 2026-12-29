import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from subprocess import STDOUT
from flask_babel import lazy_gettext as N_, gettext as _
from markupsafe import Markup
from cps import ub
from cps.tasks.download import url_link, guest_user

from cps.constants import XKLB_DB_FILE, MAX_VIDEOS_PER_DOWNLOAD, LB_WRAPPER
from cps.services.worker import WorkerThread
from cps.tasks.download import DB_TIMEOUT, TaskDownload, bring_waiting_back, bring_waiting_back_or_log, has_videos, lb_wrapper_env
from cps.services.worker import STAT_FINISH_SUCCESS, STAT_FAIL, STAT_STARTED, STAT_WAITING
from cps.tasks.download import format_duration
from cps.subproc_wrapper import process_open
from cps.tasks.process_task import ProcessTask
from .. import logger

log = logger.create()

SHORTS = "https://www.youtube.com/shorts/"


class TaskMetadataExtract(ProcessTask):
    def __init__(self, task_message, media_url, current_user_name):
        super(TaskMetadataExtract, self).__init__(task_message)
        self.message = task_message
        self.media_url = self._format_media_url(media_url)
        self.media_url_link = url_link(self.media_url)
        self.is_playlist = None
        self.current_user_name = current_user_name
        self.start_time = self.end_time = datetime.now(timezone.utc)
        self.stat = STAT_WAITING
        self.progress = 0
        self.columns = None
        self.shelf_title = None
        self.shelf_id = None
        self.unavailable = []
        self.shorts = set()
        self.left_out = {}  # how many videos and how many Shorts are over the limit
        self.extractor_error = None
        self.downloads = []

    def _format_media_url(self, media_url):
        return media_url.split("&")[0] if "&" in media_url else media_url

    def _set_failure(self, message):
        self.error = message
        self.message = None

    def _execute_subprocess(self, subprocess_args):
        try:
            # Both outputs come through one pipe, read to its end: lb-wrapper stops at a pipe that is full
            with process_open(subprocess_args, env=lb_wrapper_env(), serr=STDOUT, new_session=True) as p:
                self.stop_on_cancel(p)
                p.stdout.reconfigure(errors="replace")  # the two can cut each other's long lines inside a character
                for line in p.stdout:
                    if "[download] Downloading playlist:" in line:
                        self.is_playlist = True
                        # A channel is named first, then each of its tabs
                        self.shelf_title = self.shelf_title or line.split("Downloading playlist: ")[1].strip()
                    elif not self.extractor_error:
                        match = re.search(r"ERROR:\s+(?:\[[^]]+\]\s+)?(?:[^:]+:\s+)?(?P<message>.+)$", line)
                        if match:
                            self.extractor_error = match.group("message").strip()
            if self.was_cancelled():
                return None
            if p.returncode != 0:
                error = self.extractor_error or f"process exited with status {p.returncode}"
                self._set_failure(Markup("{} failed: {}").format(self.media_url_link, error))
                return None
            self.message = self.media_url_link + "..."
            return p
        except Exception as e:
            log.error("An error occurred during subprocess execution: %s", e)
            self._set_failure(Markup("{} failed: {}").format(self.media_url_link, e))
            return None

    def _give_shorts_a_video_address(self, conn):
        """A channel and a playlist of Shorts list each Short at youtube.com/shorts/ID, without its length, views and day.
        A Short asked for by itself, or in a playlist with other videos, comes at watch?v=ID like any video. With that
        address for all, a Short that is in the library already isn't downloaded again"""
        shorts = conn.execute("SELECT id, path FROM media WHERE path LIKE ? || '%'", (SHORTS,)).fetchall()
        for media_id, path in shorts:
            address = "https://www.youtube.com/watch?v=" + path[len(SHORTS):]
            self.shorts.add(address)
            if conn.execute("SELECT 1 FROM media WHERE path = ?", (address,)).fetchone():
                conn.execute("DELETE FROM media WHERE id = ?", (media_id,))
            else:
                conn.execute("UPDATE media SET path = ?, webpath = ? WHERE id = ?", (address, address, media_id))
        conn.commit()

    def _set_waiting_aside(self):
        """Leave no video still to download on the list, so that it holds this request's own videos after the listing,
        in their order. Those that downloads of other requests wait for are renamed until _bring_waiting_back, and the
        rest is forgotten: videos over the limit, live, failed, cancelled, or cut off by a restart"""
        if not os.path.isfile(XKLB_DB_FILE):
            return
        waiting = [(item.task.media_url,) for item in self.worker_thread.tasks
                   if isinstance(item.task, TaskDownload) and item.task.stat == STAT_WAITING]
        with closing(sqlite3.connect(XKLB_DB_FILE, timeout=DB_TIMEOUT)) as conn:
            bring_waiting_back(conn)  # if the last request could not
            if has_videos(conn):
                conn.executemany("UPDATE media SET path = 'waiting:' || path, webpath = 'waiting:' || webpath WHERE path = ?", waiting)
                conn.execute("DELETE FROM media WHERE path LIKE 'http%'")
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'captions'").fetchone():
                    # Before the listing, which can give a new video the id of a forgotten one
                    conn.execute("DELETE FROM captions WHERE media_id NOT IN (SELECT id FROM media)")
                conn.commit()

    def _bring_waiting_back(self, conn):
        """Each download does this too when it starts, so what goes wrong here goes to the log"""
        try:
            bring_waiting_back(conn)
        except sqlite3.Error as db_error:
            conn.rollback()
            log.error("The videos set aside for %s could not be brought back: %s", self.media_url, db_error)

    def _fetch_requested_urls(self, conn):
        try:
            cursor = conn.execute("PRAGMA table_info(media)")
            self.columns = [column[1] for column in cursor.fetchall()]
            for column in ("live_status", "error", "extractor_id"):
                if column not in self.columns:
                    conn.execute(f"ALTER TABLE media ADD COLUMN {column} TEXT")
                    self.columns.append(column)
            query = "SELECT path, duration, live_status FROM media WHERE path LIKE 'http%' AND (error IS NULL OR error = '') ORDER BY id"
            rows = conn.execute(query).fetchall()
            requested_urls = {}
            for path, duration, live_status in rows:
                if duration or path in self.shorts:
                    requested_urls[path] = {"duration": duration, "live_status": live_status}
                else:
                    self.unavailable.append(path)
            return requested_urls
        except sqlite3.Error as db_error:
            log.error("An error occurred while trying to connect to the database: %s", db_error)
            self._set_failure(Markup("{} failed: An error occurred ({}) while trying to connect to the database.").format(self.media_url_link, db_error))
            return {}

    def _create_shelf(self, conn):
        """Take the shelf an earlier request made for this playlist, or create a public one, owned by Guest, so it
        stays when the account that asked for it is deleted"""
        ub_session = ub.init_db_thread()
        try:
            known = None
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'playlist_shelves'").fetchone():
                known = conn.execute("SELECT shelf_uuid FROM playlist_shelves WHERE url = ?", (self.media_url,)).fetchone()
            shelf_object = ub_session.query(ub.Shelf).filter(ub.Shelf.uuid == known[0], ub.Shelf.is_public == 1).first() if known else None
            if shelf_object:
                self.shelf_id = shelf_object.id
                self.shelf_title = shelf_object.name
                return
            guest = guest_user(ub_session)
            shelf_title = self.shelf_title
            suffix = 1
            while ub_session.query(ub.Shelf).filter((ub.Shelf.name == shelf_title) & (ub.Shelf.is_public == 1)).first():
                suffix += 1
                shelf_title = f"{self.shelf_title} ({suffix})"
            shelf_object = ub.Shelf()
            shelf_object.name = shelf_title
            shelf_object.is_public = 1
            shelf_object.user_id = guest.id
            ub_session.add(shelf_object)
            ub_session.commit()
            self.shelf_id = shelf_object.id
            self.shelf_title = shelf_title
            log.info("Shelf %s created", shelf_title)
            # Last, so that the videos go on the shelf even when the download database is busy or the disk is full.
            # By uuid, since the id of a deleted shelf is given to the next new one.
            conn.execute("CREATE TABLE IF NOT EXISTS playlist_shelves (url TEXT PRIMARY KEY, shelf_uuid TEXT)")
            conn.execute("INSERT OR REPLACE INTO playlist_shelves VALUES (?, ?)", (self.media_url, shelf_object.uuid))
            conn.commit()  # lb-wrapper writes to this database next
        except Exception as e:
            ub_session.rollback()
            conn.rollback()
            log.error("An error occurred while creating the shelf %s: %s", self.shelf_title, e)
        finally:
            ub_session.close()

    def _calculate_views_per_day(self, requested_urls, conn):
        now = datetime.now(timezone.utc)
        for requested_url in requested_urls.keys():
            try:
                view_count = conn.execute("SELECT view_count FROM media WHERE path = ?", (requested_url,)).fetchone()[0]
                requested_urls[requested_url]["views"] = view_count or 0
                time_uploaded = datetime.fromtimestamp(conn.execute("SELECT time_uploaded FROM media WHERE path = ?", (requested_url,)).fetchone()[0], timezone.utc)
                days_since_publish = max((now - time_uploaded).days, 1)
                requested_urls[requested_url]["views_per_day"] = view_count / days_since_publish
            except (TypeError, ValueError, sqlite3.Error) as e:
                # A video listed without its views or its day comes after the others, the most watched first
                log.warning("No views per day for %s: %s", requested_url, e)
                requested_urls[requested_url]["views_per_day"] = 0

    def _sort_and_limit_requested_urls(self, requested_urls):
        return dict(sorted(requested_urls.items(), key=lambda item: (item[1]["views_per_day"], item[1].get("views", 0)), reverse=True)[:min(MAX_VIDEOS_PER_DOWNLOAD, len(requested_urls))])

    def _add_download_tasks_to_worker(self, requested_urls):
        playlist = list(requested_urls)
        for index, (requested_url, url_data) in enumerate(requested_urls.items()):
            task_download = TaskDownload(_("Downloading %(url)s...", url=requested_url),
                                         requested_url,
                                         self.current_user_name, self.shelf_id, duration=url_data["duration"], live_status=url_data["live_status"],
                                         playlist=playlist)
            self.downloads.append(task_download)
            if self.was_cancelled():
                task_download.cancel()
                break
            WorkerThread.add(self.current_user_name, task_download)
            num_requested_urls = len(requested_urls)
            total_duration = sum(url_data["duration"] or 0 for url_data in requested_urls.values())
            without_length = not all(url_data["duration"] for url_data in requested_urls.values())
            self.message = Markup("{}<br><br>Number of Videos: {}/{}<br>Total Duration: {}").format(
                self.media_url_link, index + 1, num_requested_urls,
                format_duration(total_duration) if total_duration else "unknown")
            if total_duration and without_length:
                self.message += " without the Shorts"
            for kind, count in self.left_out.items():
                if count:
                    self.message += Markup("<br>{} left out: {} (over the limit of {})").format(kind, count, MAX_VIDEOS_PER_DOWNLOAD)
            if self.shelf_title:
                # A link relative to the Tasks page, which sits at the top of Calibre-Web's address
                self.message += Markup("<br><br>Shelf Title: <a href='shelf/{}' target='_blank'>{}</a>").format(self.shelf_id, self.shelf_title)
            if self.unavailable:
                self.message += Markup("<br><br>Unavailable Video(s):<br>") + Markup("<br>").join(url_link(url) for url in self.unavailable)
                upcoming_live_urls = [url for url, url_data in requested_urls.items() if url_data["live_status"] == "is_upcoming"]
                live_urls = [url for url, url_data in requested_urls.items() if url_data["live_status"] == "is_live"]
                if upcoming_live_urls:
                    self.message += Markup("<br><br>Upcoming Live Video(s):<br>") + Markup("<br>").join(url_link(url) for url in upcoming_live_urls)
                if live_urls:
                    self.message += Markup("<br><br>Live Video(s):<br>") + Markup("<br>").join(url_link(url) for url in live_urls)


    def run(self, worker_thread):
        self.worker_thread = worker_thread
        log.info("Starting to fetch metadata for URL: %s", self.media_url)
        self.end_time = None  # the run time then counts while the task runs
        self.stat = STAT_STARTED
        self.progress = 0

        subprocess_args = [LB_WRAPPER, "tubeadd", self.media_url]

        try:
            self._set_waiting_aside()
        except sqlite3.Error as db_error:
            log.error("The download database could not be prepared for %s: %s", self.media_url, db_error)
            self._set_failure(Markup("{} failed: An error occurred ({}) while trying to connect to the database.").format(self.media_url_link, db_error))
            self.stat = STAT_FAIL
            return

        p = self._execute_subprocess(subprocess_args)
        if p is None:
            bring_waiting_back_or_log(self.media_url)
            self.stat = STAT_FAIL
            return

        with sqlite3.connect(XKLB_DB_FILE, timeout=DB_TIMEOUT) as conn:
            try:
                self._give_shorts_a_video_address(conn)
                requested_urls = self._fetch_requested_urls(conn)
            finally:
                self._bring_waiting_back(conn)
            if not requested_urls:
                error_row = conn.execute(
                    "SELECT id, error FROM media WHERE ? LIKE '%' || extractor_id || '%'", (self.media_url,)
                ).fetchone()
                if error_row and error_row[1]:
                    error_message = error_row[1]
                    self._set_failure(Markup("{} failed with this error: {}<br><br>To force a retry, submit the URL again.").format(self.media_url_link, error_message))
                    conn.execute("DELETE FROM media WHERE id = ?", (error_row[0],))
                elif self.extractor_error:
                    self._set_failure(Markup("{} failed: {}").format(self.media_url_link, self.extractor_error))
                elif self.unavailable:
                    self._set_failure(Markup("{} failed: Video not available.").format(self.media_url_link))
                else:
                    self._set_failure(Markup("{} failed: An error occurred while trying to fetch the requested URLs.").format(self.media_url_link))
                self.stat = STAT_FAIL
                return

            # A playlist within the limit keeps its own order. A longer one keeps the videos with the most views per
            # day. So does a page that holds many videos without being a playlist. Shorts take the places that are left.
            if len(requested_urls) > MAX_VIDEOS_PER_DOWNLOAD:
                shorts = {url: url_data for url, url_data in requested_urls.items() if url in self.shorts}
                videos = {url: url_data for url, url_data in requested_urls.items() if url not in self.shorts}
                places = max(MAX_VIDEOS_PER_DOWNLOAD - len(videos), 0)
                self.left_out = {"Videos": max(len(videos) - MAX_VIDEOS_PER_DOWNLOAD, 0), "Shorts": len(shorts) - places}
                if len(videos) > MAX_VIDEOS_PER_DOWNLOAD:
                    self._calculate_views_per_day(videos, conn)
                    videos = self._sort_and_limit_requested_urls(videos)
                requested_urls = videos | dict(list(shorts.items())[:places])
            if self.is_playlist:
                self._create_shelf(conn)
                conn.execute("UPDATE playlists SET path = ? WHERE path = ?", (f"{self.media_url}&timestamp={int(datetime.now().timestamp())}", self.media_url))

            self._add_download_tasks_to_worker(requested_urls)
        conn.close()

        self.progress = 1.0
        self.stat = STAT_FAIL if self.error else STAT_FINISH_SUCCESS

    @property
    def name(self):
        return N_("Metadata Fetch")

    def __str__(self):
        return f"Metadata fetch task for {self.media_url}"

    def cancel(self):
        """Cancel the downloads this task has started as well. Once it has finished, only those are left to cancel"""
        super().cancel()
        for download in list(self.downloads):
            download.cancel()

    @property
    def dead(self):
        return super().dead and all(download.dead for download in self.downloads)
