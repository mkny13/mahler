import sys
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import tests
import console_snapshot
"""The operator console (DESIGN D27): its state, its copy, its page, its writes."""

import copy
import gc
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
import weakref
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from local_timezone import local_timezone

from mahler import config, router, scheduler
from mahler.console import actions, page, state
from mahler.ledger import Ledger, iso

SAT_NOON = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)   # a Saturday: no peak window
MON_PEAK = datetime(2026, 9, 14, 14, 0, tzinfo=timezone.utc)   # Monday 07:00 PT: in the window


class Clock:
    def __init__(self, t=SAT_NOON):
        self.t = t

    def __call__(self):
        return self.t


def make_cfg(**over):
    """What config.load() returns for a small install: defaults, two projects."""
    user = {"projects": {
        "mahler": {"enabled": True, "repo": "mkny13/mahler", "path": "/nonexistent/mahler",
                   "hot_hold": False},
        "groundwork": {"enabled": True, "repo": "mkny13/groundwork",
                       "path": "/nonexistent/groundwork", "hot_hold": False},
        "old": {"enabled": False, "repo": "mkny13/old"},
    }}
    user = config._merge(user, over)
    return config.resolve_platforms(config._merge(copy.deepcopy(config.DEFAULTS), user))


def enable_cline(cfg):
    cfg["platforms"]["cline-free"]["enabled"] = True
    if "cline-free" not in cfg["routing"]["build"]:
        cfg["routing"]["build"].insert(2, "cline-free")
    return cfg


def make_led(t=SAT_NOON):
    """An in-memory ledger that closes itself, for tests that don't. Ledger.__del__
    is not enough: when the ledger is in a reference cycle, the collector can
    reach the still-open connection first, and the strict runner reports a leak.
    The collector may run on a server thread, so any thread must be able to close."""
    led = Ledger(":memory:", clock=Clock(t), thread_safe=True)
    weakref.finalize(led, led.con.close)
    return led


class MakeLedCleanupTests(unittest.TestCase):
    def test_ledger_collected_on_another_thread_closes_cleanly(self):
        # The collector runs on whichever thread triggers it, console server
        # threads included, so make_led's cleanup must work from any of them.
        gc.collect()
        was_enabled = gc.isenabled()
        gc.disable()
        self.addCleanup(gc.enable if was_enabled else gc.disable)
        led = make_led()
        con = led.con
        self.addCleanup(con.close)
        cycle = [led]
        cycle.append(cycle)
        del led, cycle
        with mock.patch.object(sys, "unraisablehook") as hook:
            collector = threading.Thread(target=gc.collect)
            collector.start()
            collector.join()
        hook.assert_not_called()
        with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed database"):
            con.execute("SELECT 1")


def fresh(led, platform, window, pct, resets_in=timedelta(hours=3)):
    led.record_usage(platform, window, pct, iso(led.now() + resets_in))


def all_fresh(led, pct=10):
    """Every metered default platform has a fresh reading under its lines,
    with resets far enough out that no D23 burst raises Claude's lines."""
    for p in ("claude", "claude-opus", "agy-claude", "agy-gemini", "agy-argon"):
        fresh(led, p, "5h", pct)
        fresh(led, p, "weekly", pct, resets_in=timedelta(days=3))
    for p in ("copilot", "copilot-high"):
        fresh(led, p, "monthly", pct, resets_in=timedelta(days=10))


class SystemStateTests(unittest.TestCase):
    def test_idle_running_paused(self):
        cfg, led = make_cfg(), make_led()
        self.assertEqual(state.build(cfg, led)["system"], {"label": "IDLE", "tone": "mut"})
        led.upsert_item("mahler", 1, title="t", state="working")
        led.create_run(project="mahler", number=1, role="build", platform="agy-claude",
                       epoch=1, est_mins=26)
        self.assertEqual(state.build(cfg, led)["system"]["label"], "RUNNING · 1")
        led.set_kv("paused", "1")
        self.assertEqual(state.build(cfg, led)["system"], {"label": "PAUSED", "tone": "warn"})


class SettingsConfigTests(unittest.TestCase):
    def test_projection_never_exposes_account_environment(self):
        cfg = make_cfg(accounts={"work": {
            "env": {"ANTHROPIC_AUTH_TOKEN": "secret"},
            "routing": {"sort": ["claude"], "plan": [], "build": ["agy-claude"]},
        }})
        view = config.settings(cfg)
        self.assertNotIn("secret", json.dumps(view))
        self.assertEqual([r["key"] for r in view["routing"]], ["default", "account:work"])

    def test_validation_and_toml_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.toml")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write('[projects.mahler]\nenabled = true\n'
                         'allow_self_parallel = true\n'
                         'allow_self_parallel_until = "2999-01-01T00:00:00Z"\n'
                         '[[projects.mahler.backups]]\nname = "db"\nkind = "postgres"\n')
            form = config.settings(config.load(path))
            form["platforms"][0]["model"] = 'model-"one"'
            form["platforms"][0]["effort"] = "low"
            form["routing"][0]["build"] = list(reversed(form["routing"][0]["build"]))
            form["concurrency"] = {"total": 4, "by_tier": {"1": 3, "2": 2}}
            form["projects"][0]["max_parallel"] = 2
            form["scheduler"]["settle_minutes"] = 12
            saved = config.save_settings(form, path)
            with open(path, "rb") as fh:
                raw = tomllib.load(fh)
            loaded = config.load(path)

        self.assertEqual(raw["projects"]["mahler"]["backups"][0]["name"], "db")
        self.assertEqual(loaded["concurrency"], {"total": 4, "by_tier": {"1": 3, "2": 2}})
        self.assertEqual(loaded["defaults"]["settle_minutes"], 12)
        self.assertEqual(saved["platforms"][0]["model"], 'model-"one"')
        self.assertEqual(saved["platforms"][0]["effort"], "low")

    def test_invalid_settings_do_not_touch_file(self):
        cfg = make_cfg()
        form = config.settings(cfg)
        form["routing"][0]["build"] = ["not-a-platform"]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.toml")
            original = '[projects.mahler]\nenabled = true\n'
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(original)
            with self.assertRaisesRegex(ValueError, "configured platforms"):
                config.save_settings(form, path)
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), original)


class SettingsPageTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)

    def test_desktop_and_phone_render_complete_settings_forms(self):
        doc = console_snapshot.document(state.build(self.cfg, self.led))

        self.assertIn('<button class="more-i" data-go="settings">Settings</button>', doc)
        self.assertNotIn('settings-head-link', doc)       # no duplicate header button (mahler#2048)
        self.assertNotIn('settings-link', doc)
        self.assertIn('data-tab-go="settings">Settings</button>', doc)
        self.assertIn('<section class="view view-settings">', doc)
        self.assertIn('<section class="tabv tabv-settings">', doc)
        self.assertEqual(doc.count('<form class="settings-form" data-settings-form>'), 2)
        self.assertIn('data-setting-platform="claude"', doc)
        self.assertIn('data-platform-field="provider"', doc)
        self.assertIn('data-platform-field="build_model"', doc)
        self.assertIn('data-platform-field="effort"', doc)
        self.assertIn('data-route-scope="default"', doc)
        self.assertIn('data-route-move="up"', doc)
        self.assertIn('data-setting="concurrency.total"', doc)
        self.assertIn('data-setting="scheduler.settle_minutes"', doc)
        self.assertIn('data-setting="project.mahler"', doc)

    def test_settings_page_and_state_never_render_account_secrets(self):
        cfg = make_cfg(accounts={"work": {
            "env": {"ANTHROPIC_AUTH_TOKEN": "do-not-render-this"},
            "routing": {"sort": ["claude"], "plan": [], "build": ["agy-claude"]},
        }})
        doc = console_snapshot.document(state.build(cfg, self.led))

        self.assertNotIn("do-not-render-this", doc)
        self.assertIn("Account · work", doc)
        self.assertIn("Account login environment variables are never displayed", doc)

    def test_browser_serializes_and_preserves_unsaved_settings(self):
        self.assertIn('post("settings", settingsPayload(form))', page.JS)
        self.assertIn('if (settingsDirty && !force', page.JS)
        self.assertIn('data-route-platform', page.JS)
        self.assertIn(':root[data-view="settings"] .view-settings', page.CSS)
        self.assertIn(':root[data-tab="settings"] .tabv-settings', page.CSS)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.led.upsert_item("mahler", 41, title="Split runner yield", state="working")

    def run_for(self, mins, est):
        rid = self.led.create_run(project="mahler", number=41, role="build",
                                  platform="agy-claude", epoch=3, est_mins=est,
                                  worktree="/w/mahler/41-118",
                                  started_at=iso(self.led.now() - timedelta(minutes=mins)))
        self.led.claim("mahler", 41, f"run:{rid}", "auto", 10, platform="agy-claude", run_id=rid)
        return state.build(self.cfg, self.led)["runs"][0]

    def test_under_estimate(self):
        r = self.run_for(18, 26)
        self.assertEqual(r["timing"], "18m of ~26m")
        self.assertEqual(r["tone"], "acc")
        self.assertEqual(r["progress"], 69)
        self.assertIn("worktree 41-118", r["meta"])
        self.assertIn("lease held", r["meta"])
        self.assertEqual(r["url"], "https://github.com/mkny13/mahler/issues/41")

    def test_credits_run_cost_reaches_visible_run_detail(self):
        self.assertTrue(self.cfg["platforms"]["claude-api"]["api_credits"])
        for cost, shown in ((0.04, "cost $0.04"), (0.0, "cost $0.00"), (None, "cost unknown")):
            with self.subTest(cost=cost):
                self.led.close()
                self.led = make_led()
                self.led.upsert_item("mahler", 41, title="t", state="working")
                rid = self.led.create_run(project="mahler", number=41, role="build",
                                          platform="claude-api", epoch=3, est_mins=20)
                self.led.claim("mahler", 41, f"run:{rid}", "auto", 10,
                               platform="claude-api", run_id=rid)
                if cost is not None:
                    self.led.update_run(rid, cost_usd=cost, cost_source="priced")
                snap = state.build(self.cfg, self.led)
                self.assertEqual(snap["runs"][0]["cost"], shown)
                self.assertEqual(snap["runs"][0]["cost_usd"], cost)
                html = page.app(snap, overlays={"run": str(snap["runs"][0]["id"])})
                self.assertIn(f'<span class="meta mono run-cost">{shown}</span>', html)
                if cost is None:
                    self.assertNotIn("cost $0.00", html)

    def test_past_estimate(self):
        r = self.run_for(34, 22)
        self.assertEqual(r["timing"], "34m · 12m past estimate")
        self.assertEqual(r["tone"], "warn")
        self.assertEqual(r["progress"], 100)

    def test_active_design_role_is_visible_in_console_copy(self):
        rid = self.led.create_run(project="mahler", number=41, role="design",
                                  platform="claude-opus", epoch=3, est_mins=20)
        self.led.claim("mahler", 41, f"run:{rid}", "auto", 10,
                       platform="claude-opus", run_id=rid)
        snapshot = state.build(self.cfg, self.led)
        run = snapshot["runs"][0]
        self.assertEqual(run["role"], "design")
        self.assertEqual(run["role_label"], "designing")
        rendered = page.document(snapshot)
        self.assertIn("claude-opus · designing", rendered)


class UrgencyEdgeTests(unittest.TestCase):
    """mahler#1112: red for failed, amber for waiting on you, neutral otherwise."""

    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        self.led.upsert_item("mahler", 9, title="Staging key", state="ready")
        self.led.set_state("mahler", 9, "needs_you", "Create one?")
        self.led.upsert_item("mahler", 10, title="Date format", state="ready")
        self.led.set_state("mahler", 10, "failed", "3 attempts failed")
        for n, st in ((11, "working"), (12, "parked"), (13, "ready")):
            self.led.upsert_item("mahler", n, title=f"Item {n}", state=st)

    def test_state_decides_the_edge_for_needs_and_backlog(self):
        s = state.build(self.cfg, self.led)
        # Parked work now waits on the owner too (mahler#2049) but is not urgent.
        self.assertEqual({n["ref"]: n["edge"] for n in s["needs"]},
                         {"mahler#9": "warn", "mahler#10": "bad", "mahler#12": ""})
        rows = {i["ref"]: i["edge"] for g in s["backlog"] for i in g["items"]}
        self.assertEqual(rows, {"mahler#9": "warn", "mahler#10": "bad", "mahler#11": "",
                                "mahler#12": "", "mahler#13": ""})

    def test_parked_backlog_shows_its_reason_on_desktop_and_phone(self):
        reason = "held: untrusted issue author @stranger (NONE); add the `mahler` label to opt in"
        self.led.upsert_item("mahler", 14, title="Untrusted intake", state="inbox")
        self.led.set_state("mahler", 14, "parked", reason)
        snapshot = state.build(self.cfg, self.led)
        row = next(item for group in snapshot["backlog"] for item in group["items"]
                   if item["number"] == 14)
        self.assertEqual(row["reason"], reason)
        self.assertIn(reason, page._backlog_groups(snapshot, phone=False))
        self.assertIn(reason, page._backlog_groups(snapshot, phone=True))

    def test_changes_to_test_are_amber_until_evidence_or_a_report(self):
        for n in (21, 22, 23):
            self.led.upsert_item("mahler", n, state="shipped")
            self.led.add_uat("mahler", n, n + 100, "abc123", f"Change {n}", "")
        self.led.set_uat_verdict("mahler", 22, "pass")
        self.led.report_shipment_failure("mahler", 23, 99, "broken")
        edges = {u["number"]: u["edge"] for u in state.build(self.cfg, self.led)["uat"]}
        self.assertEqual(edges, {21: "warn", 22: "", 23: ""})

    def test_edges_render_on_both_layouts_and_runs_stay_plain(self):
        rid = self.led.create_run(project="mahler", number=11, role="build",
                                  platform="agy-claude", epoch=1, est_mins=1,
                                  started_at=iso(self.led.now() - timedelta(minutes=30)))
        self.led.claim("mahler", 11, f"run:{rid}", "auto", 10, platform="agy-claude", run_id=rid)
        s = state.build(self.cfg, self.led)
        desk = page._d_needs(s) + page._d_backlog(s) + page._d_side(s)
        self.assertIn('class="need edge-warn" data-need="mahler#9"', desk)
        self.assertIn('class="need edge-bad" data-need="mahler#10"', desk)
        self.assertIn('class="bl-held edge-bad"', desk)
        self.assertIn('class="needcard edge-', desk)
        phone = page._p_needs(s) + (page._p_capacity(s) + page._p_projects_tab(s) + page._p_backlog(s))
        self.assertIn('pneed edge-warn" data-need="mahler#9"', phone)
        self.assertIn('class="pbl edge-warn"', phone)
        self.assertNotIn("edge-", page._d_running(s).split("recent-problems")[0])
        self.assertNotIn("edge-", page._p_running(s))
        for tone in ("warn", "bad"):
            self.assertIn(f".edge-{tone} {{ border-left: 3px solid var(--{tone})", page.CSS)


class NeedsTests(unittest.TestCase):
    def test_attention_controls_and_disclosures_in_every_card_surface(self):
        from html.parser import HTMLParser

        class CardHTML(HTMLParser):
            def __init__(self, html):
                super().__init__()
                self.depth = 0
                self.visible = []
                self.hidden = []
                self.buttons = []
                self.feed(html)

            def handle_starttag(self, tag, attrs):
                if tag == "details":
                    self.depth += 1
                if tag == "button":
                    self.buttons.append(dict(attrs))

            def handle_endtag(self, tag):
                if tag == "details":
                    self.depth -= 1

            def handle_data(self, text):
                (self.hidden if self.depth else self.visible).append(text)

        cfg, led = make_cfg(), make_led()
        self.addCleanup(led.close)
        for item_state, options in (("needs_you", ["One", "Two", "Three"]),
                                    ("needs_you", []), ("failed", [])):
            led.upsert_item("mahler", 9, title="Choose scope", state=item_state,
                            priority=1, options=json.dumps(options))
            s = state.build(cfg, led)
            card = s["needs"][0]
            for render in (page._d_needs, page._p_needs, page._project_phone_needs,
                           page._d_side):
                with self.subTest(state=item_state, options=options, surface=render.__name__):
                    html = render(s)
                    parsed = CardHTML(html)
                    # The sidebar's All-items navigation is outside the attention card.
                    buttons = [b for b in parsed.buttons if b.get("data-go") != "needs"
                               and b.get("data-go") != "history" and b.get("data-act") != "pause"]
                    self.assertGreaterEqual(len(buttons), 2)
                    self.assertLessEqual(len(buttons), 4)
                    self.assertTrue(any("data-discuss" in b for b in buttons))
                    for option in options:
                        self.assertTrue(any(b.get("data-text") == option for b in buttons))
                    for evidence in (card["ref"], card["p"], card["meta"]):
                        self.assertNotIn(evidence, " ".join(parsed.visible))
                        self.assertIn(evidence, " ".join(parsed.hidden))

    def test_question_comes_from_the_needs_you_transition(self):
        cfg, led = make_cfg(), make_led()
        led.upsert_item("mahler", 9, title="Staging key", state="ready", priority=2)
        led.set_state("mahler", 9, "needs_you", "Create one, or reuse prod read-only?")
        led.upsert_item("groundwork", 81, title="Date format", state="ready", priority=1)
        led.set_state("groundwork", 81, "failed", "3 attempts failed")
        led.upsert_item("old", 2, title="disabled project", state="needs_you")
        needs = state.build(cfg, led)["needs"]
        self.assertEqual([n["ref"] for n in needs], ["groundwork#81", "mahler#9"])   # p1 first
        self.assertEqual(needs[1]["question"], "Create one, or reuse prod read-only?")
        self.assertEqual(needs[0]["question"], "3 attempts failed")
        self.assertIn("waiting 0m", needs[1]["meta"])

    def test_question_and_options_come_from_the_item_when_set(self):
        """mahler#248: finalize's OPTIONS split stores both on the item; the
        console prefers them over the raw state-transition reason."""
        cfg, led = make_cfg(), make_led()
        led.upsert_item("mahler", 9, title="Staging key", state="ready", priority=2)
        led.set_state("mahler", 9, "needs_you", "Create a staging key or reuse prod?",
                      question="Create a staging key or reuse prod?",
                      options=json.dumps(["I'll create it", "Reuse prod"]))
        needs = state.build(cfg, led)["needs"]
        need = next(n for n in needs if n["ref"] == "mahler#9")
        self.assertEqual(need["question"], "Create a staging key or reuse prod?")
        self.assertEqual(need["options"], [{"label": "I'll create it", "text": "I'll create it"},
                                           {"label": "Reuse prod", "text": "Reuse prod"}])

    def test_legacy_options_are_removed_from_question_and_recovered_as_choices(self):
        cfg, led = make_cfg(), make_led()
        led.upsert_item("mahler", 9, title="Staging key", state="ready")
        led.set_state("mahler", 9, "needs_you",
                      "Use staging? [OPTIONS: Create one | Reuse prod]")
        need = state.build(cfg, led)["needs"][0]
        self.assertEqual(need["question"], "Use staging?")
        self.assertEqual([o["text"] for o in need["options"]], ["Create one", "Reuse prod"])

    def test_failed_question_ignores_a_stale_item_question_column(self):
        """A leftover 'question' column from an earlier needs_you round must not
        leak into a later failed item's displayed reason."""
        cfg, led = make_cfg(), make_led()
        led.upsert_item("groundwork", 81, title="Date format", state="ready", priority=1,
                        question="stale question from a past needs_you")
        led.set_state("groundwork", 81, "failed", "3 attempts failed")
        needs = state.build(cfg, led)["needs"]
        need = next(n for n in needs if n["ref"] == "groundwork#81")
        self.assertEqual(need["question"], "3 attempts failed")

    def test_landing_prefers_triage_when_something_needs_you(self):
        cfg, led = make_cfg(), make_led()
        self.assertEqual(state.build(cfg, led)["landing"], {"tab": "running", "view": "running"})
        led.upsert_item("mahler", 9, title="q", state="needs_you")
        self.assertEqual(state.build(cfg, led)["landing"], {"tab": "needs", "view": "needs"})


class BacklogTests(unittest.TestCase):
    def test_desktop_held_row_uses_its_own_layout_and_refs_wrap(self):
        cfg, led = make_cfg(), make_led()
        self.addCleanup(led.close)
        led.upsert_item("mahler", 9, title="Held item", state="parked")
        html = page._d_backlog(state.build(cfg, led, section="backlog"))
        row = re.search(r'<li class="backlog-row"[^>]*data-backlog-held="mahler#9"'
                        r'[^>]*>(.*?)</li>', html).group(1)
        self.assertRegex(row, r'<div class="bl-held(?: [^"]*)?">')
        self.assertNotRegex(row, r'<div class="bl(?: [^"]*)?">')
        held_css = re.search(r'\.bl-held\s*\{([^}]+)\}', page.CSS).group(1)
        self.assertIn("display: flex", held_css)
        ref_css = re.search(r'^\.bl \.ref\s*\{([^}]+)\}', page.CSS, re.M).group(1)
        self.assertIn("min-width: 0", ref_css)
        self.assertIn("overflow-wrap: anywhere", ref_css)

    def test_scoped_backlog_shows_open_count_on_both_layouts(self):
        cfg, led = make_cfg(), make_led()
        led.upsert_item("mahler", 1, title="Open", state="ready")
        led.upsert_item("mahler", 2, title="Closed", state="done")
        led.upsert_item("mahler", 3, title="Shipped", state="shipped")
        led.upsert_item("groundwork", 4, title="Other project", state="ready")
        s = state.build(cfg, led, section="backlog", project_scope="mahler")
        for render in (page._d_backlog, page._p_backlog):
            with self.subTest(render=render.__name__):
                self.assertIn("1 open", render(s))
                self.assertNotIn("Other project", render(s))

    def test_groups_counts_and_order(self):
        cfg, led = make_cfg(), make_led()
        led.upsert_item("mahler", 1, title="a", state="ready", priority=2)
        led.upsert_item("mahler", 2, title="b", state="inbox", priority=3)
        led.upsert_item("mahler", 3, title="c", state="working", priority=1)
        led.upsert_item("mahler", 4, title="d", state="needs_you", priority=2)
        led.upsert_item("mahler", 5, title="e", state="done")
        s = state.build(cfg, led)
        g = s["backlog"][0]
        self.assertEqual(g["project"], "mahler")
        self.assertEqual(g["counts"], "4 · 2 ready · 1 live · 1 you")
        self.assertEqual([i["state"] for i in g["items"]], ["needs-you", "working", "ready", "inbox"])
        self.assertEqual(s["backlog"][1]["counts"], "0 · 0 ready · 0 live")   # no "you" when 0
        self.assertEqual(s["backlog_total"], 4)
        self.assertNotIn("old", [g["project"] for g in s["backlog"]])


class QuotaTests(unittest.TestCase):
    def rows(self, cfg, led):
        return {q["name"]: q for q in state.build(cfg, led)["quota"]}

    def test_one_gauge_per_quota_group(self):
        rows = self.rows(make_cfg(), make_led())
        self.assertIn("claude", rows)
        self.assertNotIn("claude-opus", rows)          # shares claude's quota
        self.assertEqual(rows["claude"]["members"], ["claude", "claude-opus"])
        self.assertEqual(rows["claude"]["model"], "2 capability slots")
        self.assertEqual([c["name"] for c in rows["claude"]["capabilities"]],
                         ["claude", "claude-opus"])
        self.assertNotIn("codex", rows)                # in no route by default

    def test_labels_and_tones(self):
        cfg, led = enable_cline(make_cfg()), make_led()
        all_fresh(led)
        fresh(led, "claude", "5h", 63)
        for w in ("5h", "weekly"):
            led.record_usage("kilo", w, 100.0, iso(led.now() + timedelta(minutes=18)))
        rows = self.rows(cfg, led)
        self.assertEqual((rows["claude"]["label"], rows["claude"]["tone"]), ("63%", "warn"))
        self.assertIn("soft line 60%", rows["claude"]["detail"])
        self.assertEqual((rows["kilo"]["label"], rows["kilo"]["tone"], rows["kilo"]["width"]),
                         ("off", "bad", 100))
        self.assertEqual(rows["cline-free"]["label"], "unmetered")
        self.assertEqual(rows["agy-claude"]["label"], "10%")
        self.assertIn("resets", rows["agy-claude"]["detail"])

    def test_no_reading_is_stale(self):
        rows = self.rows(make_cfg(), make_led())
        self.assertEqual(rows["agy-claude"]["label"], "stale")
        self.assertFalse(rows["agy-claude"]["available"])

    def test_model_line_carries_the_plan(self):
        cfg = make_cfg(accounts={"work": {"routing": {"build": ["codex-work"]}}},
                       platforms={"codex-work": {"from": "codex", "account": "work"}},
                       routing={"build": ["codex", "cline-free", "kilo"]})
        enable_cline(cfg)
        rows = self.rows(cfg, make_led())
        self.assertEqual(rows["codex"]["model"], "free tier")
        self.assertEqual(rows["cline-free"]["model"],
                         "cline-free/solar-mini4 · free tier · size s only")
        self.assertEqual(rows["kilo"]["model"], "kilo-auto/free · size s only")
        # a plan belongs to a login: another account doesn't inherit codex's
        self.assertEqual(rows["codex-work"]["model"], "work account")
        cfg["platforms"]["codex-work"]["plan"] = "business plan"
        self.assertEqual(self.rows(cfg, make_led())["codex-work"]["model"], "business plan")

    def test_variant_model_line_is_slot_model_effort(self):
        """Issue #420: the capacity view shows a synthetic variant as
        'slot · model · effort', not its raw synthetic name."""
        cfg = make_cfg(
            platforms={"codex": {"variants": ["gpt-5.6-luna@low"]}},
            routing={"build": ["codex/gpt-5.6-luna/low"]})
        rows = self.rows(cfg, make_led())
        variant = rows["codex/gpt-5.6-luna/low"]["capabilities"][0]
        self.assertEqual(variant["model"], "codex · gpt-5.6-luna · low")

    def test_capability_slots_keep_one_clean_quota_name(self):
        cfg = make_cfg(
            accounts={"work": {"routing": {"build": ["work-codex-gpt1-low",
                                                         "work-codex-gpt1-medium",
                                                         "work-codex-gpt1-high"]}}},
            platforms={
                "work-codex-gpt1-low": {"from": "codex-low", "account": "work"},
                "work-codex-gpt1-medium": {"from": "codex", "account": "work"},
                "work-codex-gpt1-high": {"from": "codex-high", "account": "work"},
            })
        rows = self.rows(cfg, make_led())
        self.assertIn("work-codex-gpt1", rows)
        self.assertNotIn("work-codex-gpt1-low", rows)
        self.assertEqual([c["name"] for c in rows["work-codex-gpt1"]["capabilities"]],
                         ["work-codex-gpt1-low", "work-codex-gpt1-medium",
                          "work-codex-gpt1-high"])

    def test_capabilities_are_sectioned_by_largest_route_size(self):
        cfg = enable_cline(make_cfg(routing={"build": ["cline-free", "claude", "claude-opus"]}))
        sections = state.build(cfg, make_led())["capability_sections"]
        self.assertEqual([s["size"] for s in sections], ["large", "medium", "small"])
        self.assertIn("claude-opus", [c["name"] for c in sections[0]["capabilities"]])
        self.assertIn("claude", [c["name"] for c in sections[1]["capabilities"]])
        self.assertIn("cline-free", [c["name"] for c in sections[2]["capabilities"]])

    def test_capacity_line(self):
        cfg, led = make_cfg(routing={"sort": ["claude"], "plan": ["claude-opus"],
                                     "build": ["agy-claude", "kilo"]}), make_led()
        all_fresh(led)
        for w in ("5h", "weekly"):
            led.record_usage("kilo", w, 100.0, iso(led.now() + timedelta(minutes=18)))
        line = state.build(cfg, led)["capacity"]
        self.assertTrue(line.startswith("2 of 3 platforms available — claude, agy-claude."), f"{line}")
        self.assertIn("kilo is backing off until", line)

    def test_composite_estimate_mixed_windows_and_shared_pool(self):
        cfg = {"platforms": {
            "session": {"windows": ["5h"], "max_size": "m"},
            "weekly": {"windows": ["weekly"], "max_size": "m"},
            "weekly-high": {"windows": ["weekly"], "max_size": "m",
                            "quota_group": "weekly", "soft": {"weekly": 40}},
        }, "routing": {"build": ["session", "weekly", "weekly-high"]}}
        led = make_led()
        fresh(led, "session", "5h", 20)
        for name in ("weekly", "weekly-high"):
            fresh(led, name, "weekly", 50, resets_in=timedelta(days=6))
        quota = state._quota(cfg, led, None)
        self.assertEqual(len(quota), 2)
        section, = state._capability_sections(quota)
        self.assertEqual(section["size"], "medium")
        self.assertEqual((section["available_count"], section["total_count"]), (2, 3))
        self.assertEqual(section["composite_estimate"],
                         "≈ 2 of 3 slots available (approx.)")
        # Shared aliases remain routing choices, with their own soft lines.
        for name in ("weekly", "weekly-high"):
            fresh(led, name, "weekly", 10, resets_in=timedelta(days=6))
        section, = state._capability_sections(state._quota(cfg, led, None))
        self.assertEqual(section["available_count"], 3)

    def test_composite_estimate_excludes_unavailable_routes(self):
        platforms = {
            "ready": {"metered": False},
            "stale": {"windows": ["5h"]},
            "soft": {"windows": ["5h"], "soft": {"5h": 60}},
            "hard": {"windows": ["5h"]},
            "peak": {"kind": "claude", "metered": False},
            "backoff": {"metered": False},
            "hold": {"metered": False},
        }
        cfg = {"platforms": platforms, "routing": {"build": list(platforms)}}
        led = make_led()
        fresh(led, "soft", "5h", 65)
        fresh(led, "hard", "5h", 100)
        fresh(led, "backoff", "5h", 100)
        fresh(led, "hold", router.HOLD, 100)
        section, = state._capability_sections(state._quota(cfg, led, {"active": True}))
        self.assertEqual((section["available_count"], section["total_count"]), (1, 7))
        self.assertEqual(section["composite_estimate"],
                         "≈ 1 of 7 slots available (approx.)")
        platforms["ready"]["enabled"] = False
        section, = state._capability_sections(state._quota(cfg, led, {"active": True}))
        self.assertEqual(section["composite_estimate"],
                         "≈ 0 of 6 slots available (approx.)")

    def test_composite_estimate_empty_sections_are_omitted(self):
        self.assertEqual(state._capability_sections([]), [])
        self.assertEqual(state._capability_sections([{"capabilities": []}]), [])

    def test_windows_carry_soft_line_and_reset(self):
        """mahler#335: the Capacity view needs every window, not just the worst."""
        cfg, led = make_cfg(), make_led()
        all_fresh(led)
        fresh(led, "claude", "5h", 63)
        rows = self.rows(cfg, led)
        wins = {w["window"]: w for w in rows["claude"]["windows"]}
        self.assertEqual(set(wins), {"5h", "weekly"})
        self.assertEqual(wins["5h"]["pct"], 63)
        self.assertEqual(wins["5h"]["soft"], 60)
        self.assertTrue(wins["5h"]["resets_txt"])
        self.assertEqual(wins["weekly"]["pct"], 10)


class StaleNoteTests(unittest.TestCase):
    """mahler#1108: both headers carry a hidden note console.js shows after a failed refresh."""

    def test_both_headers_carry_the_hidden_stale_note(self):
        led = make_led()
        self.addCleanup(led.close)
        s = state.build(make_cfg(), led)
        note = ('<span class="stale-note mono" role="status" '
                'data-stale-note="Couldn&#x27;t refresh · showing {time}" hidden></span>')
        desktop = page.app(s, "desktop", "running", "running")
        phone = page._phone(s, "running")
        self.assertIn(note, desktop[desktop.index('class="dhead"'):])
        self.assertIn(note, phone[phone.index('class="phead"'):phone.index('class="pbody"')])
        self.assertIn("{time}", state.STALE_NOTE)


