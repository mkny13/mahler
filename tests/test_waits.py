"""Conductor-side waits (DESIGN D52, mahler#1260)."""
import copy
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from unittest import mock

import tests
from mahler import config, finalize, no_change, ship, sync, waits
from mahler.ledger import CONDUCTOR, Ledger, iso, parse

T0 = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.now = T0
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"] = {"p": {"enabled": True, "repo": "x/p", "path": "/unused"}}
        self.pings, self.lines = [], []
        self.ctx = SimpleNamespace(
            cfg=self.cfg, led=self.led, dry_run=False, say=self.lines.append,
            policy=lambda project: config.project_policy(self.cfg, project),
            ping=lambda *a, **kw: self.pings.append((a, kw)))
        self.led.upsert_item("p", 1, title="t", state="verifying")

    def advance(self, **kw):
        self.now += timedelta(**kw)

    def record(self):
        return json.loads(self.led.get_kv("wait:p#1"))

    def hold(self, cause="capacity", **kw):
        waits.hold(self.led, "p", 1, cause, "because", resume=kw.pop("resume", "verifying"), **kw)

    def test_missing_ci_wakes_when_required_check_policy_is_removed(self):
        self.led.upsert_item("p", 1, pr=88)
        remote = mock.Mock()
        remote.pr_view.return_value = {"state": "OPEN", "headRefOid": "a",
                                       "baseRefName": "main", "baseRefOid": "base",
                                       "statusCheckRollup": []}
        remote.required_status_checks.return_value = set()
        self.ctx.gh = lambda project: remote
        self.hold("ci_missing", wake={"pr": 88, "sha": "a"})
        self.advance(minutes=16)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")

    def test_missing_ci_conflicting_pr_wakes_to_verifying(self):
        self.led.upsert_item("p", 1, pr=88)
        remote = mock.Mock()
        remote.pr_view.return_value = {"state": "OPEN", "headRefOid": "a",
                                       "mergeable": "CONFLICTING", "statusCheckRollup": []}
        remote.required_status_checks.return_value = {"tests"}
        self.ctx.gh = lambda project: remote
        self.hold("ci_missing", wake={"pr": 88, "sha": "a"})
        self.assertEqual(waits._wake_ci_missing(self.ctx, "p", self.led.item("p", 1),
                                                self.record()),
                         (True, "PR conflicts with base"))
        self.advance(minutes=16)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")

    def test_missing_ci_wake_requires_remote_progress(self):
        self.led.upsert_item("p", 1, pr=88)
        remote = mock.Mock()
        remote.required_status_checks.return_value = {"tests"}
        self.ctx.gh = lambda project: remote
        for state, sha, rollup, wakes in (
                ("OPEN", "a", [], False), ("OPEN", "a", None, False),
                ("OPEN", "b", [], True), ("OPEN", "a", [{"status": "IN_PROGRESS"}], True),
                ("CLOSED", "a", [], True), ("MERGED", "a", [], True)):
            with self.subTest(state=state, sha=sha, rollup=rollup):
                self.hold("ci_missing", wake={"pr": 88, "sha": "a"})
                since = self.record()["since"]
                remote.pr_view.return_value = {"state": state, "headRefOid": sha,
                                               "baseRefOid": "base", "statusCheckRollup": rollup}
                self.advance(minutes=16)
                waits.recheck(self.ctx, "p")
                self.assertEqual(self.led.item("p", 1)["state"], "verifying" if wakes else "waiting")
                if not wakes:
                    self.assertEqual(self.record()["since"], since)
        self.assertEqual(self.pings, [])

    def test_hold_sets_state_and_record_without_ping(self):
        self.hold()
        item = self.led.item("p", 1)
        self.assertEqual(item["state"], "waiting")
        rec = self.record()
        self.assertEqual((rec["cause"], rec["resume"], rec["checks"]), ("capacity", "verifying", 0))
        self.assertEqual(rec["bound_at"], item["state_changed_at"])
        self.assertEqual(self.pings, [])

    def test_capacity_wait_checks_occupancy_before_future_backoff_and_backstop(self):
        since = iso(T0 - timedelta(hours=80))
        self.hold(since=since, checks=7, wake={"role": "review"})
        record = self.record()
        record["next_at"] = iso(T0 + timedelta(hours=6))
        self.led.set_kv(waits.key("p", 1), json.dumps(record))
        wake = mock.Mock()
        with mock.patch("mahler.ship_reserve.capacity_wait_state",
                        return_value="occupied") as check, \
                mock.patch.dict(waits.WAKES, {"capacity": wake}):
            waits.recheck(self.ctx, "p")
        check.assert_called_once_with(self.ctx, "p", self.led.item("p", 1), "review")
        wake.assert_not_called()
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertEqual(self.record()["since"], since)
        self.assertEqual(self.record()["checks"], 7)
        self.assertEqual(self.pings, [])

        wake = mock.Mock(return_value=(True, "ready"))
        with mock.patch("mahler.ship_reserve.capacity_wait_state",
                        return_value="ready"), \
                mock.patch.dict(waits.WAKES, {"capacity": wake}):
            waits.recheck(self.ctx, "p")
        wake.assert_called_once()
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")
        self.assertEqual(self.pings, [])

    def test_external_service_retry_delay_and_backstop(self):
        self.hold("external_service", resume="ready", wake={"retry_after": 1000})
        self.assertEqual(self.record()["next_at"], iso(T0 + timedelta(seconds=1000)))
        self.advance(seconds=999)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.advance(seconds=1)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "ready")
        self.hold("external_service", since=iso(T0), checks=1)
        self.assertEqual(self.record()["next_at"], iso(self.now + timedelta(minutes=30)))
        self.now = T0 + timedelta(hours=72)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "needs_you")
        self.assertEqual(len(self.pings), 1)

    def test_stated_time_wakes_at_due_time_without_ping_or_charge(self):
        for resume in ("ready", "verifying"):
            with self.subTest(resume=resume):
                self.now = T0
                until = T0 + timedelta(days=5)
                self.hold("stated_time", resume=resume, wake={"until": iso(until)})
                self.assertEqual(self.record()["next_at"], iso(until))
                self.advance(days=3)
                waits.recheck(self.ctx, "p")
                self.assertEqual(self.led.item("p", 1)["state"], "waiting")
                self.assertEqual(self.record()["next_at"], iso(until))
                self.now = until
                waits.recheck(self.ctx, "p")
                item = self.led.item("p", 1)
                self.assertEqual((item["state"], item["attempts"], item["esc_tier"]),
                                 (resume, 0, 0))
                self.assertEqual(self.pings, [])

    def test_stated_time_backstop_starts_at_due_time(self):
        until = T0 + timedelta(days=5)
        self.hold("stated_time", wake={"until": iso(until)})
        self.advance(hours=72)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertEqual(self.pings, [])
        self.now = until + timedelta(hours=72)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "needs_you")
        self.assertEqual(len(self.pings), 1)

    def test_stated_time_early_check_keeps_original_due_time(self):
        until = T0 + timedelta(days=5)
        self.hold("stated_time", wake={"until": iso(until)})
        record = self.record()
        record["next_at"] = iso(T0)
        self.led.set_kv(waits.key("p", 1), json.dumps(record))
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertEqual(self.record()["next_at"], iso(until))
        self.assertEqual(self.pings, [])

    def test_dependency_vetting_is_a_known_cause_with_carry_forward(self):
        self.assertIn("dependency_vetting", waits.CAUSES)
        since, checks = waits.vetting_carry(self.led, "p", 1, 9, "gate")
        self.assertEqual((since, checks), (iso(T0), 0))
        waits.save_vetting_carry(self.led, "p", 1, 9, "gate", iso(T0), 3)
        self.advance(hours=2)
        self.assertEqual(waits.vetting_carry(self.led, "p", 1, 9, "gate"), (iso(T0), 3))
        self.advance(hours=13)          # manual retries cannot reset the wait age
        self.assertEqual(waits.vetting_carry(self.led, "p", 1, 9, "gate"), (iso(T0), 3))

    def test_dependency_vetting_failed_wake_updates_reason_and_carry(self):
        self.led.upsert_item("p", 1, pr=88)
        gh = SiteGH()
        self.ctx.gh = lambda project: gh
        self.hold("dependency_vetting", since=iso(T0),
                  wake={"pr": 88, "kind": "gate", "sha": "abc"})
        waits.save_vetting_carry(self.led, "p", 1, 88, "gate", iso(T0), 0)
        self.advance(minutes=15)
        detail = "unsupported dependency lockfile change: pnpm-lock.yaml"
        with mock.patch("mahler.ship._vet_gate", return_value=detail):
            waits.recheck(self.ctx, "p")

        record = self.record()
        self.assertEqual(record["checks"], 1)
        self.assertIn("pnpm-lock.yaml", record["reason"])
        self.assertIn("Revert that dependency/lockfile update together", record["reason"])
        self.assertIn("pnpm-lock.yaml", waits._last_state_reason(self.led, "p", 1))
        self.assertEqual(waits.vetting_carry(self.led, "p", 1, 88, "gate"),
                         (iso(T0), 1))
        self.advance(hours=13)
        self.assertEqual(waits.vetting_carry(self.led, "p", 1, 88, "gate"),
                         (iso(T0), 1))

    def _vetting_wait(self, view_extra=None):
        self.led.upsert_item("p", 1, pr=88)
        gh = SiteGH()
        if view_extra:
            orig = gh.pr_view
            gh.pr_view = lambda pr: {**orig(pr), **view_extra}
        self.ctx.gh = lambda project: gh
        self.hold("dependency_vetting", since=iso(T0),
                  wake={"pr": 88, "kind": "gate", "sha": "abc"})
        waits.save_vetting_carry(self.led, "p", 1, 88, "gate", iso(T0), 0)
        self.advance(minutes=15)

    def test_dependency_vetting_conflicting_pr_wakes_to_verifying(self):
        self._vetting_wait({"mergeable": "CONFLICTING"})
        with mock.patch("mahler.ship._vet_gate", return_value="published less than 14 days ago: ws") as gate:
            waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")
        gate.assert_not_called()

    def test_dependency_vetting_advisory_block_wakes_to_verifying(self):
        self._vetting_wait()
        with mock.patch("mahler.ship._vet_gate", return_value=("high/critical advisory: ws", None)):
            waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")

    def test_dependency_vetting_age_block_keeps_waiting(self):
        self._vetting_wait({"mergeable": "MERGEABLE"})
        eligible = iso(T0 + timedelta(days=5))
        with mock.patch("mahler.ship._vet_gate", return_value=("published less than 14 days ago: ws", eligible)):
            waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")

    def test_existing_age_wait_rechecks_once_before_due_and_wakes_for_pin(self):
        from mahler.dependency_vetting import VettingDetail
        self.led.upsert_item("p", 1, pr=88)
        self.ctx.gh = lambda project: SiteGH()
        eligible = iso(T0 + timedelta(days=5))
        self.hold("dependency_vetting", wake={"pr": 88, "kind": "gate",
                                             "sha": "abc", "eligible_at": eligible})
        detail = VettingDetail("published less than 14 days ago: child",
                               fix_hint="Pin child to 1.2.4")
        with mock.patch("mahler.ship._vet_gate", return_value=(detail, eligible)) as gate:
            waits.recheck(self.ctx, "p")
        gate.assert_called_once()
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")

    def test_existing_age_wait_without_pin_does_not_poll_each_tick(self):
        self.led.upsert_item("p", 1, pr=88)
        self.ctx.gh = lambda project: SiteGH()
        eligible = iso(T0 + timedelta(days=5))
        self.hold("dependency_vetting", wake={"pr": 88, "kind": "gate",
                                             "sha": "abc", "eligible_at": eligible})
        with mock.patch("mahler.ship._vet_gate", return_value=(
                "published less than 14 days ago: child", eligible)) as gate:
            waits.recheck(self.ctx, "p")
            waits.recheck(self.ctx, "p")
        gate.assert_called_once()
        record = self.record()
        self.assertEqual(record["wake"]["fixable_checked_sha"], "abc")
        self.assertEqual(record["next_at"], iso(T0 + timedelta(days=5, minutes=10)))
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")

    def test_age_wait_stamped_by_older_logic_rechecks_once_and_wakes_for_pin(self):
        from mahler.dependency_vetting import VettingDetail
        self.led.upsert_item("p", 1, pr=88)
        self.ctx.gh = lambda project: SiteGH()
        eligible = iso(T0 + timedelta(days=5))
        self.hold("dependency_vetting", wake={"pr": 88, "kind": "gate", "sha": "abc",
                                             "eligible_at": eligible,
                                             "fixable_checked_sha": "abc"})
        detail = VettingDetail("published less than 14 days ago: child",
                               fix_hint="Pin child to 1.2.4")
        with mock.patch("mahler.ship._vet_gate", return_value=(detail, eligible)) as gate:
            waits.recheck(self.ctx, "p")
        gate.assert_called_once()
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")

    def test_age_wait_stamped_by_older_logic_stamps_version_and_stops_polling(self):
        self.led.upsert_item("p", 1, pr=88)
        self.ctx.gh = lambda project: SiteGH()
        eligible = iso(T0 + timedelta(days=5))
        self.hold("dependency_vetting", wake={"pr": 88, "kind": "gate", "sha": "abc",
                                             "eligible_at": eligible,
                                             "fixable_checked_sha": "abc"})
        with mock.patch("mahler.ship._vet_gate", return_value=(
                "published less than 14 days ago: child", eligible)) as gate:
            waits.recheck(self.ctx, "p")
            waits.recheck(self.ctx, "p")
        gate.assert_called_once()
        self.assertEqual(self.record()["wake"]["fixable_check_version"],
                         waits.FIXABLE_CHECK_VERSION)
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")

    def test_existing_age_wait_lookup_failure_uses_backoff(self):
        self.led.upsert_item("p", 1, pr=88)
        remote = mock.Mock()
        remote.pr_view.side_effect = RuntimeError("unavailable")
        self.ctx.gh = lambda project: remote
        eligible = iso(T0 + timedelta(days=5))
        self.hold("dependency_vetting", wake={"pr": 88, "kind": "gate",
                                             "sha": "abc", "eligible_at": eligible})
        waits.recheck(self.ctx, "p")
        waits.recheck(self.ctx, "p")
        remote.pr_view.assert_called_once()
        self.assertTrue(self.record()["transient"])
        self.assertGreater(parse(self.record()["next_at"]), T0)

    def test_dependency_vetting_evidence_kind_failed_wake_keeps_concrete_cause(self):
        self.led.upsert_item("p", 1, pr=88)
        gh = SiteGH()
        comments = []
        gh.comment = lambda n, body: comments.append((n, body))
        self.ctx.gh = lambda project: gh
        self.hold("dependency_vetting", since=iso(T0),
                  wake={"pr": 88, "kind": "evidence", "sha": "abc"})
        waits.save_vetting_carry(self.led, "p", 1, 88, "evidence", iso(T0), 0)
        detail = "unsupported dependency lockfile change: pnpm-lock.yaml"
        for _ in range(2):
            self.advance(minutes=15 if not comments else 60)
            with mock.patch("mahler.ship._vet_gate", return_value=detail):
                waits.recheck(self.ctx, "p")
        record = self.record()
        for text in (record["reason"], waits._last_state_reason(self.led, "p", 1)):
            for want in ("pnpm-lock.yaml", "PR #88", "Revert that dependency/lockfile update together",
                         "add vetted support"):
                self.assertIn(want, text)
        self.assertEqual(len(comments), 1)
        self.assertTrue(comments[0][1].startswith("<!-- mahler:agent -->\n"))
        self.assertEqual(waits.vetting_carry(self.led, "p", 1, 88, "evidence"), (iso(T0), 2))
        self.assertIn("missing or disputed", ship.vetting_reason(88, "", kind="evidence"))

    def test_identical_evidence_waits_for_conductor_fix_and_revets_current_head(self):
        self.led.upsert_item("p", 1, pr=88)
        gh = mock.Mock()
        mahler_gh = mock.Mock()
        issues = {}
        mahler_gh.issue_by_marker.side_effect = lambda marker: issues.get(marker)
        def create_issue(title, body, labels=()):
            marker = "<!-- mahler:conductor-gap:p#1:evidence -->"
            self.assertIn(marker, body)
            for text in ("x/p#1", "x/p#88", "abc", "identical evidence"):
                self.assertIn(text, body)
            issues[marker] = "https://github.com/mkny13/mahler/issues/99"
            return issues[marker]
        mahler_gh.create_issue.side_effect = create_issue
        mahler_gh.issue_state.return_value = "OPEN"
        view = {"state": "OPEN", "headRefOid": "abc", "baseRefName": "main", "baseRefOid": "base"}
        gh.pr_view.return_value = view
        self.ctx.gh = lambda project: mahler_gh if project == "mahler" else gh
        evidence_key = "dependency-vetting-evidence:p#1:88:abc"
        self.led.set_kv(evidence_key, json.dumps(
            {"sha": "abc", "clean": True, "findings": []}))
        self.led.set_kv("review:p#1", "failed review")
        ship._hold_dependency_vetting(self.ctx, "p", self.led.item("p", 1),
                                      88, gh, view, "", kind="evidence")
        with mock.patch("mahler.ship._vet_gate", return_value=(None, None)) as vet:
            self.advance(minutes=15)
            waits.recheck(self.ctx, "p")
            self.assertEqual(self.led.item("p", 1)["state"], "waiting")
            self.assertEqual(self.led.get_kv("review:p#1"), "failed review")
            self.advance(minutes=30)
            waits.recheck(self.ctx, "p")
            self.assertEqual(self.led.item("p", 1)["state"], "waiting")
            self.assertEqual(self.record()["cause"], "conductor_gap")
            self.assertEqual(self.record()["wake"]["issue"], 99)
            self.advance(hours=100)
            waits.recheck(self.ctx, "p")
            self.assertEqual(self.led.item("p", 1)["state"], "waiting")
            self.assertEqual(mahler_gh.create_issue.call_count, 1)
            mahler_gh.issue_state.return_value = "CLOSED"
            gh.pr_view.return_value = {**view, "headRefOid": "def"}
            self.advance(hours=7)
            vet.return_value = ("registry unavailable", None)
            waits.recheck(self.ctx, "p")
            self.assertEqual(self.led.item("p", 1)["state"], "waiting")
            self.assertEqual(self.led.get_kv("review:p#1"), "failed review")
            vet.return_value = (None, None)
            self.advance(hours=7)
            waits.recheck(self.ctx, "p")
            self.assertEqual(self.led.item("p", 1)["state"], "verifying")
            self.assertEqual(vet.call_args.args[-1]["headRefOid"], "def")
            self.assertFalse(self.led.get_kv("review:p#1"))
        self.assertEqual(self.pings, [])

    def test_conductor_gap_creation_failure_retries_and_reuses_marker(self):
        self.led.upsert_item("p", 1, pr=88)
        gh, mahler_gh = mock.Mock(), mock.Mock()
        gh.pr_view.return_value = {"state": "OPEN", "headRefOid": "abc", "baseRefOid": "base"}
        self.ctx.gh = lambda project: mahler_gh if project == "mahler" else gh
        mahler_gh.issue_by_marker.side_effect = [
            None, "https://github.com/mkny13/mahler/issues/99"]
        mahler_gh.create_issue.side_effect = RuntimeError("response lost")
        self.hold("dependency_vetting", wake={"pr": 88, "kind": "evidence",
                                              "sha": "abc", "evidence": None})
        with mock.patch("mahler.ship._vet_gate", return_value=(None, None)):
            self.advance(minutes=15)
            waits.recheck(self.ctx, "p")
            self.advance(minutes=30)
            waits.recheck(self.ctx, "p")
            self.assertEqual(self.led.item("p", 1)["state"], "waiting")
            self.assertEqual(self.record()["cause"], "dependency_vetting")
            self.advance(hours=72)
            waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertEqual(self.record()["cause"], "conductor_gap")
        self.assertEqual(mahler_gh.create_issue.call_count, 1)
        self.assertEqual(self.pings, [])

    def test_evidence_wait_resumes_when_evidence_or_head_changes(self):
        for new_sha in ("abc", "def"):
            with self.subTest(sha=new_sha):
                self.led.upsert_item("p", 1, pr=88)
                gh = mock.Mock()
                view = {"state": "OPEN", "headRefOid": "abc", "baseRefName": "main"}
                self.ctx.gh = lambda project: gh
                self.led.set_kv("dependency-vetting-evidence:p#1:88:abc",
                                json.dumps({"sha": "abc", "clean": True, "findings": []}))
                ship._hold_dependency_vetting(self.ctx, "p", self.led.item("p", 1),
                                              88, gh, view, "", kind="evidence")
                self.led.set_kv("review:p#1", "failed review")
                gh.pr_view.return_value = {**view, "headRefOid": new_sha}
                def regenerate(*args):
                    evidence = {"sha": new_sha, "clean": True, "findings": []}
                    if new_sha == "abc":
                        evidence = {**evidence, "clean": False, "findings": [{"name": "undici"}]}
                    self.led.set_kv("dependency-vetting-evidence:p#1:88:" + new_sha,
                                    json.dumps(evidence))
                self.advance(hours=1)
                with mock.patch("mahler.ship._vet_gate", side_effect=regenerate):
                    waits.recheck(self.ctx, "p")
                self.assertEqual(self.led.item("p", 1)["state"], "verifying")
                self.assertFalse(self.led.get_kv("review:p#1"))

    def test_dependency_vetting_comment_failure_retries_on_same_cause(self):
        self.led.upsert_item("p", 1, pr=88)
        gh = SiteGH()
        comments = []

        def comment(number, body):
            comments.append((number, body))
            if len(comments) == 1:
                raise RuntimeError("transient GitHub failure")

        gh.comment = comment
        self.ctx.gh = lambda project: gh
        self.hold("dependency_vetting", since=iso(T0),
                  wake={"pr": 88, "kind": "gate", "sha": "abc"})
        waits.save_vetting_carry(self.led, "p", 1, 88, "gate", iso(T0), 0)
        detail = "unsupported dependency lockfile change: pnpm-lock.yaml"
        key = "dependency-vetting-cause:p#1:88:abc"

        for _ in range(2):
            self.advance(minutes=15 if not comments else 60)
            with mock.patch("mahler.ship._vet_gate", return_value=detail):
                waits.recheck(self.ctx, "p")
            record = self.record()
            self.assertIn("pnpm-lock.yaml", record["reason"])
            self.assertIn("pnpm-lock.yaml", waits._last_state_reason(self.led, "p", 1))
            if len(comments) == 1:
                self.assertIsNone(self.led.get_kv(key))

        self.assertEqual(len(comments), 2)
        self.assertEqual(self.led.get_kv(key), "commented")
        self.assertEqual(record["checks"], 2)
        self.assertEqual(waits.vetting_carry(self.led, "p", 1, 88, "gate")[1], 2)

    def test_vetting_wait_age_only_does_not_escalate_at_72h_and_resumes_at_eligible_plus_margin(self):
        self.led.upsert_item("p", 1, pr=88)
        gh = SiteGH()
        self.ctx.gh = lambda project: gh
        eligible_at = iso(T0 + timedelta(days=8))
        self.hold("dependency_vetting", since=iso(T0),
                  wake={"pr": 88, "kind": "gate", "sha": "abc", "eligible_at": eligible_at})
        waits.save_vetting_carry(self.led, "p", 1, 88, "gate", iso(T0), 0)

        # Advance to 72h (the normal wait_escalate_hours backstop threshold)
        self.advance(hours=72)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertEqual(self.pings, [])
        self.assertIsNotNone(waits.load(self.led, "p", 1))

        # Advance to eligible_at + margin (8 days + 10 minutes)
        # Recheck gate passes -> wait is over, resumes to verifying
        self.advance(days=5, minutes=10)
        with mock.patch("mahler.ship._vet_gate", return_value=(None, None)):
            waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")
        self.assertIsNone(waits.load(self.led, "p", 1))
        self.assertEqual(self.pings, [])

    def test_vetting_wait_transient_error_leaves_age_clock_untouched(self):
        self.led.upsert_item("p", 1, pr=88)
        gh = SiteGH()
        self.ctx.gh = lambda project: gh
        eligible_at = iso(T0 + timedelta(days=8))
        self.hold("dependency_vetting", since=iso(T0),
                  wake={"pr": 88, "kind": "gate", "sha": "abc", "eligible_at": eligible_at})
        waits.save_vetting_carry(self.led, "p", 1, 88, "gate", iso(T0), 0)

        # Advance past 72h: still waiting, no ping, because eligible_at is still in future
        self.advance(hours=72)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertEqual(self.pings, [])

        # Gate recheck at eligible_at + margin produces a transient lookup error
        self.advance(days=5, minutes=10)
        detail = "registry/advisory lookup failed: The read operation timed out"
        with mock.patch("mahler.ship._vet_gate", return_value=(detail, None)):
            waits.recheck(self.ctx, "p")

        rec = self.record()
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertEqual(rec["wake"]["eligible_at"], eligible_at)
        self.assertEqual(rec["since"], iso(T0))
        self.assertEqual(self.pings, [])

        # 30 min later on backoff(2), gate recheck passes and resumes
        self.advance(minutes=30)
        with mock.patch("mahler.ship._vet_gate", return_value=(None, None)):
            waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")

    def test_transient_vetting_wait_without_age_marker_does_not_escalate(self):
        self.led.upsert_item("p", 1, pr=88)
        gh = SiteGH()
        self.ctx.gh = lambda project: gh
        detail = "registry/advisory lookup failed: The read operation timed out"
        ship._hold_dependency_vetting(
            self.ctx, "p", self.led.item("p", 1), 88, gh,
            {"headRefOid": "abc"}, detail)

        self.advance(hours=72)
        with mock.patch("mahler.ship._vet_gate", return_value=(detail, None)):
            waits.recheck(self.ctx, "p")

        record = self.record()
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertTrue(record.get("transient"))
        self.assertEqual(record["since"], iso(T0))
        self.assertEqual(self.pings, [])

        # A real blocker replaces the transient failure and starts its own backstop clock.
        self.advance(minutes=30)
        blocker = "unsupported dependency lockfile change: pnpm-lock.yaml"
        with mock.patch("mahler.ship._vet_gate", return_value=(blocker, None)):
            waits.recheck(self.ctx, "p")
        blocker_since = self.record()["since"]
        self.assertEqual(blocker_since, iso(self.now))
        self.assertNotIn("transient", self.record())

        self.advance(hours=71)
        with mock.patch("mahler.ship._vet_gate", return_value=(blocker, None)):
            waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertEqual(self.pings, [])

        self.advance(hours=1)
        with mock.patch("mahler.ship._vet_gate", return_value=(blocker, None)):
            waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "needs_you")
        self.assertEqual(len(self.pings), 1)

    def test_vetting_wait_non_age_blocker_clears_eligible_at_and_escalates_under_normal_backstop(self):
        self.led.upsert_item("p", 1, pr=88)
        gh = SiteGH()
        self.ctx.gh = lambda project: gh
        eligible_at = iso(T0 + timedelta(days=8))
        self.hold("dependency_vetting", since=iso(T0),
                  wake={"pr": 88, "kind": "gate", "sha": "abc", "eligible_at": eligible_at})
        waits.save_vetting_carry(self.led, "p", 1, 88, "gate", iso(T0), 0)

        # Gate produces a permanent non-age blocker (e.g. an unsupported lockfile) at eligible_at + margin
        self.advance(days=8, minutes=10)
        detail = "unsupported dependency lockfile change: pnpm-lock.yaml"
        with mock.patch("mahler.ship._vet_gate", return_value=(detail, None)):
            waits.recheck(self.ctx, "p")

        rec = self.record()
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertNotIn("eligible_at", rec["wake"])

        # Now advance 72h from that recheck -> normal backstop triggers needs_you
        self.advance(hours=72)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "needs_you")
        self.assertEqual(len(self.pings), 1)
        self.assertIsNone(waits.load(self.led, "p", 1))

    def test_unknown_cause_raises(self):
        with self.assertRaises(ValueError):
            waits.hold(self.led, "p", 1, "bogus", "x", resume="ready")
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")

    def test_recheck_before_next_at_does_nothing(self):
        self.hold()
        self.advance(minutes=5)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertEqual(self.record()["checks"], 0)

    def test_time_wake_resumes_when_next_at_reached(self):
        self.hold("github", resume="ready")
        self.advance(minutes=15)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "ready")
        self.assertFalse(self.led.get_kv("wait:p#1"))

    def test_ci_repo_wide_stays_then_resumes_when_blocker_clears(self):
        self.hold("ci_repo_wide")
        self.led.set_kv("ci_blocker:p", json.dumps({"reason": "x"}))
        self.advance(minutes=15)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.assertEqual(self.record()["checks"], 1)
        self.led.set_kv("ci_blocker:p", "")
        self.advance(minutes=30)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")
        self.assertFalse(self.led.get_kv("wait:p#1"))

    def test_backoff_sequence(self):
        self.assertEqual([waits.backoff(i) for i in range(1, 9)],
                         [timedelta(minutes=m) for m in (15, 30, 60, 120, 240, 360, 360, 360)])
        self.hold("ci_repo_wide")
        self.led.set_kv("ci_blocker:p", json.dumps({"reason": "x"}))
        for expected in (30, 60, 120):
            self.advance(minutes=int(
                (parse(self.record()["next_at"]) - self.now).total_seconds() // 60))
            waits.recheck(self.ctx, "p")
            rec = self.record()
            self.assertEqual(parse(rec["next_at"]) - self.now, timedelta(minutes=expected))

    def test_stale_bound_at_gets_fresh_other_record(self):
        self.hold("ci_repo_wide")
        self.advance(minutes=1)
        self.led.set_state("p", 1, "waiting", "re-entered", question=None)
        self.advance(minutes=1)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        rec = self.record()
        self.assertEqual(rec["cause"], "other")
        self.assertEqual(rec["bound_at"], self.led.item("p", 1)["state_changed_at"])

    def test_missing_record_gets_fresh_other_record(self):
        self.led.set_state("p", 1, "waiting", "legacy")
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.record()["cause"], "other")

    def test_backstop_escalates_once_with_one_ping(self):
        self.hold("github")
        self.advance(hours=72)
        waits.recheck(self.ctx, "p")
        item = self.led.item("p", 1)
        self.assertEqual(item["state"], "needs_you")
        self.assertIn("Waiting on github for 72h: because", item["question"])
        self.assertIn("[OPTIONS: retry now | park]", item["question"])
        self.assertFalse(self.led.get_kv("wait:p#1"))
        self.assertEqual(len(self.pings), 1)
        self.advance(hours=1)
        waits.recheck(self.ctx, "p")
        self.assertEqual(len(self.pings), 1)

    def test_conductor_check_wait_stays_waiting_until_backstop(self):
        self.hold("conductor_check", resume="ready")
        for _ in range(3):
            self.advance(hours=7)
            waits.recheck(self.ctx, "p")
            self.assertEqual(self.led.item("p", 1)["state"], "waiting")
        self.advance(hours=72)
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.led.item("p", 1)["state"], "needs_you")

    def test_go_on_waiting_item_resumes_ready_and_clears_record(self):
        self.hold()
        sync._apply_instruction(self.ctx, "p", self.led.item("p", 1), "go", None)
        self.assertEqual(self.led.item("p", 1)["state"], "ready")
        self.assertFalse(self.led.get_kv("wait:p#1"))

    def test_park_on_waiting_item_clears_record(self):
        self.hold()
        sync._apply_instruction(self.ctx, "p", self.led.item("p", 1), "park", None)
        self.assertEqual(self.led.item("p", 1)["state"], "parked")
        self.assertFalse(self.led.get_kv("wait:p#1"))

    def test_waiting_has_github_label(self):
        from mahler import gh
        self.assertEqual(gh.STATE_LABELS["waiting"], "mahler:waiting")
        self.assertIn("mahler:waiting", gh.LABEL_COLORS)


