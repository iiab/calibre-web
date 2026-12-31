import os
from signal import SIGTERM
from threading import Lock
from time import sleep

from cps.services.worker import CalibreTask, STAT_CANCELLED, STAT_STARTED, STAT_WAITING
from .. import logger

log = logger.create()


class ProcessTask(CalibreTask):
    """A task that runs other programs, such as lb-wrapper. Cancel ends them, with every program they started, and
    the task stays cancelled whatever its run says afterwards"""

    def __init__(self, message):
        self._lock = Lock()
        self._process = None
        self._cancellable = True
        super(ProcessTask, self).__init__(message)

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
        try:
            os.killpg(self._process.pid, signal)
        except (AttributeError, OSError):  # AttributeError: no program was started yet
            return False
        return True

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