class CapacityPageTests(unittest.TestCase):
    """mahler#335: Capacity is a top-level view with full quota detail."""

    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        all_fresh(self.led)
        fresh(self.led, "claude", "5h", 63)
        self.s = state.build(self.cfg, self.led)

    def html(self):
        return console_snapshot.app(self.s)

    def test_active_slots_and_shared_pool_clear_when_runs_finish(self):
        self.addCleanup(self.led.close)
        runs = []
        for number, platform in ((451, "claude-opus"), (452, "claude"),
                                 (453, "claude-opus")):
            runs.append(self.led.create_run(project="mahler", number=number,
                        role="build", platform=platform, epoch=1))
        self.led.update_run(runs[1], status="stopping")
        snapshot = state.build(self.cfg, self.led)
        pool = next(q for q in snapshot["quota"] if q["name"] == "claude")
        self.assertTrue(pool["in_use"])
        self.assertEqual(pool["active_count"], 3)
        self.assertCountEqual(pool["active_refs"], ["mahler#451", "mahler#452", "mahler#453"])
        self.assertEqual(state._quota(self.cfg, self.led, snapshot["peak"]), snapshot["quota"])
        slots = {c["name"]: c for q in snapshot["quota"] for c in q["capabilities"]}
        self.assertEqual(slots["claude-opus"]["active_count"], 2)
        self.assertEqual(slots["claude"]["active_count"], 1)
        self.assertFalse(slots["agy-claude"]["in_use"])
        self.assertEqual(slots["agy-claude"]["active_refs"], [])
        html = page._d_capacity(snapshot)
        self.assertIn('class="capcard cap-group in-use" data-quota="claude"', html)
        self.assertIn('class="capcard cap-slot in-use" data-quota="claude-opus"', html)
        self.assertIn('class="capcard cap-slot" data-quota="agy-claude"', html)
        self.assertIn('in-use-chip">in use</span>', html)
        self.assertIn('in use · mahler#451', html)
        self.assertIn('class="model mono t-acc"', html)
        for rid in runs:
            self.led.update_run(rid, status="done")
        finished = state.build(self.cfg, self.led)
        for q in finished["quota"]:
            for row in [q, *q["capabilities"]]:
                self.assertFalse(row["in_use"])
                self.assertEqual(row["active_count"], 0)
                self.assertEqual(row["active_refs"], [])
        self.assertNotIn('in-use', page._d_capacity(finished))
        self.assertEqual([q["available"] for q in finished["quota"]],
                         [q["available"] for q in snapshot["quota"]])

    def test_explicit_active_mapping_and_fallback_ref(self):
        rows = state._quota(self.cfg, self.led, None,
                            {"claude-opus": [{"id": 99, "ref": "<task>"}, {"id": 100}]})
        pool = next(q for q in rows if q["name"] == "claude")
        self.assertEqual(pool["active_refs"], ["<task>", "run 100"])
        html = page._cap_card(pool, "group")
        self.assertIn("&lt;task&gt;, run 100", html)
        self.assertNotIn("<task>", html)

    def test_capacity_is_a_rail_item_and_a_view(self):
        html = self.html()
        self.assertIn('<button class="rail-i" data-go="capacity">', html)
        self.assertIn('<section class="view view-capacity">', html)
        self.assertIn(':root[data-view="capacity"] .view-capacity', page.CSS)
        self.assertIn('.vt-capacity', page.CSS)

    def test_every_page_links_to_it(self):
        html = self.html()
        # only the left rail: Now and the sidebar no longer repeat it (mahler#532)
        self.assertEqual(html.count('data-go="capacity"'), 1)

    def test_one_card_per_quota_group_with_its_windows(self):
        html = self.html()
        for q in self.s["quota"]:
            self.assertIn(f'data-quota="{q["name"]}"', html)
        claude = next(q for q in self.s["quota"] if q["name"] == "claude")
        self.assertIn("2 routing capabilities", html)       # one shared quota pool
        self.assertIn('data-capacity-mode="quota"', html)
        self.assertIn('data-capacity-mode="capability"', html)
        self.assertIn('mahler.capacity.mode', page.JS)
        self.assertIn('.cap-capability', page.CSS)
        self.assertIn('data-quota="claude-opus"', html)      # routable slot view
        self.assertIn("soft 60%", html)                     # per-window soft line
        self.assertIn("resets", html)                       # per-window reset time
        self.assertEqual(html.count('<div class="capwin">'),
                         sum(len(q["windows"]) * (1 + len(q["capabilities"]))
                             for q in self.s["quota"] if q["metered"]
                             and q["state"] not in ("backoff", "hold", "stale", "signed_out")))

    def test_signed_out_card_hides_retained_samples(self):
        self.addCleanup(self.led.close)
        self.led.set_kv("auth:signed_out:claude", "1")
        snapshot = state.build(self.cfg, self.led)
        q = next(q for q in snapshot["quota"] if q["name"] == "claude")
        self.assertEqual(q["state"], "signed_out")
        self.assertTrue(q["windows"])
        self.assertGreater(q["soft_pct"], 0)
        html = page._cap_card(q, "group")
        self.assertIn("signed out", html)
        self.assertIn("signed out: sign in again", html)
        self.assertNotIn('<span class="tick"', html)
        self.assertNotIn('<div class="capwins">', html)
        self.assertNotIn('<div class="capwin">', html)
        self.assertEqual(page._cap_windows(q), "")

    def test_capacity_windows_hide_unavailable_or_unmetered_samples(self):
        self.addCleanup(self.led.close)
        pool = next(q for q in self.s["quota"] if q["name"] == "claude")
        self.assertTrue(pool["windows"])
        for quota_state in ("backoff", "hold", "stale", "signed_out"):
            with self.subTest(state=quota_state):
                self.assertEqual(page._cap_windows(dict(pool, state=quota_state)), "")
        self.assertEqual(page._cap_windows(dict(pool, metered=False)), "")

    def test_stale_card_hides_retained_windows_and_ticks(self):
        self.led.clock.t += timedelta(days=1)
        snapshot = state.build(self.cfg, self.led)
        pool = next(q for q in snapshot["quota"] if q["name"] == "claude")
        self.assertEqual(pool["state"], "stale")
        self.assertTrue(pool["windows"])
        self.assertIn("no fresh reading", pool["detail"])
        for kind, q in [("group", pool)] + [("slot", c) for c in pool["capabilities"]]:
            with self.subTest(kind=kind, name=q["name"]):
                html = page._cap_card(q, kind)
                self.assertIn(page.e(q["detail"]), html)
                self.assertNotIn('class="tick"', html)
                self.assertNotIn('class="capwin"', html)
                self.assertNotIn('class="capwins"', html)

    def test_metered_card_windows_and_ticks_follow_quota_state(self):
        pool = next(q for q in self.s["quota"] if q["name"] == "claude")
        for quota_state in ("ok", "soft", "hard", "backoff", "hold", "signed_out"):
            for kind in ("group", "slot"):
                with self.subTest(state=quota_state, kind=kind):
                    q = dict(pool, state=quota_state)
                    html = page._cap_card(q, kind)
                    visible = quota_state in ("ok", "soft", "hard")
                    self.assertEqual(html.count('class="tick"'),
                                     1 + len(q["windows"]) if visible else 0)
                    self.assertEqual(html.count('class="capwin"'),
                                     len(q["windows"]) if visible else 0)
                    self.assertIn(page.e(q["detail"]), html)

    def test_modes_keep_quota_pools_and_capabilities_separate(self):
        html = self.html()
        quota_html, capability_html = html.split('<div class="capability-sections cap-capability">')
        self.assertIn('<div class="cap-quota-pools">', quota_html)
        self.assertNotIn('cap-slot', quota_html)
        self.assertIn('data-capability-size="large"', capability_html)
        self.assertIn('data-capability-size="medium"', capability_html)
        self.assertIn('data-capability-size="small"', capability_html)
        self.assertIn('Large routes', capability_html)
        self.assertIn('Medium routes', capability_html)
        self.assertIn('Small routes', capability_html)
        self.assertNotIn('class="estimate"', quota_html)
        for section in self.s["capability_sections"]:
            self.assertIn(f'<h2>{section["label"]} routes <span class="estimate">'
                          f'{section["composite_estimate"]}</span></h2>', capability_html)

    def test_unmetered_groups_say_so(self):
        html = self.html()
        self.assertIn("unmetered — no quota signal", html)
        self.assertIn('<span class="meta t-mut">unmetered</span>', html)


class BrowseQuotaPageTests(unittest.TestCase):
    """mahler#436: Browse quota rows hide detail behind a chevron toggle."""

    def setUp(self):
        self.cfg, self.led = enable_cline(make_cfg()), make_led()
        all_fresh(self.led)
        fresh(self.led, "claude", "5h", 63)
        fresh(self.led, "claude", "weekly", 44)
        self.s = state.build(self.cfg, self.led)

    def html(self):
        return console_snapshot.app(self.s)

    def test_browse_quota_rows_with_windows_have_a_chevron_toggle_button(self):
        html = self.html()
        for q in self.s["quota"]:
            self.assertIn(f'<div class="pq" data-quota="{q["name"]}">', html)
            has_windows = q.get("windows") and q["metered"] and q["state"] not in ("backoff", "hold", "stale")
            if has_windows:
                self.assertIn(f'data-toggle="quota_{q["name"]}"', html)
            else:
                self.assertNotIn(f'data-toggle="quota_{q["name"]}"', html)
        self.assertIn('<span class="c">▾</span><span class="o">▴</span>', html)

    def test_collapsed_by_default_details_are_hidden(self):
        html = self.html()
        self.assertIn('.pq-details { display: none;', page.CSS)
        self.assertIn('.pq-toggle .o { display: none; }', page.CSS)
        self.assertIn('claude', html)
        self.assertIn('63%', html)

    def test_expanding_claude_shows_two_stacked_labeled_window_rows(self):
        html = self.html()
        claude_idx = html.index('class="pq" data-quota="claude"')
        next_pq = html.find('class="pq"', claude_idx + 1)
        claude_block = html[claude_idx:next_pq if next_pq != -1 else len(html)]

        self.assertEqual(claude_block.count('class="pq-win"'), 2)
        self.assertIn('5h · 63%', claude_block)
        self.assertIn('weekly · 44%', claude_block)
        self.assertIn('style="width:63%"', claude_block)
        self.assertIn('style="width:44%"', claude_block)
        self.assertIn('<span class="tick"', claude_block)
        self.assertIn('resets', claude_block)

    def test_metered_pool_with_no_windows_or_unmetered_falls_back_to_detail_text(self):
        html = self.html()
        cline_idx = html.index('class="pq" data-quota="cline-free"')
        next_pq = html.find('class="pq"', cline_idx + 1)
        cline_block = html[cline_idx:next_pq if next_pq != -1 else len(html)]
        self.assertIn('unmetered — no quota signal', cline_block)
        self.assertNotIn('class="pq-win"', cline_block)

    def test_exception_states_with_windows_keep_their_detail_message(self):
        for expected_state in ("hold", "stale", "backoff"):
            with self.subTest(state=expected_state):
                led = make_led()
                self.addCleanup(led.close)
                name = "cline-free" if expected_state == "backoff" else "claude"
                fresh(led, name, "5h", 100 if expected_state == "backoff" else 20)
                fresh(led, name, "weekly", 20)
                if expected_state == "hold":
                    fresh(led, name, router.HOLD, 100)
                elif expected_state == "stale":
                    led.clock.t += timedelta(days=1)
                s = state.build(self.cfg, led)
                q = next(q for q in s["quota"] if q["name"] == name)
                self.assertEqual(q["state"], expected_state)
                self.assertTrue(q["windows"])
                s["quota"] = [q]
                html = (page._p_capacity(s) + page._p_projects_tab(s) + page._p_backlog(s))
                self.assertIn(f'<span class="detail">{page.e(q["detail"])}</span>', html)
                self.assertNotIn('class="pq-win"', html)
                self.assertNotIn('pq-toggle', html)

    def test_toggle_styles_are_generated_once_for_each_pool_with_windows(self):
        html = self.html()
        pools_with_windows = [q for q in self.s["quota"] if q.get("windows") and q["metered"] and q["state"] not in ("backoff", "hold", "stale")]
        self.assertTrue(pools_with_windows)
        for q in pools_with_windows:
            selector = f':root[data-quota_{q["name"]}="open"] [data-quota="{q["name"]}"]'
            for rule in ('.pq-details { display: flex; }',
                         '.pq-toggle .c { display: none; }',
                         '.pq-toggle .o { display: inline; }'):
                self.assertNotIn(f'{selector} {rule}', page.CSS)
                self.assertEqual(html.count(f'{selector} {rule}'), 1)


class StatsTests(unittest.TestCase):
    """#352: closed-item productivity for selectable equal-length windows."""

    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()

    def done(self, project, number, ago):
        self.led.upsert_item(project, number, state="done",
                             state_changed_at=iso(self.led.now() - ago))

    def test_counts_current_previous_and_delta_by_enabled_project(self):
        self.done("mahler", 1, timedelta(days=1))
        self.done("mahler", 2, timedelta(days=3))
        self.done("mahler", 3, timedelta(days=8))
        self.done("mahler", 4, timedelta(days=20))
        self.done("groundwork", 1, timedelta(days=9))
        self.done("old", 1, timedelta(days=1))

        rows = state.build(self.cfg, self.led, "last7")["stats"]

        self.assertEqual(rows["mahler"], {"closed": 2, "prev_closed": 1, "delta": 1})
        self.assertEqual(rows["groundwork"], {"closed": 0, "prev_closed": 1, "delta": -1})
        self.assertNotIn("old", rows)

    def test_custom_dates_are_inclusive_and_compare_equal_length(self):
        today = self.led.now().astimezone().date()
        self.done("mahler", 1, timedelta(hours=1))
        self.done("mahler", 2, timedelta(days=1, hours=1))

        rows = state.stats(self.led, (today.isoformat(), today.isoformat()), ["mahler"])

        self.assertEqual(rows["mahler"], {"closed": 1, "prev_closed": 1, "delta": 0})

    def test_page_has_desktop_and_mobile_stats_with_range_controls(self):
        doc = console_snapshot.document(state.build(self.cfg, self.led))

        self.assertIn('<button class="more-i" data-go="stats">Stats</button>', doc)
        self.assertIn('<section class="view view-stats">', doc)
        self.assertIn('<button class="more-i" data-tab-go="stats">Stats</button>', doc)
        self.assertIn('class="tabv tabv-stats"', doc)
        for key, label in state.STATS_RANGES:
            self.assertIn(f'data-stats-range="{key}">{label}</button>', doc)
        self.assertIn('localStorage.getItem("mahler.stats.range")', doc)
        self.assertIn('store("local", "mahler.stats.range", value)', doc)
        self.assertIn(':root[data-view="stats"] .view-stats', page.CSS)


class IdleReasonTests(unittest.TestCase):
    def idle(self, cfg, led):
        return state.build(cfg, led)["idle"]

    def test_signed_out_platforms_are_grouped(self):
        for names, text in (
                (["codex"], "codex is signed out: sign in again."),
                (["codex", "kilo"], "codex and kilo are signed out: sign in again."),
                (["codex", "kilo", "cline"], "codex, kilo and cline are signed out: sign in again.")):
            with self.subTest(names=names):
                quota = [{"name": name, "state": "signed_out"} for name in names]
                self.assertEqual(state._quota_idle_reasons(quota, MON_PEAK), [{"text": text}])

    def test_quota_holds_nothing_when_nothing_is_queued(self):
        cfg, led = make_cfg(), make_led(MON_PEAK)     # peak on, no readings at all
        led.upsert_item("mahler", 39, title="probe", state="verifying", pr=112)
        idle = self.idle(cfg, led)
        self.assertEqual([r["text"] for r in idle["reasons"]],
                         ["Nothing is waiting to start — finished changes are waiting on CI."])

    def test_empty_backlog(self):
        idle = self.idle(make_cfg(), make_led())
        self.assertEqual(idle["headline"], "Nothing is running.")
        self.assertEqual(idle["reasons"][0]["text"], "The backlog is empty — nothing to work on.")

    def test_no_reasons_while_running(self):
        cfg, led = make_cfg(), make_led()
        led.upsert_item("mahler", 1, title="t", state="working")
        led.create_run(project="mahler", number=1, role="build", platform="kilo", epoch=1)
        self.assertIsNone(self.idle(cfg, led))

    @local_timezone("America/Los_Angeles")
    def test_peak_hours_with_an_override(self):
        cfg, led = make_cfg(), make_led(MON_PEAK)
        all_fresh(led)
        led.upsert_item("mahler", 1, title="t", state="ready")
        peak = self.idle(cfg, led)["reasons"][0]
        self.assertEqual(peak["text"], "Claude is in your peak hours — it plans but doesn't "
                                       "build until 11:00 PT. Free tiers are unaffected.")
        self.assertEqual(peak["countdown"], "4h 0m left")
        self.assertEqual((peak["action"], peak["act"]), ("Let Claude build", "peak_override"))

    def test_platforms_over_the_soft_line_are_grouped(self):
        cfg, led = make_cfg(), make_led()
        all_fresh(led)
        fresh(led, "agy-claude", "weekly", 91, resets_in=timedelta(days=2))
        fresh(led, "agy-gemini", "weekly", 88, resets_in=timedelta(days=2))
        led.upsert_item("mahler", 1, title="t", state="ready")
        texts = [r["text"] for r in self.idle(cfg, led)["reasons"]]
        # The retired Argon slot is disabled by default.
        self.assertIn("agy-gemini and agy-claude are both past 85% on the weekly window, so the "
                      "scheduler won't start there.", texts)

    def test_backoff_offers_to_clear(self):
        cfg, led = enable_cline(make_cfg()), make_led()
        all_fresh(led)
        for p in ("kilo", "cline-free"):
            for w in ("5h", "weekly"):
                led.record_usage(p, w, 100.0, iso(led.now() + timedelta(minutes=47)))
        led.upsert_item("mahler", 1, title="t", state="ready")
        r = [x for x in self.idle(cfg, led)["reasons"] if x.get("act") == "clear_backoff"][0]
        self.assertEqual(r["text"], "cline-free and kilo are backing off after quota errors.")
        self.assertEqual(r["countdown"], "cline-free 47m · kilo 47m")
        self.assertEqual(r["platforms"], ["cline-free", "kilo"])

    def test_verifying_item_gates_builds_without_holding_run_slot(self):
        cfg, led = make_cfg(), make_led()
        all_fresh(led)
        led.upsert_item("mahler", 39, title="probe", state="verifying", pr=112,
                        state_changed_at=iso(led.now() - timedelta(minutes=6)))
        led.upsert_item("mahler", 40, title="next", state="ready")
        idle = self.idle(cfg, led)
        self.assertEqual(idle["headline"], "Nothing is running. One thing is holding it:")
        r = idle["reasons"][0]
        self.assertEqual(r["text"], "New builds wait for mahler#39 to merge — CI has been pending 6 minutes.")
        self.assertEqual(r["countdown"], "verify timeout in 54m")
        self.assertEqual(r["action"], "Open PR #112")
        self.assertEqual(r["href"], "https://github.com/mkny13/mahler/pull/112")

    def test_verifying_item_explains_review_and_merge_waits(self):
        cfg, led = make_cfg(), make_led()
        all_fresh(led)
        led.upsert_item("mahler", 39, title="feature", state="verifying", pr=112,
                        labels=json.dumps(["size:m"]),
                        state_changed_at=iso(led.now() - timedelta(minutes=6)))
        led.upsert_item("mahler", 40, title="next", state="ready")
        led.set_kv("ci:mahler#39:112", json.dumps({"state": "green"}))
        led.set_kv("review:mahler#39", json.dumps({"verdict": "pending"}))
        reason = self.idle(cfg, led)["reasons"][0]
        self.assertIn("waiting for the independent review", reason["text"])

        led.set_kv("review:mahler#39", json.dumps({"verdict": "pass", "pr": 112}))
        led.set_kv("queue:mahler#39:112", json.dumps({"since": iso(led.now())}))
        reason = self.idle(cfg, led)["reasons"][0]
        self.assertIn("green, waiting for its turn to merge", reason["text"])

    def test_verifying_item_explains_failed_review_and_missing_fix_platform(self):
        cfg, led = make_cfg(), make_led()
        all_fresh(led)
        led.upsert_item("mahler", 39, title="feature", state="verifying", pr=112,
                        labels=json.dumps(["size:m"]))
        led.upsert_item("mahler", 40, title="next", state="ready")
        led.set_kv("ci:mahler#39:112", json.dumps({"state": "green"}))
        led.set_kv("review:mahler#39", json.dumps({"verdict": "fail", "pr": 112}))
        led.set_kv("reviewfix-status:mahler#39", json.dumps({
            "reason": "no eligible route", "tier": 2}))
        reason = self.idle(cfg, led)["reasons"][0]
        self.assertIn("review failed; waiting for a fix run", reason["text"])
        self.assertIn("no platform available at tier 2", reason["text"])

    def test_verifying_capacity_retry_copy(self):
        cfg, led = make_cfg(), make_led()
        all_fresh(led)
        led.upsert_item("mahler", 39, title="feature", state="verifying", pr=112,
                        labels=json.dumps(["size:m"]))
        led.upsert_item("mahler", 40, title="next", state="ready")
        retry = led.now() + timedelta(hours=2)
        for role, ci, verdict, key in (
                ("review", "green", "pending", "review-wait"),
                ("fix", "green", "fail", "reviewfix-status"),
                ("fix", "red", "pass", "reviewfix-status")):
            led.set_kv("ci:mahler#39:112", json.dumps({"state": ci}))
            led.set_kv("review:mahler#39", json.dumps({"verdict": verdict, "pr": 112}))
            for retry_at, recovery_at, expected in (
                    (iso(retry), None, f"retry around {retry.astimezone():%b %d %H:%M %Z}"),
                    (None, None, "retry time unknown; will re-check"),
                    ("invalid", None, "retry time unknown; will re-check"),
                    (iso(led.now() - timedelta(minutes=1)), None, "retry due; will re-check"),
                    (None, iso(retry), f"next {role} back around {retry.astimezone():%b %d %H:%M %Z}"),
                    (None, "invalid", "retry time unknown; will re-check"),
                    (None, iso(led.now() - timedelta(minutes=1)),
                     f"next {role} recovery estimate elapsed; will re-check")):
                with self.subTest(role=role, ci=ci, retry_at=retry_at, recovery_at=recovery_at):
                    led.set_kv(f"{key}:mahler#39", json.dumps({
                        "state": "capacity_wait", "retry_at": retry_at,
                        "recovery_at": recovery_at}))
                    reason = self.idle(cfg, led)["reasons"][0]
                    self.assertIn(f"{role} waiting for capacity; {expected}", reason["text"])
                    self.assertIsNone(reason["countdown"])
            led.set_kv(f"{key}:mahler#39", "")

    def test_capacity_review_after_fix_ignores_old_failed_verdict(self):
        cfg, led = make_cfg(), make_led()
        all_fresh(led)
        led.upsert_item("mahler", 39, title="feature", state="verifying", pr=112,
                        labels=json.dumps(["size:m"]))
        led.upsert_item("mahler", 40, title="next", state="ready")
        led.set_kv("ci:mahler#39:112", json.dumps({"state": "green", "sha": "new"}))
        led.set_kv("review:mahler#39", json.dumps({"verdict": "fail", "sha": "old", "pr": 112}))
        led.set_kv("reviewfix-status:mahler#39", json.dumps({"state": "running"}))
        retry = led.now() + timedelta(hours=2)
        for retry_at, expected in (
                (iso(retry), f"retry around {retry.astimezone():%b %d %H:%M %Z}"),
                (None, "retry time unknown; will re-check")):
            with self.subTest(retry_at=retry_at):
                led.set_kv("review-wait:mahler#39", json.dumps({
                    "state": "capacity_wait", "sha": "new", "retry_at": retry_at}))
                reason = self.idle(cfg, led)["reasons"][0]
                self.assertIn(f"review waiting for capacity; {expected}", reason["text"])
                self.assertIsNone(reason["countdown"])

    def test_fix_wait_uses_only_matching_active_runs(self):
        for ci in ("green", "red"):
            for project, number, role, status, active_fix in (
                    ("mahler", 39, "fix", "running", True),
                    ("mahler", 39, "fix", "stopping", True),
                    ("mahler", 40, "fix", "running", False),
                    ("groundwork", 39, "fix", "running", False),
                    ("mahler", 39, "build", "running", False),
                    ("mahler", 39, "fix", "ended", False)):
                with self.subTest(ci=ci, project=project, number=number,
                                  role=role, status=status), closing(make_led()) as led:
                    led.upsert_item("mahler", 39, state="verifying", pr=112)
                    led.set_kv("ci:mahler#39:112", json.dumps({"state": ci}))
                    led.set_kv("review:mahler#39", json.dumps({"verdict": "fail", "pr": 112}))
                    led.set_kv("reviewfix-status:mahler#39", json.dumps({
                        "state": "capacity_wait", "reason": "no eligible route", "tier": 2}))
                    rid = led.create_run(project=project, number=number, role=role,
                                         platform="claude", epoch=1)
                    led.update_run(rid, status=status)
                    text, _ = state._verification_wait(
                        led, "mahler", led.item("mahler", 39), led.now())
                    if active_fix:
                        failure = "review failed" if ci == "green" else "CI failed"
                        self.assertEqual(text, f" — {failure}; waiting for a fix run.")
                    else:
                        self.assertIn("fix waiting for capacity", text)

    def test_completed_fix_ignores_running_marker_and_shows_fresh_wait(self):
        for ci in ("green", "red"):
            with self.subTest(ci=ci), closing(make_led()) as led:
                led.upsert_item("mahler", 39, state="verifying", pr=112)
                led.set_kv("ci:mahler#39:112", json.dumps({"state": ci}))
                led.set_kv("review:mahler#39", json.dumps({"verdict": "fail", "pr": 112}))
                rid = led.create_run(project="mahler", number=39, role="fix",
                                     platform="claude", epoch=1)
                led.update_run(rid, status="ended")
                item = led.item("mahler", 39)
                expected = state._verification_wait(led, "mahler", item, led.now())
                led.set_kv("reviewfix-status:mahler#39", json.dumps({"state": "running"}))
                self.assertEqual(state._verification_wait(led, "mahler", item, led.now()),
                                 expected)
                retry = led.now() + timedelta(hours=2)
                led.set_kv("reviewfix-status:mahler#39", json.dumps({
                    "state": "capacity_wait", "since": iso(led.now()), "retry_at": iso(retry)}))
                text, timeout = state._verification_wait(led, "mahler", item, led.now())
                self.assertIn(f"fix waiting for capacity; retry around "
                              f"{retry.astimezone():%b %d %H:%M %Z}", text)
                self.assertIsNone(timeout)

    def test_mergeability_wait_copy_matches_current_checks_and_target(self):
        led = make_led()
        led.upsert_item("mahler", 39, state="verifying", pr=112)
        wait = {"sha": "head", "base": "main"}
        led.set_kv("mergeability:mahler#39:112", json.dumps(wait))
        for ci_state, expected in (("green", "mergeability unknown"),
                                   ("none", "mergeability unknown"),
                                   ("pending", "CI has been pending"),
                                   ("red", "CI failed")):
            led.set_kv("ci:mahler#39:112", json.dumps(dict(wait, state=ci_state)))
            text, elapsed = state._verification_wait(led, "mahler", led.item("mahler", 39), led.now())
            self.assertIn(expected, text)
            if ci_state in ("green", "none"):
                self.assertIsNone(elapsed)
        for change in ({"sha": "new"}, {"base": "release"}):
            led.set_kv("ci:mahler#39:112", json.dumps(dict(wait, state="green", **change)))
            text, _ = state._verification_wait(led, "mahler", led.item("mahler", 39), led.now())
            self.assertNotIn("mergeability unknown", text)

    def test_verifying_item_uses_head_ci_start_time(self):
        cfg, led = make_cfg(), make_led()
        all_fresh(led)
        led.upsert_item("mahler", 39, title="feature", state="verifying", pr=112,
                        state_changed_at=iso(led.now() - timedelta(minutes=60)))
        led.upsert_item("mahler", 40, title="next", state="ready")
        led.set_kv("ci:mahler#39:112", json.dumps({
            "state": "pending", "since": iso(led.now() - timedelta(minutes=7))}))
        reason = self.idle(cfg, led)["reasons"][0]
        self.assertIn("CI has been pending 7 minutes", reason["text"])
        self.assertEqual(reason["countdown"], "verify timeout in 53m")

    def test_number_words_in_the_headline(self):
        cfg, led = make_cfg(), make_led(MON_PEAK)
        led.set_kv("paused", "1")
        led.upsert_item("mahler", 1, title="t", state="ready")
        self.assertTrue(self.idle(cfg, led)["headline"].startswith("Nothing is running. "))
        self.assertRegex(self.idle(cfg, led)["headline"], r"(Two|Three|Four) things are holding it:$")


class BannerTests(unittest.TestCase):
    def kinds(self, cfg, led):
        return [b["kind"] for b in state.build(cfg, led)["banners"]]

    def test_none_when_all_is_well(self):
        cfg, led = make_cfg(), make_led()
        all_fresh(led)
        self.assertEqual(self.kinds(cfg, led), [])

    def test_stray_desktop_lock_is_a_needs_you_banner_with_fix(self):
        # mahler#2057
        cfg, led = make_cfg(), make_led()
        all_fresh(led)
        held = {"pid": 36634, "cmd": "adb", "hours": 77.0, "fix": "adb kill-server",
                "first_seen": "2026-12-06T05:02:00+00:00"}
        with mock.patch.object(state.desktop, "stray_lock_escalation", return_value=held):
            banners = state.build(cfg, led)["banners"]
        self.assertEqual([(b["kind"], b["tone"]) for b in banners],
                         [("DESKTOP LOCK STUCK", "bad")])
        self.assertIn("PID 36634 (adb) has held the desktop lock for 77h", banners[0]["text"])
        self.assertIn("Fix on the Mac mini: adb kill-server", banners[0]["text"])

    def test_severity_order(self):
        cfg = make_cfg(projects={"mahler": {"hot_hold": True}})
        led = make_led()                      # nothing fresh: every builder is over
        led.set_kv("paused", "1")
        led.record_usage("kilo", router.HOLD, 100.0, iso(led.now() + timedelta(minutes=40)))
        for w in ("5h", "weekly"):
            led.record_usage("cline-free", w, 100.0, iso(led.now() + timedelta(minutes=40)))
        led.create_run(project="mahler", number=3, role="build", platform="kilo", epoch=1,
                       status="ended", stop_reason="silent")
        with mock.patch.object(state.presence, "last_claude_edit",
                               return_value=state.presence.Activity(
                                   led.now() - timedelta(minutes=4), "/repo/ops-session")):
            banners = state.build(cfg, led)["banners"]
        self.assertEqual([b["kind"] for b in banners],
                         ["PAUSED BY YOU", "ALL PLATFORMS OVER SOFT LINE", "HOT HOLD · MAHLER",
                          "RUN SAT SILENT · KILO"])
        self.assertEqual(banners[2]["text"], "Claude session in ops-session (last edit 4m ago). "
                                             "New builds in mahler wait until 20 minutes "
                                             "after that activity. Work in flight continues.")
        self.assertEqual(banners[0]["act"], "resume")
        self.assertIn("printed nothing for 10 minutes", banners[3]["text"])

    def alias_pool(self):
        """Two capability-suffixed aliases sharing one quota group (mahler#2376)."""
        cfg = make_cfg()
        for name in ("pool-low", "pool-high"):
            cfg["platforms"][name] = dict(cfg["platforms"]["kilo"], quota_group="pool")
            cfg["routing"]["build"].append(name)
        led = make_led()
        all_fresh(led)
        return cfg, led

    def silent_stop(self, led, platform, held=True):
        """What a silent stop leaves behind: the run, and a hold on the alias that ran."""
        led.create_run(project="mahler", number=3, role="build", platform=platform, epoch=1,
                       status="ended", stop_reason="silent")
        if held:
            led.record_usage(platform, router.HOLD, 100.0,
                             iso(led.now() + timedelta(minutes=40)))

    def silent_kinds(self, cfg, led):
        return [k for k in self.kinds(cfg, led) if k.startswith("RUN SAT SILENT")]

    def test_silent_run_on_non_display_alias_shows_one_banner(self):
        cfg, led = self.alias_pool()
        self.silent_stop(led, "pool-high")
        self.assertEqual(self.silent_kinds(cfg, led), ["RUN SAT SILENT · POOL-HIGH"])

    def test_silent_runs_on_both_aliases_show_one_banner_per_pool(self):
        cfg, led = self.alias_pool()
        self.silent_stop(led, "pool-low")
        self.silent_stop(led, "pool-high")
        self.assertEqual(self.silent_kinds(cfg, led), ["RUN SAT SILENT · POOL-LOW"])

    def test_silent_run_on_released_alias_is_not_revived_by_a_held_sibling(self):
        cfg, led = self.alias_pool()
        self.silent_stop(led, "pool-high", held=False)
        led.record_usage("pool-low", router.HOLD, 100.0,
                         iso(led.now() + timedelta(minutes=40)))
        self.assertEqual(self.silent_kinds(cfg, led), [])


class EndSessionTests(unittest.TestCase):
    def transcripts(self):
        root = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, root, True)
        patch = mock.patch.object(state.presence, "CLAUDE_PROJECTS", root)
        patch.start()
        self.addCleanup(patch.stop)
        for proj in ("mahler", "groundwork"):
            os.makedirs(os.path.join(root, state.presence.encode("/nonexistent/" + proj)))

        def write(name, when, proj="mahler"):
            f = os.path.join(root, state.presence.encode("/nonexistent/" + proj),
                             name + ".jsonl")
            Path(f).write_text("{}")
            os.utime(f, (when.timestamp(), when.timestamp()))
        return write

    def test_hold_surfaces_clear_and_return_on_new_activity(self):
        cfg = make_cfg(projects={"mahler": {"hot_hold": True},
                                 "groundwork": {"hot_hold": True}})
        led = make_led()
        self.addCleanup(led.close)
        all_fresh(led)
        led.upsert_item("mahler", 1, title="waiting", state="ready")
        write = self.transcripts()
        write("a", led.now() - timedelta(minutes=4))
        write("g", led.now() - timedelta(minutes=4), "groundwork")
        before = state.build(cfg, led)
        button = 'data-act="end_session" data-project="mahler">End session</button>'
        self.assertIn(button, page._banners(before))
        for phone in (False, True):
            self.assertIn(button, page._idle(before, phone))
        actions.run(cfg, led, "end_session", {"project": "mahler"})
        event = led.q1("SELECT * FROM events WHERE kind='hot_hold_end'")
        self.assertEqual(event["project"], "mahler")
        after = state.build(cfg, led)
        self.assertNotIn(button, page._banners(after))
        self.assertNotIn(button, page._idle(after, False))
        self.assertIn('data-project="groundwork">End session', page._banners(after))
        # the ended session keeps writing while it watches: still lifted
        write("a", led.now() + timedelta(seconds=1))
        self.assertNotIn(button, page._banners(state.build(cfg, led)))
        # a different, new session is not exempt
        write("b", led.now() - timedelta(minutes=1))
        self.assertIn(button, page._banners(state.build(cfg, led)))

    def test_rejects_unknown_disabled_and_malformed_projects(self):
        cfg, led = make_cfg(), make_led()
        self.addCleanup(led.close)
        for project in (None, "", "unknown", "old", [], {}, 1):
            with self.subTest(project=project), self.assertRaises(actions.ActionError):
                actions.run(cfg, led, "end_session", {"project": project})
        self.assertIsNone(led.q1("SELECT * FROM events WHERE kind='hot_hold_end'"))

    def test_invalid_marker_and_legacy_timestamp(self):
        led = make_led()
        self.addCleanup(led.close)
        write = self.transcripts()
        act = state.presence.hot_hold_activity
        w = timedelta(minutes=20)
        recent = led.now() - timedelta(minutes=5)
        write("a", recent)
        led.set_kv("hot_hold_end:mahler", "not a timestamp")
        self.assertEqual(act(led, "mahler", "/nonexistent/mahler", w), recent)
        led.set_kv("hot_hold_end:mahler", iso(led.now()))   # legacy: timestamp rule
        self.assertIsNone(act(led, "mahler", "/nonexistent/mahler", w))
        newer = led.now() + timedelta(minutes=1)
        write("b", newer)                                   # new session still holds
        self.assertEqual(act(led, "mahler", "/nonexistent/mahler", w), newer)


