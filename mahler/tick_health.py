"""Bounded completed-tick telemetry and durable slow-tick episodes."""
import os
import re
import sys
from time import monotonic

from . import notify, redact
from .ledger import iso, utcnow


def _location(value):
    return re.sub(r"[^a-zA-Z0-9_.: -]", "?", redact.redact(str(value)))[:512]


class TickHealth:
    def __init__(self):
        self.started_at = iso(utcnow())
        self.started = monotonic()
        self.stalls = []
        self.valid = True

    def start(self, led):
        led.start_tick_health(self.started_at)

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
                  "stalls": self.stalls, "skipped_passes": [], "loadavg": load}
        action, state = led.record_tick_health(
            record, cfg.get("tick", {}).get("max_minutes", 10) * 60)
        if action == "alert":
            samples = []
            for sample in state["unhealthy"]:
                locations = ", ".join(f'{s["pass"]} ({s["operation"]})'
                                      for s in sample["stalls"]) or "no timed-out passes"
                samples.append(f'{sample["elapsed_seconds"]:.1f}s: {locations}')
            notify.send(cfg, "Mahler ticks are slow", "; ".join(samples),
                        priority="high", tags="warning")
        elif action == "recovery":
            notify.send(cfg, "Mahler tick health recovered",
                        f"Tick completed in {elapsed:.1f}s with {len(self.stalls)} timed-out passes.",
                        priority="default", tags="white_check_mark")


def log_failure(exc):
    print(f"tick health: could not record or notify ({type(exc).__name__})", file=sys.stderr)
