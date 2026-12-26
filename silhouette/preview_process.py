#!/usr/bin/env python3
"""Show the cut preview in a process of its own.

Reads the arguments of read_dump.show_plotcuts() as JSON from stdin and reports
its result through the exit status. The preview window belongs to this process,
so it is gone as soon as the process has exited, even while the parent is busy
cutting and serves no window events.
"""

import json
import sys

import read_dump

# Keeps results apart from the exit status 1 of an uncaught exception.
EXIT_BASE = 10

if __name__ == "__main__":
    args = json.load(sys.stdin)
    sys.exit(EXIT_BASE + read_dump.show_plotcuts(**args))
