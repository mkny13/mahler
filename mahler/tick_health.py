"""Bounded completed-tick telemetry and durable slow-tick episodes."""
import os
import json
import re
import sqlite3
import statistics
import sys
import threading
import time as _time
from pathlib import Path
from time import monotonic

from . import notify, redact
from .ledger import TICK_CURRENT_SAMPLES, Ledger, iso, parse, utcnow

STALE_SECONDS = 900
STALE_HIGH_SECONDS = 3600
STALE_KEY = "tick_stale_monitor"


def last_completed(led):
    row = led.q1("SELECT completed_at, elapsed_seconds FROM tick_health "
                 "WHERE status='completed' ORDER BY id DESC LIMIT 1")
    state = led.tick_health_state()
    return {"last_completed": state["last_completed"],
            "last_duration_seconds": row["elapsed_seconds"] if row else None}


def duration_text(health):
    seconds = health["last_duration_seconds"]
    if seconds is None:
        return "Last tick duration unknown."
    return f"Last tick took {seconds / 60:.0f} min (completed {health['last_completed']})."


def slowest_passes(led, ticks=20, top=5):
    """The `top` passes by median seconds over the last `ticks` completed ticks with data."""
    seconds = {}
    for raw in led.tick_pass_history(ticks):
        try:
            sample = {str(name): float(value) for name, value in json.loads(raw).items()}
        except (ValueError, TypeError, AttributeError):
            continue  # unreadable telemetry must not break status
        for name, value in sample.items():
            seconds.setdefault(name, []).append(value)
    rows = [{"pass": name, "median_seconds": statistics.median(values),
             "max_seconds": max(values), "samples": len(values)}
            for name, values in seconds.items()]
    rows.sort(key=lambda r: (-r["median_seconds"], -r["max_seconds"], r["pass"]))
    return rows[:top]


def slowest_text(rows):
    if not rows:
        return "Slowest passes: no data yet."
    width = max(len(r["pass"]) for r in rows)
    lines = ["Slowest passes (median / max seconds, last 20 ticks with data; samples):"]
    lines += [f"  {r['pass']:<{width}}  {r['median_seconds']:.1f} / {r['max_seconds']:.1f}"
              f"  ({r['samples']})" for r in rows]
    return "\n".join(lines)


def stale_age(led, now, completed):
    raw = led.get_kv(STALE_KEY)
    state = json.loads(raw) if raw else {}
    since = completed or state.get("first_observed")
    if not since:
        return None
    return (now - parse(since)).total_seconds()


def check_stale(led, cfg, now):
    """Reserve each threshold once per completion episode, then notify outside the lock."""
    with led._tx():
        health = led.tick_health_state()
        completed = health["last_completed"]
        row = led.q1("SELECT id FROM tick_health WHERE status='completed' ORDER BY id DESC LIMIT 1")
        episode = f"completed:{row['id']}" if row else (
            f"completed:{completed}" if completed else "bootstrap")
        raw = led.get_kv(STALE_KEY)
        state = json.loads(raw) if raw else {}
        if not state.get("first_observed"):
            state["first_observed"] = iso(now)
        since = completed or state["first_observed"]
        age = (now - parse(since)).total_seconds()
        alerts = []
        if age > STALE_SECONDS and state.get("alerted_episode") != episode:
            state["alerted_episode"] = episode
            alerts.append("default")
        if age > STALE_HIGH_SECONDS and state.get("high_alerted_episode") != episode:
            state["high_alerted_episode"] = episode
            alerts.append("high")
        if 0 <= age <= STALE_SECONDS and state.get("alerted_episode") != episode:
            state.pop("alerted_episode", None)
            state.pop("high_alerted_episode", None)
        led.set_kv(STALE_KEY, json.dumps(state))
    for priority in alerts:
        if not notify.send(cfg, "Mahler ticks are stale",
                           f"No tick has completed for {age / 60:.0f} minutes.",
                           priority="high" if priority == "high" else "default", tags="warning"):
            print("serve: tick stale notification failed or not configured", file=sys.stderr)
    return bool(alerts)


