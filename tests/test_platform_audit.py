"""mahler#206: periodic self-audit of platform tier/capability assumptions."""

import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tests
from mahler import config, model_availability, platform_audit, scheduler, tick
from mahler.gh import GHError
from mahler.ledger import Ledger, iso

NOW = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)


def proj(**over):
    pol = {"name": "mahler", "enabled": True, "repo": "mkny13/mahler", "path": "/tmp"}
    pol.update(over)
    return pol


def setUpModule():
    # Hermetic: cline-free's free-list fetch must never reach the network (mahler#1507).
    from mahler import cline_free
    patcher = mock.patch.object(cline_free, "fetch_free_models", return_value=None)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    # Hermetic: the agy catalog check is on by default (mahler#1706), so no
    # test may reach a real `agy models` on a machine that has agy installed.
    agy = mock.patch.object(platform_audit.platforms, "agy_exe", return_value=None)
    agy.start()
    unittest.addModuleCleanup(agy.stop)


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"] = {"mahler": proj()}
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh_mock = mock.Mock()
        self.ctx._gh["mkny13/mahler"] = self.gh_mock
        # Due on the very first check (no checkpoint yet).

    def test_files_when_due(self):
        platform_audit.queue(self.ctx, [proj()])
        self.gh_mock.ensure_pass_label.assert_called_once_with("platform-audit")
        self.gh_mock.create_issue.assert_called_once()
        args, kwargs = self.gh_mock.create_issue.call_args
        self.assertEqual(args[0], platform_audit.TITLE)
        self.assertIn("type:chore", args[2])
        self.assertIn("size:s", args[2])
        self.assertIn("pass:platform-audit", args[2])

        cp = self.led.maintenance_checkpoint("mahler", config.PLATFORM_AUDIT_PASS)
        self.assertEqual(iso(NOW), cp["last_filed_at"])

    def test_pass_filed_this_tick_blocks_audit(self):
        self.ctx.passes_filed.add("mahler")
        platform_audit.queue(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_maintenance_and_audit_share_one_filing(self):
        tick.queue_maintenance(self.ctx, [proj()])
        platform_audit.queue(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()
        self.assertTrue(self.led.maintenance_due("mahler", config.PLATFORM_AUDIT_PASS))

    def test_combined_dry_run_names_only_one_pass(self):
        self.ctx.dry_run = True
        tick.queue_maintenance(self.ctx, [proj()])
        platform_audit.queue(self.ctx, [proj()])
        self.assertEqual(self.ctx.lines, ["mahler: queuing security pass"])
        self.gh_mock.create_issue.assert_not_called()

    def test_audit_blocks_later_maintenance_even_in_dry_run(self):
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run):
                ctx = scheduler.Ctx(self.cfg, self.led, dry_run=dry_run)
                ctx._gh["mkny13/mahler"] = self.gh_mock
                self.led.set_maintenance_checkpoint(
                    "mahler", config.PLATFORM_AUDIT_PASS,
                    last_filed_at=NOW - timedelta(days=40))
                platform_audit.queue(ctx, [proj()])
                tick.queue_maintenance(ctx, [proj()])
                self.assertEqual(ctx.lines, ["mahler: queuing platform-audit pass"])
                self.assertEqual(ctx.passes_filed, {"mahler"})

    def test_failed_audit_does_not_claim_tick_or_reset_checkpoint(self):
        self.gh_mock.create_issue.side_effect = GHError("unavailable")
        platform_audit.queue(self.ctx, [proj()])
        self.assertEqual(self.ctx.passes_filed, set())
        self.assertIsNone(self.led.maintenance_checkpoint(
            "mahler", config.PLATFORM_AUDIT_PASS)["last_filed_at"])

    def test_not_due_skips(self):
        self.led.set_maintenance_checkpoint("mahler", config.PLATFORM_AUDIT_PASS,
                                            last_filed_at=NOW - timedelta(days=1))
        platform_audit.queue(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_dry_run_never_files_or_resets(self):
        self.ctx.dry_run = True
        platform_audit.queue(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()
        cp = self.led.maintenance_checkpoint("mahler", config.PLATFORM_AUDIT_PASS)
        self.assertIsNone(cp["last_filed_at"])

    def test_disabled_skips(self):
        self.cfg["platform_audit"] = {"enabled": False}
        platform_audit.queue(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_anchor_project_not_managed_skips(self):
        # "mahler" isn't in the passed-in projects list this tick.
        platform_audit.queue(self.ctx, [])
        self.gh_mock.create_issue.assert_not_called()

    def test_open_pass_of_any_kind_blocks_filing(self):
        """D20 discipline (mahler#204): reused here too."""
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:security"]), state="ready")
        platform_audit.queue(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_own_open_pass_blocks_refiling(self):
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:platform-audit"]),
                             state="working")
        platform_audit.queue(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_open_issue_with_matching_title_blocks_filing(self):
        self.led.upsert_item("mahler", 57, title=platform_audit.TITLE,
                             labels=json.dumps(["type:goal"]), state="ready")
        platform_audit.queue(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_custom_anchor_project(self):
        self.cfg["platform_audit"] = {"project": "other"}
        self.cfg["projects"]["other"] = proj(name="other", repo="mkny13/other")
        self.ctx._gh["mkny13/other"] = self.gh_mock
        platform_audit.queue(self.ctx, [proj(name="other", repo="mkny13/other")])
        self.gh_mock.create_issue.assert_called_once()
        cp = self.led.maintenance_checkpoint("other", config.PLATFORM_AUDIT_PASS)
        self.assertEqual(iso(NOW), cp["last_filed_at"])
        # the default project ("mahler") is untouched
        self.assertIsNone(
            self.led.maintenance_checkpoint("mahler", config.PLATFORM_AUDIT_PASS)["last_filed_at"])


class MergedThroughputTests(unittest.TestCase):
    """The 'mahler' project's own shipped PRs anchor the checkpoint's
    merged_since counter, same throughput signal D20 uses (mahler#206)."""

    def test_shipped_increments_platform_audit_for_anchor_project_only(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = {"defaults": {}, "projects": {}, "platform_audit": {"project": "mahler"}}
        led.reset_maintenance("mahler", config.PLATFORM_AUDIT_PASS)
        led.reset_maintenance("groundwork", config.PLATFORM_AUDIT_PASS)

        from mahler import ship
        ctx = mock.Mock(cfg=cfg, led=led)
        ctx.gh.return_value = mock.Mock()
        ctx.gh.return_value.comment = mock.Mock()

        ship._shipped(ctx, "mahler", 1, 10, {"summary": "x", "title": "x", "attempts": 0},
                     {"state": "MERGED"})
        self.assertEqual(
            led.maintenance_checkpoint("mahler", config.PLATFORM_AUDIT_PASS)["merged_since"], 1)

        ship._shipped(ctx, "groundwork", 2, 11, {"summary": "y", "title": "y", "attempts": 0},
                     {"state": "MERGED"})
        self.assertEqual(
            led.maintenance_checkpoint("groundwork", config.PLATFORM_AUDIT_PASS)["merged_since"], 0)


# What `verified_dates()` read from DESIGN.md before its text was consolidated
# (mahler#2388). Raise a date when a platform is verified again; never lower one.
MINIMUM_VERIFIED_DATES = {
    "claude-low": "2026-09-25",
    "claude": "2026-09-12",
    "claude-opus": "2026-09-12",
    "agy-claude": "2026-09-12",
    "agy-gemini": "2026-09-12",
    "agy-argon": "2026-09-25",
    "cline-free": "2026-10-01",
    "kilo": "2026-10-01",
    "kiro": "2026-10-01",
    "copilot": "2026-09-13",
    "copilot-high": "2026-09-13",
    "codex-low": "2026-09-13",
    "codex": "2026-09-25",
    "codex-high": "2026-09-13",
}


def lost_verified_dates(text):
    """{platform: date now read} where it is missing or older than the minimum."""
    dates = platform_audit.verified_dates(text)
    return {name: dates.get(name) for name, minimum in MINIMUM_VERIFIED_DATES.items()
            if (dates.get(name) or "") < minimum}


class VerifiedDateParsingTests(unittest.TestCase):
    def test_real_design_md_keeps_every_verified_date(self):
        self.assertEqual({}, lost_verified_dates(platform_audit._design_md_text()))

    def test_older_or_missing_verified_date_is_reported(self):
        text = "\n".join(
            f"{platform_audit.PLATFORM_ALIASES[name][-1]} verified {date}" + "." * 900
            for name, date in MINIMUM_VERIFIED_DATES.items())
        self.assertEqual({}, lost_verified_dates(text))
        self.assertEqual({"kiro": "2026-09-30"}, lost_verified_dates(
            text.replace("kiro verified 2026-10-01", "kiro verified 2026-09-30")))
        self.assertEqual({"kiro": None}, lost_verified_dates(
            text.replace("kiro verified 2026-10-01", "kiro")))

    def test_real_design_md_has_verified_dates_for_enabled_base_platforms(self):
        dates = platform_audit.verified_dates(platform_audit._design_md_text())
        for name, platform in config.DEFAULTS["platforms"].items():
            if platform.get("enabled", True) and "from" not in platform:
                with self.subTest(platform=name):
                    self.assertIn(name, dates)

    def test_finds_nearest_verified_date_for_an_alias(self):
        text = "**Kilo** does the thing. Verified end-to-end 2026-09-13 (mahler#29)."
        dates = platform_audit.verified_dates(text)
        self.assertEqual(dates["kilo"], "2026-09-13")

    def test_platform_with_no_mention_is_absent(self):
        dates = platform_audit.verified_dates("nothing relevant here")
        self.assertNotIn("kilo", dates)

    def test_picks_latest_date_when_multiple_mentions(self):
        text = ("Copilot CLI flags verified end-to-end 2026-09-13 (mahler#25); "
                "the billing probe verified 2026-09-12 (mahler#38).")
        dates = platform_audit.verified_dates(text)
        self.assertEqual(dates["copilot"], "2026-09-13")

    def test_real_design_md_parses_without_crashing(self):
        text = platform_audit._design_md_text()
        self.assertTrue(text)
        dates = platform_audit.verified_dates(text)
        self.assertIsInstance(dates, dict)


class DisabledClineAuditTests(unittest.TestCase):
    def test_default_cline_free_is_not_probed_or_reported(self):
        cfg = {"platforms": {"cline-free": copy.deepcopy(
            config.DEFAULTS["platforms"]["cline-free"])}}
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        catalog = {"status": "off", "models": [], "context": "personal"}
        with (mock.patch.object(platform_audit.cline_free, "refresh") as refresh,
              mock.patch.object(platform_audit.cline_free, "flagged",
                                return_value=["cline-free/solar-mini4"]) as flagged,
              mock.patch.object(platform_audit.cline_free, "fetch_free_models") as fetch):
            lines = platform_audit._availability_lines(cfg, led, {}, catalog)
        refresh.assert_not_called()
        flagged.assert_not_called()
        fetch.assert_not_called()
        self.assertNotIn("cline-free", "\n".join(lines))


class StaleReportTests(unittest.TestCase):
    def _cfg(self):
        return {"platforms": {"a": {"enabled": True}, "b": {"enabled": True},
                              "c": {"enabled": False}}}

    def test_flags_old_date_as_stale(self):
        rows = platform_audit.stale_report(
            self._cfg(), {"a": "2026-01-01", "b": "2026-09-01"}, NOW, stale_days=90)
        by_name = {r[0]: r for r in rows}
        self.assertTrue(by_name["a"][3])
        self.assertFalse(by_name["b"][3])

    def test_missing_date_counts_as_stale(self):
        rows = platform_audit.stale_report(self._cfg(), {}, NOW, stale_days=90)
        by_name = {r[0]: r for r in rows}
        self.assertTrue(by_name["a"][3])
        self.assertIsNone(by_name["a"][1])

    def test_disabled_platform_excluded(self):
        rows = platform_audit.stale_report(self._cfg(), {}, NOW, stale_days=90)
        self.assertNotIn("c", {r[0] for r in rows})



class VariantProvenanceTests(unittest.TestCase):
    """D33 variants inherit D25 provenance without changing audit inputs."""

    def check_variant(self, platforms, dates, expected_date, root=None):
        cfg = {"platforms": platforms}
        before = copy.deepcopy(cfg)
        rows = platform_audit.stale_report(cfg, dates, NOW, stale_days=90)
        row = next(row for row in rows if row[0] == "variant")
        age = (NOW.date() - datetime.fromisoformat(expected_date).date()).days if expected_date else None
        self.assertEqual(row, ("variant", expected_date, age,
                               expected_date is None or age >= 90))
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        with mock.patch.object(platform_audit, "verified_dates", return_value=dates):
            body = platform_audit.build_body(cfg, led, config.platform_audit_policy(cfg))
        table = body.split("## Observed ledger outcomes", 1)[0]
        cell = f"`variant` (via `{root}`)" if root else "variant"
        flag = "**NO ANNOTATION FOUND**" if not expected_date else ("**STALE**" if age >= 90 else "ok")
        self.assertIn(f"| {cell} | {expected_date or '—'} | {age if age is not None else '—'} | {flag} |", table)
        self.assertEqual(cfg, before)

    def test_base_slot_variant_inherits_fresh_and_stale_dates(self):
        for date in ("2026-09-01", "2026-01-01"):
            with self.subTest(date=date):
                self.check_variant({"base": {}, "variant": {"slot": "base"}},
                                   {"base": date}, date, "base")

    def test_derived_slot_variant_follows_slot_then_from_chain(self):
        # Synthetic entries copy `from`; following it first would bypass the owner.
        self.check_variant({"base": {}, "middle": {"from": "base"},
                            "work": {"from": "middle"}, "wrong": {},
                            "variant": {"slot": "work", "from": "wrong"}},
                           {"base": "2026-09-01", "wrong": "2026-01-01"},
                           "2026-09-01", "base")

    def test_own_annotation_wins_even_with_invalid_provenance(self):
        for owner in ("base", "missing", "variant"):
            with self.subTest(owner=owner):
                self.check_variant({"base": {}, "variant": {"slot": owner}},
                                   {"base": "2026-01-01", "variant": "2026-09-10"},
                                   "2026-09-10")

    def test_missing_evidence_has_no_via_suffix(self):
        for platforms in (
            {"variant": {"slot": "unknown", "from": "base"}, "base": {}},
            {"variant": {"slot": "work"}, "work": {"from": "unknown"}},
            {"variant": {"slot": "base"}, "base": {}},
            {"variant": {"slot": "variant"}},
            {"variant": {"slot": "work"}, "work": {"from": "variant"}},
            {"variant": {"from": "work"}, "work": {"slot": "variant"}},
        ):
            with self.subTest(platforms=platforms):
                self.check_variant(platforms, {"unknown": "2026-09-01"}, None)

    def test_all_enabled_expanded_variants_inherit_root_dates(self):
        cfg = config.load(path="/nonexistent")
        cfg["platforms"]["work-test"] = dict(cfg["platforms"]["codex"], **{"from": "codex"})
        config.expand_variants(cfg)
        dates = platform_audit.verified_dates(platform_audit._design_md_text())
        rows = platform_audit.stale_report(cfg, dates, NOW, stale_days=90)
        variants = [row for row in rows if cfg["platforms"][row[0]].get("slot")]
        self.assertTrue(variants)
        for name, date, _, _ in variants:
            with self.subTest(name=name):
                self.assertIsNotNone(date)
                self.assertEqual(date, dates[platform_audit._root_platform(cfg, name)])


class DerivedPlatformInheritanceTests(unittest.TestCase):
    """mahler#227: a `from = "<base>"` derived platform (D25) inherits its
    root base's verified date instead of being permanently flagged."""

    def _cfg(self, **platforms):
        base = {"claude": {"enabled": True}, "claude-work": {"enabled": True, "from": "claude"}}
        base.update(platforms)
        return {"platforms": base}

    def test_derived_platform_inherits_base_date(self):
        rows = platform_audit.stale_report(
            self._cfg(), {"claude": "2026-09-01"}, NOW, stale_days=90)
        by_name = {r[0]: r for r in rows}
        self.assertEqual(by_name["claude-work"][1], "2026-09-01")
        self.assertFalse(by_name["claude-work"][3])

    def test_inherited_staleness_fires_when_base_is_old(self):
        rows = platform_audit.stale_report(
            self._cfg(), {"claude": "2026-01-01"}, NOW, stale_days=90)
        by_name = {r[0]: r for r in rows}
        self.assertEqual(by_name["claude-work"][1], "2026-01-01")
        self.assertTrue(by_name["claude-work"][3])

    def test_two_hop_chain_resolves_to_root_date(self):
        cfg = self._cfg(**{
            "claude-work": {"enabled": True, "from": "claude"},
            "claude-work-2": {"enabled": True, "from": "claude-work"},
        })
        rows = platform_audit.stale_report(cfg, {"claude": "2026-09-01"}, NOW, stale_days=90)
        by_name = {r[0]: r for r in rows}
        self.assertEqual(by_name["claude-work-2"][1], "2026-09-01")

    def test_from_cycle_does_not_raise_and_reports_no_date(self):
        cfg = self._cfg(**{
            "claude": {"enabled": True, "from": "claude-work"},
            "claude-work": {"enabled": True, "from": "claude"},
        })
        rows = platform_audit.stale_report(cfg, {}, NOW, stale_days=90)
        by_name = {r[0]: r for r in rows}
        self.assertIsNone(by_name["claude-work"][1])
        self.assertTrue(by_name["claude-work"][3])

    def test_unknown_base_does_not_raise_and_reports_no_date(self):
        cfg = self._cfg(**{"claude-work": {"enabled": True, "from": "nonexistent"}})
        rows = platform_audit.stale_report(cfg, {}, NOW, stale_days=90)
        by_name = {r[0]: r for r in rows}
        self.assertIsNone(by_name["claude-work"][1])
        self.assertTrue(by_name["claude-work"][3])

    def test_base_also_missing_date_still_flags(self):
        rows = platform_audit.stale_report(self._cfg(), {}, NOW, stale_days=90)
        by_name = {r[0]: r for r in rows}
        self.assertIsNone(by_name["claude-work"][1])
        self.assertTrue(by_name["claude-work"][3])

    def test_own_date_takes_precedence_over_base_date(self):
        rows = platform_audit.stale_report(
            self._cfg(), {"claude": "2026-01-01", "claude-work": "2026-09-10"},
            NOW, stale_days=90)
        by_name = {r[0]: r for r in rows}
        self.assertEqual(by_name["claude-work"][1], "2026-09-10")

    def test_root_platform_none_for_non_derived_platform(self):
        self.assertIsNone(platform_audit._root_platform(self._cfg(), "claude"))

    def test_root_platform_none_for_unknown_platform(self):
        self.assertIsNone(platform_audit._root_platform(self._cfg(), "nope"))


class TierInversionTests(unittest.TestCase):
    def test_flags_lower_tier_outperforming_higher_tier(self):
        rows = [("kilo", 1, 10, 90.0, 0.0, 0, {"s", "m", "l"}, {"s": {"runs": 10, "done": 9}}), ("claude", 3, 10, 50.0, 0.0, 0, {"s", "m", "l"}, {"s": {"runs": 10, "done": 5}})]
        found = platform_audit.tier_inversions(rows)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][0], "kilo")
        self.assertEqual(found[0][3], "claude")

    def test_no_flag_within_margin(self):
        rows = [("kilo", 1, 10, 85.0, 0.0, 0, {"s", "m", "l"}, {"s": {"runs": 10, "done": 8.5}}), ("claude", 3, 10, 80.0, 0.0, 0, {"s", "m", "l"}, {"s": {"runs": 10, "done": 8}})]
        self.assertEqual(platform_audit.tier_inversions(rows), [])

    def test_no_flag_with_insufficient_runs(self):
        rows = [("kilo", 1, 1, 100.0, 0.0, 0, {"s", "m", "l"}, {"s": {"runs": 1, "done": 1}}), ("claude", 3, 1, 0.0, 0.0, 0, {"s", "m", "l"}, {"s": {"runs": 1, "done": 0}})]
        self.assertEqual(platform_audit.tier_inversions(rows), [])

    def test_no_flag_when_missing_data(self):
        rows = [("kilo", 1, 10, None, None, 0, {"s", "m", "l"}, {}), ("claude", 3, 10, 50.0, 0.0, 0, {"s", "m", "l"}, {"s": {"runs": 10, "done": 5}})]
        self.assertEqual(platform_audit.tier_inversions(rows), [])

    def test_size_gate_bounds(self):
        for bounds, expected in [
            ({}, {"s", "m", "l"}),
            ({"max_size": "s"}, {"s"}),
            ({"min_size": "l"}, {"l"}),
            ({"min_size": "m", "max_size": "m"}, {"m"}),
            ({"min_size": "l", "max_size": "s"}, set()),
        ]:
            with self.subTest(bounds=bounds):
                self.assertEqual(platform_audit.size_gate(bounds), expected)

    def test_disjoint_and_overlapping_gates(self):
        for lower, upper, expected in [
            ({"max_size": "s"}, {"min_size": "l"}, False),
            ({"max_size": "m"}, {"min_size": "l"}, False),
            ({"max_size": "s"}, {"max_size": "m"}, True),
            ({}, {"min_size": "l"}, True),
            ({"max_size": "s"}, {}, True),
        ]:
            with self.subTest(lower=lower, upper=upper):
                cfg = {"platforms": {"lo": dict(lower, tier=1),
                                     "hi": dict(upper, tier=3)}}
                outcomes = {"lo": {"runs": 100, "done": 90, "needs_you": 0, "by_size": {"s": {"runs": 100, "done": 90}, "m": {"runs": 100, "done": 90}, "l": {"runs": 100, "done": 90}}},
                            "hi": {"runs": 100, "done": 0, "needs_you": 0, "by_size": {"s": {"runs": 100, "done": 0}, "m": {"runs": 100, "done": 0}, "l": {"runs": 100, "done": 0}}}}
                rows = platform_audit.outcome_report(cfg, outcomes, {})
                self.assertEqual(bool(platform_audit.tier_inversions(rows)), expected)

    def test_minimum_applies_to_each_side(self):
        for lo_runs, hi_runs in [(9, 20), (20, 9), (10, 10)]:
            with self.subTest(lo_runs=lo_runs, hi_runs=hi_runs):
                rows = [("lo", 1, lo_runs, 90.0, 0.0, 0, {"s"}, {"s": {"runs": lo_runs, "done": lo_runs * 0.9}}),
                        ("hi", 3, hi_runs, 0.0, 0.0, 0, {"s"}, {"s": {"runs": hi_runs, "done": 0}})]
                found = platform_audit.tier_inversions(rows, min_runs=10)
                self.assertEqual(bool(found), lo_runs >= 10 and hi_runs >= 10)


class BuildBodyTests(unittest.TestCase):
    def test_historical_names_keep_counts_without_changing_tier_comparisons(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = {"platforms": {"lo": {"tier": 1}, "hi": {"tier": 3},
                             "disabled": {"tier": 1, "enabled": False}}}
        pol = config.platform_audit_policy(cfg)

        def add_runs(name, outcomes, role="build"):
            for outcome in outcomes:
                led.create_run(project="p", number=1, role=role, platform=name,
                               epoch=1, status="ended", outcome=outcome, size="s")

        add_runs("lo", ["DONE"] * 9 + ["NEEDS-YOU"])
        add_runs("hi", ["DONE"] * 7 + ["exit 1"] * 3)
        before_rows = platform_audit.outcome_report(cfg, led.platform_outcomes(), {})
        before_body = platform_audit.build_body(cfg, led, pol)
        add_runs("codex-work", ["DONE"] * 7 + ["NEEDS-YOU"] * 2 + ["exit 1"]
                 + ["launch failed: bug"] * 3, role="fix")
        add_runs("disabled", ["DONE"] * 10)
        add_runs("never-started", ["not claimed"] * 2)
        add_runs("sort-only", ["DONE"], role="sort")

        body = platform_audit.build_body(cfg, led, pol)
        historical = body.split("## Outcomes under names no longer configured\n", 1)[1]
        historical, comparisons = historical.split("## Possible tier inconsistencies", 1)
        self.assertIn("| codex-work | 10 | 3 | 70.0 | 20.0 |", historical)
        self.assertIn("| disabled | 10 | 0 | 100.0 | 0.0 |", historical)
        self.assertIn("| never-started | 0 | 2 | — | — |", historical)
        for name in ("lo", "hi", "sort-only"):
            self.assertNotIn(f"| {name} |", historical)
        self.assertIn("evidence belongs to its successor", historical)
        self.assertIn("attribution is a human judgment call", historical)
        self.assertIn("does not fold this history", historical)
        after_rows = platform_audit.outcome_report(cfg, led.platform_outcomes(), {})
        self.assertEqual(after_rows, before_rows)
        self.assertEqual(platform_audit.tier_inversions(after_rows),
                         platform_audit.tier_inversions(before_rows))
        self.assertIn("outperforms", comparisons)
        self.assertEqual(comparisons,
                         before_body.split("## Possible tier inconsistencies", 1)[1])

    def test_no_historical_names_collapses_to_one_line(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = {"platforms": {"current": {"tier": 2}}}
        for populated in (False, True):
            with self.subTest(populated=populated):
                if populated:
                    led.create_run(project="p", number=1, role="build", platform="current",
                                   epoch=1, status="ended", outcome="DONE", size="s")
                body = platform_audit.build_body(cfg, led, config.platform_audit_policy(cfg))
                self.assertIn("\nOutcomes under names no longer configured: None found.\n", body)
                self.assertNotIn("## Outcomes under names no longer configured", body)

    def test_body_includes_all_sections_and_no_traceback(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = config.load(path="/nonexistent")
        pol = config.platform_audit_policy(cfg)
        body = platform_audit.build_body(cfg, led, pol)
        self.assertIn("DESIGN.md verified-date staleness", body)
        self.assertIn("Observed ledger outcomes", body)
        self.assertIn("Possible tier inconsistencies", body)

    def test_launch_failures_are_visible_without_hiding_inversion(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = {"platforms": {"lo": {"tier": 1, "max_size": "s"},
                             "hi": {"tier": 3, "max_size": "s"},
                             "failed": {"tier": 2}, "unused": {"tier": 2}}}
        for platform, outcomes in {
            "lo": ["DONE"] * 9 + ["NEEDS-YOU"] + ["launch failed: bug"] * 90,
            "hi": ["DONE"] * 7 + ["exit 1"] * 3 + ["not claimed"] * 40,
            "failed": ["launch failed: bug"] * 3,
        }.items():
            for outcome in outcomes:
                led.create_run(project="p", number=1, role="build", platform=platform,
                               epoch=1, status="ended", outcome=outcome, size="s")
        rows = platform_audit.outcome_report(cfg, led.platform_outcomes(), {})
        lo = next(row for row in rows if row[0] == "lo")
        self.assertEqual(len(lo), 9)
        self.assertEqual(lo[8], 90)
        self.assertEqual(platform_audit.tier_inversions(rows, min_runs=10),
                         [("lo", 1, 90.0, "hi", 3, 70.0)])
        self.assertEqual(platform_audit.tier_inversions(rows, min_runs=11), [])
        body = platform_audit.build_body(cfg, led, config.platform_audit_policy(cfg))
        self.assertIn("| Runs started | Didn't start |", body)
        self.assertIn("done-rate over runs that actually started", body)
        self.assertIn("| lo | 1 | 10 | 90 | 90.0 | 10.0 | 0 | s |", body)
        self.assertIn("| hi | 3 | 10 | 40 | 70.0 | 0.0 | 0 | s |", body)
        self.assertIn("| failed | 2 | 0 | 3 | — | — |", body)
        self.assertIn("| unused | 2 | 0 | 0 | — | — |", body)
        self.assertIn("outperforms", body)

    def test_policy_defaults_and_overrides_reach_comparison(self):
        cfg = {"platforms": {"copilot": {"tier": 2, "max_size": "s"},
                             "agy-gemini": {"tier": 3, "max_size": "m"}}}
        led = mock.Mock()
        led.now.return_value = NOW
        led.platform_outcomes.return_value = {
            "copilot": {"runs": 10, "done": 9, "needs_you": 0, "by_size": {"s": {"runs": 10, "done": 9}}},
            "agy-gemini": {"runs": 20, "done": 14, "needs_you": 0, "by_size": {"s": {"runs": 10, "done": 7}, "m": {"runs": 10, "done": 7}}}}
        led.platform_escalations.return_value = {}
        pol = config.platform_audit_policy(cfg)
        self.assertEqual(pol["inversion_min_runs"], 10)
        self.assertEqual(pol["inversion_margin_pct"], 15.0)
        body = platform_audit.build_body(cfg, led, pol)
        self.assertIn("| Sizes |", body)
        self.assertIn("| copilot | 2 | 10 | 0 | 90.0 | 0.0 | 0 | s |", body)
        self.assertIn("`copilot` (tier 2, sizes s, 90.0% of 10 runs)", body)
        self.assertIn("`agy-gemini` (tier 3, sizes s+m, 70.0% of 20 runs)", body)
        for override in [{"inversion_min_runs": 11},
                         {"inversion_margin_pct": 21.0}]:
            with self.subTest(override=override):
                cfg["platform_audit"] = override
                pol = config.platform_audit_policy(cfg)
                body = platform_audit.build_body(cfg, led, pol)
                self.assertNotIn("outperforms", body)
                self.assertIn(f"{pol['inversion_min_runs']} runs on both sides", body)
        led.platform_outcomes.return_value["copilot"] = {
            "runs": 4, "done": 4, "needs_you": 0, "by_size": {"s": {"runs": 4, "done": 4}}}
        cfg["platform_audit"] = {}
        self.assertNotIn("outperforms", platform_audit.build_body(
            cfg, led, config.platform_audit_policy(cfg)))
        cfg["platform_audit"] = {"inversion_min_runs": 4, "inversion_margin_pct": 30.0}
        self.assertIn("outperforms", platform_audit.build_body(
            cfg, led, config.platform_audit_policy(cfg)))

    def test_derived_platform_row_shows_via_base(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = config.load(path="/nonexistent")
        cfg["platforms"]["claude-work"] = {"enabled": True, "from": "claude"}
        pol = config.platform_audit_policy(cfg)
        body = platform_audit.build_body(cfg, led, pol)
        self.assertIn("`claude-work` (via `claude`)", body)

    def test_platform_with_own_date_has_no_via_suffix(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = config.load(path="/nonexistent")
        cfg["platforms"]["claude-work"] = {"enabled": True, "from": "claude"}
        pol = config.platform_audit_policy(cfg)
        with mock.patch.object(platform_audit, "verified_dates",
                                return_value={"claude-work": "2026-09-10"}):
            body = platform_audit.build_body(cfg, led, pol)
        self.assertIn("| claude-work | 2026-09-10 |", body)
        self.assertNotIn("(via", body)

    def test_cycle_has_no_via_suffix(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = config.load(path="/nonexistent")
        cfg["platforms"]["claude"]["from"] = "claude-work"
        cfg["platforms"]["claude-work"] = {"enabled": True, "from": "claude"}
        pol = config.platform_audit_policy(cfg)
        body = platform_audit.build_body(cfg, led, pol)
        table = body[:body.index("Observed ledger outcomes")]
        self.assertIn("| claude-work | — | — | **NO ANNOTATION FOUND** |", table)
        self.assertNotIn("`claude-work` (via", table)
        self.assertNotIn("`claude` (via", table)


if __name__ == "__main__":
    unittest.main()


class ModelCandidatesTests(unittest.TestCase):
    """Issue #421 (D33): the audit's "Model candidates" section is rendered
    from a synthetic ledger and config, and the audit makes no config writes."""

    def _cfg(self, **platforms):
        cfg = config.load(path="/nonexistent")
        cfg["platforms"].update(platforms)
        return cfg

    def test_unpinned_models_seen_in_runs(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        led.create_run(project="p", number=1, role="build", platform="claude",
                       epoch=1, status="ended", outcome="DONE", size="s",
                       model="claude-sonnet-4")
        cfg = self._cfg(claude={"kind": "claude", "sort_model": "claude-sonnet-5",
                                "build_model": "claude-sonnet-5", "tier": 3,
                                "quota_group": "claude"})
        cand = platform_audit.model_candidates(cfg, led, config.platform_audit_policy(cfg))
        self.assertEqual(cand["unpinned"], ["claude-sonnet-4"])
        self.assertEqual(cand["unpriced"], [])
        self.assertEqual(cand["dominated"], [])
        self.assertEqual(cand["extra"], [])

    def test_unpriced_pinned_models_with_no_cli_cost(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        # No cost_usd: the run is unpriced, and claude-sonnet-5 has no [prices]
        # row in this synthetic cfg.
        led.create_run(project="p", number=1, role="build", platform="claude",
                       epoch=1, status="ended", outcome="DONE", size="s",
                       model="claude-sonnet-5")
        cfg = self._cfg(claude={"kind": "claude", "sort_model": "claude-sonnet-5",
                                "build_model": "claude-sonnet-5", "tier": 3,
                                "quota_group": "claude"})
        cfg["prices"] = {}      # no price row for the pinned model
        cand = platform_audit.model_candidates(cfg, led, config.platform_audit_policy(cfg))
        self.assertEqual(cand["unpriced"], ["claude-sonnet-5"])

    def test_pinned_and_priced_is_not_unpriced(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        led.create_run(project="p", number=1, role="build", platform="claude",
                       epoch=1, status="ended", outcome="DONE", size="s",
                       model="claude-sonnet-5", cost_usd=0.01, cost_source="cli")
        cfg = self._cfg(claude={"kind": "claude", "sort_model": "claude-sonnet-5",
                                "build_model": "claude-sonnet-5", "tier": 3,
                                "quota_group": "claude"})
        cfg["prices"] = {}
        cand = platform_audit.model_candidates(cfg, led, config.platform_audit_policy(cfg))
        self.assertEqual(cand["unpriced"], [])

    def test_dominated_variants_are_candidates(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        # Two build/s variants: claude-sonnet-5 proven and cheap, claude-opus-5-5
        # expensive and less successful -> dominated.
        for i in range(10):
            led.create_run(project="p", number=i + 1, role="build",
                           platform="claude", epoch=1, status="ended",
                           outcome="DONE", size="s", model="claude-sonnet-5",
                           cost_usd=0.01)
        for i in range(10):
            led.create_run(project="p", number=i + 11, role="build",
                           platform="claude-opus", epoch=1, status="ended",
                           outcome="exit 1", size="s", model="claude-opus-5-5",
                           cost_usd=0.5)
        cfg = self._cfg(claude={"kind": "claude", "sort_model": "claude-sonnet-5",
                                "build_model": "claude-sonnet-5", "tier": 3,
                                "quota_group": "claude"},
                        claude_opus={"kind": "claude", "sort_model": "claude-opus-5-5",
                                     "build_model": "claude-opus-5-5", "tier": 4,
                                     "quota_group": "claude"})
        pol = config.platform_audit_policy(cfg)
        pol["inversion_min_runs"] = 4
        pol["inversion_margin_pct"] = 30.0
        cand = platform_audit.model_candidates(cfg, led, pol)
        self.assertTrue(any(d[1] == "claude-opus-5-5" for d in cand["dominated"]))

    def test_extra_cli_models_no_slot_offers(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = self._cfg(claude={"kind": "claude", "sort_model": "claude-sonnet-5",
                                "build_model": "claude-sonnet-5", "tier": 3,
                                "quota_group": "claude"})
        cand = platform_audit.model_candidates(
            cfg, led, config.platform_audit_policy(cfg),
            cli_models={"claude-sonnet-6", "claude-sonnet-5"})
        self.assertEqual(cand["extra"], ["claude-sonnet-6"])

    def test_audit_never_writes_config(self):
        # The candidates section is read-only: build_body must not mutate cfg.
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        led.create_run(project="p", number=1, role="build", platform="claude",
                       epoch=1, status="ended", outcome="DONE", size="s",
                       model="claude-sonnet-4")
        cfg = self._cfg(claude={"kind": "claude", "sort_model": "claude-sonnet-5",
                                "build_model": "claude-sonnet-5", "tier": 3,
                                "quota_group": "claude"})
        before = copy.deepcopy(cfg)
        platform_audit.build_body(cfg, led, config.platform_audit_policy(cfg))
        self.assertEqual(cfg, before)

    def test_section_rendered_from_synthetic_ledger_and_config(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        led.create_run(project="p", number=1, role="build", platform="claude",
                       epoch=1, status="ended", outcome="DONE", size="s",
                       model="claude-sonnet-4")
        cfg = self._cfg(claude={"kind": "claude", "sort_model": "claude-sonnet-5",
                                "build_model": "claude-sonnet-5", "tier": 3,
                                "quota_group": "claude"})
        body = platform_audit.build_body(cfg, led, config.platform_audit_policy(cfg))
        self.assertIn("## Model candidates (mahler#421, D33)", body)
        self.assertIn("`claude-sonnet-4`", body)
        self.assertIn("Models seen in runs that no slot or variant pins", body)

    def test_cli_models_on_by_default_and_can_be_turned_off(self):
        # mahler#1706: `agy models` costs no quota, so the check runs by default.
        cfg = self._cfg()
        pol = config.platform_audit_policy(cfg)
        self.assertTrue(pol["model_list_cli"])
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return _proc(AGY_CATALOG)
        catalog = platform_audit.agy_catalog(pol, run=run, exe="/bin/agy")
        self.assertEqual(catalog["status"], "ok")
        self.assertEqual(calls, [["/bin/agy", "models"]])
        calls.clear()
        off = dict(pol, model_list_cli=False)
        self.assertEqual(platform_audit.agy_catalog(off, run=run, exe="/bin/agy")["status"], "off")
        self.assertIsNone(platform_audit._optional_cli_models(cfg, off))
        self.assertEqual(calls, [])

    def test_retired_agy_pin_is_reported_missing(self):
        cfg = self._cfg(**{"agy-old": {"kind": "agy", "model": "gemini-3.1-pro-high"}})
        catalog = {"status": "ok", "models": {"gemini-3.8-flash-high"},
                   "context": config.DEFAULT_ACCOUNT, "detail": "ok"}
        missing, _ = platform_audit.missing_pins(cfg, catalog)
        self.assertIn("agy-old", [name for name, _, _ in missing])


AGY_CATALOG = (
    "Fetching available models...\n"
    "claude-opus-5-5-low\tClaude Opus 5.5 (Low)\n"
    "claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)\n"
    "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
    "claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)\n")


def _proc(out="", code=0):
    return subprocess.CompletedProcess(["agy", "models"], code, stdout=out, stderr="")


def _raise(exc):
    def run(*a, **k):
        raise exc
    return run


class AgyCatalogAudit(unittest.TestCase):
    POL = {"model_list_cli": True}

    def _cfg(self, **platforms):
        cfg = config.load(path="/nonexistent")
        cfg["platforms"].update(platforms)
        return cfg

    def _catalog(self, run):
        return platform_audit.agy_catalog(self.POL, run=run, exe="/bin/agy")

    def test_parse_ignores_banner(self):
        ids = platform_audit.parse_agy_models(AGY_CATALOG)
        self.assertIn("claude-opus-5-5-medium", ids)
        self.assertEqual(len(ids), 4)

    def test_retired_pin_flagged_present_pin_not(self):
        cfg = self._cfg(**{
            "agy-old": {"enabled": True, "kind": "agy", "model": "claude-opus-4-6-thinking"},
            "agy-new": {"enabled": True, "kind": "agy", "model": "claude-opus-5-5-medium"},
            "agy-off": {"enabled": False, "kind": "agy", "model": "retired-disabled"},
            "agy-old/v/default": {"enabled": True, "kind": "agy", "slot": "agy-old",
                                  "model": "claude-opus-4-5-thinking"}})
        cat = self._catalog(lambda *a, **k: _proc(AGY_CATALOG))
        missing, skipped = platform_audit.missing_pins(cfg, cat)
        flagged = {(n, m) for n, m, _ in missing}
        self.assertIn(("agy-old", "claude-opus-4-6-thinking"), flagged)
        self.assertIn(("agy-old/v/default", "claude-opus-4-5-thinking"), flagged)
        self.assertNotIn(("agy-new", "claude-opus-5-5-medium"), flagged)
        self.assertFalse([f for f in flagged if f[0] == "agy-off"])

    def test_rendered_retired_owner_pins_flagged_even_with_runtime_fallback(self):
        from tests import test_model_availability as availability
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text('[platforms.agy-gemini]\nmodel = "gemini-3.8-flash-high"\n'
                            '[platforms.agy-argon]\nenabled = true\nmodel = "gemini-4-argon-medium"\n')
            cfg = config.load(path=path)
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        from mahler import model_availability, router
        pc = cfg["platforms"]["agy-gemini"]
        model_availability.reject(led, "agy-gemini", pc, {"role": "build"},
                                  {"available_models": availability.AGY_AVAILABLE})
        for name in cfg["platforms"]:
            for window in ("5h", "weekly"):
                led.record_usage(name, window, 0, iso(NOW + timedelta(hours=6)))
        self.assertEqual(router.pick(cfg, led, "build", pin="agy-gemini")[0],
                         "agy-gemini/gemini-4-hydrogen-medium/default")
        catalog = AGY_CATALOG + "gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n"
        with mock.patch.object(platform_audit.platforms, "agy_exe", return_value="/bin/agy"), \
                mock.patch.object(platform_audit, "bounded_run", return_value=_proc(catalog)):
            body = platform_audit.build_body(cfg, led, dict(
                config.platform_audit_policy(cfg), model_list_cli=True))
        for name, pin in (("agy-gemini", "gemini-3.8-flash-high"),
                          ("agy-argon", "gemini-4-argon-medium")):
            self.assertIn(f"| `{name}` | `{pin}` | absent from", body)

    def test_other_account_context_skipped(self):
        cfg = self._cfg(**{"agy-work": {"enabled": True, "kind": "agy",
                                        "model": "retired", "account": "work"}})
        cat = self._catalog(lambda *a, **k: _proc(AGY_CATALOG))
        missing, skipped = platform_audit.missing_pins(cfg, cat)
        self.assertFalse([m for m in missing if m[0] == "agy-work"])
        self.assertTrue([s for s in skipped if s[0] == "agy-work"])

    def test_failed_probes_are_unknown_never_empty_catalog(self):
        cases = {"timeout": _raise(subprocess.TimeoutExpired("agy", 30)),
                 "nonzero": lambda *a, **k: _proc(AGY_CATALOG, 2),
                 "empty": lambda *a, **k: _proc(""),
                 "malformed": lambda *a, **k: _proc("garbage\nno tabs\n"),
                 "oserror": _raise(OSError("x"))}
        cfg = self._cfg(**{"agy-old": {"enabled": True, "kind": "agy", "model": "retired"}})
        for label, run in cases.items():
            with self.subTest(label):
                cat = self._catalog(run)
                self.assertEqual(cat["status"], "unknown")
                self.assertEqual(platform_audit.missing_pins(cfg, cat), ([], []))
                led = Ledger(":memory:", clock=lambda: NOW)
                self.addCleanup(led.close)
                with mock.patch.object(platform_audit.platforms, "agy_exe",
                                       return_value="/bin/agy"), \
                        mock.patch.object(platform_audit, "bounded_run", run):
                    body = platform_audit.build_body(cfg, led, dict(
                        config.platform_audit_policy(cfg), model_list_cli=True))
                self.assertNotIn("absent from", body)
                self.assertIn("agy catalog check: **unknown**", body)

    def test_stderr_and_combined_overflow_are_unknown(self):
        import sys
        big = platform_audit.AGY_PROBE_MAX_BYTES + 1024
        scripts = {
            "stderr": f"import sys; sys.stderr.write('x'*{big}); sys.stderr.flush()",
            "stdout": f"import sys; sys.stdout.write('x'*{big}); sys.stdout.flush()",
            "both": f"import sys; sys.stdout.write('x'*{big}); sys.stderr.write('y'*{big})",
        }
        for label, code in scripts.items():
            with self.subTest(label):
                procs = []
                real = subprocess.Popen

                def popen(cmd, **kw):
                    p = real([sys.executable, "-c", code + "; import time; time.sleep(30)"], **kw)
                    procs.append(p)
                    return p
                with mock.patch.object(platform_audit.subprocess, "Popen", popen):
                    cat = platform_audit.agy_catalog(self.POL, exe="/bin/agy")
                self.assertEqual(cat["status"], "unknown")
                self.assertIn("size limit", cat["detail"])
                self.assertIsNotNone(procs[0].poll())

    def test_bounded_run_passes_normal_output(self):
        import sys
        r = platform_audit.bounded_run(
            [sys.executable, "-c", "print('a\\tb')"], 10, 1024)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "a\tb")

    def test_bounded_run_retains_failure_stderr(self):
        import sys
        r = platform_audit.bounded_run(
            [sys.executable, "-c", "import sys; sys.stderr.write('authentication failed'); sys.exit(9)"],
            10, 1024)
        self.assertEqual(r.returncode, 9)
        self.assertEqual(r.stderr, 'authentication failed')

    def test_probe_not_run_when_disabled(self):
        calls = []
        cat = platform_audit.agy_catalog({}, run=lambda *a, **k: calls.append(a), exe="/bin/agy")
        self.assertEqual(cat["status"], "off")
        self.assertEqual(calls, [])

    def test_body_lists_rejection_evidence_with_probing_off(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        pconf = {"enabled": True, "kind": "agy", "model": "claude-opus-4-6-thinking"}
        cfg = self._cfg(**{"agy-old": pconf})
        model_availability.reject(led, "agy-old", pconf, {"role": "build"},
                                  {"model_diagnostic": "no such model"})
        with mock.patch.object(platform_audit, "bounded_run") as run:
            body = platform_audit.build_body(cfg, led, config.platform_audit_policy(cfg))
        run.assert_not_called()
        self.assertIn("CLI rejected this selection", body)
        self.assertIn("claude-opus-4-6-thinking", body)
        self.assertNotIn("absent from", body)
        # A superseded fingerprint is ignored.
        cfg["platforms"]["agy-old"]["model"] = "claude-opus-5-5-medium"
        body = platform_audit.build_body(cfg, led, config.platform_audit_policy(cfg))
        self.assertNotIn("CLI rejected this selection", body)

    def test_enabled_probe_in_body(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = self._cfg(**{"agy-old": {"enabled": True, "kind": "agy",
                                       "model": "claude-opus-4-6-thinking"}})
        pol = dict(config.platform_audit_policy(cfg), model_list_cli=True)
        before = copy.deepcopy(cfg)
        with mock.patch.object(platform_audit.platforms, "agy_exe", return_value="/bin/agy"), \
                mock.patch.object(platform_audit, "bounded_run",
                                  return_value=_proc(AGY_CATALOG)) as run:
            body = platform_audit.build_body(cfg, led, pol)
        self.assertEqual(run.call_args[0][0], ["/bin/agy", "models"])
        self.assertEqual(cfg, before)
        self.assertIn("absent from `agy models`", body)
        self.assertIn("claude-opus-4-6-thinking", body)


class CodexPlatformAuditTests(unittest.TestCase):
    def test_audit_reports_skipped_variants_per_login(self):
        with tempfile.TemporaryDirectory() as personal_dir, tempfile.TemporaryDirectory() as work_dir:
            # Personal offers gpt-5.6-luna, not gpt-6-luna
            with open(os.path.join(personal_dir, "models_cache.json"), "w") as f:
                json.dump({"models": [{"slug": "gpt-5.6-luna"}]}, f)
            # Work offers gpt-5.6-sol, not gpt-6-luna
            with open(os.path.join(work_dir, "models_cache.json"), "w") as f:
                json.dump({"models": [{"slug": "gpt-5.6-sol"}]}, f)

            cfg = copy.deepcopy(config.DEFAULTS)
            cfg["accounts"] = {
                "personal": {"env": {"CODEX_HOME": personal_dir}},
                "work": {"env": {"CODEX_HOME": work_dir}},
            }
            cfg["platforms"]["codex-low"] = {
                "enabled": True, "kind": "codex", "model": "gpt-5.6-luna",
                "tier": 1, "quota_group": "codex", "account": "personal",
                "variants": ["gpt-5.6-luna", "gpt-6-luna@low"],
            }
            cfg["platforms"]["work-codex"] = {
                "enabled": True, "kind": "codex", "model": "gpt-5.6-sol",
                "tier": 2, "quota_group": "work-codex", "account": "work",
                "variants": ["gpt-5.6-sol", "gpt-6-luna@high"],
            }
            cfg = config.resolve_platforms(cfg)

            led = Ledger(":memory:", clock=lambda: NOW)
            self.addCleanup(led.close)

            pol = config.platform_audit_policy(cfg)
            body = platform_audit.build_body(cfg, led, pol)

            # Check that skipped variants are reported per login
            self.assertIn("- skipped `codex-low/gpt-6-luna/low` (`gpt-6-luna`):", body)
            self.assertIn("(personal)", body)
            self.assertIn("- skipped `work-codex/gpt-6-luna/high` (`gpt-6-luna`):", body)
            self.assertIn("(work)", body)
            # Available variants are not reported skipped
            self.assertNotIn("- skipped `codex-low/gpt-5.6-luna/default`", body)
            self.assertNotIn("- skipped `work-codex/gpt-5.6-sol/default`", body)


if __name__ == "__main__":
    unittest.main()
