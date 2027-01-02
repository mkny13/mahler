"""Tests for mahler status output formatting (including item_url on sqlite3.Row)."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import tests
from mahler import cli
from mahler.ledger import Ledger
from tests.skill_archive import install_skill


class StatusCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        state = patch.object(cli.config, "STATE", self.tmp.name)
        state.start()
        self.addCleanup(state.stop)
        self.db_path = os.path.join(self.tmp.name, "mahler.db")
        self.led = Ledger(self.db_path)
        self.addCleanup(self.led.close)
        self.cfg = {
            "defaults": {},
            "platforms": {},
            "projects": {
                "proj": {
                    "enabled": True,
                    "repo": "owner/proj",
                },
            },
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_reports_last_completed_tick_and_missing_history(self):
        for duration in (None, 125):
            if duration is not None:
                record = {"started_at": "2026-12-01T00:00:00+00:00",
                          "completed_at": "2026-12-01T00:02:05+00:00",
                          "elapsed_seconds": duration, "status": "completed",
                          "stalls": [], "skipped_passes": [], "loadavg": None}
                self.led.record_tick_health(record, 600)
                self.led.record_tick_health({**record, "status": "interrupted",
                                             "elapsed_seconds": 9}, 600)
            for as_json in (False, True):
                buf = io.StringIO()
                with patch("sys.stdout", buf):
                    cli.cmd_status(SimpleNamespace(json=as_json, project=None), self.cfg, self.led)
                if as_json:
                    health = json.loads(buf.getvalue())["tick_health"]
                    self.assertEqual(health["last_duration_seconds"], duration)
                    self.assertEqual(health["last_completed"],
                                     record["completed_at"] if duration is not None else None)
                else:
                    self.assertIn("last tick", buf.getvalue().lower())
                    self.assertIn("2 min" if duration else "unknown", buf.getvalue().lower())

    def test_status_reports_post_merge_pause_and_timestamp(self):
        self.led.set_kv("post_merge_paused:proj", "1")
        self.led.set_kv("post_merge_paused_at:proj", "2026-10-29T18:40:00Z")
        for as_json in (False, True):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                cli.cmd_status(SimpleNamespace(json=as_json, project=None), self.cfg, self.led)
            if as_json:
                self.assertEqual(json.loads(buf.getvalue())["post_merge_paused"],
                                 {"proj": "2026-10-29T18:40:00Z"})
            else:
                self.assertIn("post-merge checks paused for proj since 2026-10-29T18:40:00Z",
                              buf.getvalue())
                self.assertIn("mahler resume proj", buf.getvalue())

    def test_legacy_pause_displays_diagnostic_in_text_and_json(self):
        self.led.set_kv("post_merge_paused:proj", "1")
        detail = {"reason": "HTTP 403", "observed_at": "2026-11-01T00:00:00Z",
                  "permission_request": "Deployments: Read-only https://github.com/settings/apps https://github.com/settings/installations"}
        self.led.set_kv("post_merge_diagnostic:proj", json.dumps(detail))
        for as_json in (False, True):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                cli.cmd_status(SimpleNamespace(json=as_json, project=None), self.cfg, self.led)
            output = buf.getvalue()
            if as_json:
                self.assertEqual(json.loads(output)["post_merge_paused"], {"proj": ""})
                self.assertEqual(json.loads(output)["post_merge_diagnostics"], {"proj": detail})
            else:
                for text in ("HTTP 403", "Deployments: Read-only", "settings/installations",
                             "pause began before timestamp tracking", "last re-probe",
                             "automatic", "does not grant permissions"):
                    self.assertIn(text, output)

    def test_missing_scope_counts_text_json_and_project_filter(self):
        self.cfg["projects"].update({
            "a": {"enabled": True, "scope": "label", "scope_label": "custom"},
            "b": {"enabled": True, "scope": "label", "scope_label": "mahler"}})
        self.led.set_kv("missing_scope:a", "2")
        self.led.set_kv("missing_scope:b", "3")
        self.led.set_kv("missing_scope:proj", "99")
        for project, expected in ((None, {"a": 2, "b": 3}), ("a", {"a": 2})):
            for as_json in (False, True):
                with self.subTest(project=project, json=as_json):
                    buf = io.StringIO()
                    with patch("sys.stdout", buf):
                        cli.cmd_status(SimpleNamespace(json=as_json, project=project),
                                       self.cfg, self.led)
                    if as_json:
                        self.assertEqual(json.loads(buf.getvalue())["missing_scope_counts"], expected)
                    else:
                        self.assertIn("a: 2 (custom)", buf.getvalue())
                        self.assertEqual("b: 3 (mahler)" in buf.getvalue(), project is None)
                        self.assertNotIn("proj: 99", buf.getvalue())

    def test_self_filed_rejection_text_json_and_project_filter(self):
        snapshots = {
            "proj": {"closed": 12, "not_planned": 0, "percent": 0,
                     "window_days": 30, "sampled_at": "2026-12-16T12:00:00Z"},
            "other": {"closed": 4, "not_planned": 1, "percent": 25,
                      "window_days": 30, "sampled_at": "2026-12-16T12:00:00Z"},
            "empty": {"closed": 0, "not_planned": 0, "percent": None,
                      "window_days": 30, "sampled_at": "2026-12-16T12:00:00Z"},
        }
        for name, value in snapshots.items():
            self.cfg["projects"][name] = {"enabled": True, "repo": "owner/" + name}
            self.led.set_kv("self_filed_rejection:" + name, json.dumps(value))
        for project in (None, "proj", "other", "empty"):
            for as_json in (False, True):
                with self.subTest(project=project, json=as_json):
                    buf = io.StringIO()
                    with patch("sys.stdout", buf):
                        cli.cmd_status(SimpleNamespace(json=as_json, project=project),
                                       self.cfg, self.led)
                    if as_json:
                        expected = {k: v for k, v in snapshots.items()
                                    if project is None or k == project}
                        self.assertEqual(json.loads(buf.getvalue())["self_filed_rejection"], expected)
                    else:
                        for name, text in (("proj", "0/12 not planned (0%)"),
                                           ("other", "1/4 not planned (25%)"),
                                           ("empty", "0/0 not planned (n/a)")):
                            self.assertEqual(text in buf.getvalue(), project in (None, name))

    def test_parked_blocker_dependents_reason_and_filter(self):
        self.cfg["projects"]["other"] = {"enabled": True, "repo": "owner/other"}
        self.led.upsert_item("proj", 1, state="ready")
        self.led.set_state("proj", 1, "parked", "manual legacy reason")
        for n, state in ((2, "ready"), (3, "working"), (4, "done")):
            self.led.upsert_item("proj", n, state=state, depends="[1]")
        self.led.upsert_item("other", 1, state="parked")
        self.led.upsert_item("other", 2, state="ready", depends="[1]")
        for project in (None, "proj", "other"):
            for as_json in (True, False):
                with self.subTest(project=project, json=as_json):
                    buf = io.StringIO()
                    with patch("sys.stdout", buf):
                        cli.cmd_status(SimpleNamespace(json=as_json, project=project), self.cfg, self.led)
                    if as_json:
                        blockers = json.loads(buf.getvalue())["parked_blockers"]
                        self.assertEqual(len(blockers), 2 if project is None else 1)
                        if project != "other":
                            blocker = next(b for b in blockers if b["project"] == "proj")
                            self.assertEqual(blocker["dependents"], ["proj#2", "proj#3"])
                            self.assertIn("manual legacy reason", blocker["reason"])
                    elif project != "other":
                        self.assertIn("Parked blocker proj#1", buf.getvalue())
                        self.assertIn("waiting: proj#2, proj#3", buf.getvalue())
                        self.assertIn("manual legacy reason", buf.getvalue())
                    else:
                        self.assertNotIn("Parked blocker proj#1", buf.getvalue())

    def test_status_item_urls_with_sqlite_row(self):
        # Insert an item without PR
        self.led.upsert_item("proj", 1, title="Test Issue 1", state="ready")
        # Insert an item with PR
        self.led.upsert_item("proj", 2, title="Test Issue 2", state="working", pr=123)

        # Start a run
        run_id = self.led.create_run(
            project="proj", number=2, role="build", platform="platform1",
            epoch=1, worktree="/tmp/wt", branch="b1",
        )
        self.led.claim("proj", 2, f"run:{run_id}", "auto", 10, run_id=run_id, platform="platform1")

        # Record an event
        self.led.event("state", "proj", 2, "ready -> working")

        class Args:
            json = False
            project = None

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            ret = cli.cmd_status(Args(), self.cfg, self.led)

        self.assertEqual(ret, 0)
        output = buf.getvalue()
        self.assertIn(f"proj#2 — platform1 build run {run_id}, 0m", output)
        self.assertIn("https://github.com/owner/proj/issues/1", output)
        self.assertIn("https://github.com/owner/proj/pull/123", output)

    def test_interactive_claim_ignores_watch_lease_but_names_running_holder(self):
        from types import SimpleNamespace
        from mahler import config
        self.cfg["defaults"] = config.DEFAULTS["defaults"].copy()
        self.led.upsert_item("proj", 1, state="verifying", pr=91)
        self.led.upsert_item("proj", 2, state="ready")
        self.led.claim("proj", 1, "conductor", "auto", 10, capacity=False)
        claim = self.led.claim
        def bounded_claim(*args, **kwargs):
            return claim(*args, **kwargs, max_parallel=1)
        args = SimpleNamespace(item=("proj", 2), holder="test", steal=False)
        with patch.object(self.led, "claim", side_effect=bounded_claim), patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.cmd_claim(args, self.cfg, self.led), 0)
        self.led.release("proj", 2)
        self.led.release("proj", 1)
        run = self.led.create_run(project="proj", number=1, role="review",
                                  platform="claude", epoch=1)
        self.led.claim("proj", 1, f"run:{run}", "auto", 10,
                       platform="claude", run_id=run)
        buf = io.StringIO()
        with patch.object(self.led, "claim", side_effect=bounded_claim), patch("sys.stdout", buf):
            self.assertEqual(cli.cmd_claim(args, self.cfg, self.led), 1)
        self.assertIn(f"proj#1 — claude review run {run}", buf.getvalue())

    def test_status_capacity_retries_and_ordinary_items(self):
        import json
        from datetime import timedelta
        from types import SimpleNamespace
        from mahler.ledger import iso
        self.led.upsert_item("proj", 1, title="Waiting", state="verifying", pr=123)
        self.led.upsert_item("proj", 2, title="Ordinary", state="verifying", pr=124)
        retry = self.led.now() + timedelta(hours=2)
        for role, key, verdict in (("fix", "reviewfix-status", "fail"),
                                   ("review", "review-wait", "pending"),
                                   ("review", "review-wait", "fail")):
            self.led.set_kv("ci:proj#1:123", json.dumps({"state": "green"}))
            self.led.set_kv("review:proj#1", json.dumps({"verdict": verdict, "pr": 123}))
            if role == "review" and verdict == "fail":
                self.led.set_kv("ci:proj#1:123", json.dumps({"state": "green", "sha": "new"}))
                self.led.set_kv("review:proj#1", json.dumps({"verdict": "fail", "sha": "old", "pr": 123}))
                self.led.set_kv("reviewfix-status:proj#1", json.dumps({"state": "running"}))
            for retry_at, recovery_at, expected in (
                    (iso(retry), iso(retry + timedelta(hours=1)),
                     f"retry around {retry.astimezone():%b %d %H:%M %Z}"),
                    (None, None, "retry time unknown; will re-check"),
                    (None, iso(retry), f"next {role} back around {retry.astimezone():%b %d %H:%M %Z}"),
                    (None, "invalid", "retry time unknown; will re-check"),
                    (None, iso(self.led.now() - timedelta(minutes=1)),
                     f"next {role} recovery estimate elapsed; will re-check")):
                with self.subTest(role=role, retry_at=retry_at, recovery_at=recovery_at):
                    self.led.set_kv(f"{key}:proj#1", json.dumps({
                        "state": "capacity_wait", "retry_at": retry_at,
                        "recovery_at": recovery_at}))
                    buf = io.StringIO()
                    with patch("sys.stdout", buf):
                        cli.cmd_status(SimpleNamespace(json=False, project=None), self.cfg, self.led)
                    output = buf.getvalue()
                    self.assertIn(f"{role} waiting for capacity; {expected}", output)
                    ordinary = next(line for line in output.splitlines() if "Ordinary" in line)
                    self.assertTrue(ordinary.endswith("https://github.com/owner/proj/pull/124"))
                    self.assertNotIn("capacity", ordinary)
            self.led.set_kv(f"{key}:proj#1", "")

    def test_status_quota_shows_reset_countdown_chips(self):
        # mahler#52: quota lines append `[5h in ...  · wk in ...]` chips
        # when a window has a fresh, still-future reset time.
        from datetime import timedelta
        from mahler.ledger import iso
        cfg = {
            "defaults": {},
            "platforms": {
                "claude": {"enabled": True, "kind": "claude",
                           "soft": {"5h": 60, "weekly": 70},
                           "hard": {"5h": 70, "weekly": 80},
                           "stale_minutes": 15},
            },
            "projects": {},
        }
        later = iso(self.led.now() + timedelta(hours=1, minutes=26))
        self.led.record_usage("claude", "5h", 42.0, later)

        class Args:
            json = False
            project = None

        buf = io.StringIO()
        with patch("sys.stdout", buf):
               ret = cli.cmd_status(Args(), cfg, self.led)

        self.assertEqual(ret, 0)
        output = buf.getvalue()
        self.assertRegex(output, r"\[5h in 1h 2[0-9]m\]")

    def test_status_shows_burst_note(self):
        """D23: during a burst, `mahler status` prints a burst note."""
        import copy
        from datetime import timedelta
        from mahler import config
        from mahler.ledger import iso
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"] = {}
        # Claude usage within the weekly burst lead (2h), at 85%
        five_reset = iso(self.led.now() + timedelta(minutes=30))
        weekly_reset = iso(self.led.now() + timedelta(hours=2))
        self.led.record_usage("claude", "5h", 85.0, five_reset)
        self.led.record_usage("claude", "weekly", 85.0, weekly_reset)

        class Args:
            json = False
            project = None

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            cli.cmd_status(Args(), cfg, self.led)
        output = buf.getvalue()
        self.assertIn("D23", output)
        self.assertIn("burst", output)

    def test_status_shows_api_credits_detail_without_secrets(self):
        """D41/mahler#903: text and JSON status show the confirmed grant,
        reserved/settled spend and blocking reason, never key material."""
        from mahler import config as config_mod
        from mahler.ledger import iso as iso_
        toml_text = """
