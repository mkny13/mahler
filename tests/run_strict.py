#!/usr/bin/env python3
"""Run tests with resource leaks and unraisable exceptions as failures.

Usage: python3 -X dev tests/run_strict.py [--start-directory DIR]
"""
import argparse
import gc
import os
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


def main(argv=None):
    args = parse_args(argv)
    unraisables = []

    def record_unraisable(args):
        # Store text, not objects/tracebacks that can keep leaking resources alive.
        unraisables.append(
            f"{args.err_msg or 'Unraisable exception'}: {args.object!r}\n"
            + "".join(traceback.format_exception(
                args.exc_type, args.exc_value, args.exc_traceback))
        )

    previous_hook = sys.unraisablehook
    try:
        sys.unraisablehook = record_unraisable
        with warnings.catch_warnings():
            warnings.simplefilter("error", ResourceWarning)
            suite = unittest.TestLoader().discover(args.start_directory)
            result = unittest.TextTestRunner(verbosity=1).run(suite)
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
                        verbosity=1
                    ).run(regression_suite)
                    del regression_suite
                    gc.collect()
            else:
                regression_result = None
    finally:
        sys.unraisablehook = previous_hook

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