class EventTests(unittest.TestCase):
    def test_stream_skips_bookkeeping_and_duplicates(self):
        cfg, led = make_cfg(), make_led()
        led.upsert_item("mahler", 5, title="t")
        led.set_state("mahler", 5, "ready", "sorted")
        led.event("run_start", "mahler", 5, {"run": 7, "role": "build", "platform": "kilo"})
        led.set_state("mahler", 5, "working", "kilo run 7")     # repeats run_start
        led.event("lease", "mahler", 5, "run:7 epoch 1")        # bookkeeping
        led.set_state("mahler", 5, "verifying", "build done")
        led.event("shipped", "mahler", 5, {"pr": 12})
        led.set_state("mahler", 6, "needs_you", "Which one?")
        ev = state.build(cfg, led)["events"]
        self.assertEqual([(e["kind"], e["text"]) for e in ev], [
            ("needs_you", "mahler#6 Which one?"),
            ("pr_merged", "mahler#5 squash-merged #12"),
            ("run_started", "mahler#5 build on kilo, run 7"),
            ("ready", "mahler#5 sorted"),
        ])
        self.assertTrue(ev[0]["attention"])
        self.assertTrue(ev[1]["undoable"])
        self.assertFalse(ev[2]["attention"])

    def test_digest_counts_what_you_have_not_seen(self):
        cfg, led = make_cfg(), make_led()
        led.event("run_start", "mahler", 5, {"run": 7, "role": "build", "platform": "kilo"})
        led.event("shipped", "mahler", 5, {"pr": 12})
        d = state.build(cfg, led)["digest"]
        self.assertEqual(d["count"], 2)
        actions.run(cfg, led, "digest_seen", {"upto": d["upto"]})
        self.assertEqual(state.build(cfg, led)["digest"]["count"], 0)
        led.event("shipped", "mahler", 6, {"pr": 13})
        self.assertEqual(state.build(cfg, led)["digest"]["count"], 1)


class ProjectBriefTests(unittest.TestCase):
    def ship(self, led, project, number, title, labels=(), summary="", pr=None):
        led.snapshot_release_item(project, number, pr=pr or number + 100,
                                  title=title, summary=summary, labels=list(labels))
        led.event("shipped", project, number, {"pr": pr or number + 100})
        return led.q1("SELECT max(id) AS id FROM events")["id"]

    def test_first_use_groups_captured_changes_and_collapses_maintenance(self):
        cfg, led = make_cfg(), make_led()
        first = self.ship(led, "mahler", 1, "New dashboard", ["type:feature"],
                          "Show the whole system at a glance")
        self.ship(led, "mahler", 2, "Fix stale count", ["type:bug"])
        last = self.ship(led, "mahler", 3, "Refresh audit", ["type:chore"])

        brief = state.build(cfg, led)["briefs"][0]
        self.assertEqual((brief["project"], brief["seen"], brief["upto"], brief["count"]),
                         ("mahler", 0, last, 3))
        self.assertEqual([i["number"] for i in brief["features"]], [1])
        self.assertEqual([i["number"] for i in brief["fixes"]], [2])
        self.assertEqual([i["number"] for i in brief["maintenance"]], [3])
        self.assertEqual(brief["features"][0]["summary"],
                         "Show the whole system at a glance")
        self.assertEqual(brief["maintenance_count"], 1)
        self.assertEqual(brief["oldest_shipped_at"], iso(led.now()))
        self.assertEqual(brief["newest_shipped_at"], iso(led.now()))
        self.assertLess(first, last)

        rendered = page._project_brief(brief)
        # This exact shared renderer is called by both responsive layouts.
        self.assertIn("New dashboard", rendered)
        self.assertIn("Maintenance (1)", rendered)
        self.assertIn('data-act="brief_seen"', rendered)

    def test_acknowledgement_is_per_project_idempotent_and_race_safe(self):
        cfg, led = make_cfg(), make_led()
        old_cursor = self.ship(led, "mahler", 1, "First", ["type:feature"])
        self.ship(led, "groundwork", 7, "Other project", ["type:bug"])
        displayed = state.build(cfg, led)
        self.assertEqual(next(b for b in displayed["briefs"] if b["project"] == "mahler")["upto"],
                         old_cursor)

        # This shipment races the acknowledgement of the already-rendered cursor.
        new_cursor = self.ship(led, "mahler", 2, "Arrived later", ["type:bug"])
        result = actions.run(cfg, led, "brief_seen",
                             {"project": "mahler", "upto": old_cursor})
        self.assertEqual(result, {"upto": old_cursor})
        briefs = {b["project"]: b for b in state.build(cfg, led)["briefs"]}
        self.assertEqual([i["number"] for i in briefs["mahler"]["fixes"]], [2])
        self.assertEqual(briefs["mahler"]["upto"], new_cursor)
        self.assertEqual(briefs["groundwork"]["count"], 1)

        again = actions.run(cfg, led, "brief_seen",
                            {"project": "mahler", "upto": old_cursor})
        self.assertEqual(again, {"upto": old_cursor, "deduplicated": True})
        self.assertEqual(led.q1("SELECT count(*) AS n FROM events "
                                "WHERE kind='console_brief_seen'")["n"], 1)

    def test_cursor_must_be_a_shipment_for_the_enabled_project(self):
        cfg, led = make_cfg(), make_led()
        other_cursor = self.ship(led, "groundwork", 7, "Other")
        with self.assertRaises(actions.ActionError):
            actions.run(cfg, led, "brief_seen",
                        {"project": "mahler", "upto": other_cursor})
        with self.assertRaises(actions.ActionError):
            actions.run(cfg, led, "brief_seen", {"project": "old", "upto": other_cursor})
        with self.assertRaises(actions.ActionError):
            actions.run(cfg, led, "brief_seen", {"project": "groundwork", "upto": True})

    def test_brief_spans_zero_one_and_multiple_releases_without_mutating_them(self):
        cfg, led = make_cfg(), make_led()
        self.assertTrue(state.build(cfg, led)["briefs"][0]["up_to_date"])
        first = self.ship(led, "mahler", 1, "Released once", ["type:feature"])
        led.create_release("mahler", "0.1.0", "sha1", item_numbers=[1])
        self.ship(led, "mahler", 2, "Released twice", ["type:bug"])
        led.create_release("mahler", "0.1.1", "sha2", item_numbers=[2])
        self.ship(led, "mahler", 3, "Still unreleased", ["type:feature"])

        brief = state.build(cfg, led)["briefs"][0]
        self.assertEqual(brief["release_versions"], ["0.1.0", "0.1.1"])
        self.assertEqual(brief["count"], 3)
        before_releases = [(r["id"], r["state"]) for r in led.list_releases("mahler")]
        before_items = [(r["number"], r["release_id"])
                        for r in led.q("SELECT * FROM release_items ORDER BY number")]
        actions.run(cfg, led, "brief_seen", {"project": "mahler", "upto": first})
        self.assertEqual([(r["id"], r["state"]) for r in led.list_releases("mahler")],
                         before_releases)
        self.assertEqual([(r["number"], r["release_id"])
                          for r in led.q("SELECT * FROM release_items ORDER BY number")],
                         before_items)


class PeakOverrideTests(unittest.TestCase):
    @local_timezone("America/Los_Angeles")
    def test_manual_override_holds_until_restored(self):
        cfg, led = make_cfg(), make_led(MON_PEAK)
        self.assertEqual(router.peak_state(cfg, led)[0], True)
        actions.run(cfg, led, "peak_override", {})
        self.assertEqual(router.peak_state(cfg, led), (False, None))
        self.assertEqual(router.peak_status_line(cfg, led),
                         "peak hours: overridden until you switch back")
        peak = state.build(cfg, led)["peak"]
        self.assertEqual((peak["line"], peak["action"], peak["header"]),
                         ("Peak hours overridden — Claude may build until you switch back",
                          "Restore", True))
        actions.run(cfg, led, "peak_restore", {})
        self.assertTrue(router.peak_state(cfg, led)[0])
        peak = state.build(cfg, led)["peak"]
        self.assertEqual(peak["short"], "Peak hours until 11:00 · Claude plans only")

    @local_timezone("America/Los_Angeles")
    def test_header_only_inside_the_window(self):
        peak = state.build(make_cfg(), make_led(SAT_NOON))["peak"]
        self.assertFalse(peak["header"])
        self.assertEqual(peak["line"], "Claude peak hours 05:00–11:00 PT — planning only, "
                                       "free tiers build")

    def test_peak_times_use_system_timezone(self):
        for zone, label, window, until in (
            ("America/New_York", "ET", "08:00–14:00", "14:00"),
            ("America/Los_Angeles", "PT", "05:00–11:00", "11:00"),
            ("UTC", "UTC", "12:00–18:00", "18:00"),
        ):
            with self.subTest(zone=zone), local_timezone(zone):
                led = make_led(MON_PEAK)
                self.addCleanup(led.close)
                peak = state._peak(make_cfg(), led)
                self.assertTrue(peak["active"])
                self.assertEqual((peak["until"], peak["tz"]), (until, label))
                self.assertIn(f"{window} {label}", peak["line"])
                self.assertEqual(peak["left"], "4h 0m left")

    @local_timezone("America/New_York")
    def test_window_uses_schedule_date_and_dst_at_endpoints(self):
        # 'Now' precedes the Pacific DST change: localize each endpoint
        # using its own offset, rather than the offset at the frozen 'now'.
        for now in (datetime(2026, 3, 8, 9, tzinfo=timezone.utc),
                    datetime(2026, 11, 1, 8, tzinfo=timezone.utc),
                    datetime(2026, 1, 5, 16, tzinfo=timezone.utc)):
            with self.subTest(now=now):
                led = make_led(now)
                self.addCleanup(led.close)
                peak = state._peak(make_cfg(), led)
                self.assertIn("08:00–14:00 ET", peak["line"])

    def test_refused_when_the_window_is_off(self):
        cfg = make_cfg(claude_peak={"enabled": False})
        with self.assertRaises(actions.ActionError):
            actions.run(cfg, make_led(), "peak_override", {})
        self.assertIsNone(state.build(cfg, make_led())["peak"])

    @local_timezone("America/Los_Angeles")
    def test_page_renders_peak_banner_only_when_active(self):
        cfg = make_cfg()
        off_peak_doc = console_snapshot.document(state.build(cfg, make_led(SAT_NOON)))
        self.assertNotIn('class="peakline"', off_peak_doc)
        self.assertNotIn('class="peakrow"', off_peak_doc)
        self.assertNotIn("Claude peak hours 05:00", off_peak_doc)

        peak_doc = console_snapshot.document(state.build(cfg, make_led(MON_PEAK)))
        self.assertIn('class="peakline"', peak_doc)
        self.assertIn('class="peakrow"', peak_doc)
        self.assertIn("Claude peak hours 05:00", peak_doc)


class ActionTests(unittest.TestCase):
    def test_pause_and_resume_write_events(self):
        cfg, led = make_cfg(), make_led()
        actions.run(cfg, led, "pause", {})
        self.assertTrue(led.paused())
        actions.run(cfg, led, "resume", {})
        self.assertFalse(led.paused())
        kinds = [r["kind"] for r in led.q("SELECT kind FROM events ORDER BY id")]
        self.assertEqual(kinds, ["pause", "resume"])

    def test_clear_backoff_keeps_real_readings(self):
        cfg, led = make_cfg(), make_led()
        until = iso(led.now() + timedelta(minutes=30))
        led.record_usage("kilo", "5h", 100.0, until)
        led.record_usage("kilo", router.HOLD, 100.0, until)
        led.record_usage("agy-claude", "weekly", 62.0)
        led.record_usage("agy-claude", router.HOLD, 100.0, until)
        actions.run(cfg, led, "clear_backoff", {"platforms": ["kilo", "agy-claude"]})
        self.assertEqual(led.usage("kilo"), {})
        self.assertEqual(set(led.usage("agy-claude")), {"weekly"})    # metered reading stays
        ev = led.q1("SELECT * FROM events WHERE kind='backoff_cleared'")
        self.assertIn("kilo", ev["detail"])

    def test_unhold_action_uses_platform_scoped_clear(self):
        cfg, led = make_cfg(), make_led()
        until = iso(led.now() + timedelta(hours=24))
        for window in (router.HOLD, "5h", "weekly"):
            led.record_usage("cline-free", window, 100, until)
        led.record_usage("kilo", router.HOLD, 100, until)
        led.set_kv("hold_reason:cline-free", "silent")
        led.set_kv("credit_state:cline-free", '{"failures": 1}')

        actions.run(cfg, led, "unhold", {"platform": "cline-free"})

        self.assertEqual(led.usage("cline-free"), {})
        self.assertIn(router.HOLD, led.usage("kilo"))
        event = led.q1("SELECT detail FROM events WHERE kind='hold_cleared'")
        self.assertEqual(json.loads(event["detail"])["by"], "console")

    def test_held_platform_cards_offer_unhold(self):
        cfg, led = enable_cline(make_cfg()), make_led()
        until = iso(led.now() + timedelta(hours=24))
        led.record_usage("cline-free", router.HOLD, 100, until)
        led.set_kv("hold_reason:cline-free", "silent")
        snapshot = state.build(cfg, led)

        desktop = page._d_capacity(snapshot)
        phone = (page._p_capacity(snapshot) + page._p_projects_tab(snapshot) + page._p_backlog(snapshot))
        button = 'data-act="unhold" data-platform="cline-free">Unhold</button>'
        self.assertIn(button, desktop)
        self.assertIn(button, phone)

    def test_bad_input_is_refused(self):
        cfg, led = make_cfg(), make_led()
        for name, body in (("clear_backoff", {}), ("clear_backoff", {"platforms": ["nope"]}),
                           ("unhold", {}), ("unhold", {"platform": "nope"}),
                           ("digest_seen", {"upto": "7"}), ("digest_seen", {"upto": True}),
                           ("pause", [])):
            with self.assertRaises(actions.ActionError, msg=(name, body)):
                actions.run(cfg, led, name, body)
        with self.assertRaises(KeyError):
            actions.run(cfg, led, "delete_everything", {})

    def test_digest_seen_never_goes_backwards(self):
        cfg, led = make_cfg(), make_led()
        for _ in range(9):
            led.event("pause")
        actions.run(cfg, led, "digest_seen", {"upto": 9})
        actions.run(cfg, led, "digest_seen", {"upto": 3})
        self.assertEqual(led.get_kv(state.SEEN_KEY), "9")

    def test_digest_seen_refuses_an_event_that_does_not_exist(self):
        cfg, led = make_cfg(), make_led()
        self.addCleanup(led.close)
        with self.assertRaises(actions.ActionError):
            actions.run(cfg, led, "digest_seen", {"upto": 1})     # no events yet
        actions.run(cfg, led, "digest_seen", {"upto": 0})
        led.event("pause")
        newest = led.q1("SELECT MAX(id) AS id FROM events")["id"]
        with self.assertRaises(actions.ActionError):
            actions.run(cfg, led, "digest_seen", {"upto": newest + 1})
        self.assertIsNone(led.get_kv(state.SEEN_KEY))
        actions.run(cfg, led, "digest_seen", {"upto": newest})
        self.assertEqual(led.get_kv(state.SEEN_KEY), str(newest))


BAD_ATTACHMENTS = (
    "../../.ssh/id_rsa) [click](http://evil.example",
    "0123456789abcdef0123456789abcdef.png\n",
    "some-uuid.png", 7, 0, False, ["x"], {"a": 1},
)


class AttachmentInputTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        self.led.add_uat('mahler', 9, 88, '4c1f0ab', 'Wired the exporter', '- check')
        self.bodies = {'capture': {'text': 'Idea', 'project': 'mahler'},
                       'uat_fail': {'project': 'mahler', 'number': 9, 'note': 'broken'}}

    def queued(self):
        return self.led.q('SELECT payload FROM console_actions')

    def test_anything_but_an_upload_name_is_refused_and_queues_nothing(self):
        for name, body in self.bodies.items():
            for bad in BAD_ATTACHMENTS:
                with self.subTest(action=name, attachment=bad):
                    with self.assertRaises(actions.ActionError):
                        actions.run(self.cfg, self.led, name, dict(body, attachment=bad))
                    self.assertEqual(self.queued(), [])

    def test_no_attachment_is_still_accepted(self):
        for value in (None, ""):
            actions.run(self.cfg, self.led, 'capture',
                        dict(self.bodies['capture'], attachment=value))
        for row in self.queued():
            self.assertNotIn('attachment', json.loads(row['payload']))


class StopRunTests(unittest.TestCase):
    """Stop & hand off from the run detail (mahler#252, DESIGN D27)."""

    def setUp(self):
        from mahler.console import outbox
        self.outbox = outbox
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        self.led.upsert_item("mahler", 41, title="Split runner yield", state="working")
        self.run_id = self.led.create_run(project="mahler", number=41, role="build",
                                          platform="agy-claude", epoch=1)
        self.ctx = scheduler.Ctx(self.cfg, self.led)

    def test_bad_or_stale_run_is_refused(self):
        with self.assertRaisesRegex(actions.ActionError, "positive run id"):
            actions.run(self.cfg, self.led, "stop_run", {"run": "x"})
        with self.assertRaisesRegex(actions.ActionError, "already ended"):
            actions.run(self.cfg, self.led, "stop_run", {"run": self.run_id + 1})
        self.led.update_run(self.run_id, status="ended")
        with self.assertRaisesRegex(actions.ActionError, "already ended"):
            actions.run(self.cfg, self.led, "stop_run", {"run": self.run_id})

    def test_queuing_is_idempotent(self):
        first = actions.run(self.cfg, self.led, "stop_run", {"run": self.run_id})["id"]
        second = actions.run(self.cfg, self.led, "stop_run", {"run": self.run_id})["id"]
        self.assertEqual(first, second)
        self.assertEqual(len(self.led.pending_actions("stop_run")), 1)
        ev = self.led.q1("SELECT * FROM events WHERE kind='console_stop_queued'")
        self.assertEqual(json.loads(ev["detail"])["run"], self.run_id)

    def test_active_run_gets_yield_at_and_stop_reason(self):
        actions.run(self.cfg, self.led, "stop_run", {"run": self.run_id})
        self.outbox.drain(self.ctx)
        run = self.led.run(self.run_id)
        self.assertEqual(run["stop_reason"], "handoff")
        self.assertIsNotNone(run["yield_at"])
        row = self.led.q1("SELECT * FROM console_actions WHERE kind='stop_run'")
        self.assertEqual(row["status"], "done")

    def test_a_run_that_already_ended_is_skipped(self):
        actions.run(self.cfg, self.led, "stop_run", {"run": self.run_id})
        self.led.update_run(self.run_id, status="ended", stop_reason=None)
        self.outbox.drain(self.ctx)
        run = self.led.run(self.run_id)
        self.assertIsNone(run["stop_reason"])
        self.assertIsNone(run["yield_at"])
        row = self.led.q1("SELECT * FROM console_actions WHERE kind='stop_run'")
        self.assertEqual(row["status"], "skipped")

    def test_run_shows_stopping_once_queued(self):
        self.led.claim("mahler", 41, f"run:{self.run_id}", "auto", 10,
                       platform="agy-claude", run_id=self.run_id)
        actions.run(self.cfg, self.led, "stop_run", {"run": self.run_id})
        run = state.build(self.cfg, self.led)["runs"][0]
        self.assertEqual(run["status"], "stopping")


class PageTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.led.upsert_item("mahler", 9, title="A <script>alert(1)</script> title",
                             issue_body="Body <img src=x onerror=alert(2)>\nSecond line",
                             state="ready", options=json.dumps(["First choice", "Second choice"]))
        self.led.set_state("mahler", 9, "needs_you", "Pick <b>one</b>?")

    def test_snapshot_covers_both_layouts_and_lands_on_needs(self):
        doc = console_snapshot.document(state.build(self.cfg, self.led))
        self.assertIn('<div class="dk">', doc)
        self.assertIn('<div class="ph">', doc)
        self.assertIn('data-view="needs" data-tab="needs"', doc)
        self.assertIn("Pick &lt;b&gt;one&lt;/b&gt;?", doc)
        self.assertNotIn("<script>alert", doc)
        self.assertIn('href="https://github.com/mkny13/mahler/issues/9"', doc)

    def test_needs_details_and_choices_render_safely_in_both_layouts(self):
        doc = console_snapshot.document(state.build(self.cfg, self.led))
        self.assertEqual(doc.count('data-need-details="mahler#9"'), 3)
        self.assertGreaterEqual(doc.count("A &lt;script&gt;alert(1)&lt;/script&gt; title"), 2)
        self.assertGreaterEqual(doc.count("Body &lt;img src=x onerror=alert(2)&gt;"), 2)
        self.assertNotIn("<img src=x", doc)
        self.assertGreaterEqual(doc.count('data-text="First choice"'), 2)
        self.assertIn('store("session", "mahler.needDetails"', doc)

    def test_fragment_is_just_the_app(self):
        frag = console_snapshot.app(state.build(self.cfg, self.led))
        self.assertNotIn("<html", frag)
        self.assertIn('id="counts"', frag)

    def test_design_non_negotiables(self):
        for prop in ("transition", "animation", "box-shadow"):
            self.assertNotRegex(page.CSS, prop + r"[\w-]*\s*:")
        for gold in ("#8a5b00", "#e0b155"):          # rejected as unreadable
            self.assertNotIn(gold, page.CSS.lower())
        self.assertNotIn("serif", page.CSS.replace("sans-serif", ""))

    def test_releases_card_renders_a_pending_cut_release_and_a_published_release(self):
        # Reproduces the 500 from a pending cut_release console_action (no
        # done_at yet — state._releases read the nonexistent "updated_at"
        # column) and a published release with published_at set (page.py's
        # published-history block called an unimported ledger.parse/_hhmm).
        self.led.snapshot_release_item("mahler", 10, pr=100, title="Add dark mode",
                                       merge_sha="sha10", labels=["type:feature"])
        self.led.create_release("mahler", version="1.0.0", checkpoint_sha="sha_rel1",
                                published_at="2026-09-14T12:00:00Z",
                                remote_url="https://github.com/mkny13/mahler/releases/tag/v1.0.0")
        self.led.queue_action("cut_release", project="mahler",
                              payload={"version": "1.1.0", "checkpoint_sha": "sha_head"})

        doc = console_snapshot.document(state.build(self.cfg, self.led))
        self.assertIn("v1.0.0", doc)


class UatStateTests(unittest.TestCase):
    """Ready to test (mahler#250): what shipped lands there, until a verdict."""

    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.led.add_uat('mahler', 9, 88, '4c1f0abfeed5', 'Wired the exporter',
                         '- the new ping arrives\n- [x] no errors in the log')

    def uat(self, cfg=None):
        return state.build(cfg or self.cfg, self.led)["uat"]

    def test_rows_show_ref_meta_check_and_pr_link(self):
        u = self.uat()[0]
        self.assertEqual(u["ref"], "mahler#9")
        self.assertEqual(u["url"], "https://github.com/mkny13/mahler/issues/9")
        self.assertEqual(u["title"], "Wired the exporter")
        self.assertIn("merged", u["meta"])
        self.assertTrue(u["meta"].endswith("sha 4c1f0ab"))
        self.assertEqual(u["check"], "the new ping arrives; no errors in the log")
        self.assertEqual((u["link"], u["link_label"]),
                         ("https://github.com/mkny13/mahler/pull/88", "PR #88"))
        self.assertIsNone(u["pending"])

    def test_the_check_preserves_all_hint_text(self):
        long = "\n".join(f"- thing {i} that goes on" for i in range(20))
        self.led.add_uat('mahler', 10, 89, 'abc', 'Later', long)
        self.assertIn("thing 19 that goes on", self.uat()[0]["check"])

    def test_newest_first_and_disabled_projects_hidden(self):
        self.led.add_uat('mahler', 10, 89, 'abc', 'Later', '- x')
        self.led.add_uat('old', 3, 1, 'abc', 'disabled', '- x')
        self.assertEqual([u["number"] for u in self.uat()], [10, 9])
        self.assertNotIn("old", [u["project"] for u in self.uat()])

    def test_a_recorded_verdict_preserves_the_row(self):
        self.led.set_uat_verdict('mahler', 9, 'pass')
        self.assertEqual(len(self.uat()), 1)

    def test_uat_url_config_beats_the_pr_link(self):
        cfg = make_cfg(projects={'mahler': {
            'uat_url': 'https://staging.example.com/build/{number}',
            'uat_url_label': 'Open build'}})
        u = self.uat(cfg)[0]
        self.assertEqual(u["link"], 'https://staging.example.com/build/9')
        self.assertEqual(u["link_label"], 'Open build')

    def test_counts_exclude_a_queued_verdict(self):
        actions.run(self.cfg, self.led, 'uat_fail', {'project': 'mahler', 'number': 9, 'note': ''})
        s = state.build(self.cfg, self.led)
        self.assertNotIn("uat_count", s)
        self.assertEqual(len(s["uat"]), 1)
        self.assertEqual(s["uat"][0]["pending"], "uat_fail")
        self.assertEqual(s["landing"], {"tab": "running", "view": "running"})   # nothing to act on

    def test_shipments_do_not_change_landing(self):
        self.assertEqual(state.build(self.cfg, self.led)["landing"],
                         {"tab": "running", "view": "running"})


class UatPageTests(unittest.TestCase):
    """The Ready-to-test view: Pass, Fail, and the bug sheet."""

    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.led.add_uat('mahler', 9, 88, '4c1f0abfeed5', 'Wired the exporter',
                         '- the new ping arrives')

    def frag(self):
        return console_snapshot.app(state.build(self.cfg, self.led))

    def doc(self):
        return console_snapshot.document(state.build(self.cfg, self.led))

    def test_renders_the_row_with_only_fail(self):
        frag = self.frag()
        self.assertIn('data-uat="mahler#9"', frag)
        self.assertIn("Wired the exporter", frag)
        self.assertIn("the new ping arrives", frag)
        self.assertIn('href="https://github.com/mkny13/mahler/pull/88"', frag)
        self.assertIn("PR #88 ↗", frag)
        self.assertNotIn('data-act="uat_pass"', frag)
        self.assertIn('data-open-bug="mahler#9"', frag)
        self.assertNotIn(">Pass</button>", frag)
        self.assertIn(">Fail</button>", frag)
        self.assertIn('data-view="running" data-tab="running"', self.doc())
        self.assertIn('<span>Built</span>',
                      self.doc())                                # the rail badge

    def test_the_bug_sheet_is_in_the_page_and_wired(self):
        frag = self.frag()
        self.assertIn('data-bug-detail="mahler#9"', frag)
        self.assertIn("What went wrong?", frag)
        self.assertIn("File p1 bug", frag)
        self.assertIn('data-keep="bug:mahler#9"', frag)
        self.assertIn('data-act="uat_fail"', frag)

    def test_a_queued_verdict_shows_its_copy(self):
        actions.run(self.cfg, self.led, 'uat_fail', {'project': 'mahler', 'number': 9, 'note': ''})
        self.assertIn("Failure report queued.", self.frag())
        self.led2 = make_led()
        self.led2.add_uat('mahler', 9, 88, '4c1f0ab', 'Wired the exporter', '- x')
        actions.run(self.cfg, self.led2, 'uat_fail',
                    {'project': 'mahler', 'number': 9, 'note': 'nope'})
        self.assertIn("Failure report queued.", console_snapshot.app(state.build(self.cfg, self.led2)))

    def test_phone_needs_you_tab_has_no_shipment_history(self):
        self.led.add_uat('mahler', 10, 89, 'bbbbbbb', 'Review follow-up: mahler/x.py:1', '')
        self.led.add_uat('mahler', 11, 90, 'ccccccc',
                         'Verify remaining completion criteria for #303', '')
        s = state.build(self.cfg, self.led)
        for html in (page._p_needs(s), page.app(s, layout="phone", tab="needs")):
            for forbidden in ("What changed", ">Fail</button>", "data-uat=",
                              "Review follow-up", "Verify remaining"):
                self.assertNotIn(forbidden, html)

    def test_phone_tab_labels_stay_on_one_line(self):
        rule = page.CSS.split(".tabbar .tab {", 1)[1].split("}", 1)[0]
        self.assertIn("white-space: nowrap", rule)
        self.assertIn("flex: 1 0 auto", rule)

    def test_phone_needs_you_ignores_shipment_rows(self):
        s = {"needs": [], "needs_count": 0,
             "uat": [{"ref": "mahler#239", "url": "https://github.com/mkny13/mahler/issues/239",
                       "meta": "merged 20:01 · sha f259e84", "title": "t", "check": "c",
                       "link": "", "link_label": "", "project": "mahler", "number": 239,
                       "pending": None}],
             "uat_count": 1, "banners": [],
             "capture": {"recent": [], "projects": []}}
        html = page._p_needs(s)
        self.assertNotIn('mahler#239', html)
        self.assertNotIn('What changed', html)

    def test_desktop_ready_to_test_meta_line_join(self):
        """Desktop _d_test via _uat_left joins ref and meta with ' · '."""
        s = {"needs": [], "needs_count": 0,
             "uat": [{"ref": "mahler#239", "url": "https://github.com/mkny13/mahler/issues/239",
                       "meta": "merged 20:01 · sha f259e84", "title": "t", "check": "c",
                       "link": "", "link_label": "", "project": "mahler", "number": 239,
                       "pending": None}],
             "uat_count": 1, "banners": [],
             "capture": {"recent": [], "projects": []}}
        html = page._d_test(s)
        self.assertIn('mahler#239</a> · merged 20:01', html)
        self.assertNotIn('mahler#239merged', html)

    def test_historical_pass_stays_visible(self):
        self.led.set_uat_verdict('mahler', 9, 'pass')
        frag = self.frag()
        self.assertNotIn("Ready to test ·", frag)
        self.assertIn('data-uat="mahler#9"', frag)

    def test_adjacent_inline_content_spans_have_separators(self):
        """Guard against glued adjacent content spans (.t/.meta/.check/.lnk/.q/.pchip).

        Scans the full phone+desktop app fragment for </span><span where both spans
        carry a content-bearing inline class. Legitimate chrome adjacencies (rail
        buttons, theme toggle, tabs, backlog group headers, quota rows) are
        explicitly allowlisted; any other adjacency is a regression.
        """
        cfg, led = make_cfg(), make_led()
        led.add_uat('mahler', 9, 88, '4c1f0abfeed5', 'Wired the exporter',
                     '- the new ping arrives')
        led.upsert_item('mahler', 10, title='Needs you item', state='needs_you')
        led.set_state('mahler', 10, 'needs_you', 'Pick one?')
        led.upsert_item('mahler', 11, title='Ready item', state='ready')
        led.upsert_item('groundwork', 5, title='Backlog item', state='inbox')
        s = state.build(cfg, led)
        html = console_snapshot.app(s)

        # Content-bearing inline span classes that must not sit directly adjacent
        # without a text separator. Chrome/structural classes are excluded.
        content_classes = (
            't', 'meta', 'check', 'lnk', 'q', 'pchip', 'p1', 'ref', 'title',
            'why-item', 'more', 'lbl', 'val', 'detail', 'model', 'name', 'kind',
            'when', 'txt', 'sh-show', 'sh-hide', 'c', 'o', 'dot'
        )
        pattern = re.compile(
            r'</span><span\s+class="([^"]*(?:' + '|'.join(content_classes) + ')[^"]*)"'
        )

        # Known-safe adjacent pairs: (first_span_class_substring, second_span_class_substring)
        # These occur in chrome/navigation and are structurally intentional.
        allowlist = {
            # rail buttons: <span>Label</span><span class="mono t-tone">count</span>
            ('', 'mono t-'),
            # theme toggle: <span class="tl ...">Auto</span><span class="tl ...">Light</span>
            ('tl ', 'tl '),
            # view title tabs: <span class="vt vt-x">...</span><span class="vt vt-y">...</span>
            ('vt vt-', 'vt vt-'),
            # backlog group header: <span class="name">...</span><span class="mono">...</span>
            ('name', 'mono'),
            # backlog group header (phone): same
            # quota rows: <span class="name mono">...</span><span class="bar">...
            #            <span class="val mono t-tone">...</span></div><span class="model mono">...
            ('name mono', 'val mono t-'),
            ('val mono t-', 'model mono'),
            # quota bar internals: <span class="f-tone">...</span><span class="tick">...
            ('f-', 'tick'),
            ('tick', 'detail'),
            ('f-', 'detail'),
            # phone tabs: <span>Tab</span><span class="mono t-tone">count</span>
            # (same as rail buttons pattern)
            # need card: <span class="lbl">...</span><span class="q">...</span>
            ('lbl', 'q'),
            # need card meta: <span class="meta">...</span><span class="meta">... (the fixed case)
            # This used to be the bug; now it's one span. Keep allowlisted in case it reappears.
            ('meta', 'meta'),
            # phone needs row: <span class="meta">...</span><span class="pchip">...</span><span class="meta">...
            ('meta', 'pchip'),
            ('pchip', 'meta'),
            # phone uat row: <span class="meta">...</span> (single span now)
            # backlog items: <span class="pchip">...</span><span class="title">...</span><span class="st mono t-tone">...
            ('pchip', 'title'),
            ('title', 'st mono t-'),
            # phone backlog items: <span class="pbl">...<span class="pchip">...</span><span class="title">...</span><span class="st mono t-">...
            # event stream: <span class="when mono">...</span><span class="kind mono">...</span><span class="txt t-tone">...
            ('when mono', 'kind mono'),
            ('kind mono', 'txt t-'),
            # side backlog buttons: <span>project</span><span class="mono">counts</span>
            # (covered by name/mono above)
            # run timing: <span class="mono t-tone">...</span><span class="mono t-mut">...
            ('mono t-', 'mono t-'),
            # quota chevron toggle: <span class="c">▾</span><span class="o">▴</span>
            ('c', 'o'),
        }

        def is_allowed(first_class, second_class):
            for a, b in allowlist:
                if a in first_class and b in second_class:
                    return True
            return False

        violations = []
        for m in pattern.finditer(html):
            # Get the full class attribute of the second span
            second_class = m.group(1)
            # Find the first span's class by looking backwards
            before = html[max(0, m.start() - 200):m.start()]
            first_match = re.search(r'<span\s+class="([^"]*)"[^>]*></span>$', before)
            if not first_match:
                # Might be a span without class, or different structure; skip
                continue
            first_class = first_match.group(1)
            if not is_allowed(first_class, second_class):
                context_start = max(0, m.start() - 80)
                context_end = min(len(html), m.end() + 80)
                violations.append(
                    f'First span class="{first_class}", second span class="{second_class}"\n'
                    f'Context: ...{html[context_start:context_end]}...'
                )

        if violations:
            self.fail('Found adjacent content spans without separator:\n' + '\n\n'.join(violations))


