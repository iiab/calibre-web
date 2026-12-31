import os
import subprocess
from signal import SIGTERM
from threading import Lock
from time import sleep

from cps.services.worker import STAT_CANCELLED, STAT_STARTED, STAT_WAITING, CalibreTask

from .. import logger

log = logger.create()


class ProcessTask(CalibreTask):
    """A task that runs other programs, such as lb-wrapper. Cancel ends them, with every program they started, and
    the task stays cancelled whatever its run says afterwards"""

    def __init__(self, message):
        self._lock = Lock()
        self._process: subprocess.Popen | None = None
        self._cancellable = True
        super().__init__(message)

    @CalibreTask.stat.setter
    def stat(self, x):
        with self._lock:
            if getattr(self, "_stat", None) != STAT_CANCELLED:
                self._stat = x

    @property
    def is_cancellable(self):
        return self._cancellable

    def cancel(self):
        with self._lock:
            if self._cancellable and self.stat in (STAT_WAITING, STAT_STARTED):
                self._stat = STAT_CANCELLED
                self._signal_processes(SIGTERM)
                log.info("Cancelled: %s", self)

    def refuse_cancel(self):
        """Let the task run to its end from here on, unless it was cancelled before"""
        with self._lock:
            self._cancellable = False

    def stop_on_cancel(self, process):
        """Take charge of a program opened with new_session=True: it leads a process group, which every program it
        starts then belongs to"""
        with self._lock:
            self._process = process
            if self.stat == STAT_CANCELLED:
                self._signal_processes(SIGTERM)

    def _signal_processes(self, signal):
        """Send a signal to the whole group, or 0 to only look for it. False once nothing of it is left"""
        process = self._process
        if process is None:
            return False
        try:
            process_group = process.pid
            os.killpg(process_group, signal)
        except (AttributeError, OSError):
            return False
        return signal != 0 or self._process_group_is_alive(process_group)

    @staticmethod
    def _process_group_is_alive(process_group):
        """Check for live group members after killpg can still see orphaned zombies."""
        try:
            with os.scandir("/proc") as processes:
                for process in processes:
                    if not process.name.isdigit():
                        continue
                    try:
                        # A name is cut at 15 bytes, maybe inside a letter
                        with open(os.path.join(process.path, "stat"), errors="replace") as stat_file:
                            fields = stat_file.read().rsplit(")", 1)[1].split()
                        if fields[2] == str(process_group) and fields[0] not in "ZX":
                            return True
                    except (OSError, IndexError):
                        continue
        except OSError:
            return True
        return False

    def was_cancelled(self):
        """Whether the task was cancelled, said once the last of its processes has ended, so that the next task never
        runs beside them. An update of yt-dlp that lb-wrapper has begun is finished first"""
        with self._lock:
            if self.stat != STAT_CANCELLED:
                self._process = None  # it has ended, and the system may give its number to another program
                return False
        for turn in range(1, 3001):  # five minutes
            # Asked again every five seconds only, since a program may take a moment to close its files
            if not self._signal_processes(0 if turn % 50 else SIGTERM):
                return True
            sleep(0.1)
        log.error("Processes of a cancelled task are still running: %s", self)
        return True
