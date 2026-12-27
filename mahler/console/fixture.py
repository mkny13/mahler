"""Fixture config and ledger for a seeded console.

Shared by the manual console walkthrough and the console tests, so product
code never imports the test suite (mahler#2379).
"""

from .. import config
from ..ledger import Ledger


def make_cfg():
    """What config.load() returns: the defaults plus one enabled project."""
    user = {"projects": {"mahler": {"enabled": True, "repo": "mkny13/mahler",
                                    "path": "/nonexistent/mahler", "hot_hold": False}}}
    return config.resolve_platforms(config._merge(config.DEFAULTS, user))


def make_led():
    # thread_safe=True: request threads read this connection, exactly like
    # cmd_serve re-opens the real DB thread-safe
    led = Ledger(":memory:", thread_safe=True)
    led.upsert_item("mahler", 5, title="Console", state="working", priority=2)
    led.upsert_item("mahler", 9, title="A needs-you item <script>", state="needs_you",
                    issue_body="Full body <b>must be escaped</b>", priority=1)
    led.create_run(project="mahler", number=5, role="build", platform="cline-free", epoch=1)
    return led