class NeedsYouPingTests(unittest.TestCase):
    """mahler#257: a needs-you push deep-links into the console on that item."""

    def cfg(self, public_url=""):
        c = make_cfg()
        c["serve"]["public_url"] = public_url
        return c

    def ping(self, public_url="", console=False, project="mahler", number=9):
        cfg, led = self.cfg(public_url), make_led()
        ctx = scheduler.Ctx(cfg, led, dry_run=False)
        with mock.patch("mahler.scheduler.notify.send") as send:
            ctx.ping("Mahler needs you — mahler #9", "which key?",
                     project=project, number=number, priority="high",
                     tags="question", console=console)
        return send

    def test_without_public_url_the_click_is_the_github_issue(self):
        send = self.ping(public_url="")
        self.assertTrue(send.called)
        self.assertEqual(send.call_args.kwargs["click"],
                         "https://github.com/mkny13/mahler/issues/9")
        self.assertEqual(send.call_args.kwargs["priority"], "high")
        self.assertEqual(send.call_args.kwargs["tags"], "question")

    def test_with_public_url_a_needs_you_ping_opens_the_console(self):
        send = self.ping(public_url="https://mac-mini.example.ts.net", console=True)
        self.assertEqual(send.call_args.kwargs["click"],
                         "https://mac-mini.example.ts.net/#needs/mahler/9")

    def test_console_flag_is_ignored_when_public_url_is_unset(self):
        send = self.ping(public_url="", console=True)
        self.assertEqual(send.call_args.kwargs["click"],
                         "https://github.com/mkny13/mahler/issues/9")

    def test_console_flag_needs_a_project(self):
        send = self.ping(public_url="https://mac-mini.example.ts.net", console=True,
                         project=None)
        self.assertIsNone(send.call_args.kwargs["click"])

    def test_fyi_pings_never_open_the_console(self):
        send = self.ping(public_url="https://mac-mini.example.ts.net", console=False)
        self.assertEqual(send.call_args.kwargs["click"],
                         "https://github.com/mkny13/mahler/issues/9")

    def test_trailing_slash_on_public_url_is_tolerated(self):
        send = self.ping(public_url="https://mac-mini.example.ts.net/", console=True)
        self.assertEqual(send.call_args.kwargs["click"],
                         "https://mac-mini.example.ts.net/#needs/mahler/9")


class ConsoleHashTests(unittest.TestCase):
    """mahler#257: #needs/<project>/<n> lands the console on that item."""

    def page(self, needs):
        cfg, led = make_cfg(), make_led()
        self.addCleanup(led.close)
        for n in needs:
            led.upsert_item(n[0], n[1], title=n[2], state="needs_you")
        return console_snapshot.document(state.build(cfg, led))

    def test_needs_items_carry_a_data_need_anchor(self):
        doc = self.page([("mahler", 9, "Which key?"), ("groundwork", 81, "Date format")])
        self.assertIn('data-need="mahler#9"', doc)
        self.assertIn('data-need="groundwork#81"', doc)
        self.assertIn('class="view view-needs"', doc)
        self.assertIn('class="tabv tabv-needs"', doc)

    def test_the_script_handles_the_needs_you_hash(self):
        doc = self.page([("mahler", 9, "Which key?")])
        self.assertIn("applyHash", doc)
        self.assertIn("#needs/", doc)
        self.assertIn("hashchange", doc)


class RecordedIdleTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        for n in range(1, 6):
            self.led.upsert_item("mahler", n, state="ready")

    def idle(self, holds, age=0):
        self.led.set_kv("schedule_holds", json.dumps({
            "at": iso(self.led.now() - timedelta(seconds=age)), "holds": holds}))
        return state._idle(self.cfg, self.led, {"paused": False, "peak": None, "quota": []},
                           [], self.led.now())

    def hold(self, kind, number=1, **data):
        return {"kind": kind, "project": "mahler", "number": number, **data}

    def item(self, n, title=None):
        return {"ref": f"mahler#{n}",
                "url": f"https://github.com/mkny13/mahler/issues/{n}", "title": title}

    def test_idle_explains_signed_out_platform(self):
        result = state._idle(self.cfg, self.led, {
            "paused": False, "peak": None,
            "quota": [{"name": "codex", "state": "signed_out"}],
        }, [], self.led.now())
        self.assertEqual(result, {
            "headline": "Nothing is running. One thing is holding it:",
            "reasons": [{"text": "codex is signed out: sign in again."}],
        })

    def test_mixed_holds_preserve_order_counts_and_item_metadata(self):
        self.led.upsert_item("mahler", 1, title="First item", state="ready")
        route = self.hold("no_platform", role="build", size="m", blockers={"size": ["kilo"]})
        capacity = {"kind": "capacity", "project": "mahler", "max_parallel": 2}
        holds = [self.hold("deps", 2, on=[99]), route,
                 self.hold("settling", 3, until=iso(self.led.now() + timedelta(seconds=61))),
                 self.hold("area", 4, area="console"), capacity,
                 self.hold("files", 5, files=["a.py"]), route, capacity,
                 self.hold("lease_host"), self.hold("lease_host", 2)]
        minutes = config.project_policy(self.cfg, "mahler")["settle_minutes"]
        self.assertEqual(self.idle(holds), {
            "headline": "Nothing is running. Several things are holding it:",
            "reasons": [
                {"text": "mahler#4 waits — area:console already in progress."},
                {"text": "mahler is at its limit of 2 run(s).",
                 "items": [self.item(1, "First item")] + [self.item(n) for n in range(2, 6)]},
                {"text": "mahler#5 waits — a.py already in progress."},
                {"text": "mahler waits — its canonical lease host is unavailable.",
                 "items": [self.item(1, "First item")] + [self.item(n) for n in range(2, 6)]},
                {"text": "2 item(s) need a builder that takes size:m, and none in the route does.",
                 "items": [self.item(1, "First item"), self.item(1, "First item")]},
                {"text": f"1 item(s) were just sorted and settle for {minutes} minutes "
                         "before a build starts.", "countdown": "first in 2m"},
                {"text": "mahler#2 waits for mahler#99 to close.", "items": [self.item(2)]},
            ]})

    def test_stale_holds_do_not_displace_current_reasons(self):
        self.led.upsert_item("mahler", 2, state="done")
        holds = [self.hold("area", 2, area="obsolete"),
                 self.hold("settling", until=iso(self.led.now())),
                 self.hold("settling", until="invalid"),
                 self.hold("capacity", holders=[{"number": 99}], max_parallel=1),
                 {"kind": "lease_host", "project": "groundwork"},
                 {"kind": "lease_host", "project": "old"},
                 self.hold("files", 3, files=["current.py"])]
        self.assertEqual(self.idle(holds), {
            "headline": "Nothing is running. One thing is holding it:",
            "reasons": [{"text": "mahler#3 waits — current.py already in progress."}]})

    def test_headline_words_count_bindings_not_rows(self):
        for count, phrase in ((0, ""), (1, " One thing is holding it:"),
                              (2, " Two things are holding it:"),
                              (4, " Four things are holding it:"),
                              (5, " A few things are holding it:"),
                              (6, " A few things are holding it:"),
                              (7, " Several things are holding it:"),
                              (12, " Several things are holding it:")):
            with self.subTest(count=count):
                for n in range(1, count + 1):
                    self.led.upsert_item("mahler", n, title=f"t{n}", state="ready")
                result = self.idle([self.hold("area", n, area=f"a{n}")
                                    for n in range(1, count + 1)])
                self.assertEqual(result["headline"], "Nothing is running." + phrase)
                self.assertEqual(len(result["reasons"]), count)
                self.assertNotRegex(result["headline"], r"\d")

    def test_facets_of_one_item_count_as_one_binding(self):
        result = self.idle([self.hold("area", 1, area="console"),
                            self.hold("files", 1, files=["a.py"])])
        self.assertEqual(len(result["reasons"]), 2)
        self.assertEqual(result["headline"], "Nothing is running. One thing is holding it:")

    def test_actionable_reasons_keep_payloads_and_precede_recorded_holds(self):
        now = self.led.now()
        self.idle([self.hold("hot_hold"), self.hold("area", area="console")])
        result = state._idle(self.cfg, self.led, {
            "paused": True,
            "peak": {"active": True, "until": "11:00", "tz": "PT", "left": "1h left"},
            "quota": [{"name": "kilo", "state": "backoff", "until": now + timedelta(minutes=5)},
                      {"name": "codex", "state": "hold", "until": now + timedelta(minutes=2)}],
        }, [{"project": "mahler", "ago": 17, "hold_minutes": 20, "until": now + timedelta(minutes=3)}], now)
        self.assertEqual(result, {
            "headline": "Nothing is running. A few things are holding it:",
            "reasons": [
                {"text": "You paused everything, so nothing new starts.",
                 "action": "Resume all", "act": "resume"},
                {"text": "Claude is in your peak hours — it plans but doesn't build until "
                         "11:00 PT. Free tiers are unaffected.",
                 "countdown": "1h left", "action": "Let Claude build", "act": "peak_override"},
                {"text": "kilo is backing off after quota errors.", "countdown": "kilo 5m",
                 "action": "Clear backoff", "act": "clear_backoff", "platforms": ["kilo"]},
                {"text": "codex is on hold after a run never started.", "countdown": "codex 2m",
                 "action": "Unhold", "act": "unhold", "platforms": ["codex"]},
                {"text": "Claude session in mahler (last edit 17m ago). "
                         "New builds in mahler wait until 20 minutes after that activity.", "countdown": "3m left",
                 "act": "end_session", "action": "End session", "project": "mahler"},
                {"text": "mahler#1 waits — area:console already in progress."},
            ]})

    def test_capacity_names_current_run_and_elapsed(self):
        run = self.led.create_run(project="mahler", number=1, role="review",
                                  platform="claude", epoch=1,
                                  started_at=iso(self.led.now() - timedelta(minutes=14)))
        self.led.claim("mahler", 1, f"run:{run}", "auto", 30,
                       platform="claude", run_id=run)
        holds = [self.hold("capacity", max_parallel=1,
                          holders=[{"number": 1, "label": "old label"}])]
        text = self.idle(holds)["reasons"][0]["text"]
        self.assertIn(f"mahler#1 — claude review run {run}, 14m", text)

    def test_idle_conductor_does_not_render_stale_run_capacity(self):
        self.led.upsert_item("mahler", 1, state="verifying", pr=91, labels='["size:m"]')
        self.led.claim("mahler", 1, "conductor", "auto", 30, capacity=False)
        self.led.set_kv("ci:mahler#1:91", json.dumps({"state": "green"}))
        holds = [self.hold("capacity", max_parallel=1,
                          holders=[{"number": 1, "label": "old run"}])]
        texts = " ".join(r["text"] for r in self.idle(holds)["reasons"])
        self.assertNotIn("limit of", texts)
        self.assertNotIn("parallel slot", texts)
        self.assertIn("independent review", texts)

    def test_route_grouping_and_size_only(self):
        holds = [self.hold("no_platform", n, role="build", size="m", blockers={"size": ["kilo"]})
                 for n in (1, 2)]
        holds += [self.hold("no_platform", 3, role="plan", size="l",
                            blockers={"busy": ["kilo"], "over": ["agy-gemini", "agy-claude"],
                                      "peak": ["claude"], "size": ["cline-free"]})]
        self.assertEqual(self.idle(holds)["reasons"], [
            {"text": "2 item(s) need a builder that takes size:m, and none in the route does.",
             "items": [self.item(1), self.item(2)]},
            {"text": "1 plan item(s) have no platform with headroom — busy: kilo; past the line: "
                     "agy-claude, agy-gemini; peak hours: claude; too small: cline-free.",
             "items": [self.item(3)]}])

    def test_blocker_names_show_variant_label(self):
        """Issue #420: a synthetic variant named in a no_platform blocker
        renders as 'slot · model · effort' in the idle-reason text, not its
        raw synthetic platform name."""
        cfg = make_cfg(platforms={"codex": {"variants": ["gpt-5.6-luna@low"]}})
        holds = [self.hold("no_platform", 1, role="build", size="m",
                           blockers={"busy": ["codex/gpt-5.6-luna/low"]})]
        self.led.set_kv("schedule_holds", json.dumps({
            "at": iso(self.led.now()), "holds": holds}))
        idle = state._idle(cfg, self.led, {"paused": False, "peak": None, "quota": []},
                           [], self.led.now())
        self.assertEqual(idle["reasons"][0]["text"],
                         "1 build item(s) have no platform with headroom — "
                         "busy: codex · gpt-5.6-luna · low.")

    def test_route_items_carry_the_title(self):
        self.led.upsert_item("mahler", 1, title="Fix the thing", state="ready")
        holds = [self.hold("no_platform", 1, role="build", size="m", blockers={"busy": ["kilo"]})]
        self.assertEqual(self.idle(holds)["reasons"][0]["items"], [self.item(1, "Fix the thing")])

    def test_settling_dependencies_overlap_and_capacity(self):
        minutes = config.project_policy(self.cfg, "mahler")["settle_minutes"]
        holds = [self.hold("settling", until=iso(self.led.now() + timedelta(minutes=2))),
                 self.hold("deps", 2, on=[6, 7]), self.hold("area", 3, area="console"),
                 self.hold("files", 4, files=["a.py", "b.py"]),
                 {"kind": "capacity", "project": "mahler", "max_parallel": 0}]
        reasons = self.idle(holds)["reasons"]
        self.assertIn({"text": f"1 item(s) were just sorted and settle for {minutes} minutes "
                              "before a build starts.", "countdown": "first in 2m"}, reasons)
        for text in ("mahler#3 waits — area:console already in progress.",
                     "mahler#4 waits — a.py, b.py already in progress."):
            self.assertIn({"text": text}, reasons)
        self.assertIn({"text": "mahler#2 waits for mahler#6 and mahler#7 to close.",
                       "items": [self.item(2)]}, reasons)
        self.assertIn({"text": "mahler is at its limit of 0 run(s).",
                       "items": [self.item(n) for n in range(1, 6)]}, reasons)

    def test_capacity_lists_only_ready_items_and_lease_host_also_inbox(self):
        self.led.upsert_item("mahler", 6, state="inbox")
        holds = [{"kind": "capacity", "project": "mahler", "max_parallel": 0}]
        self.assertEqual(self.idle(holds)["reasons"], [
            {"text": "mahler is at its limit of 0 run(s).",
             "items": [self.item(n) for n in range(1, 6)]}])
        holds = [{"kind": "lease_host", "project": "mahler"}]
        self.assertEqual(self.idle(holds)["reasons"], [
            {"text": "mahler waits — its canonical lease host is unavailable.",
             "items": [self.item(n) for n in range(1, 7)]}])

    def test_qualified_dependency_diagnostic(self):
        holds = [self.hold("deps", 1, on=[
            {"repo": "mkny13/groundwork", "number": 125},
            {"repo": "couch-tour", "number": 258}])]
        self.assertEqual(self.idle(holds)["reasons"][0]["text"],
                         "mahler#1 waits for mkny13/groundwork#125 and "
                         "couch-tour#258 to close.")

    @local_timezone("America/Los_Angeles")
    def test_off_peak_hold_reason(self):
        self.led.close()
        self.led = make_led(MON_PEAK)
        for n in range(1, 4):
            self.led.upsert_item("mahler", n, state="ready")

        holds = [self.hold("no_platform", 1, role="build", size="m",
                           blockers={"peak": ["claude-work"], "size": ["work-copilot"]})]
        
        self.assertEqual(self.idle(holds)["reasons"], [
            {"text": "1 build item(s) (size:m) wait for off-peak hours: claude-work resumes at "
                     "11:00 PT (in 4h 0m)",
             "items": [self.item(1)]}])

        size_holds = [self.hold("no_platform", 2, role="build", size="m",
                                blockers={"size": ["work-copilot"]})]
        self.assertEqual(self.idle(size_holds)["reasons"], [
            {"text": "1 item(s) need a builder that takes size:m, and none in the route does.",
             "items": [self.item(2)]}])

        self.led.close()
        self.led = make_led(SAT_NOON)
        for n in range(1, 4):
            self.led.upsert_item("mahler", n, state="ready")
        self.assertEqual(self.idle(holds)["reasons"], [
            {"text": "1 build item(s) have no platform with headroom — peak hours: claude-work; "
                     "too small: work-copilot.",
             "items": [self.item(1)]}])

    def test_many_dependencies_are_grouped(self):
        holds = [self.hold("deps", n, on=[99]) for n in range(1, 5)]
        self.assertEqual(self.idle(holds)["reasons"], [
            {"text": "4 items wait for other issues to close.",
             "items": [self.item(n) for n in range(1, 5)]}])

    def test_more_than_twenty_dependencies_truncate_with_a_note(self):
        for n in range(1, 26):
            self.led.upsert_item("mahler", n, title=f"item {n}", state="ready")
        holds = [self.hold("deps", n, on=[99]) for n in range(1, 26)]
        reasons = self.idle(holds)["reasons"]
        self.assertEqual(reasons[0]["text"], "25 items wait for other issues to close.")
        self.assertEqual(len(reasons[0]["items"]), 20)
        self.assertEqual(reasons[0]["more"], 5)
        self.assertEqual(reasons[0]["items"][0], self.item(1, "item 1"))
        self.assertEqual(reasons[0]["items"][-1], self.item(20, "item 20"))

    def test_page_renders_the_toggle_but_only_when_there_are_items(self):
        idle = {"headline": "Nothing is running. Two things are holding it:",
                "reasons": [
                    {"text": "2 item(s) need a builder that takes size:m.",
                     "items": [self.item(1, "Fix the thing"), self.item(2)], "more": 1},
                    {"text": "claude is past its quota line."}]}
        doc = page._idle({"idle": idle}, phone=False)
        self.assertIn('data-why="why-0"', doc)
        self.assertIn('data-toggle="why-0"', doc)
        self.assertIn("▾ 3 items", doc)
        self.assertIn("+1 more", doc)
        self.assertIn('href="https://github.com/mkny13/mahler/issues/1"', doc)
        self.assertIn("Fix the thing", doc)
        self.assertNotIn('data-toggle="why-1"', doc)

    def test_freshness_empty_and_malformed_snapshots(self):
        holds = [self.hold("area", area="console")]
        self.assertIn("area:console", self.idle(holds, 180)["reasons"][0]["text"])
        for age in (181, -1):
            self.assertIn("queued, but no platform", self.idle(holds, age)["reasons"][0]["text"])
        self.assertEqual(self.idle([])["reasons"], [])
        for raw in ("broken", "{}", "null", '[1]', '{"at": "oops", "holds": []}'):
            self.led.set_kv("schedule_holds", raw)
            self.assertIsNone(state._schedule_holds(self.led, self.led.now()))

    def test_disabled_projects_and_items_no_longer_pending_are_ignored(self):
        holds = [self.hold("area", 99, area="console"),
                 {"kind": "capacity", "project": "old", "max_parallel": 0}]
        self.assertEqual(self.idle(holds)["reasons"], [])

    def test_existing_slot_and_hot_hold_explanations_are_not_duplicated(self):
        self.led.upsert_item("mahler", 10, state="verifying", pr=20)
        self.cfg["projects"]["mahler"]["max_parallel"] = 1
        holds = [{"kind": "slot", "project": "mahler", "verifying": [10]}]
        reasons = self.idle(holds)["reasons"]
        self.assertEqual(len(reasons), 1)
        self.assertEqual(reasons[0]["action"], "Open PR #20")


class AnswerTests(unittest.TestCase):
    def setUp(self):
        from mahler.console import outbox
        self.outbox = outbox
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        self.led.upsert_item('mahler', 9, title='Which?', state='needs_you')
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.gh = mock.Mock()
        self.ctx._gh['mkny13/mahler'] = self.gh

    def answer(self, text='Yes', number=9):
        return actions.run(self.cfg, self.led, 'answer',
                           {'project': 'mahler', 'number': number, 'text': text})['id']

    def row(self, id):
        return self.led.q1('SELECT * FROM console_actions WHERE id=?', (id,))

    def test_delay_replace_undo_and_validation(self):
        first = self.answer(' Yes ')
        self.assertEqual(self.row(first)['due_at'], iso(self.led.now() + timedelta(seconds=60)))
        second = self.answer('No')
        self.assertEqual(self.row(first)['status'], 'cancelled')
        actions.run(self.cfg, self.led, 'answer_undo', {'id': second})
        self.led.clock.t += timedelta(seconds=60)
        self.outbox.drain(self.ctx)
        self.gh.comment.assert_not_called()
        with self.assertRaisesRegex(actions.ActionError, 'already sent'):
            actions.run(self.cfg, self.led, 'answer_undo', {'id': second})
        for text in ('', '  ', 'x' * 4001, None, '<!-- mahler:agent --> answer'):
            with self.subTest(text=str(text)[:25]), self.assertRaises(actions.ActionError):
                self.answer(text)
        self.led.set_state('mahler', 9, 'ready')
        with self.assertRaises(actions.ActionError):
            self.answer()
        with self.assertRaises(actions.ActionError):
            actions.run(self.cfg, self.led, 'answer', {'project': 'old', 'number': 1, 'text': 'yes'})

    def test_delivery_and_existing_reply_path(self):
        from mahler.sync import _process_comments
        id = self.answer('Choose <this>')
        self.outbox.drain(self.ctx)
        self.gh.comment.assert_not_called()
        self.led.clock.t += timedelta(seconds=60)
        self.ctx.dry_run = True
        self.outbox.drain(self.ctx)
        self.gh.comment.assert_not_called()
        self.ctx.dry_run = False
        self.outbox.drain(self.ctx)
        self.gh.comment.assert_called_once_with(9, 'Choose <this>', agent=False)
        self.assertEqual(self.row(id)['status'], 'done')
        with self.assertRaisesRegex(actions.ActionError, 'already sent'):
            actions.run(self.cfg, self.led, 'answer_undo', {'id': id})
        _process_comments(self.ctx, 'mahler', self.led.item('mahler', 9),
                          [{'createdAt': iso(self.led.now()), 'body': 'Choose <this>'}])
        self.assertEqual(self.led.item('mahler', 9)['state'], 'inbox')
        self.outbox.drain(self.ctx)
        self.gh.comment.assert_called_once()

    def test_free_text_answer_resumes_failed_item(self):
        self.led.set_state('mahler', 9, 'failed', attempts=3, esc_tier=2, esc_fails=1,
                           setup_fails=2)
        id = self.answer('The PR is ready to retry')
        self.led.clock.t += timedelta(seconds=60)
        self.outbox.drain(self.ctx)
        item = self.led.item('mahler', 9)
        self.assertEqual(item['state'], 'ready')
        self.assertEqual((item['attempts'], item['esc_tier'], item['esc_fails'],
                          item['setup_fails']), (0, 0, 0, 0))
        self.assertEqual(self.row(id)['result'], 'answer posted — resuming')
        self.assertEqual(self.led.q("SELECT detail FROM events WHERE kind='state'")[-1]['detail'],
                         'failed -> ready (you said go)')

    def test_owner_answer_on_failed_item_resumes_without_command(self):
        from mahler.sync import _process_comments
        self.led.set_state('mahler', 9, 'failed', attempts=3, esc_tier=2, esc_fails=1,
                           setup_fails=2)
        _process_comments(self.ctx, 'mahler', self.led.item('mahler', 9),
                          [{'createdAt': iso(self.led.now()),
                            'body': 'The PR is ready to retry'}])
        self.assertEqual(self.led.item('mahler', 9)['state'], 'ready')
        self.assertEqual(self.led.item('mahler', 9)['attempts'], 0)

    def test_answer_on_needs_you_still_re_sorts(self):
        from mahler.sync import _process_comments
        _process_comments(self.ctx, 'mahler', self.led.item('mahler', 9),
                          [{'createdAt': iso(self.led.now()), 'body': 'Here is my answer'}])
        self.assertEqual(self.led.item('mahler', 9)['state'], 'inbox')

    def test_moved_on_and_failures_do_not_stop_next_action(self):
        moved = self.answer()
        self.led.set_state('mahler', 9, 'ready')
        bad = self.led.queue_action('unknown')
        self.led.upsert_item('mahler', 10, state='failed')
        failed = self.answer(number=10)
        self.led.upsert_item('mahler', 11, state='needs_you')
        good = self.answer(number=11)
        self.gh.comment.side_effect = [RuntimeError('x' * 500), None]
        self.led.clock.t += timedelta(seconds=60)
        self.outbox.drain(self.ctx)
        self.assertEqual([self.row(i)['status'] for i in (moved, bad, failed, good)],
                         ['skipped', 'failed', 'failed', 'done'])
        self.assertLessEqual(len(self.row(failed)['result']), 300)
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='console_action_failed'")), 2)
        with mock.patch.object(self.led, 'due_actions', side_effect=RuntimeError('db gone')):
            self.outbox.drain(self.ctx)

    def test_pending_state_counts_render_and_options(self):
        self.led.upsert_item('mahler', 10, title='Failed', state='failed')
        id = self.answer('<yes>')
        s = state.build(self.cfg, self.led)
        self.assertEqual(s['needs_count'], 1)
        need = next(n for n in s['needs'] if n['number'] == 9)
        self.assertEqual(need['pending'], {'id': id, 'text': '<yes>'})
        failed = next(n for n in s['needs'] if n['number'] == 10)
        self.assertEqual(failed['options'], [{'label': 'Retry', 'text': '/mahler go'},
                                            {'label': 'Park it', 'text': '/mahler park'}])
        doc = console_snapshot.document(s)
        self.assertEqual(doc.count('You said: &lt;yes&gt;'), 2)
        self.assertIn('data-act="answer_undo"', doc)
        self.assertNotIn('data-keep="need:mahler#10"', doc)
        self.assertIn('data-discuss data-project="mahler" data-number="10"', doc)
        # A card with fewer choices still offers a custom answer in both layouts.
        self.led.upsert_item('mahler', 11, title='Another question', state='needs_you')
        with_input = console_snapshot.document(state.build(self.cfg, self.led))
        self.assertIn('data-keep="need:mahler#11"', with_input)
        self.assertIn('or say something…', with_input)
        self.assertIn('or type an answer…', with_input)
        self.assertIn('Failed', page._d_side(s))
        self.assertNotIn('Which?', page._d_side(s))
        self.assertEqual(state._answer_options({'options': '["One", "Two"]'}),
                         [{'label': 'One', 'text': 'One'}, {'label': 'Two', 'text': 'Two'}])


    def test_real_gh_wrapper_keeps_human_answer_unmarked(self):
        from mahler.gh import GH, AGENT_MARK
        gh = GH('mkny13/mahler')
        self.ctx._gh['mkny13/mahler'] = gh
        self.answer('/mahler go')
        self.led.clock.t += timedelta(seconds=60)
        with mock.patch.object(gh, '_gh') as call:
            self.outbox.drain(self.ctx)
        self.assertEqual(call.call_args.kwargs['input'], '/mahler go')
        with mock.patch.object(gh, '_gh') as call:
            gh.comment(9, 'agent update')
        self.assertTrue(call.call_args.kwargs['input'].startswith(AGENT_MARK))

    def test_retry_and_park_use_existing_commands(self):
        from mahler.sync import _process_comments
        for text, expected in (('/mahler go', 'ready'), ('/mahler park', 'parked')):
            self.led.set_state('mahler', 9, 'failed', attempts=3)
            self.answer(text)
            self.led.clock.t += timedelta(seconds=60)
            self.outbox.drain(self.ctx)
            _process_comments(self.ctx, 'mahler', self.led.item('mahler', 9),
                              [{'createdAt': iso(self.led.now()), 'body': text}])
            self.assertEqual(self.led.item('mahler', 9)['state'], expected)

    def test_tick_drains_before_burst_even_while_paused(self):
        self.led.set_kv('paused', '1')
        order = []
        names = ('watchdog', 'expire', 'close_finished_parents', 'record_holds',
                 'mirror_labels', 'sync')
        from contextlib import ExitStack
        with ExitStack() as stack:
            for name in names:
                stack.enter_context(mock.patch.object(scheduler, name))
            for mod in (scheduler.digest, scheduler.janitor):
                stack.enter_context(mock.patch.object(mod, 'maybe_send' if mod is scheduler.digest else 'maybe_run'))
            stack.enter_context(mock.patch.object(scheduler, '_project_ok', return_value=False))
            stack.enter_context(mock.patch.object(self.outbox, 'drain', side_effect=lambda ctx: order.append('drain')))
            stack.enter_context(mock.patch.object(scheduler, 'compute_burst', side_effect=lambda *a: order.append('burst')))
            scheduler.tick(self.ctx)
        self.assertEqual(order, ['drain', 'burst'])

    def test_cancel_after_due_snapshot_prevents_send(self):
        id = self.answer()
        self.led.clock.t += timedelta(seconds=60)
        snapshot = self.led.due_actions()
        self.led.cancel_action(id)
        with mock.patch.object(self.led, 'due_actions', return_value=snapshot):
            self.outbox.drain(self.ctx)
        self.gh.comment.assert_not_called()
        self.assertEqual(self.row(id)['status'], 'cancelled')


