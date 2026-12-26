#!/usr/bin/env python3
"""Progress window with a Cancel button for a cutting job, see job.py.

Usage: job_window.py WORKER_COMMAND... SVG_COPY
The SVG copy is removed when the worker has finished.
"""

import contextlib
import gettext
import os
import queue
import subprocess
import sys
import threading

import wx

import job

_ = gettext.translation("inkscape-silhouette", job.locale_directory(),
                        fallback=True).gettext


class JobWindow(wx.Frame):
    def __init__(self, command):
        wx.Frame.__init__(self, None, title=_("Send to Silhouette"),
                          style=wx.DEFAULT_FRAME_STYLE | wx.STAY_ON_TOP)
        self.state = job.JobState()
        self.lines = queue.Queue()

        panel = wx.Panel(self)
        self.status = wx.StaticText(panel, label=_("Sending to the cutter..."))
        self.gauge = wx.Gauge(panel, range=1000, size=(360, -1))
        self.messages = wx.TextCtrl(panel, size=(360, 160),
                                    style=wx.TE_MULTILINE | wx.TE_READONLY)
        self.messages.Hide()
        self.button = wx.Button(panel, label=_("Cancel"))
        self.button.Bind(wx.EVT_BUTTON, self.on_button)
        self.Bind(wx.EVT_CLOSE, self.on_button)

        self.box = wx.BoxSizer(wx.VERTICAL)
        self.box.Add(self.status, 0, wx.ALL | wx.EXPAND, 10)
        self.box.Add(self.gauge, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 10)
        self.box.Add(self.messages, 1, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 10)
        self.box.Add(self.button, 0, wx.ALL | wx.ALIGN_RIGHT, 10)
        panel.SetSizer(self.box)
        self.panel = panel
        self.box.Fit(self)

        self.worker = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, errors="replace")
        self.reader = threading.Thread(target=self.read_worker, daemon=True)
        self.reader.start()
        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_timer, self.timer)
        self.timer.Start(100)

    def read_worker(self):
        for line in self.worker.stderr:
            self.lines.put(line)

    def on_timer(self, event):
        finished = self.worker.poll() is not None and not self.reader.is_alive()
        while not self.lines.empty():
            self.state.feed(self.lines.get())
        if self.state.visible and not self.IsShown():
            self.Show()
        if self.state.fraction is None:
            self.gauge.Pulse()
        else:
            self.gauge.SetValue(int(1000 * self.state.fraction))
        if finished:
            self.finish()

    def finish(self):
        self.timer.Stop()
        if self.state.close_by_itself(self.worker.returncode):
            self.Destroy()
            return
        self.status.SetLabel(_("The job reported a problem:"))
        self.gauge.Hide()
        self.messages.SetValue(self.state.text())
        self.messages.Show()
        self.button.SetLabel(_("Close"))
        self.button.Enable()
        self.box.Fit(self)
        self.Show()

    def on_button(self, event):
        """Cancel the running job, or close the window once it has ended."""
        if self.worker.poll() is not None and not self.timer.IsRunning():
            self.Destroy()
            return
        # The worker stops after the current piece of data, so wait for it.
        self.worker.terminate()
        self.status.SetLabel(_("Stopping..."))
        self.button.Disable()


def main(command):
    app = wx.App()
    try:
        if job.wait_for_go(sys.stdin, sys.stdout):
            JobWindow(command)
            app.MainLoop()
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(command[-1])


if __name__ == "__main__":
    main(sys.argv[1:])
