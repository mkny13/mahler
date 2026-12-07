#!/usr/bin/env python3
"""Run tests with resource leaks and unraisable exceptions as failures.

Usage: python3 -X dev tests/run_strict.py [--start-directory DIR]
"""
import argparse
import gc
import os
import re
import sqlite3
import sys
import traceback
import unittest
import warnings
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--start-directory",
        "-s",
        default="tests",
        help="directory from which to discover tests (default: tests)",
    )
    return parser.parse_args(argv)


_current_test = ["(no test running)"]
_opened = {}  # id(connection) -> where it was opened; text only, so nothing is kept alive


class _TrackingResult(unittest.TextTestResult):
    def startTest(self, test):
        _current_test[0] = test.id()
        super().startTest(test)


def _tracking_connect(real_connect):
    def connect(*a, **kw):
        con = real_connect(*a, **kw)
        stack = traceback.extract_stack(limit=8)[:-1]
        _opened[id(con)] = (
            f"opened during {_current_test[0]}\n" + "".join(traceback.format_list(stack))
        )
        return con
    return connect


_CONNECTION_AT = re.compile(r"<sqlite3\.Connection object at (0x[0-9a-fA-F]+)>")


def _origin(args):
    # sqlite3 reports an unclosed connection with object=None; its address is in the text.
    text = f"{args.err_msg} {args.exc_value}"
    found = _CONNECTION_AT.search(text)
    if not found:
        return ""
    return _opened.get(int(found.group(1), 16), "opened before tracking started\n")


def main(argv=None):
    args = parse_args(argv)
    unraisables = []

    def record_unraisable(args):
        # Store text, not objects/tracebacks that can keep leaking resources alive.
        unraisables.append(
            f"{args.err_msg or 'Unraisable exception'}: {args.object!r}\n"
            + _origin(args)
            + "".join(traceback.format_exception(
                args.exc_type, args.exc_value, args.exc_traceback))
        )

    previous_hook = sys.unraisablehook
    real_connect = sqlite3.connect
    try:
        sys.unraisablehook = record_unraisable
        # Name the test and call site behind any connection left unclosed (mahler#1997).
        sqlite3.connect = _tracking_connect(real_connect)
        with warnings.catch_warnings():
            warnings.simplefilter("error", ResourceWarning)
            suite = unittest.TestLoader().discover(args.start_directory)
            result = unittest.TextTestRunner(
                verbosity=1, resultclass=_TrackingResult).run(suite)
            # Finalize cycles before checking the hook's records and restoring it.
            del suite
            gc.collect()

            if os.path.normpath(args.start_directory) == "tests":
                with mock.patch.dict(
                    os.environ,
                    {"GIT_CONFIG_PARAMETERS": "'safe.bareRepository=explicit'"},
                ):
                    regression_suite = unittest.TestLoader().loadTestsFromName(
                        "tests.test_purge_calendar_profile_history.PurgeHistoryTest"
                    )
                    regression_result = unittest.TextTestRunner(
                        verbosity=1, resultclass=_TrackingResult
                    ).run(regression_suite)
                    del regression_suite
                    gc.collect()
            else:
                regression_result = None
    finally:
        sys.unraisablehook = previous_hook
        sqlite3.connect = real_connect

    for report in unraisables:
        print(report, file=sys.stderr)
    if unraisables:
        print(f"FAILED: {len(unraisables)} unraisable exception(s)", file=sys.stderr)
    return (
        0
        if result.wasSuccessful()
        and (regression_result is None or regression_result.wasSuccessful())
        and not unraisables
        else 1
    )


if __name__ == "__main__":
    sys.exit(main())