class SiteGH:
    """Just enough GitHub for the escalation sites (mahler#1261)."""

    def __init__(self):
        self.base_rollup = []
        self.pr_rollup = [{"name": "test", "conclusion": "FAILURE"}]

    def base_checks(self, base):
        return self.base_rollup

    def required_status_checks(self, base):
        return set()

    def pr_view(self, pr):
        return {"state": "OPEN", "headRefOid": "abc", "baseRefOid": "base", "headRefName": "b",
                "baseRefName": "main", "statusCheckRollup": self.pr_rollup}

    def failed_run_log(self, branch, tail=150):
        return 1, "red"

    def comment(self, n, body):
        pass

    def issue_state(self, n):
        return "OPEN"


class SiteTests(unittest.TestCase):
    """Each conductor-side escalation site waits instead of asking the owner (#1261)."""

    def setUp(self):
        self.now = T0
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"] = {"p": {"enabled": True, "repo": "x/p", "path": "/unused"}}
        self.pings, self.lines = [], []
        self.gh = SiteGH()
        self.ctx = SimpleNamespace(
            cfg=self.cfg, led=self.led, dry_run=False, say=self.lines.append,
            policy=lambda project: config.project_policy(self.cfg, project),
            ping=lambda *a, **kw: self.pings.append((a, kw)), gh=lambda project: self.gh,
            burst_lines=None)
        self.led.upsert_item("p", 1, title="t", state="verifying", pr=88, branch="b",
                             sorted_at=iso(T0))

    def advance(self, **kw):
        self.now += timedelta(**kw)

    def item(self):
        return self.led.item("p", 1)

    def record(self):
        return json.loads(self.led.get_kv("wait:p#1"))

    def assert_waiting(self, cause, resume="verifying"):
        self.assertEqual(self.item()["state"], "waiting")
        self.assertIsNone(self.item()["question"])
        rec = self.record()
        self.assertEqual((rec["cause"], rec["resume"]), (cause, resume))
        self.assertEqual(self.pings, [])

    def recheck_after(self, **kw):
        self.advance(**kw)
        waits.recheck(self.ctx, "p")

    # site 1
    def test_ci_pending_timeout_waits_and_restarts_timer_on_wake(self):
        view = {"headRefOid": "abc"}
        ship._ci_pending(self.ctx, "p", self.item(), 88, view)
        self.assertEqual(self.item()["state"], "verifying")
        self.advance(minutes=61)
        ship._ci_pending(self.ctx, "p", self.item(), 88, view)
        self.assert_waiting("ci_stalled")
        self.assertIsNone(self.led.lease("p", 1))
        self.recheck_after(minutes=15)
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.led.get_kv("ci:p#1:88"))

    # site 2
    def test_merge_queue_timeout_waits_and_resets_queue_since(self):
        self.led.set_kv("queue:p#1:88", json.dumps({"sha": "abc", "since": iso(self.now)}))
        self.advance(minutes=61)
        ship._merge_queued(self.ctx, "p", self.item(), 88, {"headRefOid": "abc"})
        self.assert_waiting("merge_queue")
        self.recheck_after(minutes=15)
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(json.loads(self.led.get_kv("queue:p#1:88"))["since"], iso(self.now))

    # site 3
    def test_missing_tier_waits_and_resumes_when_a_route_appears(self):
        ship._capacity_wait(self.ctx, "p", self.item(), "reviewfix-status:p#1", "abc",
                            "no route", "fix", ([], None, None), 0)
        self.assert_waiting("capacity")
        self.assertEqual(self.record()["wake"], {"role": "fix"})
        with mock.patch("mahler.router.pick_for_project", return_value=(None, ["x"])):
            self.recheck_after(minutes=15)
        self.assertEqual(self.item()["state"], "waiting")
        with mock.patch("mahler.router.pick_for_project", return_value=("claude", [])) as pick:
            self.recheck_after(minutes=30)
        self.assertEqual(pick.call_args.args[3], "fix")
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.led.get_kv("reviewfix-status:p#1"))

    def test_expired_capacity_wait_waits(self):
        status = "review-wait:p#1"
        self.led.set_kv(status, json.dumps({"sha": "abc", "at": iso(self.now - timedelta(hours=30))}))
        ship._capacity_wait(self.ctx, "p", self.item(), status, "abc", "busy", "review",
                            (["claude"], None, None))
        self.assert_waiting("capacity")
        self.assertEqual(self.record()["wake"], {"role": "review"})

    def test_legacy_capacity_marker_becomes_capacity_wait(self):
        self.led.set_state("p", 1, "needs_you", "old", question="old pause")
        ship._mark_capacity_wait(self.led, "p", self.item(), "review")
        ship.recover_capacity_waits(self.ctx, "p")
        self.assert_waiting("capacity")
        self.assertEqual(self.record()["wake"], {"role": "review"})
        self.assertFalse(self.led.get_kv("capacity-stranded:p#1"))

    # site 5 wake (the launch site is covered in test_tick_capacity)
    def test_worktree_conflict_wakes_when_branch_is_free_or_lease_gone(self):
        waits.hold(self.led, "p", 1, "worktree_conflict", "x", resume="verifying",
                   wake={"branch": "b", "path": "/elsewhere", "holder": None})
        with mock.patch("mahler.runner.find_worktree_for_branch", return_value="/elsewhere"):
            self.recheck_after(minutes=15)
        self.assertEqual(self.item()["state"], "waiting")
        with mock.patch("mahler.runner.find_worktree_for_branch", return_value=None) as find:
            self.recheck_after(minutes=30)
        find.assert_called_once_with("/unused", "b")
        self.assertEqual(self.item()["state"], "verifying")
        self.led.claim("p", 1, "human:mike", "interactive", 30)
        waits.hold(self.led, "p", 1, "worktree_conflict", "x", resume="verifying",
                   wake={"branch": "b", "path": "/elsewhere", "holder": "human:mike"})
        with mock.patch("mahler.runner.find_worktree_for_branch", return_value="/elsewhere"):
            self.recheck_after(minutes=15)
            self.assertEqual(self.item()["state"], "waiting")
            self.led.release("p", 1, holder="human:mike")
            self.recheck_after(minutes=30)
        self.assertEqual(self.item()["state"], "verifying")

    # site 6
    def red_ci(self, attempts=3):
        self.led.upsert_item("p", 1, attempts=attempts - 1, esc_tier=1, esc_fails=1)
        view = self.gh.pr_view(88)
        with mock.patch("mahler.ship.start", return_value=False):
            ship._red_ci(self.ctx, "p", self.item(), 88, view)

    def test_red_ci_at_max_attempts_repo_wide_waits_without_charge(self):
        self.gh.base_rollup = [{"name": "test", "conclusion": "FAILURE"}]
        self.red_ci()
        self.assert_waiting("ci_repo_wide")
        item = self.item()
        self.assertEqual((item["attempts"], item["esc_tier"], item["esc_fails"]), (2, 1, 1))
        self.assertFalse(self.led.get_kv("red:p#1:88:abc"))
        self.assertIsNone(self.led.lease("p", 1))

    def test_red_ci_at_max_attempts_with_active_blocker_waits_then_resumes(self):
        self.led.set_kv("ci_blocker:p", json.dumps({"reason": "x"}))
        self.red_ci()
        self.assert_waiting("ci_repo_wide")
        self.assertEqual(self.item()["attempts"], 2)
        self.recheck_after(minutes=15)
        self.assertEqual(self.item()["state"], "waiting")
        self.led.set_kv("ci_blocker:p", "")
        self.recheck_after(minutes=30)
        self.assertEqual(self.item()["state"], "verifying")

    def test_red_ci_at_max_attempts_on_own_failure_still_fails(self):
        self.gh.base_rollup = [{"name": "lint", "conclusion": "FAILURE"}]
        self.red_ci()
        self.assertEqual(self.item()["state"], "failed")
        self.assertEqual(self.item()["attempts"], 3)

    # site 7
    def test_inconclusive_review_cap_waits_six_hours_then_prefers_others(self):
        sha = "abc"
        seen = [{"run_id": i, "platform": f"p{i}"} for i in (1, 2, 3)]
        self.led.set_kv(f"reviewinconclusive:p#1:{sha}", json.dumps(seen))
        self.led.set_kv(finalize._review_kv_key("p", 1), json.dumps({"sha": sha, "run_id": 4}))
        e = SimpleNamespace(led=self.led, project="p", number=1, reason=None, outcome="x",
                            run={"id": 4, "platform": "p4"},
                            set_state=lambda state, why, **cols: self.led.set_state(
                                "p", 1, state, why, **cols))
        e.ping = lambda *a, **kw: self.pings.append((a, kw))
        finalize._review_inconclusive(e)
        self.assert_waiting("review_inconclusive")
        self.assertEqual(parse(self.record()["next_at"]) - self.now, timedelta(hours=6))
        self.recheck_after(minutes=15)
        self.assertEqual(self.item()["state"], "waiting")
        self.recheck_after(hours=6)
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.led.get_kv(f"reviewinconclusive:p#1:{sha}"))
        avoid = json.loads(self.led.get_kv(f"reviewinconclusive-avoid:p#1:{sha}"))
        self.assertEqual({r["platform"] for r in avoid}, {"p1", "p2", "p3", "p4"})

    def test_exhausted_no_change_claim_wakes_with_reset_counter(self):
        no_change.save(self.led, "p", 1, {"phase": "exhausted", "base_sha": "base",
                                          "inconclusive": 4})
        waits.hold(self.led, "p", 1, "review_inconclusive", "x", resume="verifying",
                   wake={"sha": "base"})
        self.recheck_after(hours=6)
        self.assertEqual(self.item()["state"], "verifying")
        record = no_change.read(self.led, "p", 1)
        self.assertEqual((record["phase"], record["inconclusive"]), ("waiting", 0))


