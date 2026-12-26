#!/usr/bin/env python3
# coding=utf-8
"""The preview runs in its own process, so its window is gone when it returns."""

import contextlib
import io
import os
import unittest
from unittest import mock

from silhouette import read_dump

CUTS = [[(0, 0), (10, 0), (10, 10)]]


@unittest.skipIf(read_dump.plt is None, "needs matplotlib")
@mock.patch.dict(os.environ, {"MPLBACKEND": "Agg"})
class PreviewProcessTest(unittest.TestCase):

    def test_closing_without_cut_reports_canceled(self):
        # Agg's show() returns at once, like a window closed without "Cut"
        self.assertEqual(
            read_dump.show_plotcuts_in_process(CUTS, buttons=True), 1)

    def test_passes_on_empty_path_result(self):
        self.assertEqual(read_dump.show_plotcuts_in_process([], buttons=True), 3)

    def test_crashed_preview_is_not_taken_for_a_go_ahead(self):
        unplottable = [[("a", "b"), ("c", "d")]]
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            result = read_dump.show_plotcuts_in_process(unplottable)
        self.assertEqual(result, 4)
        self.assertIn("Traceback", errors.getvalue())