class StaleMonitor:
    """A server-owned worker with an independent, bounded-wait ledger connection."""
    def __init__(self, path, load_cfg, clock=utcnow, interval=60, timeout=0.25):
        self.path, self.load_cfg, self.clock = path, load_cfg, clock
        self.interval, self.timeout = interval, timeout
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="tick-stale-monitor", daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join()

    def _run(self):
        led = None
        try:
            while not self.stop.is_set():
                try:
                    if led is None:
                        if self.path == ":memory:":
                            raise sqlite3.OperationalError("independent in-memory ledger unavailable")
                        con = sqlite3.connect(Path(self.path).resolve().as_uri() + "?mode=rw",
                                              uri=True, isolation_level=None, timeout=self.timeout)
                        con.row_factory = sqlite3.Row
                        led = Ledger.__new__(Ledger)
                        led.path, led.con = self.path, con
                    check_stale(led, self.load_cfg(), self.clock())
                except Exception as exc:  # Keep the console serving and retry unavailable checks.
                    print(f"serve: tick monitor check failed ({type(exc).__name__})", file=sys.stderr)
                    if isinstance(exc, sqlite3.Error) and led is not None:
                        led.close()
                        led = None
                self.stop.wait(self.interval)
        finally:
            if led is not None and hasattr(led, "con"):
                led.close()


def _location(value):
    return re.sub(r"[^a-zA-Z0-9_.: -]", "?", redact.redact(str(value)))[:512]


class TickHealth:
    def __init__(self):
        self.started_at = iso(utcnow())
        self.started = monotonic()
        self.budget_started = budget_now()
        self.stalls = []
        self.skipped = []
        self.passes = {}
        self.degraded = False
        self.valid = True

    def over_budget(self, cfg):
        """Latch degraded mode once the whole tick exceeds tick.max_minutes."""
        if not self.degraded:
            limit = cfg.get("tick", {}).get("max_minutes", 10) * 60
            self.degraded = budget_now() - self.budget_started > limit
        return self.degraded

    def start(self, led):
        led.start_tick_health(self.started_at)

    def timed(self, name, seconds):
        """Add one call's wall-clock seconds to its pass name."""
        name = _location(name)
        self.passes[name] = self.passes.get(name, 0) + seconds

    def stalled(self, name, operation):
        self.stalls.append({"pass": _location(name), "operation": _location(operation)})

    def finish(self, cfg, led, completed):
        elapsed = max(0, monotonic() - self.started)
        try:
            load = os.getloadavg()[0]
        except (AttributeError, OSError, NotImplementedError):
            load = None
        record = {"started_at": self.started_at, "completed_at": iso(utcnow()),
                  "elapsed_seconds": elapsed, "status": "completed" if completed else "interrupted",
                  "stalls": self.stalls, "skipped_passes": self.skipped, "loadavg": load,
                  "passes": {name: round(value, 3) for name, value in self.passes.items()}}
        action, state = led.record_tick_health(
            record, cfg.get("tick", {}).get("max_minutes", 10) * 60)
        if action == "alert" and state["slowdown"]:
            passes = ", ".join(f'{r["pass"]} {r["median_seconds"]:.0f}s'
                               for r in slowest_passes(led, TICK_CURRENT_SAMPLES))
            notify.send(cfg, "Mahler ticks are slow",
                        f'Recent ticks take {state["slowdown"]["current"] / 60:.1f} min; '
                        f'the usual is {state["slowdown"]["baseline"] / 60:.1f} min. '
                        f'Slowest passes: {passes or "no data yet"}.',
                        tags="warning")
        elif action == "alert":
            samples = []
            for sample in state["unhealthy"]:
                locations = ", ".join(f'{s["pass"]} ({s["operation"]})'
                                      for s in sample["stalls"]) or "no timed-out passes"
                samples.append(f'{sample["elapsed_seconds"]:.1f}s: {locations}')
            notify.send(cfg, "Mahler ticks are slow", "; ".join(samples),
                        tags="warning")
        elif action == "recovery":
            notify.send(cfg, "Mahler tick health recovered",
                        f"Tick completed in {elapsed:.1f}s with {len(self.stalls)} timed-out passes.",
                        priority="default", tags="white_check_mark")


def budget_now():
    """Separate from the duration clock so tests can fake each independently."""
    return _time.monotonic()


def pass_now():
    """Clock for per-pass timing, separately fakeable like budget_now."""
    return _time.monotonic()


def log_failure(exc):
    print(f"tick health: could not record or notify ({type(exc).__name__})", file=sys.stderr)
