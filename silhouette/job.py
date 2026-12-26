"""Run a cutting job in the background, watched by a progress window.

Inkscape handles no window events while an extension runs, so the extension
hands the job to job_window.py and returns at once. That window runs the
extension again as a worker and reads the worker's stderr: lines starting with
MARK carry the state of the job, all others are messages for the user.
"""

import contextlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

MARK = "@@silhouette "


class JobRunning(Exception):
    """Another job is using the cutter."""


def window_available():
    return (importlib.util.find_spec("wx") is not None
            and any(os.environ.get(name)
                    for name in ("DISPLAY", "WAYLAND_DISPLAY")))


def launch(script, argv, input_file):
    """Start the progress window, detached from the calling process."""
    # Inkscape removes its temporary file as soon as the extension returns.
    handle, copy = tempfile.mkstemp(prefix="silhouette-job-", suffix=".svg")
    os.close(handle)
    shutil.copyfile(input_file, copy)
    worker = [sys.executable, script,
              *[arg for arg in argv if arg != input_file],
              "--background=false", "--report_progress=true", copy]
    window = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "job_window.py")
    process = subprocess.Popen(
        [sys.executable, window, *worker], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    # We deliberately leave it running. Without this, Python warns about that
    # on stderr, which Inkscape shows to the user.
    process.returncode = 0


@contextlib.contextmanager
def cutter_lock():
    """Keep two jobs from sending to the cutter at the same time."""
    if fcntl is None:
        yield
        return
    path = os.path.join(tempfile.gettempdir(),
                        "silhouette-%d.lock" % os.getuid())
    with open(path, "a") as lockfile:
        try:
            fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise JobRunning()
        yield


def cutter_busy():
    """Whether another job holds the lock right now."""
    try:
        with cutter_lock():
            return False
    except JobRunning:
        return True


class JobState:
    """What the window knows about its worker."""

    def __init__(self):
        self.visible = False
        self.failed = False
        self.done = False
        self.cancelled = False
        self.fraction = None
        self.messages = []

    def feed(self, line):
        if not line.startswith(MARK):
            self.messages.append(line)
            return
        kind, *values = line[len(MARK):].split()
        if kind == "sending":
            self.visible = True
        elif kind == "progress":
            self.fraction = int(values[0]) / max(int(values[1]), 1)
        elif kind == "error":
            self.failed = True
        elif kind == "done":
            self.done = True
        elif kind == "cancelled":
            self.cancelled = True

    def text(self):
        return "".join(self.messages).strip()

    def close_by_itself(self, returncode):
        """Whether there is nothing the user still needs to see."""
        if returncode != 0 or self.failed:
            return False
        return self.done or self.cancelled or not self.text()
