import os
import re
import requests
import select
import sqlite3
import sys
from datetime import datetime
from flask_babel import lazy_gettext as N_, gettext as _

from cps.constants import XKLB_DB_FILE, EXTENSIONS_VIDEO, LB_WRAPPER
from cps.services.worker import CalibreTask, STAT_FINISH_SUCCESS, STAT_FAIL, STAT_STARTED, STAT_WAITING
from cps.subproc_wrapper import process_open
from .. import logger
from time import sleep

log = logger.create()

VIDEO_EXTENSIONS = tuple("." + ext for ext in EXTENSIONS_VIDEO)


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


class TaskDownload(CalibreTask):
    def __init__(self, task_message, media_url, original_url, current_user_name, shelf_id, duration, live_status):
        super(TaskDownload, self).__init__(task_message)
        self.message = task_message
        self.media_url = media_url
        self.media_url_link = f'<a href="{media_url}" target="_blank">{media_url}</a>'
        self.original_url = original_url
        self.current_user_name = current_user_name
        self.shelf_id = shelf_id
        self.duration = datetime.utcfromtimestamp(int(duration)).strftime("%H:%M:%S") if duration else "unknown"
        self.live_status = live_status
        self.start_time = self.end_time = datetime.now()
        self.stat = STAT_WAITING
        self.progress = 0

    def _set_failure(self, message):
        self.error = message
        self.message = None

    def run(self, worker_thread):
        """Run the download task"""
        self.worker_thread = worker_thread
        self.start_time = self.end_time = datetime.now()
        self.stat = STAT_STARTED
        self.progress = 0

        if self.media_url:
            subprocess_args = [LB_WRAPPER, "dl", self.media_url]
            log.info("Subprocess args: %s", subprocess_args)

            # Execute the download process using process_open
            try:
                p = process_open(subprocess_args, env=lb_wrapper_env(), newlines=True)

                # Define the patterns for the subprocess output
                # Equivalent Regex's: https://github.com/iiab/calibre-web/blob/8684ffb491244e15ab927dfb390114240e483eb3/scripts/lb-wrapper#L59-L60
                pattern_progress = r"^downloading"
                pattern_success = r"\[{}\]:".format(self.media_url)

                complete_progress_cycle = 0

                last_progress_time = datetime.now()
                timeout = 120  # seconds

                self.message = f"Downloading {self.media_url_link}..."
                if self.live_status == "was_live":
                    self.message += f" (formerly live video, length/duration {self.duration})"
                while p.poll() is None:
                    self.end_time = datetime.now()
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
                                    last_progress_time = datetime.now()
                    else:
                        elapsed_time = (datetime.now() - last_progress_time).total_seconds()
                        if elapsed_time >= timeout:
                            self.message = f"{self.media_url_link} is taking longer than expected. It could be a stuck download due to unavailable fragments (<a href='https://github.com/yt-dlp/yt-dlp/issues/2137' target='_blank'>yt-dlp/yt-dlp#2137</a>) and/or an error in xklb's media_check. Please wait as we keep trying. See <a href='https://github.com/iiab/calibre-web/pull/223' target='_blank'>#223</a> for more info."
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
                            if error and error[0]:
                                log.error("[xklb] An error occurred while trying to download %s: %s", error[1], error[0])
                                self._set_failure(f"{error[1]} failed to download: {error[0]}")
                            else:
                                log.error("%s failed to download: No path or error found in the database (likely the video failed due to unavailable fragments?)", self.media_url)
                                self._set_failure(f"{self.media_url_link} failed to download: No downloaded file was recorded in the database.")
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
                        self._set_failure(f"{self.media_url_link} failed to download: {db_error}")
                        return

                    self.message = self.message + "\n" + f"Almost done..."
                    response = requests.get(self.original_url, params={"requested_file": requested_file, "current_user_name": self.current_user_name, "shelf_id": self.shelf_id})
                    if response.status_code == 200:
                        log.info("Successfully sent the requested file to %s", self.original_url)
                        file_downloaded = response.json()["file_downloaded"]
                        self.message = f"Successfully downloaded {self.media_url_link} to <br><br>{file_downloaded}"
                        new_video_path = response.json()["new_book_path"]
                        new_video_path = find_downloaded_video(new_video_path)
                        if not new_video_path:
                            self._set_failure(f"{self.media_url_link} failed to download: Calibre-Web did not receive a video file.")
                            return
                        # 2024-02-17: Dedup Design Evolving... https://github.com/iiab/calibre-web/pull/125
                        conn.execute("UPDATE media SET path = ? WHERE webpath = ?", (new_video_path, self.media_url))
                        conn.execute("UPDATE media SET webpath = ? WHERE path = ?", (f"{self.media_url}&timestamp={int(datetime.now().timestamp())}", new_video_path))
                        self.progress = 1.0
                    else:
                        log.error("Failed to send the requested file to %s", self.original_url)
                        self._set_failure(f"{self.media_url_link} failed to download: {response.status_code} {response.reason}")

                conn.close()

            except Exception as e:
                log.error("An error occurred during the subprocess execution: %s", e)
                try:
                    error = self.read_error_from_database()
                except sqlite3.Error as db_error:
                    error = db_error
                self._set_failure(f"{self.media_url_link} failed to download: {error or e}")

            finally:
                self.end_time = datetime.now()
                if self.progress == 1.0:
                    self.stat = STAT_FINISH_SUCCESS
                    log.info("Download task for %s completed successfully", self.media_url)
                else:
                    self.stat = STAT_FAIL

        else:
            log.info("No media URL provided - skipping download task")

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
