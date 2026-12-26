#!/usr/bin/env python3
# coding=utf-8
"""Cutting in the background: cancel, launching, and the progress window."""

import contextlib
import gc
import io
import os
import subprocess
import sys
import tempfile
import unittest
import warnings
from unittest import mock

import sendto_silhouette  # puts Inkscape's inkex on the path
from sendto_silhouette import SendtoSilhouette
from inkex.tester import TestCase
from silhouette import job
from silhouette.Graphtec import SilhouetteCameo, CutCancelled

SQUARE = [[(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]]
MARK = job.MARK


def setUpModule():
    """Keep the lock files away from those of real jobs."""
    runtime = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(runtime.cleanup)
    environment = mock.patch.dict(os.environ, XDG_RUNTIME_DIR=runtime.name)
    environment.start()
    unittest.addModuleCleanup(environment.stop)

def dry_cutter(**kwargs):
    """A cutter that only writes its command transcript."""
    transcript = tempfile.TemporaryFile()
    with mock.patch("silhouette.Graphtec.find_usb", return_value=None):
        dev = SilhouetteCameo(log=open(os.devnull, "w"), cmdfile=transcript,
                              dry_run=True,
                              force_hardware="Silhouette_Cameo3")
    return dev, transcript


def commands(transcript):
    transcript.seek(0)
    return transcript.read().split(b"\x03")


class CancelTest(unittest.TestCase):

    def test_no_further_data_is_sent_after_cancel(self):
        dev, transcript = dry_cutter()
        dev.cancel_requested = lambda: len(commands(transcript)) > 1
        long_job = ["D%d,%d" % (i, i) for i in range(1000)]
        with self.assertRaises(CutCancelled):
            dev.safe_send_command(long_job)
        self.assertLess(transcript.tell(), 2000)

    def test_reports_progress_per_chunk(self):
        dev, _ = dry_cutter()
        seen = []
        dev.chunk_progress = lambda done, total: seen.append((done, total))
        dev.safe_send_command(["D%d,%d" % (i, i) for i in range(1000)])
        self.assertGreater(len(seen), 2)
        self.assertEqual(seen[-1][0], seen[-1][1])

    def test_cancelled_plot_returns_to_start_even_if_told_to_end_below(self):
        dev, transcript = dry_cutter()
        dev.cancel_requested = lambda: True
        with self.assertRaises(CutCancelled):
            dev.plot(pathlist=SQUARE, endposition="below")
        sent = commands(transcript)
        self.assertFalse([c for c in sent if c.startswith(b"D")])
        self.assertIn(b"M0,0", sent)
        self.assertNotIn(b"SO0", sent)


class LaunchTest(TestCase):
    effect_class = SendtoSilhouette

    def launch(self, *args, platform="linux", available=True,
               ready=True):
        effect = SendtoSilhouette()
        svg = self.data_file("plus_with_duplicate.svg")
        with mock.patch.object(sendto_silhouette, "sys_platform", platform), \
                mock.patch.object(job, "window_available",
                                  return_value=available), \
                mock.patch.object(job, "window_ready",
                                  return_value=ready), \
                mock.patch.object(job.subprocess, "Popen") as popen, \
                mock.patch("sendto_silhouette.SilhouetteCameo",
                           side_effect=OSError("no cutter here")) as cameo:
            logfile = os.path.join(self.tempdir, "launch.log")
            effect.run([*args, "--preview=false", f"--logfile={logfile}", svg])
            if effect.log:
                effect.log.close()
        return popen, cameo, svg

    def test_hands_the_job_to_a_detached_window(self):
        popen, cameo, svg = self.launch("--background=true")
        cameo.assert_not_called()
        command = popen.call_args.args[0]
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertIn("--background=false", command)
        self.assertIn("--report_progress=true", command)
        # Inkscape removes its file when we return, so the job needs a copy
        self.assertNotEqual(command[-1], svg)
        with open(command[-1], "rb") as copy, open(svg, "rb") as original:
            self.assertEqual(copy.read(), original.read())
        os.remove(command[-1])

    def test_cuts_in_the_foreground_if_the_window_does_not_start(self):
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            popen, cameo, _ = self.launch("--background=true", ready=False)
        cameo.assert_called_once()
        popen.return_value.kill.assert_called_once()
        self.assertFalse(os.path.exists(popen.call_args.args[0][-1]))
        self.assertIn("progress window", errors.getvalue())

    def test_stays_in_the_foreground_by_default(self):
        popen, cameo, _ = self.launch()
        popen.assert_not_called()
        cameo.assert_called_once()

    def test_stays_in_the_foreground_without_a_window(self):
        popen, cameo, _ = self.launch("--background=true", available=False)
        popen.assert_not_called()
        cameo.assert_called_once()

    def test_stays_in_the_foreground_on_windows(self):
        popen, cameo, _ = self.launch("--background=true", platform="win32")
        popen.assert_not_called()
        cameo.assert_called_once()


class JobStateTest(unittest.TestCase):

    def test_window_opens_once_sending_starts(self):
        state = job.JobState()
        self.assertFalse(state.visible)
        state.feed(MARK + "sending\n")
        self.assertTrue(state.visible)

    def test_tracks_progress(self):
        state = job.JobState()
        state.feed(MARK + "progress 512 2048\n")
        self.assertEqual(state.fraction, 0.25)

    def test_closes_by_itself_after_success(self):
        state = job.JobState()
        for line in ("some chatter\n", MARK + "done\n"):
            state.feed(line)
        self.assertTrue(state.close_by_itself(0))

    def test_closes_by_itself_after_aborted_preview(self):
        self.assertTrue(job.JobState().close_by_itself(0))

    def test_stays_open_to_show_an_error(self):
        state = job.JobState()
        state.feed("No media is loaded.\n")
        state.feed(MARK + "error\n")
        self.assertFalse(state.close_by_itself(0))
        self.assertIn("No media is loaded.", state.text())

    def test_stays_open_after_a_crash(self):
        state = job.JobState()
        state.feed("Traceback (most recent call last):\n")
        self.assertFalse(state.close_by_itself(1))

    def test_stays_open_if_the_script_quits_early_with_a_message(self):
        # Graphtec.py calls sys.exit(0) on a permission error
        state = job.JobState()
        state.feed("If you are not running as root, ...\n")
        self.assertFalse(state.close_by_itself(0))


@unittest.skipIf(sys.platform.startswith("win"), "background mode is POSIX only")
class WorkerTest(TestCase):
    """The real script, as the progress window runs it."""
    effect_class = SendtoSilhouette

    def run_worker(self, *args):
        with tempfile.TemporaryDirectory() as directory:
            return subprocess.run(
                [sys.executable, sendto_silhouette.__file__,
                 "--report_progress=true", "--preview=false", "--dry_run=true",
                 "--force_hardware=Silhouette_Cameo3",
                 f"--logfile={directory}/worker.log", *args,
                 self.data_file("plus_with_duplicate.svg")],
                capture_output=True, text=True, timeout=60)

    def test_reports_start_progress_and_end(self):
        result = self.run_worker()
        state = job.JobState()
        for line in result.stderr.splitlines(True):
            state.feed(line)
        self.assertTrue(state.visible, result.stderr)
        self.assertEqual(state.fraction, 1.0, result.stderr)
        self.assertTrue(state.done, result.stderr)

    def test_refuses_to_run_beside_another_job(self):
        with job.cutter_lock():
            result = self.run_worker()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(MARK + "error", result.stderr)
        self.assertIn("already", result.stderr)
        self.assertNotIn(MARK + "sending", result.stderr)


@unittest.skipIf(sys.platform.startswith("win"), "background mode is POSIX only")
class QuietLaunchTest(unittest.TestCase):

    def test_leaving_the_window_running_writes_no_warning(self):
        # Inkscape shows whatever an extension writes to stderr in a popup
        with tempfile.TemporaryDirectory() as directory:
            stay = os.path.join(directory, "stay_running")
            with open(stay, "w") as script:
                script.write("#!/bin/sh\necho ready\nsleep 2\n")
            os.chmod(stay, 0o755)
            svg = os.path.join(directory, "in.svg")
            open(svg, "w").close()
            with mock.patch.object(job.sys, "executable", stay), \
                    mock.patch.object(job.tempfile, "tempdir", directory), \
                    warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                job.launch("script.py", [svg], svg)
                gc.collect()
        self.assertEqual([str(w.message) for w in caught], [])


    def test_a_window_that_does_not_start_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as directory:
            die = os.path.join(directory, "die")
            with open(die, "w") as script:
                script.write("#!/bin/sh\necho no display >&2\nexit 1\n")
            os.chmod(die, 0o755)
            svg = os.path.join(directory, "in.svg")
            open(svg, "w").close()
            with mock.patch.object(job.sys, "executable", die), \
                    mock.patch.object(job.tempfile, "tempdir", directory), \
                    warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                problem = job.launch("script.py", [svg], svg)
                gc.collect()
            self.assertEqual(sorted(os.listdir(directory)), ["die", "in.svg"])
        self.assertEqual(problem, "no display")
        self.assertEqual([str(w.message) for w in caught], [])


@unittest.skipIf(sys.platform.startswith("win"), "background mode is POSIX only")
class LaunchFailureTest(unittest.TestCase):

    def test_reports_why_and_leaves_no_copy(self):
        full = OSError("No space left on device")
        for target in ((job.shutil, "copyfile"), (job.subprocess, "Popen")):
            with tempfile.TemporaryDirectory() as directory:
                svg = os.path.join(directory, "in.svg")
                open(svg, "w").close()
                with mock.patch.object(*target, side_effect=full), \
                        mock.patch.object(job.tempfile, "tempdir", directory):
                    problem = job.launch("script.py", [svg], svg)
                self.assertEqual(os.listdir(directory), ["in.svg"], target[1])
                self.assertIn("No space left", problem)


@unittest.skipIf(sys.platform.startswith("win"), "background mode is POSIX only")
class SecondJobLogTest(TestCase):
    effect_class = SendtoSilhouette

    def test_does_not_overwrite_the_log_of_the_running_job(self):
        logfile = os.path.join(self.tempdir, "shared.log")
        with open(logfile, "w") as log:
            log.write("first job was here\n")
        with job.running_job():
            subprocess.run(
                [sys.executable, sendto_silhouette.__file__,
                 "--preview=false", "--dry_run=true", f"--logfile={logfile}",
                 "--force_hardware=Silhouette_Cameo3",
                 self.data_file("plus_with_duplicate.svg")],
                capture_output=True, timeout=60)
        with open(logfile) as log:
            self.assertIn("first job was here", log.read())


def busy_cutter(statuses):
    """A cutter that records writes and reports the given states."""
    dev, _ = dry_cutter()
    dev.dry_run = False
    dev.written = []
    dev.write = lambda data, **kwargs: dev.written.append(data)
    dev.status = lambda: statuses(dev)
    return dev


class LateCancelTest(unittest.TestCase):

    def test_stops_waiting_for_a_stalled_cutter(self):
        dev = busy_cutter(lambda dev: "moving")
        dev.cancel_requested = lambda: bool(dev.written)
        with mock.patch("silhouette.Graphtec.time.sleep") as sleep:
            with self.assertRaises(CutCancelled):
                dev.safe_send_command(["D%d,%d" % (i, i) for i in range(1000)])
        sleep.assert_not_called()

    def test_cancel_during_the_last_piece_is_too_late(self):
        dev = busy_cutter(lambda dev: "moving")
        dev.cancel_requested = lambda: bool(dev.written)
        with self.assertRaises(CutCancelled) as cancelled:
            dev.safe_send_command(["D1,1"])
        self.assertTrue(cancelled.exception.too_late)

    def test_cancel_before_the_last_piece_is_in_time(self):
        dev = busy_cutter(lambda dev: "moving")
        dev.cancel_requested = lambda: bool(dev.written)
        with self.assertRaises(CutCancelled) as cancelled:
            dev.safe_send_command(["D%d,%d" % (i, i) for i in range(1000)])
        self.assertFalse(cancelled.exception.too_late)

    def test_keeps_why_the_return_to_start_failed(self):
        dev, _ = dry_cutter()
        dev.cancel_requested = lambda: True
        failure = OSError("cutter stalled")
        with mock.patch.object(dev, "send_command", side_effect=failure):
            with self.assertRaises(CutCancelled) as cancelled:
                dev.plot(pathlist=SQUARE)
        self.assertIs(cancelled.exception.return_error, failure)

    def test_cancel_after_the_data_returns_to_start_instead_of_below(self):
        dev, transcript = dry_cutter()
        dev.cancel_requested = lambda: any(
            c.startswith(b"D") for c in commands(transcript))
        with self.assertRaises(CutCancelled) as cancelled:
            dev.plot(pathlist=SQUARE, endposition="below")
        self.assertTrue(cancelled.exception.too_late)
        self.assertNotIn(b"SO0", commands(transcript))
        self.assertIn(b"M0,0", commands(transcript))


class CancelMessageTest(TestCase):
    effect_class = SendtoSilhouette

    def run_cancelled(self, cancelled):
        effect = SendtoSilhouette()
        effect.options = mock.Mock(report_progress=True)
        effect.log = effect.tty = None
        with mock.patch.object(effect, "_effect",
                               side_effect=cancelled), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            effect.effect()
        state = job.JobState()
        for line in errors.getvalue().splitlines(True):
            state.feed(line)
        return state

    def test_says_so_when_cancel_came_too_late(self):
        state = self.run_cancelled(CutCancelled(too_late=True))
        self.assertIn("too late", state.text())
        self.assertFalse(state.close_by_itself(0))

    def test_stays_open_if_the_cutter_did_not_return_to_start(self):
        cancelled = CutCancelled()
        cancelled.return_error = OSError("cutter stalled")
        state = self.run_cancelled(cancelled)
        self.assertIn("start position", state.text())
        self.assertIn("cutter stalled", state.text())
        self.assertFalse(state.close_by_itself(0))

    def test_closes_after_a_cancel_in_time(self):
        self.assertTrue(self.run_cancelled(CutCancelled()).close_by_itself(0))


@unittest.skipIf(sys.platform.startswith("win"), "background mode is POSIX only")
class HandshakeTest(unittest.TestCase):

    def start(self, code):
        process = subprocess.Popen([sys.executable, "-c", code],
                                   stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stdin.close)
        return process

    def test_accepts_a_window_that_reports_ready(self):
        process = self.start("print('ready', flush=True); input()")
        self.assertTrue(job.window_ready(process, 10))

    def test_rejects_a_window_that_dies(self):
        self.assertFalse(job.window_ready(self.start("raise SystemExit(1)"), 10))

    def test_rejects_a_window_that_stays_silent(self):
        process = self.start("import time; time.sleep(30)")
        self.assertFalse(job.window_ready(process, 0.2))

    def test_window_starts_only_when_told_to(self):
        for answer, expected in (("go\n", True), ("", False)):
            output = io.StringIO()
            self.assertIs(
                job.wait_for_go(io.StringIO(answer), output), expected)
            self.assertEqual(output.getvalue(), "ready\n")


@unittest.skipIf(sys.platform.startswith("win"), "background mode is POSIX only")
class LockTest(unittest.TestCase):

    def test_lock_lives_in_the_private_runtime_directory(self):
        with tempfile.TemporaryDirectory() as runtime, \
                mock.patch.dict(os.environ, XDG_RUNTIME_DIR=runtime):
            with job.cutter_lock():
                self.assertTrue(os.listdir(runtime))

    def test_cuts_without_a_lock_if_the_file_cannot_be_opened(self):
        with mock.patch.dict(os.environ, XDG_RUNTIME_DIR="/nonexistent/x"), \
                contextlib.redirect_stderr(io.StringIO()):
            with job.cutter_lock():
                pass

    def test_first_job_is_alone_and_the_second_is_not(self):
        with job.running_job() as first_is_not_alone:
            with job.running_job() as second_is_not_alone:
                pass
        self.assertFalse(first_is_not_alone)
        self.assertTrue(second_is_not_alone)


class SmallThingsTest(TestCase):
    effect_class = SendtoSilhouette

    def test_a_dead_window_does_not_stop_the_job(self):
        broken = mock.Mock()
        broken.write.side_effect = BrokenPipeError
        stream = job.TolerantStream(broken)
        print("progress", file=stream, flush=True)

    def test_cancel_while_connecting_leaves_the_cutter_unconfigured(self):
        dev, _ = dry_cutter()
        dev.setup = mock.Mock()
        effect = SendtoSilhouette()
        effect.cancel_requested = True
        logfile = os.path.join(self.tempdir, "connect.log")
        with mock.patch.object(sendto_silhouette.signal, "signal"), \
                mock.patch("sendto_silhouette.SilhouetteCameo",
                           return_value=dev), \
                mock.patch.object(effect, "require_media_loaded"), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            effect.run(["--preview=false", "--report_progress=true",
                        f"--logfile={logfile}",
                        self.data_file("plus_with_duplicate.svg")])
        effect.log.close()
        dev.setup.assert_not_called()
        self.assertIn(MARK + "cancelled", errors.getvalue())

    def test_aborted_preview_counts_as_cancelled(self):
        effect = SendtoSilhouette()
        with mock.patch.object(sendto_silhouette.signal, "signal"), \
                mock.patch("silhouette.read_dump.show_plotcuts_in_process",
                        return_value=1), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            logfile = os.path.join(self.tempdir, "preview.log")
            effect.run(["--preview=true", "--report_progress=true",
                        f"--logfile={logfile}",
                        self.data_file("plus_with_duplicate.svg")])
        effect.log.close()
        self.assertIn(MARK + "cancelled", errors.getvalue())

    def test_finds_translations_installed_next_to_the_extension(self):
        with tempfile.TemporaryDirectory() as extensions:
            os.mkdir(os.path.join(extensions, "locale"))
            module = os.path.join(extensions, "silhouette", "job.py")
            with mock.patch.object(job, "__file__", module):
                self.assertEqual(job.locale_directory(),
                                 os.path.join(extensions, "locale"))

    def test_uses_system_translations_otherwise(self):
        with tempfile.TemporaryDirectory() as extensions:
            module = os.path.join(extensions, "silhouette", "job.py")
            with mock.patch.object(job, "__file__", module):
                self.assertIsNone(job.locale_directory())