class InconclusiveRecoveryTests(SiteTests):
    """Holds caused by discarded review verdicts recover on the next tick (#2327)."""

    LINE = "Done looks like: every frame shows its source."

    def setUp(self):
        super().setUp()
        self.led.upsert_item("p", 1, issue_body="## Problem\n\n" + self.LINE + "\n")

    def held(self, **entry):
        rid = self.led.create_run(project="p", number=1, role="review", platform="claude",
                                  epoch=1, status="ended")
        self.led.update_run(rid, outcome="REVIEW-FAIL")
        self.led.set_kv("reviewinconclusive:p#1:abc", json.dumps(
            [{"run_id": rid, "platform": "claude", **entry}]))
        waits.hold(self.led, "p", 1, "review_inconclusive", "x", resume="verifying",
                   wake={"sha": "abc"})
        return rid

    def payload(self, done_when):
        return json.dumps({"findings": [dict(
            severity="blocking", category="scope", location="a.py:1", scenario="s",
            consequence="c", done_when=done_when)]})

    def test_stored_payload_that_now_parses_becomes_the_verdict(self):
        rid = self.held(sha="abc", verb="REVIEW-FAIL", text=self.payload(self.LINE))
        waits.recheck(self.ctx, "p")
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.led.get_kv("wait:p#1"))
        info = json.loads(self.led.get_kv("review:p#1"))
        self.assertEqual((info["verdict"], info["sha"], info["pr"], info["run_id"]),
                         ("fail", "abc", 88, rid))
        self.assertIn("a.py:1", info["findings"])
        self.assertEqual(len(json.loads(self.led.get_kv("reviewfindings:p#1"))), 1)
        with mock.patch("mahler.ship._review_triggered_fix") as fix, \
                mock.patch("mahler.ship._maybe_start_design", return_value=False), \
                mock.patch("mahler.ship._unchanged_done_review", return_value=False), \
                mock.patch("mahler.ship._vet_pr_dependencies", return_value=True), \
                mock.patch("mahler.ship._review_not_converging"), \
                mock.patch("mahler.review_gate._review_required", return_value=True):
            ship._review_gate(self.ctx, "p", self.item(), 88,
                              {"headRefOid": "abc", "statusCheckRollup": []})
        fix.assert_called_once()

    def test_payload_still_unparseable_keeps_waiting(self):
        self.held(sha="abc", verb="REVIEW-FAIL", text=self.payload("not in the issue"))
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.item()["state"], "waiting")

    def test_unstored_payloads_clear_the_hold_and_excluded_reviewers_once(self):
        self.held()
        self.led.set_kv("reviewinconclusive-avoid:p#1:abc", json.dumps([{"platform": "kilo"}]))
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.item()["state"], "verifying")
        for key in ("reviewinconclusive:p#1:abc", "wait:p#1"):
            self.assertFalse(self.led.get_kv(key))
        waits.hold(self.led, "p", 1, "review_inconclusive", "x", resume="verifying",
                   wake={"sha": "abc"})
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.item()["state"], "waiting")

    def test_hold_recovered_before_the_fix_gets_one_more_fresh_review(self):
        self.held()
        self.led.set_kv("reviewrecovery:p#1:abc", "1")  # written by the #2327 recovery
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.led.get_kv("reviewinconclusive:p#1:abc"))
        waits.hold(self.led, "p", 1, "review_inconclusive", "x", resume="verifying",
                   wake={"sha": "abc"})
        waits.recheck(self.ctx, "p")
        self.assertEqual(self.item()["state"], "waiting")