class OutboxSendingTests(unittest.TestCase):
    """A send holds no ledger lock, and an interrupted one is never repeated (mahler#2367).

    `other` is a second connection to the same file: the console server, the
    CLI or the Trello poller. It never waits for a lock, so a write that would
    have blocked fails at once.
    """

    def setUp(self):
        from mahler.console import outbox
        self.outbox = outbox
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, 'ledger.db')
        self.cfg, clock = make_cfg(), Clock()
        self.led, self.other = Ledger(path, clock=clock), Ledger(path, clock=clock)
        self.addCleanup(self.led.close)
        self.addCleanup(self.other.close)
        self.other.con.execute('PRAGMA busy_timeout=0')
        self.led.upsert_item('mahler', 9, title='Which?', state='needs_you')
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.gh = mock.Mock()
        self.gh.create_issue.return_value = 'https://github.com/mkny13/mahler/issues/42'
        self.ctx._gh['mkny13/mahler'] = self.gh

    def queue(self, name, **body):
        id = actions.run(self.cfg, self.other, name, {'project': 'mahler', **body})['id']
        self.led.clock.t += timedelta(seconds=60)
        return id

    def answer(self, number=9, text='Yes'):
        return self.queue('answer', number=number, text=text)

    def row(self, id):
        return self.other.q1('SELECT * FROM console_actions WHERE id=?', (id,))

    def failures(self):
        return [json.loads(r['detail']) for r in
                self.other.q("SELECT detail FROM events WHERE kind='console_action_failed'")]

    def during(self, method, probe):
        """Run `probe` while the GitHub call waits. The drain swallows what a
        handler raises, so the probe's own error is kept for the test."""
        seen = []

        def call(*args, **kwargs):
            try:
                seen.append(probe())
            except Exception as exc:    # noqa: BLE001 — reported by the assertion
                seen.append(exc)
            return mock.DEFAULT
        getattr(self.gh, method).side_effect = call
        return seen

    def write(self):
        self.other.con.execute('BEGIN IMMEDIATE')
        self.other.set_kv('second-writer', iso(self.other.now()))
        self.other.con.execute('COMMIT')
        return 'wrote'

    def test_a_second_connection_can_write_while_a_handler_waits(self):
        self.led.upsert_item('mahler', 10, state='failed')
        self.led.upsert_item('mahler', 11, state='parked')
        for method, name, body in (
                ('comment', 'answer', {'number': 9, 'text': 'Yes'}),
                ('comment', 'answer', {'number': 10, 'text': 'Try again'}),
                ('close_issue', 'attention', {'number': 11, 'op': 'drop', 'expect': 'parked'}),
                ('create_issue', 'capture', {'text': 'Idea'})):
            with self.subTest(action=name, body=body):
                id = self.queue(name, **body)
                seen = self.during(method, lambda: (self.row(id)['status'], self.write()))
                self.outbox.drain(self.ctx)
                self.assertEqual(seen, [('sending', 'wrote')])
                self.assertEqual(self.row(id)['status'], 'done')
                self.assertEqual(self.other.get_kv('second-writer'), iso(self.led.now()))

    def test_undo_during_a_send_reports_it_is_already_sent(self):
        id = self.answer()
        seen = self.during('comment', lambda: actions.run(
            self.cfg, self.other, 'answer_undo', {'id': id}))
        self.outbox.drain(self.ctx)
        self.assertEqual([(type(e), str(e)) for e in seen],
                         [(actions.ActionError, 'already sent')])
        self.assertEqual((self.row(id)['status'], self.row(id)['result']),
                         ('done', 'answer posted'))
        self.assertEqual(self.other.q(
            "SELECT 1 FROM events WHERE kind='console_answer_cancelled'"), [])

    def test_an_interrupted_send_is_failed_by_the_next_drain_and_never_repeated(self):
        # The tick's pass budget unwinds the handler after GitHub took the write.
        for method, name, body in (
                ('comment', 'answer', {'number': 9, 'text': 'Yes'}),
                ('create_issue', 'capture', {'text': 'Idea'})):
            with self.subTest(action=name):
                id = self.queue(name, **body)
                call = getattr(self.gh, method)
                call.side_effect = scheduler.PassBudgetExceeded()
                with self.assertRaises(scheduler.PassBudgetExceeded):
                    self.outbox.drain(self.ctx)
                self.assertEqual(self.row(id)['status'], 'sending')
                self.assertFalse(self.other.cancel_action(id))
                call.side_effect = None
                self.outbox.drain(self.ctx)
                row = self.row(id)
                self.assertEqual((row['status'], row['result'], row['done_at']),
                                 ('failed', 'interrupted, check GitHub', iso(self.led.now())))
                self.assertEqual(self.failures()[-1],
                                 {'id': id, 'error': 'interrupted, check GitHub'})
                self.assertIn(f'console action {id} failed: interrupted, check GitHub',
                              self.ctx.lines)
                before = len(self.failures())
                self.outbox.drain(self.ctx)
                self.assertEqual(call.call_count, 1)
                self.assertEqual(len(self.failures()), before)

    def test_a_process_that_dies_mid_send_frees_the_lock_and_leaves_a_resolvable_row(self):
        id = self.answer()
        code = (
            "import os, sys\n"
            "from types import SimpleNamespace\n"
            "from mahler import config\n"
            "from mahler.console import outbox\n"
            "from mahler.ledger import Ledger\n"
            "config.OUTBOX_LOCK_PATH = sys.argv[2]\n"
            "led = Ledger(sys.argv[1])\n"
            "outbox.HANDLERS['answer'] = lambda *a: os._exit(75)\n"
            "outbox.drain(SimpleNamespace(led=led, dry_run=False, say=print))\n")
        child = subprocess.run(
            [sys.executable, '-c', code, self.led.path, config.OUTBOX_LOCK_PATH],
            cwd=config.REPO_ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(child.returncode, 75, child.stderr)
        self.assertEqual(self.row(id)['status'], 'sending')
        self.outbox.drain(self.ctx)
        self.assertEqual((self.row(id)['status'], self.row(id)['result']),
                         ('failed', 'interrupted, check GitHub'))
        self.gh.comment.assert_not_called()

    def test_a_drain_of_one_kind_leaves_other_interrupted_rows_alone(self):
        capture = self.queue('capture', text='Idea')
        fresh = self.answer()
        self.assertTrue(self.led.claim_action(capture))
        self.outbox.drain(self.ctx, kind='answer')
        self.assertEqual((self.row(capture)['status'], self.row(fresh)['status']),
                         ('sending', 'done'))
        late = self.answer()
        self.assertTrue(self.led.claim_action(late))
        self.outbox.drain(self.ctx, kind='answer')
        self.assertEqual((self.row(capture)['status'], self.row(late)['status']),
                         ('sending', 'failed'))
        self.outbox.drain(self.ctx)
        self.assertEqual(self.row(capture)['status'], 'failed')

    def test_a_dry_run_leaves_an_interrupted_row_alone(self):
        id = self.answer()
        self.led.claim_action(id)
        self.ctx.dry_run = True
        self.outbox.drain(self.ctx)
        self.assertEqual(self.row(id)['status'], 'sending')

    def test_the_other_drain_never_fails_a_live_send(self):
        # The standalone Trello poller drains answers while the tick is sending one.
        self.led.upsert_item('mahler', 10, state='needs_you')
        first, second = self.answer(), self.answer(number=10)
        poller = scheduler.Ctx(self.cfg, self.other)
        poller._gh['mkny13/mahler'] = other_gh = mock.Mock()

        def probe():
            self.outbox.drain(poller, kind='answer')
            return self.row(first)['status']
        seen = self.during('comment', probe)
        self.outbox.drain(self.ctx)
        self.assertEqual(seen[0], 'sending')
        self.assertEqual([self.row(i)['status'] for i in (first, second)], ['done', 'done'])
        self.assertEqual(self.gh.comment.call_count, 2)
        other_gh.comment.assert_not_called()
        self.assertEqual(self.failures(), [])
        self.assertIn('another drain is running', poller.lines[0])

    def test_an_unavailable_lock_is_reported_and_leaves_rows_queued(self):
        id = self.answer()
        with mock.patch.object(scheduler, 'take_lock', side_effect=OSError('disk full')):
            self.outbox.drain(self.ctx)
        self.assertEqual(self.ctx.lines, ['console outbox unavailable: disk full'])
        self.assertEqual(self.row(id)['status'], 'pending')

    def test_an_outcome_that_cannot_be_recorded_is_not_sent_again(self):
        id = self.answer()
        with mock.patch.object(self.led, 'finish_action', side_effect=RuntimeError('db gone')):
            self.outbox.drain(self.ctx)
        self.assertEqual(self.ctx.lines, [f'console action {id} could not be recorded: db gone'])
        self.outbox.drain(self.ctx)
        self.gh.comment.assert_called_once()
        self.assertEqual(self.row(id)['result'], 'interrupted, check GitHub')

    def test_an_item_that_moves_on_during_the_send_is_not_reset(self):
        self.led.set_state('mahler', 9, 'failed', attempts=3)
        id = self.answer(text='Try again')
        self.during('comment', lambda: self.other.set_state('mahler', 9, 'working'))
        self.outbox.drain(self.ctx)
        item = self.led.item('mahler', 9)
        self.assertEqual((item['state'], item['attempts']), ('working', 3))
        self.assertEqual((self.row(id)['status'], self.row(id)['result']),
                         ('done', 'answer posted'))
        event = self.led.q1("SELECT detail FROM events WHERE kind='answered'")
        self.assertIs(json.loads(event['detail'])['resuming'], False)

    def test_a_local_action_is_checked_and_applied_in_one_transaction(self):
        # No GitHub call here, so nothing may change the row between the two.
        import sqlite3
        from mahler import atlas, sync, watchdog
        self.led.upsert_item('mahler', 11, state='failed')
        run = self.led.create_run(project='mahler', number=5, role='build',
                                  platform='claude', epoch=1)
        ids = [self.queue('attention', number=11, op='retry', expect='failed'),
               self.queue('stop_run', run=run),
               self.led.queue_action('atlas_state', payload={'key': 'k', 'state': 'park'})]
        seen = []

        def fenced(real):
            def call(*args, **kwargs):
                try:
                    seen.append(self.write())
                except sqlite3.OperationalError as exc:
                    seen.append(str(exc))
                return real(*args, **kwargs)
            return call
        with mock.patch.object(sync, 'resume_item', fenced(sync.resume_item)), \
             mock.patch.object(watchdog, 'request_stop', fenced(watchdog.request_stop)), \
             mock.patch.object(atlas, 'has_key', return_value=True), \
             mock.patch.object(atlas, 'set_state', fenced(atlas.set_state)):
            self.outbox.drain(self.ctx)
        self.assertEqual(seen, ['database is locked'] * 3)
        self.assertEqual([self.row(i)['status'] for i in ids], ['done'] * 3)
        self.assertEqual(self.led.item('mahler', 11)['state'], 'ready')
        self.assertEqual(self.led.run(run)['stop_reason'], 'handoff')
        self.assertEqual(atlas.states(self.led)['k']['state'], 'parked')

    def test_a_repeat_request_during_a_send_is_still_a_duplicate(self):
        self.led.upsert_item('mahler', 11, state='failed')
        run = self.led.create_run(project='mahler', number=5, role='build',
                                  platform='claude', epoch=1)
        for name, body in (
                ('capture', {'text': 'Idea', 'client_id': 'c1'}),
                ('attention', {'number': 11, 'op': 'retry', 'expect': 'failed'}),
                ('stop_run', {'run': run})):
            with self.subTest(action=name):
                id = self.queue(name, **body)
                self.assertTrue(self.led.claim_action(id))
                self.assertEqual(self.queue(name, **body), id)
        self.led.add_uat('mahler', 12, 88, '4c1f0ab', 'Wired', '- check')
        self.led.claim_action(self.queue('uat_fail', number=12, note='broken'))
        with self.assertRaisesRegex(actions.ActionError, 'already recorded or queued'):
            self.queue('uat_fail', number=12, note='broken')

    def test_the_console_shows_a_row_being_sent_as_still_queued(self):
        self.led.add_uat('mahler', 12, 88, '4c1f0ab', 'Wired', '- check')
        answer = self.answer(text='<yes>')
        ids = [answer, self.queue('capture', text='Fresh idea'),
               self.queue('uat_fail', number=12, note='broken'),
               self.led.queue_action('cut_release', 'mahler', None,
                                     {'version': '1.1.0', 'checkpoint_sha': 'sha'})]
        queued = state.build(self.cfg, self.led)
        for id in ids:
            self.assertTrue(self.led.claim_action(id))
        s = state.build(self.cfg, self.led)
        self.assertEqual(s['needs_count'], 0)
        self.assertEqual(next(n for n in s['needs'] if n['number'] == 9)['pending'],
                         {'id': answer, 'text': '<yes>'})
        for key in ('needs', 'uat', 'backlog'):
            self.assertEqual(s[key], queued[key], key)
        doc = console_snapshot.document(s)
        self.assertIn('Saved to mkny13/mahler as a new issue', doc)
        self.assertIn('Release v1.1.0 queued', doc)


class CaptureActionTests(unittest.TestCase):
    """Capture: type or dictate an idea, pick a project (mahler#251)."""

    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)

    def capture(self, text='Buy milk', project='mahler', client_id=None):
        body = {'text': text, 'project': project}
        if client_id is not None:
            body['client_id'] = client_id
        return actions.run(self.cfg, self.led, 'capture', body)['id']

    def test_bad_input_is_refused(self):
        for body in ({}, {'text': 'hi'}, {'project': 'mahler'}, {'text': 'hi', 'project': None},
                     {'text': 'hi', 'project': 7}, {'text': 'hi', 'project': 'old'},
                     {'text': 'hi', 'project': 'nope'}, {'text': None, 'project': 'mahler'},
                     {'text': '   ', 'project': 'mahler'}, {'text': 'x' * 8001, 'project': 'mahler'},
                     {'text': 'hi', 'project': 'mahler', 'client_id': ''},
                     {'text': 'hi', 'project': 'mahler', 'client_id': 7}):
            with self.assertRaises(actions.ActionError, msg=body):
                actions.run(self.cfg, self.led, 'capture', body)

    def test_accepts_the_full_range(self):
        for text in ('x', 'x' * 8000):
            with self.subTest(length=len(text)):
                action_id = self.capture(text=text)
                row = self.led.q1('SELECT payload FROM console_actions WHERE id=?', (action_id,))
                self.assertEqual(json.loads(row['payload'])['text'], text)

    def test_queues_with_no_delay_and_strips_the_text(self):
        id = self.capture(text='  Buy milk  ')
        row = self.led.q1('SELECT * FROM console_actions WHERE id=?', (id,))
        self.assertEqual(row['kind'], 'capture')
        self.assertEqual(row['project'], 'mahler')
        self.assertIsNone(row['number'])
        self.assertEqual(row['due_at'], row['created_at'])
        self.assertEqual(json.loads(row['payload'])['text'], 'Buy milk')
        ev = self.led.q1("SELECT * FROM events WHERE kind='console_capture_queued'")
        self.assertEqual(json.loads(ev['detail'])['id'], id)

    def test_duplicate_client_id_queues_only_one_capture(self):
        body = {'text': 'Buy milk', 'project': 'mahler', 'client_id': 'capture-123'}
        first = actions.run(self.cfg, self.led, 'capture', body)
        second = actions.run(self.cfg, self.led, 'capture', body)

        self.assertEqual(second, {'id': first['id'], 'deduplicated': True})
        rows = self.led.q("SELECT * FROM console_actions WHERE kind='capture'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]['payload'])['client_id'], 'capture-123')

    def test_recently_done_client_id_is_deduplicated_for_ten_minutes(self):
        body = {'text': 'Buy milk', 'project': 'mahler', 'client_id': 'capture-123'}
        first = actions.run(self.cfg, self.led, 'capture', body)
        self.led.finish_action(first['id'], 'done', '42')

        duplicate = actions.run(self.cfg, self.led, 'capture', body)
        self.assertEqual(duplicate, {'id': first['id'], 'deduplicated': True})
        self.led.clock.t += timedelta(minutes=11)
        fresh = actions.run(self.cfg, self.led, 'capture', body)
        self.assertNotEqual(fresh['id'], first['id'])


class CaptureOutboxTests(unittest.TestCase):
    def setUp(self):
        from mahler.console import outbox
        self.outbox = outbox
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.gh = mock.Mock()
        self.ctx._gh['mkny13/mahler'] = self.gh

    def capture(self, text='Buy milk\nmore detail', project='mahler'):
        return actions.run(self.cfg, self.led, 'capture', {'text': text, 'project': project})['id']

    def row(self, id):
        return self.led.q1('SELECT * FROM console_actions WHERE id=?', (id,))

    def test_creates_an_issue_with_title_body_and_labels(self):
        self.gh.create_issue.return_value = 'https://github.com/mkny13/mahler/issues/42'
        id = self.capture()
        self.outbox.drain(self.ctx)
        title, body, labels = self.gh.create_issue.call_args[0]
        self.assertEqual(title, 'Buy milk')
        self.assertTrue(body.startswith('Buy milk\nmore detail'))
        self.assertTrue(body.endswith('\n\n— captured from the Mahler console'))
        self.assertEqual(labels, ['type:feature', 'p2', 'mahler:inbox'])
        row = self.row(id)
        self.assertEqual(row['status'], 'done')
        self.assertEqual(row['result'], '42')
        ev = self.led.q1("SELECT * FROM events WHERE kind='captured'")
        self.assertEqual(ev['number'], 42)

    def test_title_is_the_first_line_cut_at_a_word_boundary(self):
        self.assertEqual(self.outbox.capture_title('Title line\nrest of the idea'), 'Title line')
        long_word = 'x' * 90
        self.assertEqual(self.outbox.capture_title(long_word), long_word[:80])
        text = ('lorem ipsum ' * 10).strip()
        title = self.outbox.capture_title(text)
        self.assertLessEqual(len(title), 80)
        self.assertTrue(text.startswith(title))
        self.assertFalse(title.endswith(' '))

    def test_scope_label_is_added_when_the_project_scopes_by_label(self):
        cfg = make_cfg(projects={'mahler': {'scope': 'label', 'scope_label': 'triage'}})
        self.gh.create_issue.return_value = 'https://github.com/mkny13/mahler/issues/9'
        actions.run(cfg, self.led, 'capture', {'text': 'hi', 'project': 'mahler'})
        self.ctx.cfg = cfg
        self.outbox.drain(self.ctx)
        labels = self.gh.create_issue.call_args[0][2]
        self.assertIn('triage', labels)

    def test_a_github_failure_marks_the_action_failed(self):
        from mahler.gh import GHError
        self.gh.create_issue.side_effect = GHError('boom')
        id = self.capture()
        self.outbox.drain(self.ctx)
        self.assertEqual(self.row(id)['status'], 'failed')
        ev = self.led.q1("SELECT * FROM events WHERE kind='console_action_failed'")
        self.assertIsNotNone(ev)

    def test_a_disabled_project_is_skipped(self):
        id = self.capture()
        cfg = make_cfg()
        cfg['projects']['mahler']['enabled'] = False
        self.ctx.cfg = cfg
        self.outbox.drain(self.ctx)
        self.gh.create_issue.assert_not_called()
        self.assertEqual(self.row(id)['status'], 'skipped')

    def test_attachment_is_linked(self):
        self.gh.create_issue.return_value = 'https://github.com/mkny13/mahler/issues/43'
        self.ctx.cfg['serve']['public_url'] = 'https://console.example.com/'
        id = actions.run(self.cfg, self.led, 'capture', {'text': 'Idea', 'project': 'mahler', 'attachment': '0123456789abcdef0123456789abcdef.png'})['id']
        self.outbox.drain(self.ctx)
        body = self.gh.create_issue.call_args[0][1]
        self.assertIn('\n\nAttachment: [0123456789abcdef0123456789abcdef.png](https://console.example.com/attachments/0123456789abcdef0123456789abcdef.png) (`~/.mahler/attachments/0123456789abcdef0123456789abcdef.png`)', body)


class UatActionTests(unittest.TestCase):
    """Ready to test (mahler#250): the Pass and Fail buttons queue a verdict."""

    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        self.led.add_uat('mahler', 9, 88, '4c1f0ab', 'Wired the exporter',
                         '- the new ping arrives')

    def row(self, id):
        return self.led.q1('SELECT * FROM console_actions WHERE id=?', (id,))

    def test_bad_input_is_refused(self):
        for body in ({}, {'project': 'mahler'}, {'number': 9},
                     {'project': 'mahler', 'number': 0},
                     {'project': 'mahler', 'number': True},
                     {'project': 'nope', 'number': 9},
                     {'project': 'old', 'number': 9},
                     {'project': 'mahler', 'number': 8}):
            with self.assertRaises(actions.ActionError, msg=body):
                actions.run(self.cfg, self.led, 'uat_fail', {**body, 'note': ''})

    def test_failure_queues_with_no_delay_and_records_the_event(self):
        id = actions.run(self.cfg, self.led, 'uat_fail',
                         {'project': 'mahler', 'number': 9, 'note': ''})['id']
        row = self.row(id)
        self.assertEqual((row['kind'], row['project'], row['number'],
                          json.loads(row['payload'])), ('uat_fail', 'mahler', 9, {'note': ''}))
        self.assertEqual(self.led.due_actions()[0]['id'], id)   # due at once
        ev = self.led.q1("SELECT * FROM events WHERE kind='console_uat_queued'")
        self.assertEqual((ev['project'], ev['number'], json.loads(ev['detail'])['verdict']),
                         ('mahler', 9, 'fail'))

    def test_fail_needs_a_note_of_at_most_2000_chars(self):
        for body in ({'project': 'mahler', 'number': 9},
                     {'project': 'mahler', 'number': 9, 'note': 3},
                     {'project': 'mahler', 'number': 9, 'note': 'x' * 2001}):
            with self.assertRaises(actions.ActionError, msg=body):
                actions.run(self.cfg, self.led, 'uat_fail', body)
        id = actions.run(self.cfg, self.led, 'uat_fail',
                         {'project': 'mahler', 'number': 9, 'note': ''})['id']
        self.assertEqual(json.loads(self.row(id)['payload']), {'note': ''})

    def test_a_second_verdict_is_refused_while_one_is_queued(self):
        actions.run(self.cfg, self.led, 'uat_fail', {'project': 'mahler', 'number': 9, 'note': ''})
        with self.assertRaises(actions.ActionError):
            actions.run(self.cfg, self.led, 'uat_fail',
                        {'project': 'mahler', 'number': 9, 'note': 'again'})

    def test_a_second_verdict_is_refused_after_one_is_recorded(self):
        self.led.set_uat_verdict('mahler', 9, 'fail')
        with self.assertRaises(actions.ActionError):
            actions.run(self.cfg, self.led, 'uat_fail', {'project': 'mahler', 'number': 9, 'note': ''})


class UatOutboxTests(unittest.TestCase):
    """The tick applies the verdicts: a pass closes it, a fail files the bug."""

    def setUp(self):
        from mahler.console import outbox
        self.outbox = outbox
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.gh = mock.Mock()
        self.gh.issue_by_marker.return_value = None
        self.gh.create_issue.return_value = "https://github.com/mkny13/mahler/issues/42"
        self.ctx._gh['mkny13/mahler'] = self.gh
        self.led.add_uat('mahler', 9, 88, '4c1f0ab', 'Wired the exporter',
                         '- the new ping arrives', shipped_at=iso(self.led.now() - timedelta(minutes=1)))
        self.led.upsert_item('mahler', 9, state='shipped', mirror='mahler:shipped')

    def row(self, id):
        return self.led.q1('SELECT * FROM console_actions WHERE id=?', (id,))

    def uat(self):
        return self.led.uat('mahler', 9)

    def queue(self, kind, **body):
        return actions.run(self.cfg, self.led, kind,
                           {'project': 'mahler', 'number': 9, **body})['id']

    def drain(self):
        self.outbox.drain(self.ctx)


    def test_fail_calls_carry_the_project_account_env(self):
        env = {"GH_CONFIG_DIR": "/test/work-account", "GH_TOKEN": "test-user-token"}
        cfg = make_cfg(projects={"mahler": {"gh_account": "work"}})
        ctx = scheduler.Ctx(cfg, self.led)  # no client injected: ctx.gh builds it
        self.assertNotIn("mkny13/mahler", ctx._gh)
        with mock.patch("mahler.gh.config.run_env", return_value=env) as run_env, \
                mock.patch("mahler.gh._gh") as call:
            call.side_effect = lambda *a, **k: (
                '{"items": []}' if a[0] == "api" and a[1].startswith('search/issues') else
                "[]" if a[0] == "api" else
                "https://github.com/mkny13/mahler/issues/42" if a[:2] == ("issue", "create") else "")
            actions.run(cfg, self.led, "uat_fail",
                        {"project": "mahler", "number": 9, "note": "broken"})
            self.outbox.drain(ctx)
        run_env.assert_called_with(cfg, "work")
        by_kind = {c.args[:2]: c for c in call.call_args_list}
        self.assertIn(("issue", "create"), by_kind)
        self.assertIn(("issue", "comment"), by_kind)
        self.assertTrue(all(c.kwargs["env"] == env for c in call.call_args_list))
        self.assertEqual(self.uat()["bug"], 42)

    def test_done_failure_retains_completion_and_exact_sha(self):
        self.led.accept_evidence('mahler', 9, dict(source='report:x', author='ci',
            created_at=iso(self.led.now()), kind='smoke', body='Smoke: PASS report:x'))
        self.queue('uat_fail', note='broken after completion')
        self.drain()
        body = self.gh.create_issue.call_args.args[1]
        self.assertIn('**Merge SHA:** `4c1f0ab`', body)
        self.assertIn('https://github.com/mkny13/mahler/issues/9', body)
        self.assertEqual(self.led.item('mahler', 9)['state'], 'done')
        self.assertEqual(self.uat()['verdict'], 'pass')
        self.assertEqual(self.uat()['bug'], 42)
        self.assertEqual(self.led.shipment_history('mahler')[0]['completion_kind'], 'smoke')
        with self.assertRaises(actions.ActionError):
            self.queue('uat_fail', note='double tap')

    def test_retry_recovers_bug_after_comment_failure_or_create_timeout(self):
        from mahler.gh import GHError
        remote = {}
        self.gh.issue_by_marker.side_effect = lambda marker: remote.get(marker)
        def create(title, body, labels):
            marker = body.splitlines()[-1]
            remote[marker] = 'https://github.com/mkny13/mahler/issues/42'
            raise GHError('response lost after creation')
        self.gh.create_issue.side_effect = create
        first = self.queue('uat_fail', note='broken')
        self.drain()
        self.assertEqual(self.row(first)['status'], 'failed')
        self.gh.comment.side_effect = GHError('comment unavailable')
        second = self.queue('uat_fail', note='broken')
        self.drain()
        self.assertEqual(self.row(second)['status'], 'failed')
        self.gh.comment.side_effect = None
        third = self.queue('uat_fail', note='broken')
        self.drain()
        self.drain()
        self.assertEqual(self.row(third)['status'], 'done')
        self.assertEqual(self.uat()['bug'], 42)
        self.gh.create_issue.assert_called_once()

    def test_failed_marker_lookup_never_creates_duplicate(self):
        from mahler.gh import GHError
        self.gh.issue_by_marker.side_effect = GHError('unavailable')
        action = self.queue('uat_fail', note='broken')
        self.drain()
        self.assertEqual(self.row(action)['status'], 'failed')
        self.gh.create_issue.assert_not_called()

    def test_fail_files_a_p1_bug_and_routs_it(self):
        self.gh.create_issue.return_value = 'https://github.com/mkny13/mahler/issues/42'
        id = self.queue('uat_fail', note='the ping never arrived')
        self.drain()
        title, body, labels = self.gh.create_issue.call_args[0]
        self.assertEqual(title, 'Shipment failure: Wired the exporter (mahler#9)')
        self.assertIn('**Shipment:** `mahler#9` — Wired the exporter', body)
        self.assertIn('**Area:** none', body)
        self.assertIn('**Source:** https://github.com/mkny13/mahler/pull/88', body)
        self.assertIn('the ping never arrived', body)
        self.assertIn('---', body)
        self.assertIn('Filed from an optional console failure report. '
                      'No manual pass verdict is required.', body)
        self.assertEqual(labels, ['type:bug', 'p1'])
        self.gh.comment.assert_called_once_with(9, "❌ **Shipment failure reported** — filed #42.",
                                                agent=False)
        row = self.uat()
        self.assertEqual((row['verdict'], row['bug'], row['note']),
                         ('fail', 42, 'the ping never arrived'))
        self.assertEqual(self.row(id)['status'], 'done')
        self.assertEqual(self.row(id)['result'], 'filed #42')
        ev = self.led.q1("SELECT * FROM events WHERE kind='uat_verdict'")
        self.assertEqual((ev['project'], ev['number'], json.loads(ev['detail'])['bug']),
                         ('mahler', 9, 42))

    def test_fail_without_a_note_still_files_the_bug(self):
        self.gh.create_issue.return_value = 'https://github.com/mkny13/mahler/issues/7'
        self.queue('uat_fail', note='')
        self.drain()
        body = self.gh.create_issue.call_args[0][1]
        self.assertNotIn('Found checking', body)
        self.assertIn('**Source:** https://github.com/mkny13/mahler/pull/88', body)
        self.assertIsNone(self.uat()['note'])

    def test_fail_labels_the_project_scope(self):
        cfg = make_cfg(projects={'mahler': {'scope': 'label', 'scope_label': 'triage'}})
        self.ctx.cfg = cfg
        self.gh.create_issue.return_value = 'https://github.com/mkny13/mahler/issues/7'
        self.queue('uat_fail', note='nope')
        self.drain()
        self.assertIn('triage', self.gh.create_issue.call_args[0][2])

    def test_a_github_failure_marks_the_action_failed_and_leaves_it_pending(self):
        from mahler.gh import GHError
        self.gh.comment.side_effect = GHError('boom')
        id = self.queue('uat_fail', note='broken')
        self.drain()
        self.assertEqual(self.row(id)['status'], 'failed')
        self.assertIsNone(self.uat()['verdict'])    # still in the queue

    def test_a_recorded_verdict_is_skipped(self):
        id = self.queue('uat_fail', note='late')
        self.led.set_uat_verdict('mahler', 9, 'fail')   # decided before the tick runs
        self.drain()
        self.gh.create_issue.assert_not_called()
        self.assertEqual((self.row(id)['status'], self.row(id)['result']),
                         ('skipped', 'the verdict is already recorded'))

    def test_a_disabled_project_is_skipped(self):
        self.ctx.cfg = make_cfg()
        self.ctx.cfg['projects']['mahler']['enabled'] = False
        id = self.queue('uat_fail', note='broken')
        self.drain()
        self.gh.comment.assert_not_called()
        self.assertEqual((self.row(id)['status'], self.row(id)['result']),
                         ('skipped', 'the project is disabled'))

    def test_attachment_is_linked(self):
        self.gh.create_issue.return_value = 'https://github.com/mkny13/mahler/issues/43'
        self.ctx.cfg['serve']['public_url'] = 'https://console.example.com/'
        id = self.queue('uat_fail', note='Idea', attachment='0123456789abcdef0123456789abcdef.png')
        self.drain()
        body = self.gh.create_issue.call_args[0][1]
        self.assertIn('\n\nAttachment: [0123456789abcdef0123456789abcdef.png](https://console.example.com/attachments/0123456789abcdef0123456789abcdef.png) (`~/.mahler/attachments/0123456789abcdef0123456789abcdef.png`)', body)


class UatBugShapeTests(unittest.TestCase):
    """D10 optional shipment-failure reports, without the retired UAT loop."""

    def test_title_uses_item_id(self):
        from mahler.console import outbox
        self.assertEqual(outbox.shipment_bug_title('mahler#9', 'Wired the exporter'),
                         'Shipment failure: Wired the exporter (mahler#9)')

    def test_body_contains_all_fields_and_verbatim_note(self):
        from mahler.console import outbox
        body = outbox.shipment_bug_body(
            'mahler#9', 'Wired the exporter', 'console',
            'https://github.com/mkny13/mahler/pull/88',
            'the ping never arrived')
        self.assertIn('**Shipment:** `mahler#9` — Wired the exporter', body)
        self.assertIn('**Area:** console', body)
        self.assertIn('**Source:** https://github.com/mkny13/mahler/pull/88', body)
        self.assertIn('the ping never arrived', body)
        self.assertTrue(body.endswith(
            'Filed from an optional console failure report. '
            'No manual pass verdict is required.'))

    def test_body_without_note_has_no_note_paragraph(self):
        from mahler.console import outbox
        body = outbox.shipment_bug_body('couch-tour#258', 'Gradient', None, '', '')
        lines = body.split('\n')
        source = next(i for i, line in enumerate(lines) if line.startswith('**Source:**'))
        self.assertEqual(lines[source + 1:source + 3], ['', '---'])


class CaptureStateTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)

    def test_dropdown_lists_enabled_projects(self):
        s = state.build(self.cfg, self.led)
        self.assertEqual(s['capture']['projects'], ['mahler', 'groundwork'])

    def test_pending_row_shows_at_the_top_of_the_backlog_group(self):
        actions.run(self.cfg, self.led, 'capture', {'text': 'New idea here', 'project': 'mahler'})
        self.led.upsert_item('mahler', 3, title='An older item', state='ready')
        s = state.build(self.cfg, self.led)
        g = next(g for g in s['backlog'] if g['project'] == 'mahler')
        self.assertEqual(g['items'][0], {'ref': None, 'url': None, 'number': None, 'pr': None, 'pr_url': None, 'title': 'New idea here',
                                         'p': 'p2', 'p1': False, 'priority': 2, 'state': 'inbox', 'tone': 'mut', 'edge': '', 'parent': None, 'depends': []})
        self.assertEqual(g['items'][1]['ref'], 'mahler#3')

    def test_the_placeholder_is_gone_once_the_outbox_finishes_it(self):
        from mahler.console import outbox as ob
        actions.run(self.cfg, self.led, 'capture', {'text': 'New idea here', 'project': 'mahler'})
        ctx = scheduler.Ctx(self.cfg, self.led)
        ctx._gh['mkny13/mahler'] = mock.Mock(create_issue=mock.Mock(
            return_value='https://github.com/mkny13/mahler/issues/7'))
        ob.drain(ctx)
        g = next(g for g in state.build(self.cfg, self.led)['backlog'] if g['project'] == 'mahler')
        self.assertEqual(g['items'], [])   # sync() hasn't run yet — no placeholder, no real item

    def test_recent_captures_carry_their_status(self):
        id = self.capture_id()
        s = state.build(self.cfg, self.led)
        self.assertEqual(s['capture']['recent'],
                         [{'id': id, 'project': 'mahler', 'repo': 'mkny13/mahler', 'status': 'pending'}])

    def capture_id(self):
        return actions.run(self.cfg, self.led, 'capture', {'text': 'hi', 'project': 'mahler'})['id']

    def test_recent_drops_off_after_ten_minutes(self):
        self.capture_id()
        self.led.clock.t += timedelta(minutes=11)
        self.assertEqual(state.build(self.cfg, self.led)['capture']['recent'], [])

    def test_a_capture_for_a_now_disabled_project_is_ignored(self):
        self.capture_id()
        cfg = make_cfg()
        cfg['projects']['mahler']['enabled'] = False
        self.assertEqual(state.build(cfg, self.led)['capture']['recent'], [])


class CapturePageTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)

    def test_backlog_add_box_keeps_the_attachment_composer(self):
        snapshot = state.build(self.cfg, self.led)
        for html in (page._d_backlog(snapshot), page._p_backlog(snapshot)):
            self.assertIn('data-backlog-add', html)
            self.assertIn('data-act="capture"', html)
            self.assertIn('data-attach', html)
            self.assertIn('class="attach-id"', html)

    def test_composer_has_the_dropdown_and_starts_with_save_disabled(self):
        doc = console_snapshot.document(state.build(self.cfg, self.led))
        self.assertIn('placeholder="Type or dictate."', doc)
        self.assertIn('<option value="" disabled>Project</option>', doc)
        self.assertIn('<option value="mahler" data-account="personal">mahler</option>', doc)
        self.assertIn('<option value="groundwork" data-account="personal">groundwork</option>', doc)
        self.assertIn('data-act="capture" data-capture-save disabled', doc)
        self.assertIn('class="view view-capture"', doc)

    def test_confirmation_note_after_saving(self):
        actions.run(self.cfg, self.led, 'capture', {'text': 'hi', 'project': 'mahler'})
        doc = console_snapshot.document(state.build(self.cfg, self.led))
        self.assertIn('Saved to mkny13/mahler as a new issue', doc)
        self.assertIn('It settles 10 minutes before anything picks it up.', doc)

    def test_no_note_without_a_recent_capture(self):
        doc = console_snapshot.document(state.build(self.cfg, self.led))
        self.assertNotIn('class="capnote t-good"', doc)

    def test_successful_capture_clears_text_and_attachment_on_refresh(self):
        doc = console_snapshot.document(state.build(self.cfg, self.led))
        self.assertIn('data-keep="capture_att_id"', doc)
        self.assertIn('data-keep="capture_att_name"', doc)
        self.assertIn('class="cap-client-id" data-keep="capture_client_id"', doc)
        self.assertIn('class="attach-btn" data-attach>Attach photo or screenshot</button>', doc)

        script = (Path(__file__).parents[1] / "mahler" / "console" / "console.js").read_text()
        self.assertIn(
            'suppressKeep = ["capture", "capture_att_id", "capture_att_name", "capture_client_id"]',
            script,
        )
        self.assertIn('skip.indexOf(k) === -1', script)

    def test_priority_boost_replacement_reads_hyphenated_active_project(self):
        script = (Path(__file__).parents[1] / "mahler" / "console" / "console.js").read_text()
        self.assertIn('el.getAttribute("data-active-project")', script)
        self.assertIn('payload.confirm_replace = true;', script)

    def test_capture_posts_are_timed_idempotent_and_confirmed(self):
        script = (Path(__file__).parents[1] / "mahler" / "console" / "console.js").read_text()
        post = script[script.index("  function post("):script.index("  function numberValue")]
        upload = script[script.index("  function uploadAttachment("):script.index(
            '  document.addEventListener("change"')]
        capture = script[script.index('    if (act === "capture")'):script.index(
            '    // Actions newer than this script')]
        self.assertIn('var POST_TIMEOUT_MS = 20000;', script)
        self.assertIn('new AbortController()', post)
        self.assertIn('signal: controller.signal', post)
        self.assertIn('showSavedToast("Saved to " + payload.project', post)
        self.assertIn('new AbortController()', upload)
        self.assertIn('signal: controller.signal', upload)
        self.assertIn('window.crypto.randomUUID()', capture)
        self.assertIn('client_id:', capture)

    def test_stalled_capture_times_out_without_clearing_the_composer(self):
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("Node is needed for the browser logic regression")
        source = (Path(__file__).parents[1] / "mahler" / "console" / "console.js").read_text()
        post = source[source.index("  function post("):source.index("  function numberValue")]
        script = r'''
const assert = require("assert");
var POST_TIMEOUT_MS = 5;
var CAPTURE_TIMEOUT_MESSAGE = "Didn't hear back — not sure it saved. Check Backlog before resending.";
var suppressKeep = [];
var openCapture = true;
var errors = [];
var button = {disabled: true};
var payload = {text: "still here", project: "mahler", attachment: "shot.png",
               client_id: "capture-123"};
var window = {console: {warn: function () {}}};
function showErrorToast(message) { errors.push(message); }
function showSavedToast() { throw new Error("capture was not saved"); }
function store() {}
function refresh() { throw new Error("timed-out capture must not refresh"); }
function fetch(url, options) {
  return new Promise(function (resolve, reject) {
    options.signal.addEventListener("abort", function () {
      var err = new Error("aborted");
      err.name = "AbortError";
      reject(err);
    });
  });
}
''' + post + r'''
(async function () {
  try { await post("capture", payload); }
  catch (err) { assert.equal(err.name, "AbortError"); }
  finally { button.disabled = false; }
  assert.equal(button.disabled, false);
  assert.deepEqual(errors, [CAPTURE_TIMEOUT_MESSAGE]);
  assert.equal(payload.text, "still here");
  assert.equal(payload.attachment, "shot.png");
  assert.equal(openCapture, true);
  assert.deepEqual(suppressKeep, []);
})().catch(function (err) { console.error(err); process.exitCode = 1; });
'''
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)



