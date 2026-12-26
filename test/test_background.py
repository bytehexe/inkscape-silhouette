#!/usr/bin/env python3
# coding=utf-8
"""Cutting in the background: cancel, launching, and the progress window."""

import gc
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

    def launch(self, *args, platform="linux", available=True):
        effect = SendtoSilhouette()
        svg = self.data_file("plus_with_duplicate.svg")
        with mock.patch.object(sendto_silhouette, "sys_platform", platform), \
                mock.patch.object(job, "window_available",
                                  return_value=available), \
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
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(popen.call_args.kwargs[stream], subprocess.DEVNULL)
        self.assertIn("--background=false", command)
        self.assertIn("--report_progress=true", command)
        # Inkscape removes its file when we return, so the job needs a copy
        self.assertNotEqual(command[-1], svg)
        with open(command[-1], "rb") as copy, open(svg, "rb") as original:
            self.assertEqual(copy.read(), original.read())
        os.remove(command[-1])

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
                script.write("#!/bin/sh\nsleep 2\n")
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


@unittest.skipIf(sys.platform.startswith("win"), "background mode is POSIX only")
class SecondJobLogTest(TestCase):
    effect_class = SendtoSilhouette

    def test_does_not_overwrite_the_log_of_the_running_job(self):
        logfile = os.path.join(self.tempdir, "shared.log")
        with open(logfile, "w") as log:
            log.write("first job was here\n")
        with job.cutter_lock():
            subprocess.run(
                [sys.executable, sendto_silhouette.__file__,
                 "--preview=false", "--dry_run=true", f"--logfile={logfile}",
                 "--force_hardware=Silhouette_Cameo3",
                 self.data_file("plus_with_duplicate.svg")],
                capture_output=True, timeout=60)
        with open(logfile) as log:
            self.assertIn("first job was here", log.read())