class MigrationTests(SiteTests):
    """waits.migrate_legacy converts conductor-generated escalations once (#1261)."""

    CASES = (
        ("needs_you", "PR #88: CI still running after 61 min", "ci_stalled"),
        ("needs_you", "No fix run could start for PR #88 after 90 minutes: no route",
         "capacity"),
        ("needs_you", "setup failed 2 times in a row — the environment, not the task", "setup"),
        ("needs_you", "PR #88 passed checks but hasn't merged in 70 min — check the merge queue",
         "merge_queue"),
        ("needs_you", "Independent no-change reviews exhausted inconclusive attempts. "
                      "Review manually or retry?", "review_inconclusive"),
        ("needs_you", "4 reviews of this PR head ended without a verdict (platforms: a, b). "
                      "Review it yourself, or re-run it?", "review_inconclusive"),
    )

    def test_each_question_pattern_converts(self):
        for state, text, cause in self.CASES:
            with self.subTest(cause=cause, text=text):
                self.led.set_kv("waits-migrated:p", "")
                self.led.set_state("p", 1, state, text, question=text)
                self.assertEqual(waits.migrate_legacy(self.ctx, "p"), 1)
                self.assert_waiting(cause, "ready" if cause == "setup" else "verifying")

    def test_failed_state_event_detail_converts(self):
        self.led.set_state("p", 1, "failed", "PR #88: CI still running after 61 min")
        waits.migrate_legacy(self.ctx, "p")
        self.assert_waiting("ci_stalled")

    def test_ci_still_red_converts_only_when_repo_wide_now(self):
        self.led.set_state("p", 1, "failed", "CI still red on PR #88 after 3 attempts", attempts=3)
        waits.migrate_legacy(self.ctx, "p")
        self.assertEqual(self.item()["state"], "failed")
        self.led.set_kv("waits-migrated:p", "")
        self.led.set_kv("red:p#1:88:abc:before", json.dumps(
            {"attempts": 2, "esc_tier": 0, "esc_fails": 0}))
        self.gh.base_rollup = [{"name": "test", "conclusion": "FAILURE"}]
        waits.migrate_legacy(self.ctx, "p")
        self.assert_waiting("ci_repo_wide")
        self.assertEqual(self.item()["attempts"], 2)

    def test_legacy_inconclusive_pr_item_wakes_with_reset_and_avoid_list(self):
        seen = [{"run_id": i, "platform": f"p{i}"} for i in (1, 2, 3, 4)]
        self.led.set_kv("reviewinconclusive:p#1:abc", json.dumps(seen))
        text = "4 reviews of this PR head ended without a verdict (platforms: a, b). Re-run?"
        self.led.set_state("p", 1, "needs_you", text, question=text)
        waits.migrate_legacy(self.ctx, "p")
        self.assert_waiting("review_inconclusive")
        self.assertEqual(self.record()["wake"], {"sha": "abc"})
        self.recheck_after(hours=6)
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.led.get_kv("reviewinconclusive:p#1:abc"))
        avoid = json.loads(self.led.get_kv("reviewinconclusive-avoid:p#1:abc"))
        self.assertEqual({r["platform"] for r in avoid}, {"p1", "p2", "p3", "p4"})

    def test_legacy_inconclusive_migration_retries_after_head_lookup_outage(self):
        seen = [{"run_id": i, "platform": f"p{i}"} for i in (1, 2, 3, 4)]
        self.led.set_kv("reviewinconclusive:p#1:abc", json.dumps(seen))
        text = "4 reviews of this PR head ended without a verdict (platforms: a, b). Re-run?"
        self.led.set_state("p", 1, "needs_you", text, question=text)

        with mock.patch.object(self.gh, "pr_view", side_effect=RuntimeError("temporary outage")):
            self.assertEqual(waits.migrate_legacy(self.ctx, "p"), 0)
        self.assertEqual(self.item()["state"], "needs_you")
        self.assertFalse(self.led.get_kv("wait:p#1"))
        self.assertFalse(self.led.get_kv("waits-migrated:p"))

        self.assertEqual(waits.migrate_legacy(self.ctx, "p"), 1)
        self.assert_waiting("review_inconclusive")
        self.assertEqual(self.record()["wake"], {"sha": "abc"})
        self.recheck_after(hours=6)
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.led.get_kv("reviewinconclusive:p#1:abc"))
        avoid = json.loads(self.led.get_kv("reviewinconclusive-avoid:p#1:abc"))
        self.assertEqual({r["platform"] for r in avoid}, {"p1", "p2", "p3", "p4"})

    def test_legacy_no_change_item_resumes_review_not_build(self):
        no_change.save(self.led, "p", 1, {"phase": "exhausted", "base_sha": "base",
                                          "inconclusive": 4})
        self.led.upsert_item("p", 1, pr=None)
        text = ("Independent no-change reviews exhausted inconclusive attempts. "
                "Review manually or retry?")
        self.led.set_state("p", 1, "needs_you", text, question=text)
        waits.migrate_legacy(self.ctx, "p")
        self.assert_waiting("review_inconclusive")
        self.recheck_after(hours=6)
        self.assertEqual(self.item()["state"], "verifying")
        record = no_change.read(self.led, "p", 1)
        self.assertEqual((record["phase"], record["inconclusive"]), ("waiting", 0))

    def test_owner_question_is_left_alone(self):
        owner = ("[product] Should the weekly digest go out on Monday or Friday? "
                 "PR #88: the copy differs after 60 min of review")
        for text in ("Should the weekly digest go out on Monday or Friday?", owner,
                     "Which Stripe account should PR #88 charge against?"):
            with self.subTest(text=text):
                self.led.set_kv("waits-migrated:p", "")
                self.led.set_state("p", 1, "needs_you", text, question=text)
                self.assertEqual(waits.migrate_legacy(self.ctx, "p"), 0)
                self.assertEqual(self.item()["state"], "needs_you")
                self.assertEqual(self.item()["question"], text)

    def test_migration_runs_once(self):
        waits.migrate_legacy(self.ctx, "p")
        text = "PR #88: CI still running after 61 min"
        self.led.set_state("p", 1, "needs_you", text, question=text)
        self.assertEqual(waits.migrate_legacy(self.ctx, "p"), 0)
        self.assertEqual(self.item()["state"], "needs_you")


if __name__ == "__main__":
    unittest.main()