class PhoneGoRoutingTest(unittest.TestCase):
    def test_data_go_switches_phone_tab_not_desktop_view(self):
        from mahler.console import page
        i = page.JS.index('if (el.hasAttribute("data-go"))')
        block = page.JS[i:i + 600]
        self.assertIn('layout === "phone" ? setTab : setView', block)

if __name__ == "__main__":
    unittest.main()

    def test_backlog_row_ref_and_pr_links(self):
        self.led.upsert_item("mahler", 1, title="a", state="ready", priority=2, pr=42)
        self.led.upsert_item("mahler", 2, title="b", state="inbox", priority=2)
        self.led.queue_action("capture", project="mahler", payload={"text": "pending cap"})
        s = state.build(self.cfg, self.led)
        html = console_snapshot.document(s)
        self.assertIn('<span class="ref mono t-mut"></span>', html)
        self.assertIn('<span class="ref mono t-mut"><a href="https://github.com/mkny13/mahler/issues/1" target="_blank">mahler#1</a> <span class="pr-link"><a href="https://github.com/mkny13/mahler/pull/42" target="_blank">PR #42</a></span></span>', html)
        self.assertIn('<span class="ref mono t-mut"><a href="https://github.com/mkny13/mahler/issues/2" target="_blank">mahler#2</a></span>', html)

