"""Run a cutting job in the background, watched by a progress window.

Inkscape handles no window events while an extension runs, so the extension
hands the job to job_window.py and returns at once. That window runs the
extension again as a worker and reads the worker's stderr: lines starting with
MARK carry the state of the job, all others are messages for the user.
"""

import contextlib
import importlib.util
import os
import select
import shutil
import subprocess
import sys
import tempfile

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

MARK = "@@silhouette "
# seconds the progress window has to come up
WINDOW_TIMEOUT = 20


class JobRunning(Exception):
    """Another job is using the cutter."""


def window_available():
    return (importlib.util.find_spec("wx") is not None
            and any(os.environ.get(name)
                    for name in ("DISPLAY", "WAYLAND_DISPLAY")))


def locale_directory():
    """Translations of a user-local install, None for the system ones."""
    directory = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "locale")
    return directory if os.path.isdir(directory) else None


def wait_for_go(stdin, stdout):
    """The window's side of the start: report ready, wait to be told to go.

    The worker must not start before the caller has decided to hand over,
    or the same design could be cut twice.
    """
    stdout.write("ready\n")
    stdout.flush()
    return stdin.readline() == "go\n"


def window_ready(process, timeout):
    """Whether the progress window reports ready within timeout seconds."""
    readable, _, _ = select.select([process.stdout], [], [], timeout)
    return bool(readable) and process.stdout.readline() == b"ready\n"


def launch(script, argv, input_file):
    """Start the progress window, detached from the calling process.

    Returns None once the window has taken over the job, else why it has not.
    """
    copy = None
    try:
        # Inkscape removes its temporary file as soon as the extension returns.
        handle, copy = tempfile.mkstemp(prefix="silhouette-job-",
                                        suffix=".svg")
        os.close(handle)
        shutil.copyfile(input_file, copy)
        problem = start_window(script, argv, input_file, copy)
    except OSError as e:
        problem = str(e)
    if problem is not None and copy:
        with contextlib.suppress(FileNotFoundError):
            os.remove(copy)
    return problem


def start_window(script, argv, input_file, copy):
    """Start the window for the SVG copy, see launch() for the result."""
    worker = [sys.executable, script,
              *[arg for arg in argv if arg != input_file],
              "--background=false", "--report_progress=true", copy]
    window = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "job_window.py")
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            [sys.executable, window, *worker], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=errors, start_new_session=True)
        if window_ready(process, WINDOW_TIMEOUT):
            try:
                process.stdin.write(b"go\n")
                process.stdin.close()
                process.stdout.close()
                # We deliberately leave it running. Without this, Python warns
                # about that on stderr, which Inkscape shows to the user.
                process.returncode = 0
                return None
            except BrokenPipeError:
                pass
        process.kill()
        process.wait()
        process.stdout.close()
        with contextlib.suppress(BrokenPipeError):
            process.stdin.close()
        errors.seek(0)
        lines = errors.read().decode(errors="replace").strip().splitlines()
        return lines[-1] if lines else ""


def open_lockfile(suffix):
    """Open a lock file of this user, None where locking is not possible."""
    if fcntl is None:
        return None
    # The runtime directory is private, others cannot create files in it
    directory = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    path = os.path.join(directory, "silhouette-%d.%s" % (os.getuid(), suffix))
    try:
        return open(path, "a")
    except OSError as e:
        print("Cannot check for other cutting jobs: %s" % e, file=sys.stderr)
        return None


def lock_alone(lockfile):
    """Take the exclusive lock if nobody else holds a lock."""
    try:
        fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextlib.contextmanager
def cutter_lock():
    """Keep two jobs from sending to the cutter at the same time."""
    lockfile = open_lockfile("lock")
    if lockfile is None:
        yield
        return
    with lockfile:
        if not lock_alone(lockfile):
            raise JobRunning()
        yield


@contextlib.contextmanager
def running_job():
    """Announce this job for as long as it runs.

    The value says whether another job was already running, in which case its
    log files must not be truncated.
    """
    lockfile = open_lockfile("jobs")
    if lockfile is None:
        yield False
        return
    with lockfile:
        others = not lock_alone(lockfile)
        fcntl.flock(lockfile, fcntl.LOCK_SH)
        yield others


class TolerantStream:
    """A stream whose reader may go away without stopping the job."""

    def __init__(self, stream):
        self.stream = stream

    def write(self, text):
        try:
            return self.stream.write(text)
        except OSError:
            return len(text)

    def flush(self):
        with contextlib.suppress(OSError):
            self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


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