[accounts.work]
env = {}
routing = { build = ["work-claude-api"] }

[platforms.work-claude-api]
from = "claude-api"
account = "work"
enabled = true

[api_credits]
enabled = true
workspace_id = "wrkspc_mahler"
api_key_expires = "2027-10-16"
admin_key_expires = "2027-10-16"

[[api_credits.grants]]
granted_at = "2026-10-09"
expires_at = "2026-10-15T00:00:00Z"
pool_usd = 260

[projects.work-only]
enabled = false
account = "work"
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.toml")
            with open(path, "w") as fh:
                fh.write(toml_text)
            cfg = config_mod.load(path)
        clock = lambda: datetime(2026, 10, 10, 12, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            led = Ledger(os.path.join(tmp, "status.db"), clock=clock)
            try:
                led.set_kv("api_credits:key:claude-api@work",
                          json.dumps({"status": "ok", "at": iso_(clock())}))
                led.reserve_credit("claude-api@work", "2026-10-09", "attempt-1", 2.5, 20.0, run_id=1)

                class Args:
                    json = False
                    project = None

                buf = io.StringIO()
                with patch("sys.stdout", buf):
                    cli.cmd_status(Args(), cfg, led)
                output = buf.getvalue()
                self.assertIn("API credits (claude-api@work, D41)", output)
                self.assertIn("confirmed", output)
                self.assertIn("credits first · hand-entered grant", output)
                self.assertIn("reserved/settled", output)
                self.assertNotIn("sk-ant", output)

                class JsonArgs:
                    json = True
                    project = None

                buf2 = io.StringIO()
                with patch("sys.stdout", buf2):
                    cli.cmd_status(JsonArgs(), cfg, led)
                payload = json.loads(buf2.getvalue())
                snap = payload["api_credits"]["work-claude-api"]
                self.assertTrue(snap["grant_confirmed"])
                self.assertEqual(snap["grant_id"], "2026-10-09")
                self.assertEqual(snap["grant_source"], "hand-entered")
                self.assertGreaterEqual(snap["reserved_exposure_usd"], 2.5)
                self.assertNotIn("sk-ant", buf2.getvalue())
            finally:
                led.close()

    def test_status_warns_when_ledger_and_workspace_spend_diverge(self):
        """mahler#2045: >25% ledger-vs-Admin-API divergence is surfaced."""
        from mahler import api_credits
        base = {"configured": True, "state": "ok", "blocking": None, "cycle_start": "2026-11-15T00:00",
                "cycle_end": "2026-12-15T00:00", "grant_confirmed": True,
                "grant_source": "hand-entered", "org_spend_usd": 57.58, "org_sampled_at": "t",
                "pool_usd": 380.0, "safety_margin_usd": 5.0, "allowance_usd": 380.0,
                "mahler_spend_usd": 0.0, "reserved_exposure_usd": 0.0, "unpriced_runs": 0,
                "unresolved_other_grants": 0, "remaining_usd": 1.0, "keys": []}
        def run(ledger_usd, ws):
            snap = {**base, "ledger_spend_usd": ledger_usd, "workspace_spend_usd": ws}
            cfg = {"platforms": {"p": {"api_credits": True, "enabled": True,
                                       "credit_pool": {"group": "g"}}},
                   "projects": {}, "accounts": {}}
            buf = io.StringIO()
            with tempfile.TemporaryDirectory() as tmp:
                led = Ledger(os.path.join(tmp, "s.db"))
                try:
                    class Args:
                        json = False
                        project = None
                    with patch("sys.stdout", buf), \
                         patch.object(api_credits, "snapshot", return_value=snap), \
                         patch.object(api_credits, "policy_text", return_value="x"):
                        cli.cmd_status(Args(), cfg, led)
                finally:
                    led.close()
            return buf.getvalue()
        out = run(135.32, 32.04)
        self.assertIn("WARNING    ledger spend $135.32 diverges from workspace spend $32.04", out)
        self.assertIn("Mahler     $0.00 of $380.00 allowance", out)
        self.assertNotIn("diverges", run(35.0, 32.04))
        self.assertNotIn("diverges", run(135.32, None))

    def test_status_synthesized_and_no_active_grant(self):
        from mahler import api_credits, config
        cfg = config.resolve_platforms(config._merge(
            config.DEFAULTS.copy(), {
                "accounts": {"work": {"env": {}, "routing": {"build": ["work-claude-api"]}}},
                "platforms": {"work-claude-api": {"from": "claude-api", "account": "work",
                                                    "enabled": True}},
                "api_credits": {"enabled": True, "workspace_id": "workspace"},
                "projects": {},
            }))
        api_credits.validate(cfg)
        api_credits.attach(cfg)
        led = Ledger(":memory:", clock=lambda: datetime(2026, 12, 1, tzinfo=timezone.utc))
        self.addCleanup(led.close)
        led.set_kv("api_credits:key:claude-api@work",
                   json.dumps({"status": "ok", "at": led.now().isoformat()}))
        snap = api_credits.snapshot(led, "work-claude-api", cfg["platforms"]["work-claude-api"])
        self.assertEqual(snap["grant_source"], "synthesized")
        for missing in (False, True):
            with self.subTest(missing=missing):
                fixture = dict(snap)
                if missing:
                    fixture.update(grant_source=None, grant_confirmed=False, grant_id=None,
                                   state="hard", blocking="no active grant available",
                                   reserved_exposure_usd=2.5)
                with patch.object(api_credits, "snapshot", return_value=fixture):
                    for as_json in (False, True):
                        buf = io.StringIO()
                        with patch("sys.stdout", buf):
                            cli.cmd_status(SimpleNamespace(json=as_json, project=None), cfg, led)
                        if as_json:
                            result = json.loads(buf.getvalue())["api_credits"]["work-claude-api"]
                            self.assertEqual(result["grant_source"], None if missing else "synthesized")
                            self.assertFalse(result["grant_confirmed"])
                            if missing:
                                self.assertEqual(result["reserved_exposure_usd"], 2.5)
                                self.assertEqual(result["blocking"], "no active grant available")
                        else:
                            output = buf.getvalue()
                            self.assertIn("credits first · " +
                                          ("no active grant" if missing else "synthesized grant"), output)
                            if missing:
                                self.assertIn("no active grant available", output)
                                self.assertIn("$2.50 reserved/settled", output)
                                self.assertNotIn("synthesized grant", output)
                                self.assertNotIn("hand-entered grant", output)


class DaemonUpdateStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.app = self.state / "app"
        self.app.mkdir()
        self.log = self.state / "logs" / "update.log"
        self.log.parent.mkdir()
        state = patch.object(cli.config, "STATE", self.tmp.name)
        state.start()
        self.addCleanup(state.stop)
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.now = datetime(2026, 10, 3, 12, tzinfo=timezone.utc)
        clock = patch.object(self.led, "now", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.cfg = {"defaults": {}, "platforms": {}, "projects": {}}
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "installed")
        self.head = self.git("rev-parse", "HEAD")
        for i in range(2):
            self.git("commit", "-q", "--allow-empty", "-m", f"new {i}")
        self.candidate = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.candidate)
        self.git("checkout", "-q", "--detach", self.head)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.app), "-c", "user.name=Test",
             "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def decision(self, hours, outcome="blocked", reason="checks_not_green",
                 head=None, candidate=None):
        at = (self.now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return (f"{at} head={head or self.head} candidate={candidate or self.candidate} "
                f"outcome={outcome} reason={reason}\n")

    def status(self, json_output=False):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            result = cli.cmd_status(
                SimpleNamespace(json=json_output, project=None), self.cfg, self.led)
        self.assertEqual(result, 0)
        return buf.getvalue()

    def test_long_stall_reports_count_elapsed_latest_action_offline(self):
        self.log.write_text(self.decision(26.5, candidate=self.head)
                            + self.decision(1, reason="rollback_excluded"))
        before = self.log.read_bytes()
        with patch.object(cli.subprocess, "run", wraps=subprocess.run) as run:
            output = self.status()
        self.assertIn("2 commits behind fetched origin/main", output)
        self.assertIn("blocked for 26h 30m", output)
        self.assertIn("rollback_excluded: origin/main is the rolled-back bad_sha", output)
        self.assertEqual(self.log.read_bytes(), before)
        self.assertEqual([call.args[0][3] for call in run.call_args_list],
                         ["rev-parse", "rev-list"])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        data = json.loads(self.status(json_output=True))["daemon_update_stall"]
        self.assertEqual(data["commits_behind"], 2)
        self.assertEqual(data["blocked_seconds"], 26 * 3600 + 30 * 60)
        self.assertEqual(data["blocked_since"], "2026-10-02T09:30:00+00:00")
        self.assertEqual(data["reason"], "rollback_excluded")

    def test_threshold_and_recent_delay(self):
        for hours, warns in ((23.999, False), (24, True)):
            with self.subTest(hours=hours):
                self.log.write_text(self.decision(hours))
                self.assertEqual("WARNING: daemon update stalled" in self.status(), warns)

    def test_warning_clears_when_checkout_catches_up(self):
        self.log.write_text(self.decision(30))
        self.git("checkout", "-q", "--detach", self.candidate)
        self.assertNotIn("daemon update stalled", self.status())
        self.assertNotIn("daemon_update_stall", json.loads(self.status(True)))
        # Even diagnostics naming the now-current HEAD cannot produce a warning.
        self.log.write_text(self.decision(30, head=self.candidate))
        self.assertNotIn("daemon update stalled", self.status())

    def test_nonblocked_and_unproven_entries_break_streak(self):
        for interruption in (
                self.decision(25, outcome="updated", reason="ci_and_tests_passed"),
                self.decision(25, outcome="unchanged", reason="already_current"),
                self.decision(25, outcome="rolled_back", reason="tick_failed"),
                self.decision(25, head=self.candidate),
                self.decision(25, head="unknown"),
                self.decision(25, reason="unrecognized"),
                "legacy or malformed diagnostic\n",
                self.decision(25).replace("2026-10-02", "2026-99-02"),
                self.decision(-1),
                self.decision(31),
        ):
            with self.subTest(interruption=interruption):
                self.log.write_text(self.decision(30) + interruption + self.decision(1))
                self.assertNotIn("daemon update stalled", self.status())

    def test_rejected_tests_and_unknown_candidate_continue_streak(self):
        self.log.write_text(self.decision(25, outcome="rejected", reason="tests_failed")
                            + self.decision(1, reason="fetch_failed", candidate="unknown"))
        output = self.status()
        self.assertIn("blocked for 25h 0m", output)
        self.assertIn("fetch_failed: check origin access", output)

    def test_missing_malformed_and_unreadable_diagnostics(self):
        self.assertNotIn("daemon update stalled", self.status())
        for content in ("", "malformed\n", self.decision(30) + "partial",
                        self.decision(30) + "\N{SNOWMAN}\n"):
            with self.subTest(content=content):
                self.log.write_text(content)
                self.assertNotIn("daemon update stalled", self.status())
        with patch("builtins.open", side_effect=PermissionError("unreadable")):
            self.assertNotIn("daemon update stalled", self.status())

    def test_unavailable_git_evidence_omits_warning(self):
        self.log.write_text(self.decision(30))
        for error in (FileNotFoundError("git"), subprocess.TimeoutExpired("git", 5),
                      subprocess.CalledProcessError(128, "git")):
            with self.subTest(error=error), patch.object(cli.subprocess, "run", side_effect=error):
                self.assertNotIn("daemon update stalled", self.status())
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.assertNotIn("daemon update stalled", self.status())


class StrayDesktopLockStatusTests(unittest.TestCase):
    """mahler#2057: a long-held stray desktop lock is a status warning with its fix."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name
        state = patch.object(cli.config, "STATE", tmp.name)
        state.start()
        self.addCleanup(state.stop)
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.now = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
        clock = patch.object(self.led, "now", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.cfg = {"defaults": {}, "platforms": {}, "projects": {}}

        lock = str(Path(self.state, "desktop.lock"))
        code = (f"import fcntl, os, time; fd = os.open({lock!r}, os.O_RDWR | os.O_CREAT); "
                "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)")
        self.holder = subprocess.Popen([sys.executable, "-c", code],
                                       stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.holder.stdout.close)
        self.addCleanup(self.holder.wait)
        self.addCleanup(self.holder.kill)
        self.assertEqual(self.holder.stdout.readline().strip(), "held")

    def marker(self, hours):
        Path(self.state, "desktop.lock.alert.feedfacefeedface").write_text(json.dumps({
            "pid": self.holder.pid, "cmd": "adb", "fix": "adb kill-server", "pinged": True,
            "first_seen": (self.now - timedelta(hours=hours)).timestamp()}))

    def status(self, json_output=False):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            self.assertEqual(cli.cmd_status(
                SimpleNamespace(json=json_output, project=None), self.cfg, self.led), 0)
        return buf.getvalue()

    def test_warning_and_json_after_two_hours(self):
        self.marker(3)
        self.assertIn(f"WARNING: PID {self.holder.pid} (adb) has held the desktop lock for 3h",
                      self.status())
        self.assertIn("Fix on the Mac mini: adb kill-server", self.status())
        holder = json.loads(self.status(json_output=True))["desktop_lock_holder"]
        self.assertEqual((holder["pid"], holder["fix"], holder["hours"]),
                         (self.holder.pid, "adb kill-server", 3.0))

    def test_quiet_before_two_hours(self):
        self.marker(1)
        self.assertNotIn("desktop lock", self.status())
        self.assertNotIn("desktop_lock_holder", json.loads(self.status(json_output=True)))


class StatusSummaryTests(StatusCliTests):
    SCRIPT = Path(cli.__file__).resolve().parent.parent / ".claude/skills/mini-status/mini-status.sh"

    def summary(self, project=None):
        buf = io.StringIO()
        with patch("sys.stdout", buf), patch.object(cli, "_launchctl_state", return_value="running"):
            rc = cli.cmd_status(SimpleNamespace(json=False, project=project, summary=True),
                                self.cfg, self.led)
        self.assertEqual(rc, 0)
        return buf.getvalue()

    def test_idle(self):
        out = self.summary()
        self.assertIn("Running:\n  none", out)
        self.assertIn("Shipped: 0", out)
        self.assertIn("no completed tick", out)

    def test_shipped_count_includes_post_merge_and_done_states(self):
        for project, number, state in (("proj", 101, "shipped"),
                                       ("proj", 102, "done"),
                                       ("other", 103, "shipped")):
            self.led.upsert_item(project, number, title=f"Completed item {number}",
                                 state=state)
        for project, expected in ((None, 3), ("proj", 2), ("other", 1)):
            with self.subTest(project=project):
                out = self.summary(project)
                self.assertEqual(int(out.splitlines()[-1].split(":")[1]), expected)
                for number in (101, 102, 103):
                    self.assertNotIn(f"#{number}", out)
                    self.assertNotIn(f"Completed item {number}", out)

    def test_busy_orders_sections_and_counts_shipped_only(self):
        self.led.upsert_item("proj", 1, title="Queued thing", state="ready")
        self.led.upsert_item("proj", 2, title="Secret shipped title", state="done")
        out = self.summary()
        self.assertIn("proj#1", out)
        self.assertNotIn("Secret shipped title", out)
        self.assertNotIn("proj#2", out)
        self.assertIn("Shipped: 1", out)
        heads = ["Needs you:", "Blocked/failed:", "Running:", "Next up:", "Quota:",
                 "Services:", "Errors 24h:", "Shipped:"]
        self.assertEqual([out.index(h) for h in heads], sorted(out.index(h) for h in heads))

    def test_blocked_and_needs_you_show_reason(self):
        self.led.upsert_item("proj", 3, title="Pick", state="needs_you", question="Which colour?")
        self.led.upsert_item("proj", 4, title="Broke", state="failed", summary="tests keep failing")
        out = self.summary()
        self.assertRegex(out, r"Needs you:\n  proj#3.*Which colour\?")
        self.assertIn("proj#4 failed: tests keep failing", out)

    def test_quota_exhausted(self):
        self.cfg["platforms"] = {"plat": {"kind": "claude", "enabled": True}}
        with patch.object(cli.router, "usage_state", return_value=("hard", "week at 99%")), \
                patch.object(cli.router, "window_countdowns", return_value=[("wk", "in 2h")]):
            out = self.summary()
        self.assertIn("plat hard week at 99% [wk in 2h]", out)

    def test_project_filter_explains_nothing_running(self):
        self.cfg["projects"]["other"] = {"enabled": True}
        self.led.upsert_item("proj", 5, title="Waits on you", state="needs_you", question="ok?")
        self.led.upsert_item("other", 6, title="Other work", state="ready")
        out = self.summary("proj")
        self.assertIn("nothing running on proj", out)
        self.assertNotIn("other#6", out)

    def _error_event(self, kind, project, hours_ago, detail):
        at = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
        self.led.event(kind, project, None, detail, at=at)

    def test_errors_are_not_evicted_by_newer_unrelated_events(self):
        self._error_event("pass_failed", "proj", 2, "buried-diagnostic")
        self._error_event("pass_failed", "proj", 25, "stale-diagnostic")
        for _ in range(201):
            self._error_event("synced", "proj", 1, "noise")
        out = self.summary()
        self.assertIn("buried-diagnostic", out)
        self.assertNotIn("stale-diagnostic", out)

    def test_project_errors_are_not_evicted_by_another_projects_errors(self):
        self._error_event("pass_failed", "proj", 2, "my-diagnostic")
        for _ in range(201):
            self._error_event("pass_failed", "other", 1, "their-diagnostic")
        out = self.summary("proj")
        self.assertIn("my-diagnostic", out)
        self.assertNotIn("their-diagnostic", out)

    def test_line_cap(self):
        for n in range(100):
            self.led.upsert_item("proj", n + 10, title="t", state="ready")
            self.led.upsert_item("proj", n + 500, title="t", state="failed", summary="x")
        out = self.summary()
        self.assertLessEqual(len(out.splitlines()), 40)
        self.assertIn("more)", out)

    def _run_script(self, env_extra, *args):
        bindir = tempfile.mkdtemp(dir=self.tmp.name)
        ssh = Path(bindir) / "ssh"
        ssh.write_text("#!/bin/sh\nexit 255\n")
        ssh.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k != "MAHLER_MINI_HOST"}
        env["PATH"] = f"{bindir}:{env['PATH']}"
        env.update(env_extra)
        return subprocess.run(["/bin/sh", str(self.SCRIPT), *args], env=env,
                              capture_output=True, text=True, timeout=30)

    def test_script_unreachable_host_one_line_nonzero(self):
        r = self._run_script({"MAHLER_MINI_HOST": "unreachable.invalid"})
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len((r.stdout + r.stderr).strip().splitlines()), 1)

    def test_script_requires_host(self):
        r = self._run_script({})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("MAHLER_MINI_HOST", r.stderr)


class InstalledMiniStatusSkillTests(unittest.TestCase):
    def test_readme_install_command_installs_and_runs_script(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        skill_dir = install_skill("mini-status", home)
        installed_files = {
            path.relative_to(skill_dir).as_posix()
            for path in skill_dir.rglob("*") if path.is_file()
        }
        self.assertEqual(installed_files, {"SKILL.md", "mini-status.sh"})

        bin_dir = home / "bin"
        bin_dir.mkdir()
        calls_file = home / "ssh-args.json"
        ssh = bin_dir / "ssh"
        ssh.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['FAKE_SSH_ARGS'], 'w') as stream:\n"
            "    json.dump(sys.argv[1:], stream)\n"
            "print('fixed summary')\n"
        )
        ssh.chmod(0o755)
        env = {
            "HOME": str(home),
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "MAHLER_MINI_HOST": "mini.invalid",
            "FAKE_SSH_ARGS": str(calls_file),
        }
        result = subprocess.run(
            [str(skill_dir / "mini-status.sh")],
            cwd=home,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "fixed summary\n")
        args = json.loads(calls_file.read_text())
        self.assertEqual(len(args), 6)
        self.assertEqual(args[:5], [
            "-o", "ConnectTimeout=10", "-o", "BatchMode=yes", "mini.invalid",
        ])
        self.assertTrue(args[5].endswith("mahler status --summary"))


if __name__ == "__main__":
    unittest.main()