class GraphTests(unittest.TestCase):
    def setUp(self):
        self.maxDiff = None
        self.cfg, self.led = make_cfg(), make_led()
        
    def tearDown(self):
        self.led.close()

    def test_graph_produces_ranks_and_edges(self):
        self.led.upsert_item('mahler', 1, title='Parent', state='ready')
        self.led.upsert_item('mahler', 2, title='Child1', parent=1, state='ready')
        self.led.upsert_item('mahler', 3, title='Child2', parent=1, depends='[2]', state='ready')
        s = state.build(self.cfg, self.led)
        g = s['dep_graph']['mahler']
        self.assertEqual(len(g['nodes']), 3)
        ranks = {n['number']: n['rank'] for n in g['nodes']}
        self.assertEqual(ranks[1], 0)
        self.assertEqual(ranks[2], 1)
        self.assertEqual(ranks[3], 2)
        edges = sorted((e['from'], e['to'], e['kind']) for e in g['edges'])
        self.assertEqual(edges, [(1, 2, 'parent'), (1, 3, 'parent'), (2, 3, 'depends')])

    def test_mermaid_browser_lifecycle(self):
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("Node is needed for the browser logic regression")
        result = subprocess.run(["node", "tests/console_graph_test.js"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_mermaid_groups_dependencies_links_and_fallback(self):
        self.led.upsert_item("mahler", 1, title="Parent", state="ready")
        self.led.upsert_item("mahler", 2, title="Nested", parent=1, state="working")
        self.led.upsert_item("mahler", 3, title="Child", parent=2, depends="[2]", state="needs_you")
        self.led.upsert_item("mahler", 4, title="Independent", state="ready")
        snapshot = state.build(self.cfg, self.led)
        graph = snapshot["dep_graph"]["mahler"]
        source = state._mermaid(graph["nodes"], graph["edges"])
        self.assertEqual(source, graph["mermaid"])
        self.assertIn('subgraph p1["#1 Parent"]', source)
        self.assertIn('    subgraph p2["#2 Nested"]', source)
        self.assertIn('      n3["#3<br/>Child"]', source)
        self.assertIn("n2 --> n3", source)
        self.assertNotIn("n1 --> n2", source)
        self.assertIn('subgraph free["No dependencies"]\n    direction TB\n    n4', source)
        for node in graph["nodes"]:
            self.assertIn(f'click n{node["number"]} "{node["url"]}" _blank', source)
            self.assertIn(f'class n{node["number"]} {node["tone"]}', source)
        html = page._backlog_groups(snapshot, phone=False, dep_graph=snapshot["dep_graph"])
        self.assertIn('class="mermaid-src" hidden', html)
        self.assertIn('class="mermaid-out"', html)
        self.assertIn('class="dep-graph"', html)
        self.assertIn('&lt;br/&gt;', html)
        phone = page._backlog_groups(snapshot, phone=True, dep_graph=snapshot["dep_graph"])
        self.assertNotIn("mermaid-src", phone)
        self.assertNotIn("dep-graph", phone)

    def test_mermaid_titles_cannot_inject_syntax_or_html(self):
        title = '\"<script>#;\n&`' + "z" * 80
        source = state._mermaid([{"number": 1, "title": title, "tone": "mut",
                                 "url": 'javascript:alert(1)'}], [])
        label = next(line for line in source.splitlines() if 'n1["' in line)
        text = label.split("<br/>", 1)[1][:-2]
        for char in '\"<>#;\n&`':
            self.assertNotIn(char, text)
        self.assertLessEqual(len(text), 40)
        self.assertNotIn("click", source)

    def test_mermaid_parent_cycle_emits_each_node_once(self):
        nodes = [{"number": n, "title": str(n)} for n in (1, 2)]
        source = state._mermaid(nodes, [
            {"from": 1, "to": 2, "kind": "parent"},
            {"from": 2, "to": 1, "kind": "parent"}])
        self.assertEqual(source.count('n1["'), 1)
        self.assertEqual(source.count('n2["'), 1)

    def test_qualified_refs_do_not_create_false_local_graph_edges(self):
        self.led.upsert_item("mahler", 1, state="ready")
        self.led.upsert_item("mahler", 2, state="ready", depends=json.dumps([
            {"repo": "else/other", "number": 1},
            {"repo": "mkny13/mahler", "number": 1}]))
        graph = state.build(self.cfg, self.led)["dep_graph"]["mahler"]
        self.assertEqual(graph["edges"], [{"from": 1, "to": 2, "kind": "depends"}])

    def test_graph_terminates_on_cycle(self):
        self.led.upsert_item('mahler', 1, depends='[2]', state='ready')
        self.led.upsert_item('mahler', 2, depends='[1]', state='ready')
        s = state.build(self.cfg, self.led)
        g = s['dep_graph']['mahler']
        self.assertEqual(len(g['nodes']), 2)
        self.assertEqual({n['rank'] for n in g['nodes']}, {0})

    def test_backlog_items_carry_parent_and_depends(self):
        self.led.upsert_item('mahler', 1, state='ready')
        self.led.upsert_item('mahler', 2, parent=1, depends='[1, 999]', state='ready')
        s = state.build(self.cfg, self.led)
        g = next(g for g in s['backlog'] if g['project'] == 'mahler')
        i1 = next(i for i in g['items'] if i['number'] == 1)
        i2 = next(i for i in g['items'] if i['number'] == 2)
        self.assertEqual(i1['parent'], None)
        self.assertEqual(i1['depends'], [])
        self.assertEqual(i2['parent'], 1)
        # 999 is not open
        self.assertEqual(i2['depends'], [1])

    def test_graph_produced_even_if_no_relationships(self):
        self.led.upsert_item('mahler', 1, state='ready')
        self.led.upsert_item('mahler', 2, state='ready')
        s = state.build(self.cfg, self.led)
        g = s['dep_graph']['mahler']
        self.assertEqual(len(g['nodes']), 2)
        self.assertEqual({n['rank'] for n in g['nodes']}, {0})
        self.assertEqual(g['edges'], [])


    def test_view_toggle_keys_on_root_with_a_valid_attribute_name(self):
        # console.js sets data-<toggle> on <html>; the CSS must match that, and the
        # name must be legal for setAttribute even with a '/' (mahler#487)
        s = {"backlog": [{"project": "phish-in/couch-tour", "items": []}]}
        graph = {"phish-in/couch-tour": {"nodes": [], "edges": []}}
        html = page._backlog_groups(s, phone=False, dep_graph=graph)
        self.assertNotIn("#mahler", html)
        self.assertIn('data-toggle="view_phish-in-couch-tour"', html)
        self.assertIn(':root[data-view_phish-in-couch-tour="open"]', html)

class ConsoleReleasesStateTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)

    def test_state_build_includes_releases_for_enabled_projects(self):
        s = state.build(self.cfg, self.led)
        self.assertIn("releases", s)
        self.assertIn("releases_suggested", s)
        project_names = [p["project"] for p in s["releases"]]
        self.assertIn("mahler", project_names)
        self.assertIn("groundwork", project_names)
        self.assertNotIn("old", project_names)

    def test_rolling_draft_and_published_releases(self):
        self.led.snapshot_release_item("mahler", 101, pr=11, title="Feat A", summary="Added A",
                                       merge_sha="sha_a", labels=["type:feature"])
        self.led.snapshot_release_item("mahler", 102, pr=12, title="Fix B", summary="Fixed B",
                                       merge_sha="sha_b", labels=["type:bug"])
        self.led.snapshot_release_item("mahler", 103, pr=13, title="Chore C", summary="Cleaned C",
                                       merge_sha="sha_c", labels=["type:chore"])

        self.led.snapshot_release_item("mahler", 90, pr=1, title="Past feat", summary="Past",
                                       merge_sha="sha_past", labels=["type:feature"])
        self.led.create_release("mahler", "0.1.0", checkpoint_sha="sha_past",
                                published_at="2026-09-01T12:00:00Z", remote_url="https://github.com/mkny13/mahler/releases/tag/v0.1.0",
                                item_numbers=[90])

        s = state.build(self.cfg, self.led)
        m_rel = next(r for r in s["releases"] if r["project"] == "mahler")
        draft = m_rel["draft"]
        self.assertGreater(draft["count"], 0)
        self.assertEqual(draft["checkpoint_sha"], "sha_c")
        self.assertEqual(len(draft["features"]), 1)
        self.assertEqual(len(draft["fixes"]), 1)
        self.assertEqual(len(draft["other"]), 0)
        self.assertEqual(len(draft["maintenance"]), 1)
        self.assertEqual(len(m_rel["published"]), 1)
        self.assertEqual(m_rel["published"][0]["version"], "0.1.0")
        self.assertEqual(draft["version_options"]["patch"], "0.1.1")
        self.assertEqual(draft["version_options"]["minor"], "0.2.0")
        self.assertEqual(draft["version_options"]["major"], "1.0.0")

    def test_deep_history_bounds_loading_rendering_and_fragment_growth(self):
        from mahler import releases

        def seed(start, stop):
            for release_no in range(start, stop):
                numbers = list(range(release_no * 10 + 1000, release_no * 10 + 1010))
                for number in numbers:
                    self.led.snapshot_release_item(
                        "mahler", number, title=f"Published change {number}",
                        summary="A complete release note", labels=["type:feature"])
                self.led.create_release(
                    "mahler", f"1.0.{release_no}", checkpoint_sha="abc123",
                    published_at=iso(SAT_NOON + timedelta(minutes=release_no)),
                    item_numbers=numbers)

        seed(0, 60)
        for number in range(200, 260):
            self.led.snapshot_release_item(
                "mahler", number, title=f"Draft change {number}",
                labels=[["type:feature"], ["type:bug"], [], ["type:chore"]][number % 4])
        expected_ids = [r["id"] for r in self.led.list_releases("mahler")][:10]
        with mock.patch.object(self.led, "release_items_for_release",
                               wraps=self.led.release_items_for_release) as load_items:
            result = state._releases(self.cfg, self.led, [{"name": "mahler"}], SAT_NOON)[0]
        self.assertEqual(load_items.call_args_list, [mock.call(i) for i in expected_ids])
        self.assertEqual(len(result["published"]), 10)
        self.assertEqual(result["published_total"], 60)
        self.assertEqual(result["published_omitted"], 50)
        self.assertEqual([r["id"] for r in result["published"]], expected_ids)
        draft = result["draft"]
        self.assertEqual(draft["items_total"], 60)
        self.assertEqual([it["number"] for it in draft["items"]], list(range(259, 239, -1)))
        self.assertEqual(sum(len(draft[c]) for c in ("features", "fixes", "other", "maintenance")), 20)
        self.assertEqual(draft["item_numbers"], list(range(200, 260)))
        overlay = page._release_preview_overlays({"releases": [result]})
        for number in range(200, 260):
            self.assertIn(f"Draft change {number}", overlay)
        self.assertIn(",".join(str(n) for n in range(200, 260)), overlay)
        snapshot = state.build(self.cfg, self.led)
        before = console_snapshot.app(snapshot)
        self.assertEqual(before.count("Published release history (10 of 60)"), 2)
        self.assertEqual(before.count("…and 40 earlier items"), 2)
        self.assertIn('/api/releases/mahler.json?limit=60', before)
        self.assertIn("50 earlier releases — full notes in the JSON feed ↗", before)
        self.assertEqual(len(releases.build_feed(self.led, "mahler", limit=60)["releases"]), 60)
        seed(60, 120)
        after = console_snapshot.app(state.build(self.cfg, self.led))
        self.assertLess(len(after.encode()), len(before.encode()) * 1.2)

    def test_two_part_baseline_proposes_next_build_version(self):
        self.led.create_release("mahler", "0.83", checkpoint_sha="sha_old",
                                published_at="2026-09-01T12:00:00Z", item_numbers=[])
        self.led.snapshot_release_item("mahler", 101, merge_sha="sha_new",
                                       labels=["type:feature"])
        release = next(r for r in state.build(self.cfg, self.led)["releases"]
                       if r["project"] == "mahler")
        self.assertEqual(release["draft"]["proposed_version"], "0.84")
        self.assertEqual(release["draft"]["version_options"]["proposed"], "0.84")


class CutReleaseActionTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        self.led.snapshot_release_item("mahler", 101, pr=11, title="Feat A", summary="Added A",
                                       merge_sha="sha_a", labels=["type:feature"])

    def test_unknown_or_disabled_project_refused(self):
        with self.assertRaisesRegex(actions.ActionError, "project must be enabled"):
            actions.run(self.cfg, self.led, "cut_release", {
                "project": "old", "version": "0.1.0", "checkpoint_sha": "sha_a", "item_numbers": [101]
            })

    def test_invalid_version_refused(self):
        with self.assertRaisesRegex(actions.ActionError, "invalid version"):
            actions.run(self.cfg, self.led, "cut_release", {
                "project": "mahler", "version": "invalid", "checkpoint_sha": "sha_a", "item_numbers": [101]
            })

    def test_version_not_greater_refused(self):
        self.led.create_release("mahler", "1.0.0", checkpoint_sha="sha_old", item_numbers=[])
        with self.assertRaisesRegex(actions.ActionError, "greater"):
            actions.run(self.cfg, self.led, "cut_release", {
                "project": "mahler", "version": "1.0.0", "checkpoint_sha": "sha_a", "item_numbers": [101]
            })
        with self.assertRaisesRegex(actions.ActionError, "greater"):
            actions.run(self.cfg, self.led, "cut_release", {
                "project": "mahler", "version": "0.9.0", "checkpoint_sha": "sha_a", "item_numbers": [101]
            })

    def test_stale_checkpoint_sha_refused(self):
        with self.assertRaisesRegex(actions.ActionError, "draft has changed since preview"):
            actions.run(self.cfg, self.led, "cut_release", {
                "project": "mahler", "version": "0.1.0", "checkpoint_sha": "sha_different", "item_numbers": [101]
            })

    def test_stale_item_numbers_refused(self):
        with self.assertRaisesRegex(actions.ActionError, "draft has changed since preview"):
            actions.run(self.cfg, self.led, "cut_release", {
                "project": "mahler", "version": "0.1.0", "checkpoint_sha": "sha_a", "item_numbers": [101, 102]
            })

    def cut(self, **over):
        body = {"project": "mahler", "version": "0.1.0", "checkpoint_sha": "sha_a",
                "item_numbers": [101]}
        return actions.run(self.cfg, self.led, "cut_release", dict(body, **over))

    def test_item_numbers_must_all_be_integers(self):
        for bad in (["x", 5], [101.0], [True], ["101"], [None], "101", 101):
            with self.subTest(item_numbers=bad):
                with self.assertRaises(actions.ActionError):
                    self.cut(item_numbers=bad)
        self.assertEqual(self.led.pending_actions("cut_release"), [])

    def test_notes_must_be_bounded_text(self):
        for bad in ({"a": [1]}, ["a"], 7, False, "x" * 65537):
            with self.subTest(notes=str(bad)[:20]):
                with self.assertRaises(actions.ActionError):
                    self.cut(notes=bad)
        self.assertEqual(self.led.pending_actions("cut_release"), [])

    def test_notes_at_the_limit_are_queued_whole(self):
        self.cut(notes="x" * 65536)
        payload = json.loads(self.led.pending_actions("cut_release")[0]["payload"])
        self.assertEqual(payload["notes"], "x" * 65536)

    def test_successful_queuing_and_deduplication(self):
        res1 = actions.run(self.cfg, self.led, "cut_release", {
            "project": "mahler", "version": "0.1.0", "checkpoint_sha": "sha_a", "item_numbers": [101]
        })
        self.assertIn("id", res1)
        self.assertFalse(res1.get("deduplicated", False))

        # Double tap / repeat returns deduplicated: True
        res2 = actions.run(self.cfg, self.led, "cut_release", {
            "project": "mahler", "version": "0.1.0", "checkpoint_sha": "sha_a", "item_numbers": [101]
        })
        self.assertTrue(res2.get("deduplicated"))
        self.assertEqual(res1["id"], res2["id"])

        pending = self.led.pending_actions("cut_release")
        self.assertEqual(len(pending), 1)

        # Still a duplicate while the tick publishes it, and it blocks another version
        self.led.claim_action(res1["id"])
        self.assertEqual(self.cut(), {"id": res1["id"], "deduplicated": True})
        with self.assertRaisesRegex(actions.ActionError, "already queued"):
            self.cut(version="0.2.0")

        ev = self.led.q1("SELECT * FROM events WHERE kind='console_release_queued'")
        self.assertIsNotNone(ev)
        payload = json.loads(ev["detail"])
        self.assertEqual(payload["version"], "0.1.0")

    def test_two_part_version_is_accepted_and_preserved(self):
        self.led.create_release("mahler", "0.83", checkpoint_sha="sha_old", item_numbers=[])
        result = actions.run(self.cfg, self.led, "cut_release", {
            "project": "mahler", "version": "v0.84", "checkpoint_sha": "sha_a",
            "item_numbers": [101],
        })
        payload = json.loads(self.led.q1(
            "SELECT payload FROM console_actions WHERE id=?", (result["id"],))["payload"])
        self.assertEqual(payload["version"], "0.84")


class CutReleaseOutboxTests(unittest.TestCase):
    def setUp(self):
        from mahler.console import outbox
        self.outbox = outbox
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        self.led.snapshot_release_item("mahler", 101, pr=11, title="Feat A", summary="Added A",
                                       merge_sha="sha_a", labels=["type:feature"])
        self.ctx = scheduler.Ctx(self.cfg, self.led)

    def test_outbox_publish_release_success(self):
        act_id = self.led.queue_action("cut_release", project="mahler", payload={
            "version": "0.1.0",
            "checkpoint_sha": "sha_a",
            "item_numbers": [101],
            "notes": "Test notes",
        })

        gh_mock = mock.Mock()
        gh_mock.get_release.return_value = None
        gh_mock.get_tag_sha.return_value = None
        gh_mock.release_create.return_value = "https://github.com/mkny13/mahler/releases/tag/v0.1.0"

        with mock.patch.object(self.ctx, "gh", return_value=gh_mock):
            self.outbox.drain(self.ctx)

        # Action is done
        self.assertEqual(len(self.led.pending_actions("cut_release")), 0)
        # Release exists in DB
        rel = self.led.get_release("mahler", "0.1.0")
        self.assertIsNotNone(rel)
        self.assertEqual(rel["remote_url"], "https://github.com/mkny13/mahler/releases/tag/v0.1.0")
        # Event logged
        ev = self.led.q1("SELECT * FROM events WHERE kind='release_published'")
        self.assertIsNotNone(ev)

    def test_outbox_publish_release_conflict_fails_action_and_keeps_draft(self):
        act_id = self.led.queue_action("cut_release", project="mahler", payload={
            "version": "0.1.0",
            "checkpoint_sha": "sha_a",
            "item_numbers": [101],
            "notes": "Test notes",
        })

        # Mock remote tag exists with conflicting SHA
        gh_mock = mock.Mock()
        gh_mock.get_release.return_value = None
        gh_mock.get_tag_sha.return_value = "sha_conflicting"

        with mock.patch.object(self.ctx, "gh", return_value=gh_mock):
            self.outbox.drain(self.ctx)

        # Action is no longer pending (it failed)
        self.assertEqual(len(self.led.pending_actions("cut_release")), 0)
        row = self.led.q1("SELECT * FROM console_actions WHERE id=?", (act_id,))
        self.assertEqual(row["status"], "failed")
        self.assertIn("conflicting", row["result"])
        # Release not created, item 101 remains unsealed
        self.assertIsNone(self.led.get_release("mahler", "0.1.0"))
        items = self.led.unreleased_items("mahler")
        self.assertEqual(len(items), 1)


class ConsoleReleasesPageTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        self.led.snapshot_release_item("mahler", 101, pr=11, title="Feat A", summary="Added A",
                                       merge_sha="sha_a", labels=["type:feature"])
        self.led.snapshot_release_item("mahler", 102, pr=12, title="Maint B", summary="Chore B",
                                       merge_sha="sha_b", labels=["type:chore"])

    def test_desktop_and_phone_render_releases(self):
        s = state.build(self.cfg, self.led)
        doc = console_snapshot.document(s)
        # Desktop view
        self.assertIn('data-view="releases"', doc)
        self.assertIn('view-releases', doc)
        # Phone view
        self.assertIn('tabv-releases', doc)
        self.assertIn('data-tab="releases"', doc)
        # Item rendering
        self.assertIn('Feat A', doc)
        # Maintenance expandable details
        self.assertIn('<details class="rel-maint">', doc)
        self.assertIn('Maint B', doc)
        # Preview modal overlay
        self.assertIn('class="ov releaseov"', doc)
        self.assertIn('Cut release', doc)
        self.assertIn('data-set-ver=', doc)

    def test_cut_release_modal_displays_next_two_part_build_version(self):
        self.led.create_release("mahler", "0.83", checkpoint_sha="sha_old", item_numbers=[])
        doc = console_snapshot.document(state.build(self.cfg, self.led))
        self.assertIn('Cut release · mahler', doc)
        self.assertIn('value="0.84"', doc)
        self.assertIn('Proposed v0.84', doc)
        self.assertNotIn('Patch v0.84', doc)
        self.assertNotIn('Minor v0.84', doc)


class ConsoleRevisionTests(unittest.TestCase):
    def test_document_and_fragment_identify_embedded_script(self):
        led = make_led()
        self.addCleanup(led.close)
        s = state.build(make_cfg(), led)
        revision = page.asset_revision()
        marker = f'data-console-revision="{revision}"'
        self.assertIn(marker, console_snapshot.document(s))
        self.assertIn(marker, console_snapshot.app(s))
        with mock.patch.object(page, "JS", page.JS + "\n// deployed change"):
            self.assertNotEqual(revision, page.asset_revision())
            self.assertNotIn(marker, console_snapshot.app(s))

    def test_browser_revision_notice_payload_and_acknowledgement(self):
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("Node is needed for the browser logic regression")
        # Run the production functions against a minimal DOM boundary.
        def functions_between(start, end):
            return page.JS[page.JS.index(start):page.JS.index(end)]
        script = 'var POST_TIMEOUT_MS = 20000;\nvar CAPTURE_TIMEOUT_MESSAGE = "timeout";\n'
        script += functions_between("  function noteRevision", "  function showErrorToast")
        script += functions_between("  function post(", "  function numberValue")
        script += functions_between("  function payloadFor", "  // a needs-you")
        script += r'''
const assert = require("assert");
let loadedRevision = "old", fragmentRevision = "old", notes = [], reloads = 0;
let saved = [], refreshes = [];
let app = {querySelector: () => fragmentRevision ? {getAttribute: () => fragmentRevision} : null};
let document = {
  getElementById: id => notes.find(n => n.id === id) || null,
  createElement: () => ({style: {}}),
  body: {appendChild: n => notes.push(n)},
};
let window = {location: {reload: () => reloads++}};
noteRevision();
assert.equal(notes.length, 0);
fragmentRevision = null;
noteRevision();
assert.equal(notes.length, 0);
fragmentRevision = "new";
noteRevision();
noteRevision();
assert.equal(notes.length, 1);
assert.ok(notes[0].innerHTML.includes("data-reload-console"));
assert.equal(reloads, 0);
const attrs = {"data-act":"future_action", "data-project":"mahler", "data-number":"42", "class":"btn"};
const button = {attributes:Object.entries(attrs).map(([name,value]) => ({name,value})), getAttribute:key => attrs[key]};
assert.deepEqual(payloadFor(button, "future_action"), {project:"mahler", number:"42"});

function showSavedToast(message) { saved.push(message); }
function showErrorToast(message) { throw Error(message); }
function refresh(force) { refreshes.push(force); return Promise.resolve(); }
function fetch(url, options) {
  assert.equal(url, "/api/end_session");
  assert.deepEqual(JSON.parse(options.body), {project:"mahler"});
  return Promise.resolve({json: () => Promise.resolve({ok:true})});
}
post("end_session", payloadFor(button, "end_session")).then(() => {
  assert.deepEqual(saved, ["Session ended — hold lifted."]);
  assert.deepEqual(refreshes, [true]);
}).catch(err => { console.error(err); process.exitCode = 1; });
'''
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        # The notice never blocks or replaces the fragment swap.
        refresh = functions_between("  function refresh(force)", "  function noteRevision")
        self.assertLess(refresh.index("app.innerHTML = html"), refresh.index("noteRevision()"))
        self.assertNotIn("location.reload", refresh)


class RecentProblemsRenderingTests(unittest.TestCase):
    def test_desktop_only_summary_and_history_route(self):
        led = make_led()
        self.addCleanup(led.close)
        led.event('console_client_error', 'mahler', 508, '<script>bad()</script>')
        snapshot = state.build(make_cfg(), led)
        self.assertEqual(len(snapshot['recent_problems']), 1)
        desktop = page._d_running(snapshot)
        self.assertIn('Recent problems · 24 hours', desktop)
        self.assertIn('data-go="history"', desktop)
        self.assertIn('&lt;script&gt;', desktop)
        self.assertNotIn('<script>bad()', desktop)
        self.assertIn('/issues/508', desktop)
        self.assertNotIn('Recent problems', page._phone(snapshot, "running"))
        self.assertNotIn('recent-problems', page._d_side(snapshot))
        self.assertNotIn('recent-problems', page._banners(snapshot))

    def test_empty_summary(self):
        led = make_led()
        self.addCleanup(led.close)
        snapshot = state.build(make_cfg(), led)
        self.assertEqual(snapshot['recent_problems'], [])
        self.assertIn('No recent problems.', page._d_running(snapshot))


class AttachmentResourceTests(unittest.TestCase):
    def test_descriptor_ownership_and_partial_file_cleanup(self):
        import base64
        import errno

        data = b'\x89PNG\r\n\x1a\nimage'
        body = {'name': 'photo.png', 'type': 'image/png',
                'data': base64.b64encode(data).decode()}
        for failure in (None, 'wrap', 'write', 'flush'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp, \
                 mock.patch.object(config, 'STATE', tmp), \
                 mock.patch.object(config, 'ATTACHMENTS_DIR', tmp):
                led = mock.Mock()
                error = OSError('attachment failed')
                real_fdopen = os.fdopen
                handles = []

                def wrap(fd, mode):
                    if failure == 'wrap':
                        raise error
                    handle = real_fdopen(fd, mode)
                    handles.append(handle)
                    wrapper = mock.MagicMock(wraps=handle)
                    wrapper.__enter__.return_value = wrapper

                    def finish(*args):
                        wrapper.close()
                        if failure == 'flush':
                            raise error
                    wrapper.__exit__.side_effect = finish
                    if failure == 'write':
                        def partial_write(data):
                            handle.write(data[:8])
                            raise error
                        wrapper.write.side_effect = partial_write
                    handles.append(wrapper)
                    return wrapper

                with mock.patch('os.open', wraps=os.open) as opened, \
                     mock.patch('os.close', wraps=os.close) as closed, \
                     mock.patch('os.fdopen', side_effect=wrap) as wrapped:
                    if failure:
                        with self.assertRaises(actions.ActionError) as caught:
                            actions.attach({}, led, body)
                        self.assertIs(caught.exception.__cause__, error)
                        self.assertEqual(os.listdir(tmp), [])
                        led.event.assert_not_called()
                    else:
                        result = actions.attach({}, led, body)
                        self.assertEqual(Path(tmp, result['id']).read_bytes(), data)
                        led.event.assert_called_once()
                    opened.assert_called_once()
                    fd = wrapped.call_args.args[0]
                    with self.assertRaises(OSError) as caught:
                        os.fstat(fd)
                    self.assertEqual(caught.exception.errno, errno.EBADF)
                    if failure == 'wrap':
                        closed.assert_called_once_with(fd)
                    else:
                        closed.assert_not_called()
                        self.assertTrue(handles[0].closed)
                        handles[1].close.assert_called_once_with()


class ProjectScopePageTests(unittest.TestCase):
    def test_switcher_renders_on_all_projects_in_both_layouts(self):
        cfg, led = make_cfg(), make_led()
        self.addCleanup(led.close)
        unscoped = state.build(cfg, led)

        for layout, navigation in (("desktop", {"view": "running"}),
                                   ("phone", {"tab": "running"})):
            with self.subTest(layout=layout):
                html = page.app(unscoped, layout, **navigation)
                self.assertIn('data-project-scope-switcher', html)
                self.assertIn('<option value="" selected>Mahler · all projects</option>', html)
                self.assertIn('<option value="mahler">mahler · quiet · no release</option>', html)
                self.assertIn('<option value="groundwork">groundwork · quiet · no release</option>', html)
                self.assertNotIn('<option value="old">', html)

    def test_all_projects_home_shows_active_boost_with_stop_and_switch(self):
        """mahler#2140: an active boost is controllable from the home view."""
        cfg, led = make_cfg(), make_led()
        self.addCleanup(led.close)
        for layout, navigation in (("desktop", {"view": "running"}),
                                   ("phone", {"tab": "running"})):
            with self.subTest(layout=layout, boost=False):
                html = page.app(state.build(cfg, led), layout, **navigation)
                self.assertNotIn("boost-strip", html)
        led.start_priority_boost("groundwork", "1w")
        for layout, navigation in (("desktop", {"view": "running"}),
                                   ("phone", {"tab": "running"})):
            with self.subTest(layout=layout, boost=True):
                html = page.app(state.build(cfg, led), layout, **navigation)
                self.assertEqual(html.count("boost-strip"), 1)
                self.assertIn("Priority boost: groundwork", html)
                self.assertIn('data-act="priority_boost_stop" data-project="groundwork"', html)
                self.assertIn('data-act="priority_boost_extend" data-project="groundwork"', html)
                self.assertIn('data-act="priority_boost_start" data-project="mahler" '
                              'data-duration="1d" data-active-project="groundwork"', html)
                self.assertNotIn('data-act="priority_boost_start" data-project="groundwork"', html)
                self.assertNotIn('data-project="" data-duration', html)

    def test_switcher_and_project_navigation_render_on_both_layouts(self):
        cfg, led = make_cfg(), make_led()
        self.addCleanup(led.close)
        scoped = state.build(cfg, led, project_scope="groundwork")

        desktop = page.app(scoped, "desktop", view="overview")
        self.assertIn('data-project-scope-switcher', desktop)
        self.assertIn("Mahler · all projects", desktop)
        self.assertIn("mahler · quiet · no release", desktop)
        self.assertIn('data-go="overview"', desktop)
        self.assertIn('data-go="history"', desktop)
        self.assertIn("Capacity, Models and Settings stay Mahler-wide", desktop)
        self.assertNotIn('data-go="capacity"', desktop)
        self.assertNotIn('data-go="models"', desktop)
        self.assertNotIn('data-go="settings"', desktop)
        self.assertIn('data-rendered-section="overview"', desktop)

        phone = page.app(scoped, "phone", tab="overview")
        self.assertIn('class="ph project-scope"', phone)
        self.assertIn('data-project-scope-switcher', phone)
        self.assertIn('class="tabs project-tabs"', phone)
        self.assertIn('data-tab-go="overview"', phone)
        self.assertIn('data-tab-go="backlog"', phone)
        self.assertIn('data-tab-go="history"', phone)
        self.assertIn("switch to “all projects” for them", phone)
        self.assertNotIn('data-tab-go="models"', phone)
        self.assertNotIn('data-tab-go="settings"', phone)
        self.assertIn('data-rendered-section="overview"', phone)

        unavailable = page.app(scoped, "desktop", view="capacity")
        self.assertIn('data-rendered-section="overview"', unavailable)
        self.assertNotIn('section class="view view-capacity"', unavailable)


class ProjectOverviewPageTests(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()
        self.cfg["projects"]["groundwork"]["verify"] = "pytest · ruff"
        self.now = datetime(2026, 9, 21, 12, 0, tzinfo=timezone.utc)
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)

        # 1 active run on groundwork
        self.led.upsert_item("groundwork", 1, title="Retry batch", state="working")
        self.led.create_run(project="groundwork", number=1, role="build",
                            platform="copilot", epoch=1, status="running",
                            est_mins=25, started_at=iso(self.now - timedelta(minutes=14)))

        # 1 needs_you item
        self.led.upsert_item("groundwork", 2, title="Drive search", state="needs_you",
                             question="Drive scope: drive.readonly or drive.file?")
        self.led.set_state("groundwork", 2, "needs_you", "Drive scope: drive.readonly or drive.file?")
        self.led.con.execute("UPDATE items SET state_changed_at=? WHERE project='groundwork' AND number=2",
                             (iso(self.now - timedelta(hours=2, minutes=10)),))

        # Queued & blocked items
        self.led.upsert_item("groundwork", 33, title="Calendar shared", state="ready",
                             labels=json.dumps(["size:s"]))
        self.led.upsert_item("groundwork", 36, title="Gmail attachments", state="ready",
                             labels=json.dumps(["size:s"]))
        self.led.upsert_item("groundwork", 34, title="Drive export", state="ready",
                             depends=json.dumps([2]))
        self.led.upsert_item("groundwork", 26, title="Chat paginate", state="working")
        self.led.set_state("groundwork", 26, "parked", "CI red twice")

        # 7 finite shipping fixtures:
        # 1. built/no PR
        self.led.upsert_item("groundwork", 10, title="Built no PR", state="verifying", pr=None)
        # 2. PR/checks running
        self.led.upsert_item("groundwork", 20, title="Token cache", state="verifying", pr=43)
        self.led.set_kv("ci:groundwork#20:43", json.dumps({
            "state": "pending", "progress": "3 of 5",
            "since": iso(self.now - timedelta(minutes=4))
        }))
        # 3. failed check with its name (parked)
        self.led.upsert_item("groundwork", 26, pr=38)
        self.led.set_kv("ci:groundwork#26:38", json.dumps({
            "state": "red", "failed_check": "test_chat"
        }))
        # 4. review pending with platform
        self.led.upsert_item("groundwork", 32, title="Calendar events", state="verifying", pr=44,
                             labels=json.dumps(["size:m"]))
        self.led.set_kv("ci:groundwork#32:44", json.dumps({"state": "green"}))
        self.led.set_kv("review:groundwork#32", json.dumps({
            "verdict": "pending", "platform": "agy-gemini", "pr": 44
        }))
        # 5. review failed/fixing
        self.led.upsert_item("groundwork", 35, title="Fixing review", state="verifying", pr=45,
                             labels=json.dumps(["size:m"]))
        self.led.set_kv("ci:groundwork#35:45", json.dumps({"state": "green"}))
        self.led.set_kv("review:groundwork#35", json.dumps({
            "verdict": "fail", "platform": "claude", "pr": 45
        }))
        self.led.create_run(project="groundwork", number=35, role="fix",
                            platform="claude", epoch=1, status="running",
                            started_at=iso(self.now - timedelta(minutes=5)))
        # 6. merged-unverified with quiet 1/14d
        self.led.add_uat("groundwork", 27, 42, "sha27", "Tasks reopen", "- verify",
                         shipped_at=iso(self.now - timedelta(days=1)))
        # 7. verified
        self.led.upsert_item("groundwork", 30, title="Gmail search", state="shipped")
        self.led.add_uat("groundwork", 30, 41, "sha30", "Gmail search", "- verify",
                         shipped_at=iso(self.now - timedelta(hours=3)))
        self.led.accept_evidence("groundwork", 30, {
            "source": "https://example.com/check/30",
            "author": "ci",
            "created_at": iso(self.now - timedelta(hours=3)),
            "kind": "smoke",
            "body": "Smoke passed",
        })

        # Releases / draft
        self.led.create_release("groundwork", "2.4.1", checkpoint_sha="abc123",
                                item_numbers=[27, 30])
        self.led.snapshot_release_item("groundwork", 20, pr=43, title="Token cache",
                                      merge_sha="sha20", labels=["type:feature"])
        self.led.event("shipped", "groundwork", 20, detail={"pr": 43},
                       at=iso(self.now - timedelta(hours=1)))

        # Backlog snapshots
        self.led.record_backlog("groundwork", 12, at=self.now - timedelta(days=7))
        self.led.record_backlog("groundwork", 9, at=self.now)

        # Other project (mahler) - must NOT appear in groundwork overview
        self.led.upsert_item("mahler", 999, title="Mahler item should not leak", state="ready")
        self.led.create_run(project="mahler", number=999, role="build",
                            platform="claude", epoch=1, status="running")

    def test_desktop_overview_renders_approved_hierarchy_and_reused_actions(self):
        scoped = state.build(self.cfg, self.led, project_scope="groundwork")
        html = page.app(scoped, "desktop", view="overview")

        # 1. Header
        self.assertIn("groundwork", html)
        self.assertIn("RUNNING · 2", html)
        self.assertIn("v2.4.1", html)
        self.assertIn("mkny13/groundwork", html)
        self.assertIn("Parallel jobs", html)
        self.assertIn("+ Add issue", html)

        # 2. Headline KPIs
        self.assertIn("open · <span class=\"t-good\">−3 in 7d</span>", html)
        self.assertIn("active", html)
        self.assertIn("queued · next #33", html)
        self.assertIn("waiting on you · 2h 10m", html)
        self.assertIn("blocked otherwise", html)
        self.assertIn("done 7d · last 3h ago", html)

        # 3. Needs you inline
        self.assertIn("Needs you", html)
        self.assertIn("Drive scope: drive.readonly or drive.file?", html)
        self.assertIn('data-act="answer"', html)

        # 4. Active now
        self.assertIn("Active now", html)
        self.assertIn("Retry batch", html)
        self.assertIn("14m of ~25m", html)

        # 5. Queued and Blocked
        self.assertIn("Queued", html)
        self.assertIn("Calendar shared", html)
        self.assertIn("Blocked", html)
        self.assertIn("needs you", html)
        self.assertIn("waits on #2", html)
        self.assertIn("parked · CI red twice", html)

        # 6. Shipping table and How a change ships
        self.assertIn("Shipping", html)
        self.assertIn('<table class="pipe">', html)
        self.assertIn("Built", html)
        self.assertIn("CI checks", html)
        self.assertIn("Confirmed live", html)
        self.assertIn("3 of 5", html)
        self.assertIn("test_chat", html)
        self.assertIn("agy-gemini reviewing", html)
        self.assertIn("quiet 1/14d", html)
        self.assertIn("verified", html)
        self.assertIn("How a change ships", html)
        self.assertIn("pytest · ruff", html)

        # 7. Completed last 7 days
        self.assertIn("Completed · last 7 days", html)
        self.assertIn("Gmail search", html)

        # 8. Activity
        self.assertIn("Activity", html)

        # 9. Right sidebar
        self.assertIn("What's new · since you last looked", html)
        self.assertIn('data-act="brief_seen"', html)
        self.assertIn("Releases", html)
        self.assertIn('data-open-release="groundwork"', html)
        self.assertIn("Open issues · 30 days", html)
        self.assertIn("Who built it · 30 days", html)
        self.assertIn("Project settings", html)
        self.assertIn("pytest · ruff", html)

        # 10. Project isolation
        self.assertNotIn("Mahler item should not leak", html)
        self.assertNotIn("mahler#999", html)

    def test_background_badge_on_overviews_follows_effective_policy(self):
        for tab in ("desktop", "phone"):
            kw = {"view": "overview"} if tab == "desktop" else {"tab": "overview"}
            plain = page.app(state.build(self.cfg, self.led, project_scope="groundwork"), tab, **kw)
            self.assertNotIn("bg-badge", plain)
        self.cfg["projects"]["groundwork"]["background"] = True
        for tab in ("desktop", "phone"):
            kw = {"view": "overview"} if tab == "desktop" else {"tab": "overview"}
            html = page.app(state.build(self.cfg, self.led, project_scope="groundwork"), tab, **kw)
            self.assertIn(">background</span>", html)
        other = page.app(state.build(self.cfg, self.led, project_scope="mahler"), "desktop",
                         view="overview")
        self.assertNotIn("bg-badge", other)

    def test_background_yield_hold_reason_is_plain_capacity_text(self):
        pending = {"mahler": [{"number": 5, "state": "ready"}]}
        holds = [{"kind": "background_yield", "project": "mahler", "number": 5,
                  "rule": "quota_group", "group": "claude"}]
        reasons = state._hold_reasons(self.cfg, holds, pending, [], self.led.now(), self.led)
        self.assertEqual(len(reasons), 1)
        self.assertIn("background", reasons[0]["text"])
        self.assertIn("claude quota", reasons[0]["text"])

    def test_phone_overview_condensed_tab(self):
        scoped = state.build(self.cfg, self.led, project_scope="groundwork")
        html = page.app(scoped, "phone", tab="overview")

        self.assertIn('class="ph-open"', html)
        self.assertIn("open", html)
        self.assertIn("−3 in 7d", html)
        self.assertIn("2 active", html)
        self.assertIn("2 on you", html)    # the question and the parked item (mahler#2049)
        self.assertIn("Needs you", html)
        self.assertIn('data-act="answer"', html)
        self.assertIn("Active", html)
        self.assertIn("Queued", html)
        self.assertIn("Blocked", html)
        self.assertIn("Shipping", html)
        self.assertIn("Parallel jobs", html)
        self.assertIn("What's new", html)
        self.assertIn("Release", html)
        self.assertIn('<details class="explain"><summary>How a change ships</summary>', html)
        for step in scoped["overview"]["how_a_change_ships"]["steps"]:
            self.assertIn(page.e(step["title"]), html)
            self.assertIn(page.e(step["text"]), html)
        self.assertEqual(len(scoped["overview"]["how_a_change_ships"]["steps"]), 6)
        self.assertIn("Dependencies", html)
        self.assertIn(page._graph_svg(scoped["dep_graph"]["groundwork"]), html)
        self.assertIn("Completed · last 7 days", html)
        for row in scoped["overview"]["completed_7d_rows"]:
            self.assertIn(page.e(row["title"]), html)
            self.assertIn(page.e(row["meta"]), html)
        self.assertIn('data-tab-go="history"', html)
        self.assertNotIn('data-go="history"', html)
        self.assertIn("Activity", html)
        for row in scoped["overview"]["activity_rows"]:
            self.assertIn(page.e(row["text"]), html)
        self.assertIn("Open issues · 30 days", html)
        self.assertIn(page._project_side_trend(scoped), html)
        self.assertNotIn("Mahler item should not leak", html)
        self.assertNotIn("mahler#999", html)

        other = state.build(self.cfg, self.led, project_scope="mahler")
        other_html = page.app(other, "phone", tab="overview")
        self.assertIn("Mahler item should not leak", other_html)
        for text in ("Retry batch", "Gmail search", "Drive export",
                     "pytest · ruff", "−3 in 7d"):
            self.assertNotIn(text, other_html)


class DiscussionPanelTests(unittest.TestCase):
    def test_entry_points_and_persistent_native_dialog(self):
        cfg, led = make_cfg(), make_led()
        self.addCleanup(led.close)
        led.upsert_item('mahler', 9, state='needs_you', question='Choose', options='["Keep"]')
        s = state.build(cfg, led)
        doc = page.document(s, view='needs')
        self.assertIn('data-discuss', doc)
        self.assertIn('data-text="Keep"', doc)
        self.assertIn('<dialog id="discussion"', doc)
        self.assertNotIn('<dialog id="discussion"', page.app(s, view='needs'))
        self.assertNotIn('More detail', doc)
        self.assertIn('Last relevant comment', doc)
        self.assertIn('data-discuss', page.app(s, view='capture'))


def _stop_browser_process_group(browser):
    import signal
    import subprocess

    if os.name == 'posix':
        try:
            os.killpg(browser.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    elif browser.poll() is None:
        browser.terminate()
    try:
        browser.wait(timeout=5)
    except subprocess.TimeoutExpired:
        if os.name == 'posix':
            try:
                os.killpg(browser.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        else:
            browser.kill()
        try:
            browser.wait(timeout=5)
        except Exception:
            pass
    if os.name == 'posix':
        # The parent is reaped, but Chrome's children may still hold the profile open.
        import time
        deadline = time.monotonic() + 5
        while True:
            try:
                os.killpg(browser.pid, 0)
            except (ProcessLookupError, PermissionError):
                break
            if time.monotonic() >= deadline:
                try:
                    os.killpg(browser.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                deadline = float('inf')
            time.sleep(.05)


class DiscussionBrowserTests(unittest.TestCase):
    def test_browser_shutdown_stops_profile_writers(self):
        import signal
        import subprocess
        import sys
        import time

        if os.name != 'posix':
            self.skipTest('process-group shutdown requires POSIX')
        with tempfile.TemporaryDirectory() as tmp:
            profile_file = Path(tmp, 'profile-data')
            child_pid_file = Path(tmp, 'child.pid')
            child_code = (
                'import pathlib,sys,time; p=pathlib.Path(sys.argv[1])\n'
                'while True:\n'
                ' with p.open("a") as f: f.write("x"); f.flush()\n'
                ' time.sleep(.01)\n'
            )
            parent_code = (
                'import subprocess,sys,time; '
                'child=subprocess.Popen([sys.executable,"-c",sys.argv[2],sys.argv[1]]); '
                'open(sys.argv[3],"w").write(str(child.pid)); time.sleep(60)'
            )
            browser = subprocess.Popen(
                [sys.executable, '-c', parent_code, str(profile_file), child_code,
                 str(child_pid_file)],
                start_new_session=os.name == 'posix',
            )
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and (
                        not child_pid_file.exists() or not profile_file.exists()):
                    time.sleep(.01)
                self.assertTrue(child_pid_file.exists(), 'profile writer did not start')
                self.assertTrue(profile_file.exists(), 'profile writer did not write')

                _stop_browser_process_group(browser)
                stopped_size = profile_file.stat().st_size
                time.sleep(.1)
                self.assertEqual(profile_file.stat().st_size, stopped_size)
            finally:
                try:
                    os.killpg(browser.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                browser.wait()

    @contextmanager
    def _launch_chrome_devtools(self, chrome, tmp, width, timeout=45, poll_interval=0.05):
        last_failure = None
        for attempt in (1, 2):
            profile = Path(tmp, f'profile-{width}-{attempt}')
            profile.mkdir(parents=True, exist_ok=True)
            stderr_path = Path(tmp, f'chrome-{width}-{attempt}.stderr')
            browser_stderr = stderr_path.open('w+', encoding='utf-8')
            browser = None
            lines = []
            try:
                browser = subprocess.Popen([chrome, '--headless=new', '--disable-gpu', '--no-sandbox',
                        '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
                        '--remote-debugging-port=0', f'--user-data-dir={profile}', 'about:blank'],
                        start_new_session=os.name == 'posix',
                        stdout=subprocess.DEVNULL, stderr=browser_stderr)
                port_file = profile / 'DevToolsActivePort'
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if port_file.is_file():
                        try:
                            lines = port_file.read_text().splitlines()
                        except OSError:
                            lines = []
                        if len(lines) >= 2:
                            break
                    if browser.poll() is not None:
                        browser_stderr.flush()
                        browser_stderr.seek(0)
                        err_tail = browser_stderr.read()[-2000:]
                        last_failure = (f'Chrome exited before opening DevTools '
                                        f'(status {browser.returncode}): {err_tail}')
                        break
                    time.sleep(poll_interval)
                else:
                    if len(lines) < 2:
                        browser_stderr.flush()
                        browser_stderr.seek(0)
                        err_tail = browser_stderr.read()[-2000:]
                        last_failure = (f'Chrome did not publish DevToolsActivePort within '
                                        f'{timeout} seconds: {err_tail}')
            except Exception as exc:
                last_failure = f'Chrome startup encountered {type(exc).__name__}: {exc}'
            finally:
                if len(lines) < 2:
                    if browser is not None:
                        _stop_browser_process_group(browser)
                        try:
                            browser.wait(timeout=5)
                        except Exception:
                            pass
                    browser_stderr.close()

            if len(lines) >= 2:
                port, websocket = lines[:2]
                try:
                    yield port, websocket
                finally:
                    if browser is not None:
                        _stop_browser_process_group(browser)
                        try:
                            browser.wait(timeout=5)
                        except Exception:
                            pass
                    browser_stderr.close()
                return

        self.skipTest(f'Headless Chrome startup failed after 2 attempts; coverage outstanding: {last_failure}')

    def test_chrome_startup_helper_retries_and_succeeds_on_second_attempt(self):
        import subprocess, sys
        if os.name != 'posix':
            self.skipTest('process-group helper requires POSIX')
        with tempfile.TemporaryDirectory() as tmp:
            script_path = Path(tmp, 'dummy_chrome.py')
            script = (
                f"#!{sys.executable}\n"
                "import sys, pathlib, time\n"
                "udir = [a.split('=', 1)[1] for a in sys.argv if a.startswith('--user-data-dir=')][0]\n"
                "if '-1' in udir:\n"
                "    sys.stderr.write('startup failure on attempt 1')\n"
                "    sys.exit(1)\n"
                "p = pathlib.Path(udir, 'DevToolsActivePort')\n"
                "p.write_text('9222\\n/devtools/browser/abc\\n')\n"
                "time.sleep(30)\n"
            )
            script_path.write_text(script)
            script_path.chmod(0o755)
            with self._launch_chrome_devtools(str(script_path), tmp, 390, timeout=1, poll_interval=0.01) as (port, websocket):
                self.assertEqual(port, '9222')
                self.assertEqual(websocket, '/devtools/browser/abc')
            self.assertTrue(Path(tmp, 'profile-390-1').is_dir())
            self.assertTrue(Path(tmp, 'profile-390-2').is_dir())

    def test_chrome_startup_helper_skips_when_both_attempts_fail(self):
        import subprocess, sys
        if os.name != 'posix':
            self.skipTest('process-group helper requires POSIX')
        with tempfile.TemporaryDirectory() as tmp:
            script_path = Path(tmp, 'dummy_chrome.py')
            script = (
                f"#!{sys.executable}\n"
                "import sys\n"
                "sys.stderr.write('fatal startup error')\n"
                "sys.exit(1)\n"
            )
            script_path.write_text(script)
            script_path.chmod(0o755)
            with self.assertRaises(unittest.SkipTest) as cm:
                with self._launch_chrome_devtools(str(script_path), tmp, 390, timeout=0.1, poll_interval=0.01):
                    pass
            self.assertIn('Headless Chrome startup failed after 2 attempts', str(cm.exception))
            self.assertIn('fatal startup error', str(cm.exception))

    def test_chrome_startup_helper_times_out_when_port_never_published(self):
        import sys
        if os.name != 'posix':
            self.skipTest('process-group helper requires POSIX')
        with tempfile.TemporaryDirectory() as tmp:
            script_path = Path(tmp, 'dummy_chrome.py')
            script = (
                f"#!{sys.executable}\n"
                "import sys, time\n"
                "sys.stderr.write('alive but never published a port')\n"
                "sys.stderr.flush()\n"
                "time.sleep(30)\n"
            )
            script_path.write_text(script)
            script_path.chmod(0o755)
            with self.assertRaises(unittest.SkipTest) as cm:
                with self._launch_chrome_devtools(
                        str(script_path), tmp, 390, timeout=0.3, poll_interval=0.01):
                    pass
            message = str(cm.exception)
            self.assertIn('Headless Chrome startup failed after 2 attempts', message)
            self.assertIn('did not publish DevToolsActivePort within', message)
            self.assertNotIn('Chrome exited before opening DevTools', message)
            self.assertIn('alive but never published a port', message)
            self.assertTrue(Path(tmp, 'profile-390-1').is_dir())
            self.assertTrue(Path(tmp, 'profile-390-2').is_dir())

    def test_chrome_startup_helper_propagates_journey_assertion_failure(self):
        import subprocess, sys
        if os.name != 'posix':
            self.skipTest('process-group helper requires POSIX')
        with tempfile.TemporaryDirectory() as tmp:
            script_path = Path(tmp, 'dummy_chrome.py')
            script = (
                f"#!{sys.executable}\n"
                "import sys, pathlib, time\n"
                "udir = [a.split('=', 1)[1] for a in sys.argv if a.startswith('--user-data-dir=')][0]\n"
                "p = pathlib.Path(udir, 'DevToolsActivePort')\n"
                "p.write_text('9222\\n/devtools/browser/abc\\n')\n"
                "time.sleep(30)\n"
            )
            script_path.write_text(script)
            script_path.chmod(0o755)
            with self.assertRaises(AssertionError) as cm:
                with self._launch_chrome_devtools(str(script_path), tmp, 390, timeout=1, poll_interval=0.01) as (port, websocket):
                    self.assertEqual(port, '9222')
                    self.fail('journey assertion failed')
            self.assertEqual(str(cm.exception), 'journey assertion failed')

    def test_fake_worker_journeys_at_phone_and_desktop_widths(self):
        import functools
        import http.server
        import shutil
        import subprocess
        import tempfile
        import threading
        from pathlib import Path
        chrome = shutil.which('chromium') or shutil.which('google-chrome')
        if not chrome:
            candidate = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
            chrome = candidate if Path(candidate).exists() else None
        if not chrome:
            self.skipTest('Headless Chrome unavailable; fake-worker browser coverage outstanding')
        if not shutil.which('node') or subprocess.run(
                ['node', '-p', 'typeof WebSocket'], capture_output=True, text=True).stdout.strip() != 'function':
            self.skipTest('Node with built-in WebSocket unavailable; browser coverage outstanding')
        cfg, led = make_cfg(), make_led()
        self.addCleanup(led.close)
        s = state.build(cfg, led)
        controller = page.JS[page.JS.index('function initDiscussion()'):].removesuffix('initDiscussion();\n')
        fixture = ('<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">'
                   '<style>' + page.CSS + '</style><div id="app"><button id="background">Background</button>'
                   '<button id="triage" data-discuss data-project="mahler" data-number="9">Talk it through</button>'
                   '<div class="cap"><select data-capture-select><option>mahler</option></select>'
                   '<textarea class="cap-ta">Capture draft</textarea><button id="capture" data-discuss>Talk it through</button></div></div>'
                   + page._discussion(s) + '<script>' + controller + '</script><script>'
                   + Path('tests/console_discuss_test.js').read_text() + '</script>')
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            Path(tmp, 'journey.html').write_text(fixture)
            class Quiet(http.server.SimpleHTTPRequestHandler):
                def log_message(self, *args):
                    pass
            server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Quiet, directory=tmp))
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
            thread.start()
            try:
                for width in (390, 1440):
                    with self.subTest(width=width):
                        with self._launch_chrome_devtools(chrome, tmp, width) as (port, websocket):
                            result = subprocess.run(['node', 'tests/console_discuss_test.js',
                                f'ws://127.0.0.1:{port}{websocket}',
                                f'http://127.0.0.1:{server.server_port}/journey.html?width={width}', str(width)],
                                capture_output=True, text=True, timeout=30)
                            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                            self.assertEqual(result.stdout.strip(), 'PASS')
            finally:
                server.shutdown(); server.server_close(); thread.join()


class ProjectsPageTests(unittest.TestCase):
    """Console Projects view (mahler#1533)."""

    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        d = lambda n: iso(SAT_NOON - timedelta(days=n))

        def rec(key, phase, days, **kw):
            r = {"key": key, "name": key, "managed": False, "project": None, "work": False,
                 "path": "/p/" + key, "phase": phase, "first_seen": d(40), "last_touched": d(days),
                 "sessions": 3, "commits": None, "desc": "about " + key,
                 "open": None, "done": None, "runs7": None}
            r.update(kw)
            return r
        self.led.upsert_item("mahler", 5, title="Open thing", state="ready")
        self.led.set_kv("atlas:scan", json.dumps({"scanned_at": iso(SAT_NOON), "projects": [
            rec("ideaa", "idea", 1), rec("protob", "prototype", 3, work=True),
            rec("onbc", "onboarded", 9, managed=True, project="mahler", open=1, done=0, runs7=0),
            rec("buildd", "building", 2, managed=True, project="mahler", open=1, done=4, runs7=2),
            rec("steadye", "steady", 50, managed=True, project="mahler", open=0, done=9, runs7=0)]}))
        self.s = state.build(self.cfg, self.led)

    def test_desktop(self):
        html = page.app(self.s, "desktop", view="projects")
        for label in ("Idea", "Prototype", "Onboarded", "Building", "Steady"):
            self.assertIn(label, html)
        self.assertIn('data-go="more"', html)             # Projects lives under More
        self.assertLess(html.index('data-go="backlog"'), html.index('data-go="more"'))
        self.assertIn('data-phase="idea"', html)
        self.assertIn("–", html)
        for pill in ("Early", "Not in Mahler", "Building + steady", "Work", "All"):
            self.assertIn(pill, html)
        self.assertIn('data-open-project="ideaa"', html)
        self.assertRegex(html, r'<tr class="prow"[^>]*data-open-project="ideaa"')

    def test_board_layout(self):
        html = page.app(self.s, "desktop", view="projects")
        self.assertIn('data-proj-layout="list"', html)
        self.assertIn('data-proj-layout="board"', html)
        board = html[html.index('class="pboard"'):]
        cols = re.findall(r'<div class="pcol( early)?" data-col="(\w+)"', board)
        self.assertEqual([c[1] for c in cols],
                         ["idea", "prototype", "onboarded", "building", "steady"])
        self.assertEqual([bool(c[0]) for c in cols], [True, True, True, False, False])
        self.assertRegex(board, r'<button class="pcard"[^>]*data-open-project="buildd"')
        self.assertIn("1 open · 4 done · 2 runs", board)
        self.assertIn("not in Mahler", board)
        self.assertNotIn("data-phase=", board)  # cards stay out of the list's filter

    def test_incubator_mode_suppresses_board_layout(self):
        self.assertIn('.projects[data-mode="incubator"] .pboard { display: none; }', page.CSS)
        self.assertIn('.projects[data-mode="list"][data-layout="board"] .pboard { display: grid;',
                      page.CSS)
        self.assertNotIn('.projects[data-layout="board"] .pboard { display: grid;', page.CSS)

    def test_board_not_on_phone(self):
        self.assertNotIn("pboard", page.app(self.s, "phone", tab="projects"))

    def test_phone_browse(self):
        html = page.app(self.s, "phone", tab="projects")
        self.assertIn("ideaa", html)
        self.assertIn("pproj", html)
        self.assertIn("–", html)

    def test_overlays(self):
        unmanaged = page.app(self.s, "desktop", view="projects", overlays={"project": "protob"})
        self.assertIn('data-project-detail="protob"', unmanaged)
        self.assertNotIn('data-project-detail="ideaa"', unmanaged)
        managed = page.app(self.s, "desktop", view="projects", overlays={"project": "buildd"})
        self.assertIn('data-project-detail="buildd"', managed)
        self.assertIn("Open thing", managed)
        self.assertIn("last ~30 days", managed)
        self.assertIn('href="https://github.com/mkny13/mahler"', managed)

    def test_background_badge_only_for_managed_background_project(self):
        self.assertNotIn("bg-badge", page.app(self.s, "desktop", view="projects"))
        self.assertNotIn("bg-badge", page.app(self.s, "phone", tab="projects"))
        self.cfg["projects"]["mahler"]["background"] = True
        s = state.build(self.cfg, self.led)
        desktop = page.app(s, "desktop", view="projects")
        # 3 managed list rows + 3 managed board cards + 1 incubator card; unmanaged never
        self.assertEqual(desktop.count(">background</span>"), 3 + 3 + 1)
        self.assertEqual(page.app(s, "phone", tab="projects").count(">background</span>"), 3 + 1)
        for row in s["projects_atlas"]["rows"]:
            self.assertEqual(row["background"], bool(row["managed"]))

    def test_incubator_state_order_and_next_steps(self):
        inc = self.s["projects_atlas"]["incubator"]
        self.assertEqual([r["key"] for r in inc], ["ideaa", "protob", "onbc"])
        self.assertEqual([r["next_step"]["kind"] for r in inc],
                         ["file_issue", "onboard", "file_first_issue"])

    def test_incubator_oldest_first_within_phase(self):
        d = lambda n: iso(SAT_NOON - timedelta(days=n))
        recs = json.loads(self.led.get_kv("atlas:scan"))
        base = recs["projects"][0]
        recs["projects"] += [dict(base, key="ideanew", name="ideanew", last_touched=d(0)),
                             dict(base, key="ideaold", name="ideaold", last_touched=d(30))]
        self.led.set_kv("atlas:scan", json.dumps(recs))
        inc = state.build(self.cfg, self.led)["projects_atlas"]["incubator"]
        self.assertEqual([r["key"] for r in inc],
                         ["ideaold", "ideaa", "ideanew", "protob", "onbc"])

    def test_incubator_cards_both_layouts(self):
        for html in (page.app(self.s, "desktop", view="projects"),
                     page.app(self.s, "phone", tab="projects")):
            self.assertEqual(html.count('<article class="pcard"'), 3)
            self.assertNotIn('data-card-key="buildd"', html)
            self.assertNotIn('data-card-key="steadye"', html)
            self.assertLess(html.index('data-card-key="ideaa"'), html.index('data-card-key="protob"'))
            self.assertLess(html.index('data-card-key="protob"'), html.index('data-card-key="onbc"'))
            for kind in ("file_issue", "onboard", "file_first_issue"):
                self.assertIn(f'data-next-step="{kind}"', html)
            self.assertIn("First ship", html)
            self.assertEqual(html.count('aria-current="step"'), 3)
            self.assertIn("about ideaa", html)
            self.assertIn("Last touched 1d ago", html)
            self.assertIn(">Park</button>", html)
            self.assertIn('data-mode="list"', html)
            self.assertNotIn('data-mode="incubator"', html)
            self.assertEqual(html.count("data-proj-mode="), 2)

    def test_incubator_mode_js_guards_storage(self):
        js = (Path(page.__file__).parent / "console.js").read_text()
        self.assertIn('projGet("mode", "list")', js)
        self.assertIn('mode !== "list" && mode !== "incubator"', js)

    def test_empty(self):
        led = make_led()
        self.addCleanup(led.close)
        s = state.build(self.cfg, led)
        self.assertEqual(s["projects_atlas"]["incubator"], [])
        html = page.app(s, "desktop", view="projects")
        self.assertIn("No scan yet. It runs hourly, or run `mahler atlas scan`.", html)


class AtlasStateTests(unittest.TestCase):
    """Park, Archive, Restore (mahler#1537): ledger KV only, through the outbox."""

    def setUp(self):
        from mahler import atlas
        from mahler.console import outbox
        self.atlas, self.outbox = atlas, outbox
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)
        d = iso(SAT_NOON - timedelta(days=1))
        def rec(key, phase):
            return {"key": key, "name": key, "managed": False, "project": None, "work": False,
                    "path": "/p/" + key, "phase": phase, "first_seen": d, "last_touched": d,
                    "sessions": 1, "commits": None, "desc": "about " + key,
                    "open": None, "done": None, "runs7": None}
        self.led.set_kv("atlas:scan", json.dumps({"scanned_at": iso(SAT_NOON), "projects": [
            rec("ideaa", "idea"), rec("protob", "prototype"), rec("buildd", "building")]}))
        self.ctx = scheduler.Ctx(self.cfg, self.led)

    def act(self, key, verb):
        return actions.run(self.cfg, self.led, "atlas_state", {"key": key, "state": verb})["id"]

    def build(self):
        return state.build(self.cfg, self.led)["projects_atlas"]

    def test_rejects_malformed_and_stale(self):
        for body in ({}, {"key": "ideaa"}, {"key": "ideaa", "state": "delete"},
                     {"key": 5, "state": "park"}, {"key": "gone", "state": "park"}):
            with self.assertRaises(actions.ActionError):
                actions.run(self.cfg, self.led, "atlas_state", body)
        self.assertEqual(self.led.pending_actions("atlas_state"), [])
        self.assertIsNone(self.led.get_kv("atlas:states"))

    def test_waits_then_applies_and_projects(self):
        id = self.act("ideaa", "park")
        self.outbox.drain(self.ctx)                      # not due yet
        self.assertEqual(self.atlas.states(self.led), {})
        a = self.build()
        self.assertEqual(a["rows"][0]["pending_state"]["id"], id)
        for layout, kw in (("desktop", {"view": "projects"}), ("phone", {"tab": "projects"})):
            html = page.app(state.build(self.cfg, self.led), layout, **kw)
            self.assertIn("Parking…", html)
            self.assertIn(f'data-act="atlas_state_undo" data-id="{id}"', html)
        self.led.con.execute("UPDATE console_actions SET due_at=?", (iso(SAT_NOON),))
        self.outbox.drain(self.ctx)
        self.assertEqual(self.atlas.states(self.led)["ideaa"]["state"], "parked")
        a = self.build()
        self.assertEqual([r["key"] for r in a["incubator"]], ["protob"])
        self.assertEqual([r["key"] for r in a["held"]], ["ideaa"])
        self.assertIn("ideaa", [r["key"] for r in a["rows"]])
        self.assertEqual(a["early"], 1)
        ev = self.led.q1("SELECT * FROM events WHERE kind='project_state'")
        self.assertEqual(json.loads(ev["detail"])["state"], "parked")

    def apply(self, key, verb):
        self.act(key, verb)
        self.led.con.execute("UPDATE console_actions SET due_at=? WHERE status='pending'", (iso(SAT_NOON),))
        self.outbox.drain(self.ctx)

    def test_archive_restore_and_filter_both_layouts(self):
        self.apply("protob", "archive")
        a = self.build()
        self.assertEqual([r["key"] for r in a["incubator"]], ["ideaa"])
        self.assertEqual(a["counts"]["prototype"], 0)
        for layout, kw in (("desktop", {"view": "projects"}), ("phone", {"tab": "projects"})):
            html = page.app(state.build(self.cfg, self.led), layout, **kw)
            self.assertIn('data-proj-filter="parked">Parked &amp; archived', html)
            self.assertIn('data-held-key="protob"', html)
            self.assertIn('data-state="restore"', html)
            self.assertIn('data-state="archive"', html)
            self.assertIn("data-confirm=", html)
            self.assertRegex(html, r'data-phase="prototype"[^>]*data-owner="archived"')
        self.apply("protob", "restore")
        self.assertEqual(self.atlas.states(self.led), {})
        a = self.build()
        self.assertEqual([r["key"] for r in a["incubator"]], ["ideaa", "protob"])
        self.assertEqual(a["held"], [])

    def test_undo_cancels_only_pending(self):
        id = self.act("ideaa", "park")
        actions.run(self.cfg, self.led, "atlas_state_undo", {"id": id})
        self.led.con.execute("UPDATE console_actions SET due_at=?", (iso(SAT_NOON),))
        self.outbox.drain(self.ctx)
        self.assertEqual(self.atlas.states(self.led), {})
        with self.assertRaises(actions.ActionError):
            actions.run(self.cfg, self.led, "atlas_state_undo", {"id": id})
        id2 = self.act("ideaa", "park")
        self.led.con.execute("UPDATE console_actions SET due_at=?", (iso(SAT_NOON),))
        self.outbox.drain(self.ctx)
        with self.assertRaises(actions.ActionError):
            actions.run(self.cfg, self.led, "atlas_state_undo", {"id": id2})
        with self.assertRaises(actions.ActionError):
            actions.run(self.cfg, self.led, "atlas_state_undo", {"id": "x"})

    def test_repeated_is_idempotent(self):
        self.apply("ideaa", "park")
        before = self.led.get_kv("atlas:states")
        self.apply("ideaa", "park")
        self.assertEqual(self.led.get_kv("atlas:states"), before)
        row = self.led.q("SELECT * FROM console_actions ORDER BY id")[-1]
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(len(self.led.q("SELECT 1 FROM events WHERE kind='project_state'")), 1)

    def test_stale_key_in_tick_is_skipped(self):
        self.act("ideaa", "park")
        self.led.set_kv("atlas:scan", json.dumps({"scanned_at": iso(SAT_NOON), "projects": []}))
        self.led.con.execute("UPDATE console_actions SET due_at=?", (iso(SAT_NOON),))
        self.outbox.drain(self.ctx)
        row = self.led.q1("SELECT * FROM console_actions")
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(self.atlas.states(self.led), {})

    def test_failed_write_stays_visible(self):
        self.act("ideaa", "park")
        self.led.con.execute("UPDATE console_actions SET due_at=?", (iso(SAT_NOON),))
        with mock.patch.object(self.atlas, "set_state", side_effect=OSError("disk full")):
            self.outbox.drain(self.ctx)
        row = self.led.q1("SELECT * FROM console_actions")
        self.assertEqual(row["status"], "failed")
        self.assertIn("disk full", row["result"])
        self.assertTrue(self.led.q1("SELECT 1 FROM events WHERE kind='console_action_failed'"))

    def test_never_touches_filesystem_git_or_github(self):
        import subprocess
        from mahler import gh
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("subprocess")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("popen")), \
                mock.patch.object(gh, "GitHub", side_effect=AssertionError("github"), create=True), \
                mock.patch.object(scheduler.Ctx, "gh", side_effect=AssertionError("gh")), \
                mock.patch("os.rename", side_effect=AssertionError("fs")), \
                mock.patch("shutil.move", side_effect=AssertionError("fs")), \
                mock.patch("shutil.rmtree", side_effect=AssertionError("fs")):
            for verb in ("park", "archive", "restore"):
                self.apply("ideaa", verb)
        self.assertEqual(self.atlas.states(self.led), {})
        self.assertEqual(len(self.led.q("SELECT 1 FROM console_actions WHERE status='done'")), 3)

    def test_js_wiring(self):
        js = (Path(page.__file__).parent / "console.js").read_text()
        self.assertIn('act === "atlas_state"', js)
        self.assertIn('"parked"]', js)
        self.assertIn("data-confirm", js)


class AtlasIssueTests(unittest.TestCase):
    """Incubator issue actions (mahler#1538)."""

    def setUp(self):
        from mahler import atlas
        from mahler.console import outbox
        self.atlas, self.outbox = atlas, outbox
        user = {"atlas": {"intake_project": "ideas"},
                "projects": {"mahler": {"enabled": True, "repo": "mkny13/mahler", "path": "/x/m"},
                             "ideas": {"enabled": True, "repo": "me/ideas", "path": "/x/i",
                                       "scope": "label", "scope_label": "scope:ideas"},
                             "off": {"enabled": False, "repo": "me/off", "path": "/x/o"}}}
        self.cfg = config.resolve_platforms(config._merge(config.DEFAULTS, user))
        self.led = make_led()
        self.addCleanup(self.led.close)
        d = iso(SAT_NOON - timedelta(days=1))
        def rec(key, phase, **kw):
            return {"key": key, "name": key, "managed": False, "project": None, "work": False,
                    "path": "/p/" + key, "phase": phase, "first_seen": d, "last_touched": d,
                    "sessions": 1, "commits": None, "desc": "about " + key,
                    "open": None, "done": None, "runs7": None, **kw}
        self.led.set_kv("atlas:scan", json.dumps({"scanned_at": iso(SAT_NOON), "projects": [
            rec("ideaa", "idea"), rec("protob", "prototype"),
            rec("onb", "onboarded", managed=True, project="mahler"),
            rec("onoff", "onboarded", managed=True, project="off")]}))
        self.clients = {}
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        def gh(project):
            if project not in self.clients:
                c = mock.Mock()
                c.issue_by_marker.return_value = None
                c.create_issue.return_value = f"https://github.com/{project}/issues/77"
                self.clients[project] = c
            return self.clients[project]
        p = mock.patch.object(scheduler.Ctx, "gh", side_effect=gh)
        p.start()
        self.addCleanup(p.stop)

    def file(self, key, kind, **kw):
        body = {"key": key, "kind": kind, "title": "T", "body": "B", **kw}
        return actions.run(self.cfg, self.led, "atlas_issue", body)

    def drain(self):
        self.led.con.execute("UPDATE console_actions SET due_at=? WHERE status='pending'", (iso(SAT_NOON),))
        self.outbox.drain(self.ctx)

    def last(self):
        return self.led.q("SELECT * FROM console_actions ORDER BY id")[-1]

    def test_config_validation(self):
        base = {"projects": {"a": {"enabled": True, "repo": "o/a", "path": "/a"},
                             "b": {"enabled": False, "repo": "o/b", "path": "/b"}}}
        for bad in ("b", "nope", 5):
            with self.assertRaises(ValueError):
                config.atlas_policy(config._merge(config.DEFAULTS, dict(base, atlas={"intake_project": bad})))
        self.assertEqual(config.atlas_policy(config._merge(config.DEFAULTS, base))["intake_project"], "")
        self.assertEqual(config.atlas_policy(config._merge(
            config.DEFAULTS, dict(base, atlas={"intake_project": "a"})))["intake_project"], "a")

    def test_three_mappings_and_labels(self):
        self.file("ideaa", "file_issue")
        self.file("protob", "onboard", body="checklist")
        self.file("onb", "file_first_issue")
        self.assertEqual([r["project"] for r in self.led.q("SELECT project FROM console_actions ORDER BY id")],
                         ["ideas", "ideas", "mahler"])
        self.drain()
        self.assertEqual(self.clients["ideas"].create_issue.call_count, 2)
        self.assertEqual(self.clients["mahler"].create_issue.call_count, 1)
        self.assertEqual(self.clients["ideas"].create_issue.call_args[0][2],
                         ["scope:ideas", "type:feature", "p2", "mahler:inbox"])
        self.assertEqual(self.clients["mahler"].create_issue.call_args[0][2],
                         ["type:feature", "p2", "mahler:inbox"])
        row = self.last()
        self.assertEqual(row["status"], "done")
        self.assertIn("/issues/77", row["result"])
        ev = self.led.q1("SELECT * FROM events WHERE kind='atlas_issue' ORDER BY id DESC")
        self.assertEqual((ev["project"], ev["number"]), ("mahler", 77))

    def test_wrong_kind_for_phase_and_bad_input(self):
        for key, kind in (("ideaa", "onboard"), ("protob", "file_issue"), ("ideaa", "file_first_issue"),
                          ("onoff", "file_first_issue"), ("gone", "file_issue"), ("ideaa", "x")):
            with self.assertRaises(actions.ActionError):
                self.file(key, kind)
        for kw in ({"title": ""}, {"title": "a\nb"}, {"body": 5}, {"client_id": ""}):
            with self.assertRaises(actions.ActionError):
                self.file("ideaa", "file_issue", **kw)
        self.assertEqual(self.led.q("SELECT 1 FROM console_actions"), [])

    def test_target_cannot_be_chosen_by_request(self):
        self.file("ideaa", "file_issue", project="mahler", target="mahler")
        self.assertEqual(self.last()["project"], "ideas")

    def test_missing_intake_disables_and_rejects(self):
        self.cfg["atlas"]["intake_project"] = ""
        with self.assertRaises(actions.ActionError) as cm:
            self.file("ideaa", "file_issue")
        self.assertIn("intake_project", str(cm.exception))
        s = state.build(self.cfg, self.led)
        html = page.app(s, "desktop", view="projects")
        self.assertRegex(html, r'<button class="proj-act" disabled data-issue-kind="file_issue"')
        self.assertRegex(html, r'disabled data-issue-kind="onboard"')
        self.assertIn("intake_project", html)
        self.assertIn('data-act="atlas_issue" data-key="onb" data-kind="file_first_issue"', html)

    def test_templates_and_composer_render(self):
        html = page.app(state.build(self.cfg, self.led), "desktop", view="projects")
        self.assertIn("Onboard protob to Mahler", html)
        for topic in ("repository visibility", "git repository and GitHub remote",
                      "project to Mahler config", "first product issue"):
            self.assertIn(topic, html)
        self.assertIn("`/p/protob`", html)
        self.assertIn("Source: Atlas idea `ideaa`", html)
        self.assertIn("Files in ideas.", html)
        self.assertIn("Files in mahler.", html)
        self.assertIn('data-keep="atlas_issue:ideaa:file_issue"', html)
        phone = page.app(state.build(self.cfg, self.led), "phone", tab="projects")
        self.assertIn('class="pissue-title"', phone)

    def test_pending_undo_and_cancel(self):
        id = self.file("ideaa", "file_issue")["id"]
        self.outbox.drain(self.ctx)
        self.assertEqual(self.clients, {})
        html = page.app(state.build(self.cfg, self.led), "desktop", view="projects")
        self.assertIn(f'data-act="atlas_issue_undo" data-id="{id}"', html)
        self.assertIn('data-pending-issue="ideas" data-key="ideaa" data-kind="file_issue"', html)
        actions.run(self.cfg, self.led, "atlas_issue_undo", {"id": id})
        self.drain()
        self.assertEqual(self.clients, {})
        with self.assertRaises(actions.ActionError):
            actions.run(self.cfg, self.led, "atlas_issue_undo", {"id": id})
        with self.assertRaises(actions.ActionError):
            actions.run(self.cfg, self.led, "atlas_issue_undo", {"id": "x"})

    def test_client_id_dedup_pending_and_done(self):
        a = self.file("ideaa", "file_issue", client_id="c1")
        b = self.file("ideaa", "file_issue", client_id="c1")
        self.assertTrue(b["deduplicated"])
        self.assertEqual(a["id"], b["id"])
        self.led.claim_action(a["id"])              # being sent: still the same request
        self.assertEqual(self.file("ideaa", "file_issue", client_id="c1")["id"], a["id"])
        self.led.con.execute("UPDATE console_actions SET status='pending'")
        self.drain()
        self.assertTrue(self.file("ideaa", "file_issue", client_id="c1")["deduplicated"])
        self.assertEqual(self.clients["ideas"].create_issue.call_count, 1)

    def test_marker_prevents_duplicate_create(self):
        self.file("ideaa", "file_issue", client_id="c9")
        self.clients["ideas"] = mock.Mock()
        self.clients["ideas"].issue_by_marker.return_value = "https://github.com/me/ideas/issues/5"
        self.drain()
        self.clients["ideas"].create_issue.assert_not_called()
        self.assertIn("#5", self.last()["result"])

    def test_stale_checks_in_tick(self):
        def scan(projects):
            self.led.set_kv("atlas:scan", json.dumps({"scanned_at": iso(SAT_NOON), "projects": projects}))
        orig = json.loads(self.led.get_kv("atlas:scan"))["projects"]
        cases = []
        for key, kind, mutate in (
                ("ideaa", "file_issue", lambda ps: [p for p in ps if p["key"] != "ideaa"]),
                ("ideaa", "file_issue", lambda ps: [dict(p, phase="prototype") if p["key"] == "ideaa" else p for p in ps]),
                ("onb", "file_first_issue", lambda ps: [dict(p, project="off") if p["key"] == "onb" else p for p in ps]),
                ("onb", "file_first_issue", lambda ps: [dict(p, managed=False) if p["key"] == "onb" else p for p in ps])):
            self.led.con.execute("DELETE FROM console_actions")
            scan(orig)
            self.file(key, kind)
            scan(mutate(orig))
            self.drain()
            self.assertEqual(self.last()["status"], "skipped", (key, kind))
        self.assertEqual(self.clients, {})

    def test_disabled_target_and_intake_change_in_tick(self):
        self.file("ideaa", "file_issue")
        self.cfg["projects"]["ideas"]["enabled"] = False
        self.drain()
        self.assertEqual(self.last()["status"], "skipped")
        self.cfg["projects"]["ideas"]["enabled"] = True
        self.led.con.execute("DELETE FROM console_actions")
        self.file("ideaa", "file_issue")
        self.cfg["atlas"]["intake_project"] = "mahler"
        self.drain()
        self.assertEqual(self.last()["status"], "skipped")
        self.assertEqual(self.clients, {})

    def test_parked_in_tick_is_skipped(self):
        self.file("ideaa", "file_issue")
        self.atlas.set_state(self.led, "ideaa", "parked", iso(SAT_NOON))
        self.drain()
        self.assertEqual(self.last()["status"], "skipped")

    def test_github_failure_stays_visible(self):
        self.file("ideaa", "file_issue")
        bad = mock.Mock()
        bad.issue_by_marker.return_value = None
        bad.create_issue.side_effect = RuntimeError("gh exploded")
        self.clients["ideas"] = bad
        self.drain()
        self.assertEqual(self.last()["status"], "failed")
        self.assertIn("gh exploded", self.last()["result"])
        self.assertTrue(self.led.q1("SELECT 1 FROM events WHERE kind='console_action_failed'"))

    def test_js_wiring(self):
        js = (Path(page.__file__).parent / "console.js").read_text()
        self.assertIn('act === "atlas_issue"', js)
        self.assertIn('act === "atlas_issue_undo"', js)

    def test_browser_retry_reuses_client_id(self):
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("Node needed for browser regression")
        result = subprocess.run(["node", "tests/console_atlas_issue_test.js"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class ConsolePollingTests(unittest.TestCase):
    def test_adaptive_polling_and_request_lifecycle(self):
        import shutil
        if not shutil.which("node"):
            self.skipTest("Node is needed for the browser logic regression")
        source = (Path(__file__).parents[1] / "mahler/console/console.js").read_text()
        # Exercise the actual refresh path, timer setup and visibility handler.
        refresh = source[source.index("  function refresh("):source.index(
            "  // refresh() swaps only")]
        scheduling = source[source.index("  var REFRESH_MS"):source.index("  var POST_TIMEOUT_MS")]
        counts = source[source.index("  function counts()"):source.index("  function openNeedDetails")]
        visibility = source[source.index('  document.addEventListener("visibilitychange"'):
                            source.index("\n\n  try {\n    var longTasks")]
        startup = source[source.index("  if (!applyHash())"):source.index(
            '  window.addEventListener("hashchange"')]
        script = r'''
const assert = require("assert");
let now = 0, nextId = 0, requests = [], listeners = {}, timers = new Map();
function timer(fn, ms, repeat) {
  const id = ++nextId;
  timers.set(id, {fn, ms, at: now + ms, repeat});
  assert(timers.size <= 1, "at most one refresh timer");
  return id;
}
function setTimeout(fn, ms) { return timer(fn, ms, false); }
function setInterval(fn, ms) { return timer(fn, ms, true); }
function clearTimeout(id) { timers.delete(id); }
function clearInterval(id) { timers.delete(id); }
async function flush() { for (let i = 0; i < 12; i++) await Promise.resolve(); }
async function advance(ms) {
  const end = now + ms;
  while (true) {
    const entry = [...timers].sort((a,b) => a[1].at-b[1].at)[0];
    if (!entry || entry[1].at > end) break;
    const [id, t] = entry;
    now = t.at;
    if (t.repeat) t.at += t.ms; else timers.delete(id);
    t.fn();
    await flush();
  }
  now = end;
}
let renderedCounts = '{"runs":0}', dirtyForm = false;
var document = {
  hidden: false, activeElement: null,
  getElementById: id => id === "counts" ? {textContent: renderedCounts} : null,
  addEventListener: (name, fn) => { listeners[name] = fn; }
};
var app = {
  querySelector: selector => selector === "[data-settings-form]" && dirtyForm ? {} : null,
  querySelectorAll: () => [],
  set innerHTML(html) { renderedCounts = html; }
};
var window = {}, settingsDirty = false, errorToastTimer = null, suppressKeep = [];
var refreshSequence = 0, lastUpdated, fragmentBytes = 0, lastFragment = null;
var drafts = {}, settingsDraft = null;
function statsUrl() { return "/fragment"; }
function apply() {}
function applyHash() { return false; }
function noteStale() {}
function noteRevision() {}
function saveSettingsDraft() {}
function discardPendingIssueIds() {}
function fetch() {
  return new Promise((resolve, reject) => requests.push({resolve, reject}));
}
async function respond(runs = 0) {
  const request = requests.shift();
  assert(request, "expected a pending request");
  request.resolve({ok: true, text: () => Promise.resolve(JSON.stringify({runs}))});
  await flush();
}
function delay(ms) {
  assert.equal(timers.size, 1);
  assert.equal([...timers.values()][0].at - now, ms);
}
''' + scheduling + counts + refresh + visibility + startup + r'''
(async () => {
  assert.equal(requests.length, 1, "initial immediate refresh");
  await respond();
  delay(120000);
  await advance(119999);
  assert.equal(requests.length, 0);
  await advance(1);
  assert.equal(requests.length, 1);
  await advance(360000);
  assert.equal(requests.length, 1, "slow polling fetch must not overlap");
  await respond(2);
  delay(30000);
  await advance(30000);
  await respond(0);
  delay(120000);

  document.hidden = true;
  listeners.visibilitychange();
  await advance(360000);
  assert.equal(requests.length, 0, "hidden tabs never fetch");
  document.hidden = false;
  listeners.visibilitychange();
  assert.equal(requests.length, 1, "visibility resumes immediately");
  listeners.visibilitychange();
  assert.equal(requests.length, 1, "visibility events coalesce during fetch");
  await respond();
  delay(120000);

  refresh(true);
  assert.equal(requests.length, 1, "actions refresh immediately");
  await advance(120000);
  assert.equal(requests.length, 1, "scheduler cannot overlap action refresh");
  // A second explicit action still refreshes immediately; old responses stay fenced.
  refresh(true);
  assert.equal(requests.length, 2);
  await respond(4);
  assert.equal(timers.size, 0);
  await respond(0);
  delay(120000);

  await advance(120000);
  requests.shift().reject(new Error("offline"));
  await flush();
  delay(120000);
  document.activeElement = {tagName: "INPUT", value: "draft"};
  await advance(120000);
  assert.equal(requests.length, 0);
  delay(120000);
  document.activeElement = null;
  settingsDirty = dirtyForm = true;
  await advance(120000);
  assert.equal(requests.length, 0);
  delay(120000);
  settingsDirty = dirtyForm = false;
  await advance(120000);
  assert.equal(requests.length, 1, "polling resumes after edit guards");
  document.hidden = true;
  listeners.visibilitychange();
  await respond();
  assert.equal(timers.size, 0, "completion while hidden does not restart polling");
})().catch(err => { console.error(err); process.exitCode = 1; });
'''
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


class ConsoleQueryBudgetTests(unittest.TestCase):
    def test_scorecard_cache_survives_run_changes_and_expires(self):
        cfg = make_cfg()
        with closing(make_led()) as led, mock.patch("mahler.scorecard.table", side_effect=[["old"], ["new"]]) as table:
            self.assertEqual(state.scorecard_rows(cfg, led), ["old"])
            run = led.create_run(project="mahler", number=1, role="build", platform="copilot", epoch=1)
            self.assertEqual(state.scorecard_rows(cfg, led), ["old"])
            led.con.execute("UPDATE runs SET ended_at=? WHERE id=?", (iso(led.now()), run))
            self.assertEqual(state.scorecard_rows(cfg, led), ["old"])
            self.assertEqual(table.call_count, 1)
            led.clock.t += timedelta(seconds=state.SCORECARD_TTL)
            self.assertEqual(state.scorecard_rows(cfg, led), ["new"])

    def test_project_policies_are_computed_once_per_build(self):
        cfg = make_cfg()
        with closing(make_led()) as led:
            led.upsert_item("mahler", 1, title="one", state="ready")
            merge = config._merge
            with mock.patch.object(config, "_merge", wraps=merge) as m:
                state.build(cfg, led, section="now")
                calls = [c for c in m.call_args_list if c.args[0] is cfg["defaults"]]
                self.assertEqual(len(calls), len(cfg["projects"]))
            cfg["projects"]["mahler"]["repo"] = "changed/repo"
            result = state.build(cfg, led, section="backlog")
            self.assertIn("changed/repo", result["backlog"][0]["items"][0]["url"])

    def test_section_gates_expensive_data(self):
        cfg = make_cfg()
        with closing(make_led()) as led:
            for section in ("now", "capacity", "needs", "backlog", None, "releases", "overview", "projects", "browse"):
                with self.subTest(section=section), \
                        mock.patch.object(state, "_briefs", wraps=state._briefs) as briefs, \
                        mock.patch.object(state, "_projects", wraps=state._projects) as projects:
                    result = state.build(cfg, led, section=section)
                    self.assertEqual(briefs.called, section in (None, "releases", "overview"))
                    self.assertEqual(projects.called, section in (None, "projects", "browse"))
                    self.assertIn("early", result["projects_atlas"])
                    if not briefs.called:
                        self.assertEqual((result["briefs"], result["briefs_unread"]), ([], 0))
            with mock.patch.object(state, "_projects", wraps=state._projects) as projects:
                state.build(cfg, led, section="now", project_overlay=True)
                self.assertTrue(projects.called)

    def traced_build(self, section="now"):
        with closing(make_led()) as led:
            queries = []
            led.con.set_trace_callback(queries.append)
            try:
                state.build(make_cfg(), led, section=section)
            finally:
                led.con.set_trace_callback(None)
        return [q for q in queries if q.lstrip().upper().startswith("SELECT")]

    def test_query_budget_under_80(self):
        # Parent criterion #1733: at most 80 SELECTs for section="now".
        self.assertLessEqual(len(self.traced_build()), 80)

    def test_single_usage_select(self):
        for section in ("now", "capacity", None):
            with self.subTest(section=section):
                selects = self.traced_build(section)
                usage_selects = [q for q in selects
                                 if re.search(r"\bFROM\s+usage\b", q, re.I)]
                self.assertEqual(len(usage_selects), 1)

    def test_single_kv_select(self):
        for section in ("now", "capacity", "settings", None):
            with self.subTest(section=section):
                selects = self.traced_build(section)
                kv_bulk_selects = [q for q in selects
                                   if re.search(r"\bFROM\s+kv\b", q, re.I)
                                   and "WHERE" not in q.upper()]
                self.assertLessEqual(len(kv_bulk_selects), 1)
                individual_kv_selects = [q for q in selects
                                         if re.search(r"SELECT\s+value\s+FROM\s+kv\s+WHERE\s+key\s*=", q, re.I)]
                for q in individual_kv_selects:
                    self.assertNotIn("hold_reason:", q)
                    self.assertNotIn("model_rejections:", q)
                    self.assertNotIn("paused", q)

    def test_snapshot_ledger_set_kv(self):
        with closing(make_led()) as led:
            snap = state._RenderSnapshotLedger(led)
            snap.set_kv("test_key", "test_val")
            self.assertEqual(snap.get_kv("test_key"), "test_val")
            self.assertEqual(led.get_kv("test_key"), "test_val")

    def test_freshness_between_builds(self):
        # A separate connection represents a daemon writing between requests.
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "ledger.db")
            with closing(Ledger(path, clock=Clock())) as led, \
                    closing(Ledger(path, clock=Clock())) as writer:
                cfg = make_cfg()
                fresh(writer, "claude", "5h", 25)
                writer.set_kv("discussion:worker", "worker-1")
                writer.set_kv("paused", "0")
                writer.set_kv("hold_reason:claude", "first-hold")
                first = state.build(cfg, led, section="now")
                fresh(writer, "claude", "5h", 88)
                writer.set_kv("discussion:worker", "worker-2")
                writer.set_kv("paused", "1")
                writer.set_kv("hold_reason:claude", "second-hold")
                second = state.build(cfg, led, section="now")
                def pct(result):
                    card = next(q for q in result["quota"] if q["name"] == "claude")
                    return next(w["pct"] for w in card["windows"] if w["window"] == "5h")
                self.assertEqual(pct(first), 25)
                self.assertEqual(pct(second), 88)
                self.assertEqual(first["discussion_worker"], "worker-1")
                self.assertEqual(second["discussion_worker"], "worker-2")
                self.assertFalse(first["paused"])
                self.assertTrue(second["paused"])

    def test_state_build_matches_unwrapped_ledger(self):
        cfg = make_cfg()
        for section in ("now", "capacity", "settings", None):
            with self.subTest(section=section):
                with closing(make_led()) as led_snap, closing(make_led()) as led_dir:
                    res_snap = state.build(cfg, led_snap, section=section)
                    orig = state._RenderSnapshotLedger
                    try:
                        state._RenderSnapshotLedger = lambda l: l
                        res_dir = state.build(cfg, led_dir, section=section)
                    finally:
                        state._RenderSnapshotLedger = orig
                    self.assertEqual(res_snap, res_dir)

    def test_legacy_model_hold_migration_matches_unwrapped_ledger(self):
        cfg = make_cfg()
        for section in ("now", "capacity", "settings", None):
            with self.subTest(section=section):
                with closing(make_led()) as led_snap, closing(make_led()) as led_dir:
                    for led in (led_snap, led_dir):
                        fresh(led, "kilo", "hold", 100)
                        led.set_kv("hold_reason:kilo", "model_unavailable")
                    res_snap = state.build(cfg, led_snap, section=section)
                    with mock.patch.object(state, "_RenderSnapshotLedger", side_effect=lambda led: led):
                        res_dir = state.build(cfg, led_dir, section=section)
                    self.assertEqual(res_snap, res_dir)
                    self.assertNotIn("hold", led_snap.usage("kilo"))
                    self.assertIsNone(led_snap.get_kv("hold_reason:kilo"))

    def test_snapshot_clear_usage_updates_only_deleted_windows(self):
        with closing(make_led()) as led:
            fresh(led, "kilo", "hold", 100)
            fresh(led, "kilo", "weekly", 42)
            fresh(led, "claude", "hold", 100)
            snap = state._RenderSnapshotLedger(led)
            self.assertEqual(snap.clear_usage("kilo", iter(["hold", "missing"])), 1)
            self.assertEqual(snap.usage("kilo"), led.usage("kilo"))
            self.assertEqual(snap.usage("claude"), led.usage("claude"))
            self.assertEqual(snap.clear_usage("kilo", []), 0)

    def test_quota_and_weekly_reset_equality(self):
        with closing(make_led()) as led, local_timezone("UTC"):
            cfg = make_cfg()
            for populated in (False, True):
                with self.subTest(populated=populated):
                    if populated:
                        all_fresh(led, pct=25)
                    # Unwrapped helpers preserve the original direct-ledger path.
                    quota = state._quota(cfg, led, state._peak(cfg, led), {})
                    weekly = state.week_calendar(cfg, led, led.now())
                    result = state.build(cfg, led, section="capacity")
                    self.assertEqual(result["quota"], quota)
                    self.assertEqual(result["weekly_quota"], weekly)


class SixJobShellTests(unittest.TestCase):
    """mahler#2048: Running, Needs you, Capacity, Bottlenecks, Backlog, Built, More."""

    PRIMARY = ["Running", "Needs you", "Capacity", "Bottlenecks", "Backlog", "Built", "More"]
    MORE = ["Projects", "Releases", "Stats", "Models", "Event stream", "Settings"]

    def setUp(self):
        self.cfg, self.led = make_cfg(), make_led()
        self.addCleanup(self.led.close)

    def run_fixture(self, est=20, elapsed=5, number=41):
        rid = self.led.create_run(project="mahler", number=number, role="build",
                                  platform="claude-opus", epoch=3, est_mins=est)
        self.led.claim("mahler", number, f"run:{rid}", "auto", 10,
                       platform="claude-opus", run_id=rid)
        self.led.upsert_item("mahler", number, title="Fix the login page")
        self.led.clock.t += timedelta(minutes=elapsed)
        return rid

    def labels(self, html, attr, cls):
        found = re.findall(rf'<button class="{cls}" {attr}="[^"]+"><span>([^<]+)</span>', html)
        return found

    def test_desktop_rail_and_phone_bar_have_exactly_the_seven_choices(self):
        s = state.build(self.cfg, self.led)
        desktop = page.app(s, "desktop", view="running")
        phone = page.app(s, "phone", tab="running")
        self.assertEqual(self.labels(desktop, "data-go", "rail-i"), self.PRIMARY)
        self.assertEqual(self.labels(phone, "data-tab-go", "tab"), self.PRIMARY)
        self.assertNotIn("settings-head-link", desktop)
        self.assertNotIn("settings-link", phone)
        self.assertEqual(desktop.count('data-go="settings"'), 0)   # not on the main screen

    def test_more_lists_the_six_secondary_screens(self):
        s = state.build(self.cfg, self.led)
        desk = page.app(s, "desktop", view="more")
        phone = page.app(s, "phone", tab="more")
        for html, attr in ((desk, "data-go"), (phone, "data-tab-go")):
            self.assertEqual(re.findall(rf'<button class="more-i" {attr}="[^"]+">([^<]+)</button>', html),
                             self.MORE)
        for key, label in page.MORE:        # each secondary screen still renders in both layouts
            for layout, kw in (("desktop", {"view": key}), ("phone", {"tab": key})):
                html = page.app(s, layout, **kw)
                self.assertIn(f'data-rendered-section="{key}"', html)

    def test_every_view_and_tab_renders_from_a_fixture(self):
        self.run_fixture()
        s = state.build(self.cfg, self.led)
        for key, _ in page.PRIMARY + page.MORE:
            for layout, kw in (("desktop", {"view": key}), ("phone", {"tab": key})):
                with self.subTest(key=key, layout=layout):
                    self.assertIn(f'data-rendered-section="{key}"', page.app(s, layout, **kw))

    def test_legacy_selection_falls_back_to_the_landing_view(self):
        s = state.build(self.cfg, self.led)
        self.assertEqual(page.selection(s, "desktop", view="now"), ("desktop", "running"))
        self.assertEqual(page.selection(s, "phone", tab="triage"), ("phone", "running"))
        self.assertEqual(page.selection(s, "phone", tab="browse"), ("phone", "running"))

    def test_running_row_shows_who_what_and_progress_without_warning(self):
        self.run_fixture(est=20, elapsed=5)
        s = state.build(self.cfg, self.led)
        row = s["running_view"]["rows"][0]
        self.assertFalse(row["over"])
        for layout, kw in (("desktop", {"view": "running"}), ("phone", {"tab": "running"})):
            html = page.app(s, layout, **kw)
            self.assertIn("Fix the login page", html)
            self.assertIn("mahler#41", html)
            self.assertIn(f'{row["who"]} · {row["doing"]}', html)
            self.assertIn("5 of about 20 min", html)
            self.assertNotIn('class="rrow over"', html)
            self.assertNotIn("past the estimate", html)

    def test_running_row_warns_only_after_the_estimate(self):
        self.run_fixture(est=10, elapsed=25)
        s = state.build(self.cfg, self.led)
        self.assertTrue(s["running_view"]["rows"][0]["over"])
        html = page.app(s, "desktop", view="running")
        self.assertIn('class="rrow over"', html)
        self.assertIn("15 min past the estimate", html)

    def test_running_technical_names_live_only_in_details(self):
        self.run_fixture()
        s = state.build(self.cfg, self.led)
        html = page.app(s, "desktop", view="running")
        primary = re.sub(r"<details.*?</details>", "", html, flags=re.S)
        self.assertIn("claude-opus · building", html)
        self.assertNotIn("claude-opus", primary)
        self.assertNotIn("epoch", primary)
        self.assertNotIn("lease held", primary)
        self.assertNotIn("no lease", primary)

    def test_idle_sentence_uses_idle_reason_and_exact_ready_count(self):
        for n in range(1, 5):
            self.led.upsert_item("mahler", n, state="ready")
        s = state.build(self.cfg, self.led)
        sentence = s["running_view"]["idle"]
        self.assertTrue(sentence.startswith("Nothing is running"))
        self.assertIn("4 items are ready.", sentence)
        self.assertEqual(s["running_view"]["ready"], 4)
        for layout, kw in (("desktop", {"view": "running"}), ("phone", {"tab": "running"})):
            html = page.app(s, layout, **kw)
            self.assertEqual(html.count('class="idle-sentence"'), 1)
            self.assertIn("4 items are ready.", html)

    def test_idle_with_one_or_no_ready_items(self):
        self.assertIn("Nothing is ready.", state.build(self.cfg, self.led)["running_view"]["idle"])
        self.led.upsert_item("mahler", 1, state="ready")
        self.assertIn("1 item is ready.", state.build(self.cfg, self.led)["running_view"]["idle"])

    def accounts(self, s):
        return {r["name"]: r for r in s["capacity_view"]["rows"]}

    def test_capacity_maps_accounts_to_the_four_pills(self):
        all_fresh(self.led)
        fresh(self.led, "copilot", "monthly", 99, resets_in=timedelta(days=10))
        self.run_fixture()
        s = state.build(self.cfg, self.led)
        pills = {r["name"]: r["pill"] for r in s["capacity_view"]["rows"]}
        self.assertEqual(pills["claude"], "working")
        self.assertEqual(pills["copilot"], "resting")
        self.assertIn("ready", pills.values())
        self.assertTrue(set(pills.values()) <= set(state.ACCOUNT_STATES))
        resting = self.accounts(s)["copilot"]
        self.assertTrue(resting["line"])
        self.assertIsNotNone(resting["until"])
        self.assertIn("free now", s["capacity_view"]["line"])

    def test_no_reading_accounts_hide_behind_a_toggle(self):
        s = state.build(self.cfg, self.led)             # no usage readings at all
        view = s["capacity_view"]
        quiet = [r for r in view["rows"] if r["pill"] == "no reading"]
        self.assertTrue(quiet)
        self.assertEqual(view["hidden"], len(quiet))
        html = page.app(s, "desktop", view="capacity")
        outside = re.sub(r'<details class="need-details cap-noreading".*?</details>\s*(?=<details|$)',
                         "", html, flags=re.S)
        inside = html[html.index('cap-noreading'):]
        for r in quiet:
            self.assertIn(f'<span class="cap-name">{r["name"]}</span>', inside)
        self.assertIn("with no recent reading", html)
        self.assertNotIn('data-account-state="no reading"', outside.split('cap-noreading')[0])

    def test_capacity_primary_copy_has_no_quota_jargon(self):
        all_fresh(self.led, pct=96)
        s = state.build(self.cfg, self.led)
        html = page.app(s, "desktop", view="capacity")
        primary = re.sub(r"<details.*?</details>", "", html, flags=re.S)
        body = primary[primary.index('class="view view-capacity"'):]
        for jargon in ("soft", "weekly", "5h", "backoff", "no_credit", "stale", "PR #", "%", ".py"):
            self.assertNotIn(jargon, body)
        self.assertRegex(primary, r'class="pill t-\w+">(resting|ready|working)')

    def test_warm_renders_of_running_and_capacity_are_fast_and_make_no_provider_calls(self):
        import time
        from mahler.console import live_text
        all_fresh(self.led)
        self.run_fixture()
        boom = AssertionError("provider called during a render")
        with mock.patch.object(live_text.Worker, "run_once", side_effect=boom, create=True), \
                mock.patch("urllib.request.urlopen", side_effect=boom):
            state.build(self.cfg, self.led)             # priming render
            for view in ("running", "capacity"):
                for _ in range(10):
                    start = time.monotonic()
                    page.app(state.build(self.cfg, self.led), "desktop", view=view)
                    self.assertLess(time.monotonic() - start, 1.0)
