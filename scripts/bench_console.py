#!/usr/bin/env python3
"""Benchmark console builds on a disposable copy of a ledger."""

import argparse
import copy
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mahler import config
from mahler.console import state
from mahler.ledger import Ledger

VIEWS = ("now", "needs", "backlog", "capacity", "projects", "releases",
         "models", "stats", "history", "settings")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--ledger", type=Path, help="ledger copy (opened read-only)")
    source.add_argument("--synthetic", action="store_true", help="use a synthetic ledger with active runs")
    parser.add_argument("--config", type=Path, help="config TOML corresponding to the ledger")
    args = parser.parse_args()
    if args.config and not args.config.is_file():
        parser.error("config file does not exist")
    if args.ledger and not args.ledger.is_file():
        parser.error("ledger file does not exist")
    if args.ledger and args.ledger.resolve() == Path(config.DB_PATH).resolve():
        parser.error("use a ledger copy, not the live Mahler database")

    with tempfile.TemporaryDirectory(prefix="mahler-console-bench-") as tmp:
        db = Path(tmp) / "ledger.db"
        if args.ledger:
            with closing(sqlite3.connect(args.ledger.resolve().as_uri() + "?mode=ro", uri=True)) as src:
                with closing(sqlite3.connect(db)) as dest:
                    src.backup(dest)
        led = Ledger(str(db))
        try:
            if args.synthetic:
                for number in range(1, 1001):
                    led.upsert_item("bench", number, title=f"Benchmark issue {number}",
                                    state="working" if number <= 4 else "ready")
                for number in range(1, 5):
                    led.create_run(project="bench", number=number, role="build",
                                   platform="copilot", epoch=1)
            if args.config:
                cfg = config.load(str(args.config))
            else:
                names = [row["project"] for row in led.q("SELECT DISTINCT project FROM items")]
                cfg = config.resolve_platforms(config._merge(copy.deepcopy(config.DEFAULTS), {
                    "projects": {name: {"enabled": True, "repo": f"example/{name}",
                                        "path": str(Path(tmp) / name), "hot_hold": False}
                                 for name in names}}))
            # Synthetic mode gates CI: wide limits catch breakage and gross slowdowns on
            # slow runners. Ledger mode keeps the fine limits.
            cold_limit, warm_limit = (10, 5) if args.synthetic else (3, 1)
            print("view          cold(s)   warm(s)")
            passed = True
            for view in VIEWS:
                if hasattr(led, "_console_scorecard"):
                    del led._console_scorecard
                start = time.perf_counter()
                state.build(cfg, led, section=view)
                cold = time.perf_counter() - start
                start = time.perf_counter()
                state.build(cfg, led, section=view)
                warm = time.perf_counter() - start
                print(f"{view:12} {cold:8.3f} {warm:9.3f}")
                passed &= cold < cold_limit and warm < warm_limit
            return 0 if passed else 1
        finally:
            led.close()


if __name__ == "__main__":
    sys.exit(main())
