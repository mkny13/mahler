"""Models state from synthetic run history."""
import json
import os
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests import console_snapshot

from mahler import config
from mahler.console import actions, page, state
from mahler.ledger import Ledger, iso


class RunningLogStateTests(unittest.TestCase):
    def test_build_with_non_object_log_lines(self):
        with tempfile.TemporaryDirectory() as tmp, closing(Ledger(":memory:")) as led:
            log = os.path.join(tmp, "run.log")
            with open(log, "w") as f:
                f.write("42\nnull\n[1,2]\n")
            cfg = config.resolve_platforms(config._merge(
                config.DEFAULTS, {"projects": {"p": {"enabled": True}}}))
            led.upsert_item("p", 1, title="Running", state="working")
            run_id = led.create_run(project="p", number=1, role="build",
                                    platform="claude", epoch=1, log_path=log)
            with mock.patch.object(config, "STATE", tmp), mock.patch.object(config, "load", return_value=cfg):
                built = state.build(cfg, led, section="running")
            row, = built["runs"]
            self.assertEqual(row["id"], run_id)
            self.assertEqual((row["status"], row["status_tone"]), ("running", "mut"))


class TickHealthDisplayTests(unittest.TestCase):
    def test_duration_missing_and_completed_not_interrupted(self):
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with closing(Ledger(":memory:", clock=lambda: now)) as led:
            cfg = config.resolve_platforms(config._merge(config.DEFAULTS, {"projects": {}}))
            built = state.build(cfg, led)
            self.assertIsNone(built["tick_health"]["last_duration_seconds"])
            self.assertIn("unknown", page._banners(built).lower())
            record = {"started_at": iso(now), "completed_at": iso(now),
                      "elapsed_seconds": 125, "status": "completed",
                      "stalls": [], "skipped_passes": [], "loadavg": None}
            led.record_tick_health(record, 600)
            led.record_tick_health({**record, "status": "interrupted",
                                    "elapsed_seconds": 5}, 600)
            built = state.build(cfg, led)
            self.assertEqual(built["tick_health"]["last_duration_seconds"], 125)
            self.assertIn("2 min", page._banners(built))

    def test_bootstrap_grace_and_stale_banner_clear_on_completion(self):
        from mahler import tick_health
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        clock = [now]
        with closing(Ledger(":memory:", clock=lambda: clock[0])) as led:
            cfg = config.resolve_platforms(config._merge(config.DEFAULTS, {"projects": {}}))
            with mock.patch("mahler.notify.send"):
                tick_health.check_stale(led, cfg, now)
                for seconds, stale in ((-100, False), (900, False), (901, True)):
                    clock[0] = now + timedelta(seconds=seconds)
                    built = state.build(cfg, led)
                    self.assertEqual(any(b["kind"] == "TICK HEALTH STALE"
                                         for b in built["banners"]), stale)
                record = {"started_at": iso(now), "completed_at": iso(clock[0]),
                          "elapsed_seconds": 10, "status": "completed",
                          "stalls": [], "skipped_passes": [], "loadavg": None}
                led.record_tick_health(record, 600)
                self.assertFalse(any(b["kind"] == "TICK HEALTH STALE"
                                     for b in state.build(cfg, led)["banners"]))


class ModelsTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)

    def test_models_copy_tone_and_drilldown_for_every_size(self):
        for number, size in enumerate((None, '', 's'), 1):
            self.led.upsert_item('p', number)
            self.led.create_run(project='p', number=number, role='build',
                                size=size, platform='slot', model='Luna',
                                effort='low', epoch=1, status='ended',
                                ended_at=iso(self.now), outcome='DONE',
                                exit_code=0, cost_usd=.04, actual_mins=6, pid=123)
        data = state.models(self.led, {})
        self.assertEqual(state.MODELS_LABEL, 'Models')
        self.assertEqual([g['title'] for g in data['groups']],
                         ['Build · unknown size', 'Build · unknown size', 'Build · s'])
        for group in data['groups']:
            row, = group['rows']
            self.assertIn('Luna · low', row['text'])
            self.assertIn('1 of 1 done first try', row['text'])
            self.assertIn('~$0.04 each · $0.04 per success · 6 min', row['text'])
            self.assertIn('unproven', row['text'])
            self.assertEqual(row['tone'], 'mut')
            self.assertEqual(row['details_label'], 'Run outcomes')
            self.assertIn('success: DONE with no adverse evidence', row['details'][0])
        self.assertIn('Pending and excluded runs do not count.', data['note'])

    def test_zero_scored_rows_collapse_under_one_disclosure(self):
        self.led.upsert_item('p', 1)
        self.led.create_run(project='p', number=1, role='build', size='s',
                            platform='slot', model='Idle', effort='low', epoch=1,
                            status='ended', ended_at=iso(self.now),
                            outcome='not claimed', exit_code=0, pid=123)
        self.led.upsert_item('p', 2)
        self.led.create_run(project='p', number=2, role='build', size='s',
                            platform='slot', model='Real', effort='low', epoch=1,
                            status='ended', ended_at=iso(self.now),
                            outcome='DONE', exit_code=0, pid=123)
        data = state.models(self.led, {})
        self.assertEqual(len(data['groups']), 1)
        self.assertIn('Real', data['groups'][0]['rows'][0]['text'])
        self.assertEqual(len(data['no_scored']), 1)
        self.assertIn('0 of 0', data['no_scored'][0]['text'])
        html = page._model_rows({'models': data})
        self.assertEqual(html.count('No scored runs'), 1)
        self.assertLess(html.index('Real'), html.index('No scored runs'))
        self.assertGreater(html.index('Idle'), html.index('No scored runs'))

    def test_empty_state(self):
        data = state.models(self.led, {})
        self.assertEqual(data['groups'], [])
        self.assertEqual(data['empty'], 'No attempts in this window.')


    def test_large_history_has_bounded_outcomes_and_fragment(self):
        from mahler.console import page
        from mahler.scorecard import table
        from test_console import make_cfg

        for number in range(1, 122):
            self.led.upsert_item('p', number)
            self.led.create_run(project='p', number=number, role='build',
                                size='s', platform='slot', model='Luna',
                                effort='low', epoch=1, status='ended',
                                ended_at=iso(self.now), outcome='DONE', exit_code=0, pid=123)
        cfg = make_cfg()
        row = state.models(self.led, cfg)['groups'][0]['rows'][0]
        self.assertEqual(len(row['details']), 21)
        self.assertTrue(row['details'][0].startswith('Run 121 ·'))
        self.assertTrue(row['details'][19].startswith('Run 102 ·'))
        self.assertEqual(row['details'][20], '…and 101 earlier runs')
        self.assertIn('121 of 121 done first try', row['text'])
        self.assertEqual(len(table(self.led, cfg)[0]['attempts']), 121)
        fragment = console_snapshot.app(state.build(cfg, self.led))
        self.assertEqual(fragment.count('<p>Run '), 40)  # 20 per layout
        self.assertEqual(fragment.count('…and 101 earlier runs'), 2)
        self.assertLess(len(fragment.encode()), 300_000)

    def test_refresh_skips_identical_fragments_but_clears_submitted_drafts(self):
        import shutil
        import subprocess
        from mahler.console import page
        if not shutil.which('node'):
            self.skipTest('Node is needed for browser regression')
        script = page.JS[page.JS.index('  var REFRESH_MS'):page.JS.index('  var POST_TIMEOUT_MS')]
        script += page.JS[page.JS.index('  function counts()'):page.JS.index('  function openNeedDetails')]
        script += page.JS[page.JS.index('  var lastFragment'):page.JS.index('  // refresh() swaps')]
        script += page.JS[page.JS.index('  function discardPendingIssueIds(container, keep) {'):
                          page.JS.index('  function markSeen()')]
        script += r'''
const assert = require('assert');
let swaps = 0, applies = 0, revisions = 0, html = 'first';
function setTimeout() { return 1; }
function clearTimeout() {}
let app = {querySelector: () => null, querySelectorAll: () => [], set innerHTML(v) { swaps++; }};
let document = {hidden: false, activeElement: null, getElementById: () => null};
let settingsDirty = false, errorToastTimer = null, suppressKeep = [];
let window = {console};
function statsUrl() { return '/fragment'; }
function apply() { applies++; }
function noteRevision() { revisions++; }
function fetch() { return Promise.resolve({ok: true, text: () => Promise.resolve(html)}); }
(async () => {
  await refresh();
  await refresh();
  await refresh(true);
  assert.deepStrictEqual([swaps, applies, revisions], [1, 2, 1]);
  html = 'changed';
  await refresh();
  assert.deepStrictEqual([swaps, applies, revisions], [2, 3, 2]);
  suppressKeep = ['submitted'];
  await refresh(true);
  assert.deepStrictEqual([swaps, applies, revisions], [3, 4, 3]);
})().catch(err => { console.error(err); process.exit(1); });
'''
        subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)


class PostMergePausedBannerTests(unittest.TestCase):
    def test_legacy_pause_shows_cause_and_persistent_request(self):
        now = datetime(2026, 11, 1, tzinfo=timezone.utc)
        led = Ledger(':memory:', clock=lambda: now)
        self.addCleanup(led.close)
        led.set_kv('post_merge_paused:gw', '1')
        led.set_kv('post_merge_diagnostic:gw', json.dumps({
            'reason': 'HTTP 403', 'observed_at': '2026-11-01T00:00:00Z',
            'permission_request': 'Deployments: Read-only https://github.com/settings/apps https://github.com/settings/installations'}))
        banners = state._banners({'projects': {'gw': {}, 'other': {}}}, led, False, [], [], now)
        self.assertEqual(len(banners), 1)
        for text in ('HTTP 403', 'Deployments: Read-only', 'settings/installations',
                     'pause began before timestamp tracking', 'last re-probe',
                     'automatic', 'does not grant permissions'):
            self.assertIn(text, banners[0]['text'])

    def test_banner_shows_start_time_and_resume_action(self):
        now = datetime(2026, 10, 31, 12, tzinfo=timezone.utc)
        led = Ledger(':memory:', clock=lambda: now)
        self.addCleanup(led.close)
        cfg = {'projects': {'gw': {'enabled': True}, 'ok': {'enabled': True}}}
        self.assertEqual(state._banners(cfg, led, False, [], [], now), [])
        led.set_kv('post_merge_paused:gw', '1')
        led.set_kv('post_merge_paused_at:gw', '2026-10-29T18:40:00Z')
        banners = state._banners(cfg, led, False, [], [], now)
        self.assertEqual(len(banners), 1)
        self.assertEqual(banners[0]['act'], 'resume_post_merge')
        self.assertEqual(banners[0]['project'], 'gw')
        self.assertEqual(banners[0]['action'], 'Resume post-merge')
        self.assertIn('2026-10-29T18:40:00Z', banners[0]['text'])


class PriorityBoostConsoleTests(unittest.TestCase):
    def test_overview_menu_active_controls_and_switcher_marker(self):
        from test_serve import make_cfg

        now = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        led = Ledger(":memory:", clock=lambda: now)
        self.addCleanup(led.close)
        cfg = make_cfg()
        cfg["projects"]["other"] = {"enabled": True, "repo": "x/other",
                                    "path": "/unused"}
        led.start_priority_boost("mahler", "1d")
        snapshot = state.build(cfg, led, project_scope="other")
        for layout, selection in (("desktop", {"view": "overview"}),
                                  ("phone", {"tab": "overview"})):
            rendered = page.app(snapshot, layout, **selection)
            self.assertIn("left", rendered)
            self.assertIn("2026-10-02T12:00:00+00:00", rendered)
            self.assertIn("Extend", rendered)
            self.assertIn("Stop", rendered)
            self.assertIn("Replace with 1 hour", rendered)
            self.assertIn("Replace with 1 day", rendered)
            self.assertIn("Replace with 1 week", rendered)
            self.assertIn("▲", rendered)
            self.assertEqual(rendered.count("▲"), 1)
            self.assertIn('data-active-project="mahler"', rendered)
        self.assertIn("Replace the active priority boost for ", page.JS)
        self.assertIn("with \" + payload.project", page.JS)
        led.stop_priority_boost("mahler")
        inactive = state.build(cfg, led, project_scope="other")
        rendered = page.app(inactive, "desktop", view="overview")
        self.assertEqual(rendered.count('data-act="priority_boost_start"'), 3)
        self.assertEqual(rendered.count("1 hour"), 1)
        self.assertEqual(rendered.count("1 day"), 1)
        self.assertEqual(rendered.count("1 week"), 1)
        self.assertNotIn("▲", rendered)


class RecentProblemsTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 9, 26, 12, tzinfo=timezone.utc)
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)

    def test_window_kinds_and_descriptions(self):
        from datetime import timedelta
        for kind in state.PROBLEM_KINDS:
            self.led.event(kind, detail={'message': 'something failed'})
        self.led.event('console_ok')
        for hours in (24, 25, -1):
            self.led.con.execute('INSERT INTO events(at, kind, detail) VALUES(?,?,?)',
                                (iso(self.now - timedelta(hours=hours)), 'console_client_error', str(hours)))
        rows = state._recent_problems({}, self.led, self.now)
        self.assertEqual(len(rows), 4)
        self.assertIn('24', [r['text'] for r in rows])
        self.assertNotIn('25', [r['text'] for r in rows])
        self.assertNotIn('-1', [r['text'] for r in rows])
        self.assertEqual({r['kind'] for r in rows}, set(state.PROBLEM_KINDS))
        self.assertIn('message=something failed', [r['text'] for r in rows])

    def test_empty_bounded_and_newest_first(self):
        self.assertEqual(state._recent_problems({}, self.led, self.now), [])
        for i in range(12):
            self.led.event('console_action_failed', detail=f'{i}\n' + 'x' * 400)
        rows = state._recent_problems({}, self.led, self.now)
        self.assertEqual(len(rows), state.RECENT_PROBLEMS_SHOWN)
        self.assertTrue(rows[0]['text'].startswith('11 '))
        self.assertTrue(all(len(r['text']) <= 200 and '\n' not in r['text'] for r in rows))


class ScorecardCacheTests(unittest.TestCase):
    """mahler#532: the scorecard rescans all history, so pages that don't show
    it skip it and the rest reuse it until it goes stale."""

    def setUp(self):
        from test_console import make_cfg
        self.now = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.cfg = make_cfg()

    def table(self):
        from unittest import mock
        from mahler import scorecard
        return mock.patch.object(scorecard, 'table', wraps=scorecard.table)

    def test_views_without_measurements_never_build_it(self):
        with self.table() as table:
            for section in ('now', 'needs', 'test', 'backlog', 'triage', ''):
                s = state.build(self.cfg, self.led, section=section)
                self.assertIsNone(s['models'])
                self.assertEqual(s['measured_routes'], [])
        table.assert_not_called()

    def test_models_reuses_rows_across_run_changes_until_ttl(self):
        from datetime import timedelta
        with self.table() as table:
            state.build(self.cfg, self.led, section='models')
            state.build(self.cfg, self.led, section='capacity')
            self.assertEqual(table.call_count, 1)
            self.led.upsert_item('p', 1)
            self.led.create_run(project='p', number=1, role='build', platform='slot',
                                epoch=1, status='ended', ended_at=iso(self.now), outcome='DONE')
            state.build(self.cfg, self.led, section='models')
            self.assertEqual(table.call_count, 1)
            self.now += timedelta(seconds=state.SCORECARD_TTL + 1)
            state.build(self.cfg, self.led, section='models')
            self.assertEqual(table.call_count, 2)

    def test_full_state_still_includes_measurements(self):
        s = state.build(self.cfg, self.led)
        self.assertIsNotNone(s['models'])

    def test_separate_ledgers_do_not_share_a_cache(self):
        other = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(other.close)
        with self.table() as table:
            state.build(self.cfg, self.led, section='models')
            state.build(self.cfg, other, section='models')
        self.assertEqual(table.call_count, 2)


class WeeklyQuotaTests(unittest.TestCase):
    def setUp(self):
        from local_timezone import local_timezone
        self.tz = local_timezone('America/New_York')
        self.tz.__enter__()
        self.addCleanup(self.tz.__exit__, None, None, None)
        self.now = datetime(2026, 9, 23, 16, tzinfo=timezone.utc)
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.cfg = {'platforms': {}, 'routing': {'build': []}}

    def pool(self, name, reset=None, window='weekly', **conf):
        self.cfg['platforms'][name] = {'windows': [window], **conf}
        self.cfg['routing']['build'].append(name)
        if reset is not None:
            self.led.record_usage(name, window, 42, reset)

    def view(self):
        return state.week_calendar(self.cfg, self.led, self.now)

    def test_week_boundary_grouping_and_routing_order(self):
        self.pool('sat', '2026-09-27T00:00:00Z')
        self.pool('z-first', '2026-09-27T17:40:00Z')
        self.pool('a-second', '2026-09-27T17:40:00Z')
        self.pool('earlier', '2026-09-27T16:00:00Z')
        v = self.view()
        self.assertEqual(v['lines'], [
            {'day': 'Sun', 'time': '12:00', 'names': ['earlier']},
            {'day': 'Sun', 'time': '13:40', 'names': ['z-first', 'a-second']},
            {'day': 'Sat', 'time': '20:00', 'names': ['sat']}])
        for key in ('days', 'hours', 'markers', 'summary', 'legend'):
            self.assertNotIn(key, v)

    def test_past_weekly_reset_rolls_to_next_occurrence(self):
        self.pool('past-sunday', '2026-09-20T17:40:00Z')
        past = self.view()['lines']
        self.led.record_usage('past-sunday', 'weekly', 42, '2026-09-27T17:40:00Z')
        self.assertEqual(past, self.view()['lines'])
        self.assertEqual(past, [{'day': 'Sun', 'time': '13:40', 'names': ['past-sunday']}])

    def test_unknown_unmetered_and_monthly(self):
        self.pool('unknown')
        self.pool('malformed', 'bad timestamp')
        self.pool('free', metered=False)
        self.pool('short-window', window='5h')
        self.pool('monthly', '2026-09-24T01:30:00Z', 'monthly')
        self.pool('next-month', '2026-10-01T00:00:00Z', 'monthly')
        self.pool('past-monthly', '2026-09-21T00:00:00Z', 'monthly')
        v = self.view()
        self.assertEqual(v['unknown'], ['unknown', 'malformed'])
        self.assertEqual(v['unmetered'], ['free', 'short-window'])
        self.assertEqual(v['lines'], [{'day': 'Wed', 'time': '21:30', 'names': ['monthly']}])
        self.assertEqual(v['outside'], ['next-month · monthly · Wed 30 Sep 20:00'])

    def test_latest_non_routed_alias_reading_counts_shared_group_once(self):
        self.pool('work-low', '2026-09-21T00:00:00Z', quota_group='work')
        self.pool('work-medium', quota_group='work')
        self.cfg['platforms']['work-alias'] = {'quota_group': 'work'}
        self.now += timedelta(seconds=1)
        self.led.record_usage('work-alias', 'weekly', 42, '2026-09-24T01:30:00Z')
        self.assertEqual(self.view()['lines'], [
            {'day': 'Wed', 'time': '21:30', 'names': ['work']}])

    def test_empty(self):
        self.assertEqual(self.view()['lines'], [])

    def test_render_layouts_escape_names_and_scope_computation(self):
        from mahler.console import page
        from test_console import make_cfg
        self.pool('Account <one>', '2026-09-24T01:30:00Z')
        self.pool('unknown')
        self.pool('free', metered=False)
        self.pool('later', '2026-10-01T00:00:00Z', 'monthly')
        snapshot = state.build(make_cfg(), self.led)
        snapshot['weekly_quota'] = self.view()
        desktop = page.app(snapshot, view='capacity')
        phone = page.app(snapshot, layout='phone', tab='capacity')
        rendered = page._weekly_quota(snapshot)
        self.assertIn('data-capacity-mode="weekly"', desktop)
        for html in (desktop, phone):
            self.assertIn(rendered, html)
            self.assertIn('Wed 21:30</span> · Account &lt;one&gt;', html)
            self.assertNotIn('Account <one>', html)
            for label in ('Reset unknown', 'No weekly cycle', 'Monthly resets outside this week'):
                self.assertIn(label, html)
            for removed in ('weekly-cell', 'weekly-hour', 'weekly-now', 'weekly-grid',
                            'weekly-bar', 'weekly-legend', 'Freshest:', 'Leanest:'):
                self.assertNotIn(removed, html)
        self.assertNotIn('Weekly resets', page.app(snapshot, view='running'))
        from unittest.mock import patch
        with patch.object(state, 'week_calendar', side_effect=AssertionError('inactive')):
            self.assertIsNone(state.build(make_cfg(), self.led, section='now')['weekly_quota'])

    def test_dst_week_localizes_next_reset_individually(self):
        self.now = datetime(2026, 11, 4, 16, tzinfo=timezone.utc)
        self.pool('dst', '2026-11-01T04:00:00Z')  # Sunday 00:00 EDT
        self.assertEqual(self.view()['lines'], [
            {'day': 'Sat', 'time': '23:00', 'names': ['dst']}])
        self.now = datetime(2026, 3, 11, 16, tzinfo=timezone.utc)
        self.led.record_usage('dst', 'weekly', 42, '2026-03-08T05:00:00Z')
        self.assertEqual(self.view()['lines'], [
            {'day': 'Sun', 'time': '01:00', 'names': ['dst']}])


class ApiCreditsRowTests(unittest.TestCase):
    """D41/mahler#903: the console's quota row for a credits platform shows
    the confirmed grant and spend, built from the same api_credits.snapshot
    used by `mahler status`."""

    def setUp(self):
        from mahler import config as config_mod
        import os
        import tempfile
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

[[api_credits.grants]]
granted_at = "2026-10-09"
expires_at = "2026-10-15T00:00:00Z"
pool_usd = 260

[projects.work-only]
enabled = false
account = "work"
"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "config.toml")
        with open(path, "w") as fh:
            fh.write(toml_text)
        self.cfg = config_mod.load(path)
        self.now = datetime(2026, 10, 10, 12, tzinfo=timezone.utc)
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.led.set_kv("api_credits:key:claude-api@work",
                        json.dumps({"status": "ok", "at": iso(self.now)}))

    def test_row_shows_grant_and_spend_without_secrets(self):
        self.led.reserve_credit("claude-api@work", "2026-10-09", "attempt-1", 3.0, 20.0, run_id=1)
        row = state._quota_row(self.cfg, self.led, {}, "work-claude-api",
                               ["work-claude-api"], {"work-claude-api"}, {})
        self.assertIn("grant ends", row["detail"])
        self.assertNotIn("sk-ant", row["detail"])
        self.assertNotEqual(row["label"], "burst")

    def test_row_flags_a_presumed_grant(self):    # uncovered period: synthesized (mahler#1928)
        self.now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        row = state._quota_row(self.cfg, self.led, {}, "work-claude-api",
                               ["work-claude-api"], {"work-claude-api"}, {})
        self.assertIn("credits first", row["detail"])
        self.assertIn("synthesized grant", row["detail"])
        self.assertNotIn("hand-entered", row["detail"])

    def test_row_shows_credits_first_and_hand_entered_source(self):
        row = state._quota_row(self.cfg, self.led, {}, "work-claude-api",
                               ["work-claude-api"], {"work-claude-api"}, {})
        self.assertIn("credits first · hand-entered grant", row["detail"])
        self.assertNotIn("synthesized", row["detail"])

    def test_row_without_active_grant_assigns_no_source(self):
        snap = {"grant_source": None}
        from mahler import api_credits
        self.assertEqual(api_credits.policy_text(snap), "credits first · no active grant")
        self.assertEqual(api_credits.policy_text({}), "credits first · no active grant")

    def test_capacity_renders_grant_provenance_and_escapes_detail(self):
        from html import escape
        from mahler import api_credits
        for source in ("hand-entered", "synthesized", None):
            with self.subTest(source=source):
                self.now = (datetime(2026, 10, 10, 12, tzinfo=timezone.utc)
                            if source == "hand-entered" else
                            datetime(2026, 12, 1, tzinfo=timezone.utc))
                snap = api_credits.snapshot(self.led, "work-claude-api",
                                            self.cfg["platforms"]["work-claude-api"])
                if source is None:
                    snap.update(grant_source=None, grant_confirmed=False, grant_id=None,
                                state="hard", blocking="no active grant <blocked>")
                else:
                    self.assertEqual(snap["grant_source"], source)
                with mock.patch.object(api_credits, "snapshot", return_value=snap):
                    built = state.build(self.cfg, self.led, section="capacity")
                    row = next(q for q in built["quota"] if "work-claude-api" in q["members"])
                    expected = ("credits first · no active grant" if source is None else
                                f"credits first · {source} grant")
                    self.assertIn(expected, row["detail"])
                    html = page.app(built, view="capacity")
                    self.assertIn(f'<span class="detail">{escape(row["detail"])}</span>', html)
                    if source is None:
                        self.assertIn("no active grant &lt;blocked&gt;", html)
                        self.assertNotIn("no active grant <blocked>", html)
                        self.assertNotIn("synthesized grant", row["detail"])
                        self.assertNotIn("hand-entered grant", row["detail"])
                        self.assertFalse(row["available"])


class NetBacklogStateTests(unittest.TestCase):
    """Console net backlog (mahler#1104): figures plus all copy from state.py."""

    def setUp(self):
        from datetime import timedelta
        self.now = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)
        for days_ago, count in ((31, 40), (7, 33), (1, 25), (0, 28)):
            self.led.record_backlog('a', count, at=self.now - timedelta(days=days_ago))
        self.led.record_backlog('b', 10, at=self.now - timedelta(days=9))
        self.led.record_backlog('b', 6, at=self.now)
        self.projects = [{'name': 'a', 'scope': 'all'},
                         {'name': 'b', 'scope': 'label', 'scope_label': 'mahler'},
                         {'name': 'c', 'scope': 'all'}]

    def test_figures_and_copy(self):
        nb = state._net_backlog({}, self.led, self.projects, self.now)
        self.assertIn('+ means more issues opened than closed — the backlog grew', nb['explain'])
        self.assertIn('shrank', nb['explain'])
        a, b, c = nb['rows']
        self.assertEqual([(w['key'], w['text'], w['tone'], w['note']) for w in a['windows']],
                         [('24h', '+3', 'bad', None), ('7d', '\u22125', 'good', None),
                          ('30d', '\u221212', 'good', None)])
        self.assertIsNone(a['scope'])
        self.assertEqual([(w['text'], w['full'], w['note']) for w in b['windows']][-1],
                         ('\u22124', False, 'only 9d of history'))
        self.assertIn('labelled mahler', b['scope'])
        self.assertEqual(c['windows'], [])
        self.assertEqual(c['empty'], state.NET_BACKLOG_EMPTY)
        self.assertEqual([point['count'] for point in a['series']], [33, 25, 28])
        self.assertEqual(a['trend_caption'], 'Open issues · last 7 days: 33 → 28')
        self.assertEqual(a['trend_label'],
                         'Open issues over the last 7 days: 33 to 28, low 25, high 33')
        self.assertEqual(c['series'], [])
        self.assertIsNone(c['trend_caption'])
        self.assertIsNone(c['trend_label'])

    def test_page_renders_on_phone_and_desktop(self):
        from mahler.console import page
        nb = state._net_backlog({}, self.led, self.projects, self.now)
        s = {'net_backlog': nb, 'stats_range': 'week', 'projects': ['a'],
             'stats': {'a': {'delta': 0, 'closed': 3, 'prev_closed': 4}}}
        html = page._net_backlog(s)
        for text in ('data-nb-project="a"', '+3', 'only 9d of history', 'labelled mahler',
                     state.NET_BACKLOG_TITLE.replace('·', '·')):
            self.assertIn(text, html)
        self.assertEqual(html.count('<svg class="nb-trend"'), 2)
        self.assertNotIn('<svg class="nb-trend"', html.split('data-nb-project="c"', 1)[1])
        for render in (page._d_stats, page._p_stats):
            self.assertEqual(render(s).count('<svg class="nb-trend"'), 2)

    def test_one_snapshot_has_no_trend(self):
        self.led.record_backlog('single', 7, at=self.now)
        nb = state._net_backlog({}, self.led, [{'name': 'single'}], self.now)
        self.assertEqual(nb['rows'][0]['series'], [])
        self.assertIsNone(nb['rows'][0]['trend_caption'])
        from mahler.console import page
        self.assertNotIn('<svg class="nb-trend"', page._net_backlog({'net_backlog': nb}))

    def test_trend_caption_uses_the_series_span_in_days(self):
        self.led.record_backlog('hours', 5, at=self.now - timedelta(hours=6))
        self.led.record_backlog('hours', 4, at=self.now)
        nb = state._net_backlog({}, self.led, [{'name': 'hours'}], self.now)
        self.assertEqual(nb['rows'][0]['trend_caption'],
                         'Open issues · last 0.25 days: 5 → 4')

    def test_trend_svg_scales_known_series_and_uses_theme_colours(self):
        from mahler.console import page
        points = [
            {'at': iso(self.now - timedelta(days=2)), 'count': 10},
            {'at': iso(self.now - timedelta(days=1)), 'count': 20},
            {'at': iso(self.now), 'count': 15},
        ]
        svg = page._trend_svg(points, 'Open issues over the last 2 days')
        line = 'M0.0,38.7 L120.0,5.3 L240.0,22.0'
        area = f'{line} L240.0,44.0 L0.0,44.0 Z'
        self.assertIn(f'class="nb-trend-line" d="{line}"', svg)
        self.assertIn(f'class="nb-trend-area" d="{area}"', svg)
        self.assertIn('aria-label="Open issues over the last 2 days"', svg)
        self.assertNotIn('#', svg)
        self.assertNotIn('rgb(', svg)
        self.assertIn('.nb-trend-line { fill: none; stroke: var(--acc);', page.CSS)
        self.assertIn('.nb-trend-area { fill: var(--acc);', page.CSS)
        flat = page._trend_svg([
            {'at': iso(self.now - timedelta(days=1)), 'count': 7},
            {'at': iso(self.now), 'count': 7},
        ], 'Flat series')
        self.assertIn('class="nb-trend-line" d="M0.0,22.0 L240.0,22.0"', flat)
        uneven = page._trend_svg([
            {'at': iso(self.now - timedelta(days=2)), 'count': 10},
            {'at': iso(self.now - timedelta(days=2) + timedelta(hours=6)), 'count': 20},
            {'at': iso(self.now), 'count': 15},
        ], 'Uneven timestamps')
        self.assertIn('class="nb-trend-line" d="M0.0,38.7 L30.0,5.3 L240.0,22.0"',
                      uneven)


class ProjectScopeStateTests(unittest.TestCase):
    def setUp(self):
        from test_console import make_cfg

        self.cfg = make_cfg()
        self.now = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)

        self.led.upsert_item("mahler", 101, title="Mahler queued", state="ready")
        self.led.upsert_item("groundwork", 201, title="Groundwork waiting", state="needs_you")
        self.led.set_state("groundwork", 201, "needs_you", "Choose an option")
        self.led.upsert_item("groundwork", 202, title="Groundwork queued", state="ready")
        self.led.upsert_item("groundwork", 203, title="Groundwork running", state="working")
        self.led.create_run(project="groundwork", number=203, role="build",
                            platform="cline-free", epoch=1, status="running",
                            started_at=iso(self.now))
        for project, number, version in (
            ("mahler", 101, "1.2.3"), ("groundwork", 202, "2.4.1")):
            self.led.snapshot_release_item(project, number, pr=number + 1000,
                title=f"{project} shipped", merge_sha="abc123", labels=["type:feature"])
            self.led.create_release(project, version, checkpoint_sha="abc123",
                                    item_numbers=[number])
            self.led.event("run_start", project=project, number=number)

    def test_project_views_filter_exactly_and_menu_uses_snapshot_status(self):
        all_projects = state.build(self.cfg, self.led)
        selected = state.build(self.cfg, self.led, project_scope="groundwork")

        self.assertEqual(selected["project_scope"], "groundwork")
        self.assertEqual({row["project"] for row in selected["needs"]}, {"groundwork"})
        self.assertEqual({row["project"] for row in selected["backlog"]}, {"groundwork"})
        self.assertEqual({row["project"] for row in selected["releases"]}, {"groundwork"})
        self.assertEqual(set(selected["stats"]), {"groundwork"})
        self.assertEqual({row["project"] for row in selected["net_backlog"]["rows"]},
                         {"groundwork"})
        self.assertEqual({row["project"] for row in selected["events"]}, {"groundwork"})
        self.assertEqual({row["project"] for row in all_projects["needs"]},
                         {"groundwork"})
        self.assertEqual({row["project"] for row in all_projects["backlog"]},
                         {"mahler", "groundwork"})
        self.assertEqual({row["project"] for row in all_projects["releases"]},
                         {"mahler", "groundwork"})
        self.assertEqual(set(all_projects["stats"]), {"mahler", "groundwork"})
        self.assertEqual({row["project"] for row in all_projects["events"]},
                         {"mahler", "groundwork"})

        summary = next(row for row in selected["scope_options"]
                       if row["name"] == "groundwork")
        self.assertEqual(summary, {
            "name": "groundwork", "status": "running", "running": 1, "queued": 1,
            "waiting_on_you": 1, "paused": False, "project_paused": False,
            "current_version": "2.4.1", "priority_boosted": False})
        queued_summary = next(row for row in selected["scope_options"]
                              if row["name"] == "mahler")
        self.assertEqual((queued_summary["status"], queued_summary["queued"],
                          queued_summary["current_version"]), ("1 queued", 1, "1.2.3"))
        self.assertEqual(selected["landing"], {"view": "overview", "tab": "overview"})

        self.led.set_kv("paused", "1")
        paused = state.build(self.cfg, self.led, project_scope="groundwork")
        paused_summary = next(row for row in paused["scope_options"]
                              if row["name"] == "groundwork")
        self.assertTrue(paused_summary["paused"])
        self.assertEqual(paused_summary["status"], "paused")

    def test_unknown_and_disabled_scope_falls_back_to_all_projects(self):
        self.cfg["projects"]["disabled"] = {"enabled": False}
        selected = state.build(self.cfg, self.led, project_scope="disabled")
        self.assertIsNone(selected["project_scope"])
        self.assertEqual(set(selected["stats"]), {"mahler", "groundwork"})
        self.assertEqual(selected["landing"], {"view": "needs", "tab": "needs"})

    def test_project_event_limits_apply_after_filtering(self):
        for number in range(60):
            self.led.event("console_client_error", project="mahler", number=101,
                           detail={"message": f"other project {number}"})
        self.led.event("console_client_error", project="groundwork", number=201,
                       detail={"message": "selected project"})

        selected = state.build(self.cfg, self.led, project_scope="groundwork")
        self.assertTrue(selected["events"])
        self.assertEqual({row["project"] for row in selected["events"]}, {"groundwork"})
        self.assertEqual({row["project"] for row in selected["recent_problems"]},
                         {"groundwork"})
        self.assertIn("selected project", selected["recent_problems"][0]["text"])


class ProjectOverviewStateTests(unittest.TestCase):
    def setUp(self):
        from test_console import make_cfg
        self.cfg = make_cfg()
        self.cfg["projects"]["groundwork"]["verify"] = "pytest · ruff"
        self.now = datetime(2026, 9, 21, 12, 0, tzinfo=timezone.utc)
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)

    def test_overview_six_headline_measures_and_two_project_isolation(self):
        # Setup groundwork (project under test)
        # 1 active run
        self.led.upsert_item("groundwork", 1, title="Active run", state="working")
        self.led.create_run(project="groundwork", number=1, role="build",
                            platform="copilot", epoch=1, status="running",
                            est_mins=25, started_at=iso(self.now - timedelta(minutes=14)))

        # 1 waiting on owner with age 2h 10m
        self.led.upsert_item("groundwork", 2, title="Waiting on you", state="needs_you",
                             question="Drive scope: drive.readonly or drive.file?")
        self.led.set_state("groundwork", 2, "needs_you", "Drive scope: drive.readonly or drive.file?")
        self.led.con.execute("UPDATE items SET state_changed_at=? WHERE project='groundwork' AND number=2",
                             (iso(self.now - timedelta(hours=2, minutes=10)),))

        # 2 queued items: #33 (next, size:s) and #36 (size:s)
        self.led.upsert_item("groundwork", 33, title="Calendar shared", state="ready",
                             labels=json.dumps(["size:s"]))
        self.led.upsert_item("groundwork", 36, title="Gmail attachments", state="ready",
                             labels=json.dumps(["size:s"]))

        # 2 blocked otherwise:
        # - #34 waits on #2
        self.led.upsert_item("groundwork", 34, title="Drive export", state="ready",
                             depends=json.dumps([2]))
        # - #26 parked with CI failure reason
        self.led.upsert_item("groundwork", 26, title="Chat paginate", state="working")
        self.led.set_state("groundwork", 26, "parked", "CI red twice")

        # 7 completed in last 7 days; most recent shipped 3 hours ago
        for num in range(40, 47):
            shipped_at = iso(self.now - timedelta(hours=3 if num == 46 else 24 * (num - 39)))
            self.led.add_uat("groundwork", num, num + 100, f"sha{num}",
                             f"Completed feature {num}", "- verify", shipped_at=shipped_at)
            # Make #46 verified with completion evidence
            if num == 46:
                self.led.upsert_item("groundwork", 46, title="Completed feature 46", state="shipped")
                self.led.accept_evidence("groundwork", num, {
                    "source": "https://example.com/check/1",
                    "author": "ci",
                    "created_at": shipped_at,
                    "kind": "smoke",
                    "body": "Smoke passed",
                })

        # Backlog snapshots: 7-day delta -3 (from 9 open down from 12)
        self.led.record_backlog("groundwork", 12, at=self.now - timedelta(days=7))
        self.led.record_backlog("groundwork", 9, at=self.now)

        # Now setup mahler (other project) with different data that MUST NOT leak
        self.led.upsert_item("mahler", 901, title="Mahler active", state="working")
        self.led.create_run(project="mahler", number=901, role="build",
                            platform="claude", epoch=1, status="running",
                            est_mins=10, started_at=iso(self.now - timedelta(minutes=5)))
        self.led.upsert_item("mahler", 902, title="Mahler waiting", state="needs_you",
                             question="Mahler question?")
        self.led.set_state("mahler", 902, "needs_you", "Mahler question?")
        self.led.upsert_item("mahler", 903, title="Mahler queued", state="ready")
        self.led.upsert_item("mahler", 904, title="Mahler parked", state="parked")
        self.led.add_uat("mahler", 905, 9905, "shama", "Mahler done", "- v",
                         shipped_at=iso(self.now - timedelta(hours=1)))
        self.led.record_backlog("mahler", 50, at=self.now - timedelta(days=7))
        self.led.record_backlog("mahler", 55, at=self.now)

        s = state.build(self.cfg, self.led, project_scope="groundwork")
        self.assertIn("overview", s)
        ov = s["overview"]

        # Check the 6 headline measures
        kpis = ov["kpis"]
        # 1. Open count and 7-day delta
        self.assertEqual(kpis["open"], 6)  # 6 open items: #1, #2, #33, #36, #34, #26
        self.assertEqual(kpis["open_delta_7d"], -3)
        self.assertEqual(kpis["open_delta_text"], "−3 in 7d")
        self.assertEqual(kpis["open_delta_tone"], "good")

        # 2. Active count
        self.assertEqual(kpis["active"], 1)

        # 3. Queued count and next queued work
        self.assertEqual(kpis["queued"], 2)
        self.assertEqual(kpis["next_item"], "#33")

        # 4. Waiting on owner with age
        # Parked work now waits on the owner too (mahler#2049): the same
        # inventory as the Needs-you cards, so the counts agree.
        self.assertEqual(kpis["waiting_on_you"], 2)
        self.assertEqual(kpis["waiting_age"], "2h 10m")

        # 5. Other blocked count
        self.assertEqual(kpis["blocked_otherwise"], 1)

        # 6. Done in 7 days and last shipped age
        self.assertEqual(kpis["done_7d"], 7)
        self.assertEqual(kpis["last_shipped_age"], "3h ago")

        # Verify no items or counts from mahler leaked in
        for key in ("needs_you", "active_rows", "queued_rows", "blocked_rows",
                    "shipping_rows", "completed_7d_rows", "activity_rows"):
            for row in ov.get(key, []):
                ref = row.get("ref") or row.get("id") or ""
                self.assertNotIn("mahler", ref)
                self.assertNotEqual(row.get("project"), "mahler")

    def test_shipping_rows_mechanically_distinguish_all_seven_finite_fixtures(self):
        # 1. built/no PR
        self.led.upsert_item("groundwork", 10, title="Built no PR", state="verifying", pr=None)

        # 2. PR/checks running
        self.led.upsert_item("groundwork", 20, title="Token cache", state="verifying", pr=43)
        self.led.set_kv("ci:groundwork#20:43", json.dumps({
            "state": "pending", "progress": "3 of 5",
            "since": iso(self.now - timedelta(minutes=4))
        }))

        # 3. failed check with its name
        self.led.upsert_item("groundwork", 26, title="Chat paginate", state="parked", pr=38)
        self.led.set_state("groundwork", 26, "parked", "checks failed twice, fixes used up · parked")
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

        # 6. merged-unverified with quiet N/14d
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

        s = state.build(self.cfg, self.led, project_scope="groundwork")
        shipping = {r["number"]: r for r in s["overview"]["shipping_rows"]}

        expected_stages = {
            10: ["ok", "now", "", "", "", ""],
            20: ["ok", "ok", "now", "", "", ""],
            26: ["ok", "ok", "bad", "", "", ""],
            32: ["ok", "ok", "ok", "now", "", ""],
            35: ["ok", "ok", "ok", "bad", "", ""],
            27: ["ok", "ok", "ok", "ok", "ok", "wait"],
            30: ["ok", "ok", "ok", "ok", "ok", "ok"],
        }

        for num, stages in expected_stages.items():
            self.assertIn(num, shipping, f"Item #{num} missing from shipping rows")
            actual = [st["status"] for st in shipping[num]["stages"]]
            self.assertEqual(actual, stages, f"Mismatch for item #{num}: got {actual}, want {stages}")

        # Check failing check name on red
        self.assertEqual(shipping[26]["stages"][2]["status"], "bad")
        self.assertIn("test_chat", shipping[26]["stages"][2]["text"])

        # Check reviewing platform
        self.assertEqual(shipping[32]["stages"][3]["status"], "now")
        self.assertIn("agy-gemini", shipping[32]["change_subtitle"])

        # Check quiet period counter
        self.assertEqual(shipping[27]["stages"][5]["status"], "wait")
        self.assertEqual(shipping[27]["stages"][5]["text"], "quiet 1/14d")

        # Check verified state
        self.assertEqual(shipping[30]["stages"][5]["status"], "ok")
        self.assertEqual(shipping[30]["stages"][5]["text"], "verified")

    def test_ci_green_with_optional_failures_surfaces_note_without_blocking_merge(self):
        self.led.upsert_item("groundwork", 55, title="Optional failure item", state="verifying", pr=155)
        self.led.set_kv("ci:groundwork#55:155", json.dumps({
            "state": "green",
            "non_required_failures": ["Vercel"],
        }))
        s = state.build(self.cfg, self.led, project_scope="groundwork")
        shipping = {r["number"]: r for r in s["overview"]["shipping_rows"]}
        ci_stage = shipping[55]["stages"][2]
        self.assertEqual(ci_stage["status"], "ok")
        self.assertIn("optional check failed: Vercel", ci_stage["text"])
        self.assertIn("ready to merge", shipping[55]["change_subtitle"])

    def test_how_a_change_ships_explainer_copy(self):
        s = state.build(self.cfg, self.led, project_scope="groundwork")
        explainer = s["overview"]["how_a_change_ships"]
        self.assertEqual(explainer["title"], "How a change ships")
        steps = explainer["steps"]
        self.assertEqual(len(steps), 6)
        step_titles = [st["title"] for st in steps]
        self.assertEqual(step_titles, ["Built", "PR", "CI checks", "Review", "Merged", "Confirmed live"])
        # Built mentions project's own checks: pytest · ruff
        self.assertIn("pytest · ruff", steps[0]["text"])
        self.assertIn("Mahler (not the agent) pushes the branch and opens a pull request", steps[1]["text"])
        self.assertIn("fix", steps[2]["text"])
        self.assertIn("parked", steps[2]["text"])
        self.assertIn("different AI platform", steps[3]["text"])
        self.assertIn("closes the issue", steps[4]["text"])
        self.assertIn("14 quiet days", steps[5]["text"])

    def test_blocked_rows_named_reasons(self):
        # 1. owner question -> "needs you"
        self.led.upsert_item("groundwork", 1, title="Needs owner", state="needs_you")
        self.led.set_state("groundwork", 1, "needs_you", "Question?")

        # 2. dependency -> "waits on #1"
        self.led.upsert_item("groundwork", 2, title="Waits on dep", state="ready",
                             depends=json.dumps([1]))

        # 3. parked CI failure -> "parked · CI red twice"
        self.led.upsert_item("groundwork", 3, title="Parked item", state="working")
        self.led.set_state("groundwork", 3, "parked", "CI red twice")

        s = state.build(self.cfg, self.led, project_scope="groundwork")
        blocked = {r["number"]: r for r in s["overview"]["blocked_rows"]}
        self.assertEqual(blocked[1]["reason"], "needs you")
        self.assertEqual(blocked[1]["tone"], "bad")
        self.assertEqual(blocked[2]["reason"], "waits on #1")
        self.assertEqual(blocked[2]["tone"], "warn")
        self.assertEqual(blocked[3]["reason"], "parked · CI red twice")
        self.assertEqual(blocked[3]["tone"], "bad")

    def _vetting_wait(self, project, n, pr=88):
        from mahler import waits
        self.led.upsert_item(project, n, title="Upstream", state="verifying", pr=pr)
        waits.hold(self.led, project, n, "dependency_vetting",
                   f"PR #{pr} dependency vetting blocked: unsupported dependency lockfile change: "
                   "pnpm-lock.yaml. Fix path: revert that dependency/lockfile update together",
                   resume="verifying", wake={"pr": pr, "kind": "gate"})

    def test_blocked_row_names_upstream_vetting_cause(self):
        self._vetting_wait("groundwork", 1)
        self.led.upsert_item("groundwork", 2, title="Dependent", state="ready",
                             depends=json.dumps([1]))
        s = state.build(self.cfg, self.led, project_scope="groundwork")
        blocked = {r["number"]: r for r in s["overview"]["blocked_rows"]}
        self.assertIn("waits on #1", blocked[2]["reason"])
        self.assertIn("dependency vetting", blocked[2]["reason"])
        self.assertIn("pnpm-lock.yaml", blocked[2]["reason"])
        self.assertIn("Next retry", blocked[2]["reason"])
        self.assertIn("Escalates to Retry now / park", blocked[2]["reason"])

    def test_blocked_row_shows_eligible_time_for_age_wait(self):
        from mahler import waits
        from mahler.ledger import iso
        from datetime import timedelta
        eligible = iso(self.led.now() + timedelta(days=8))
        self.led.upsert_item("groundwork", 1, title="Upstream", state="verifying", pr=88)
        waits.hold(self.led, "groundwork", 1, "dependency_vetting",
                   "PR #88 dependency vetting blocked: published less than 14 days ago: safe-package",
                   resume="verifying", wake={"pr": 88, "kind": "gate", "eligible_at": eligible})
        self.led.upsert_item("groundwork", 2, title="Dependent", state="ready",
                             depends=json.dumps([1]))
        s = state.build(self.cfg, self.led, project_scope="groundwork")
        blocked = {r["number"]: r for r in s["overview"]["blocked_rows"]}
        self.assertIn("waits on #1", blocked[2]["reason"])
        self.assertIn("Eligible at", blocked[2]["reason"])
        self.assertNotIn("Escalates to Retry now / park", blocked[2]["reason"])


    def _closed(self, project, n, reason):
        self.led.upsert_item(project, n, title="Closed", state="done")
        self.led.record_close_reason(project, n, reason)

    def test_dependency_hold_text_names_the_close_reason(self):
        self._closed("groundwork", 1, "not_planned")
        self._closed("groundwork", 2, "duplicate")
        self.led.upsert_item("groundwork", 3, state="working")
        remedy = "Remove the dependency, or reopen and finish it."
        for on, text in (
                ([1], "groundwork#9 is held: groundwork#1 was closed as not planned. " + remedy),
                ([1, 2], "groundwork#9 is held: groundwork#1 was closed as not planned and "
                         "groundwork#2 was closed as duplicate. " + remedy),
                ([3, 2], "groundwork#9 is held: groundwork#2 was closed as duplicate. " + remedy
                         + " It also waits for groundwork#3 to close.")):
            with self.subTest(on=on):
                out, = state._dependency_hold_reasons(
                    self.cfg, [{"project": "groundwork", "number": 9, "on": on}], {}, self.led)
                self.assertEqual(out["text"], text)

    def test_dependency_hold_text_names_go_for_a_wait_only_a_run_reported(self):
        self._closed("groundwork", 1, "not_planned")
        self._closed("groundwork", 2, "duplicate")
        self.led.upsert_item("groundwork", 9, state="ready", issue_body="Depends on: #2")
        self.led.set_kv("blocked-deps:groundwork#9", "[1, 2]")
        go = "omment /mahler go on groundwork#9 to stop waiting for "
        held = "groundwork#9 is held: groundwork#1 was closed as not planned"
        for on, text in (
                ([1], f"{held}. C{go}it, or reopen and finish it."),
                ([1, 2], f"{held} and groundwork#2 was closed as duplicate. Remove the "
                         f"dependency on groundwork#2, c{go}groundwork#1, or reopen and finish it.")):
            with self.subTest(on=on):
                out, = state._dependency_hold_reasons(
                    self.cfg, [{"project": "groundwork", "number": 9, "on": on}], {}, self.led)
                self.assertEqual(out["text"], text)

    def test_closed_dependency_is_not_folded_into_the_waiting_summary(self):
        self._closed("groundwork", 1, "not_planned")
        self.led.upsert_item("groundwork", 3, state="working")
        deps = [{"project": "groundwork", "number": n, "on": [1 if n == 12 else 3]}
                for n in range(10, 15)]
        out = state._dependency_hold_reasons(self.cfg, deps, {}, self.led)
        self.assertEqual([r["text"].split(".")[0] for r in out],
                         ["groundwork#12 is held: groundwork#1 was closed as not planned",
                          "4 items wait for other issues to close"])

    def test_raw_failure_held_on_a_closed_cause_is_shown(self):
        self._closed("groundwork", 1, "not_planned")
        self.led.upsert_item("groundwork", 3, state="working")
        pending = {"groundwork": [self.led.upsert_item("groundwork", n, state="inbox")
                                  for n in (8, 9)]}
        holds = [{"kind": "upstream_cause", "project": "groundwork", "number": n, "on": [on]}
                 for n, on in ((8, 1), (9, 3))]
        out = state._hold_reasons(self.cfg, holds, pending, [], self.now, self.led)
        self.assertEqual([r["text"].split(".")[0] for r in out],
                         ["groundwork#8 is held: groundwork#1 was closed as not planned"])

    def test_blocked_row_names_a_closed_dependency(self):
        self._closed("groundwork", 1, "not_planned")
        other = next(p for p in self.cfg["projects"] if p != "groundwork")
        self._closed(other, 7, "duplicate")
        repo = self.cfg["projects"][other]["repo"]
        for n, state_, deps in ((2, "ready", [1]), (3, "ready", [{"repo": repo, "number": 7}]),
                                (4, "working", [1])):
            self.led.upsert_item("groundwork", n, title="Dependent", state=state_,
                                 depends=json.dumps(deps))
        s = state.build(self.cfg, self.led, project_scope="groundwork")
        blocked = {r["number"]: r["reason"] for r in s["overview"]["blocked_rows"]}
        self.assertEqual(blocked, {
            2: "waits on #1, which was closed as not planned",
            3: f"waits on {repo}#7, which was closed as duplicate"})

    def test_dependency_hold_text_names_upstream_cause_same_and_cross_project(self):
        self._vetting_wait("groundwork", 1)
        names = [p for p in self.cfg["projects"] if p != "groundwork"]
        other = names[0]
        self._vetting_wait(other, 7)
        cross = {"repo": self.cfg["projects"][other]["repo"], "number": 7}
        deps = [{"project": "groundwork", "number": 2, "on": [1]},
                {"project": "groundwork", "number": 3, "on": [cross]}]
        out = state._dependency_hold_reasons(self.cfg, deps, {}, self.led)
        self.assertIn("groundwork#1 (waiting on dependency vetting:", out[0]["text"])
        self.assertIn("pnpm-lock.yaml", out[0]["text"])
        self.assertIn("#7 (waiting on dependency vetting:", out[1]["text"])
        self.assertIn("Next retry", out[1]["text"])


class ProjectHeaderControlsTests(unittest.TestCase):
    def setUp(self):
        from test_console import make_cfg
        self.cfg = make_cfg()
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)

    def _html(self, phone):
        s = state.build(self.cfg, self.led, project_scope="mahler")
        return s, (page._project_overview(s, phone=True) if phone
                   else page._project_desktop_head(s, 'overview'))

    def test_state_and_both_layouts(self):
        self.cfg["projects"]["mahler"]["max_parallel"] = 64
        self.led.create_run(project="mahler", number=1, role="build", platform="x", epoch=1)
        s, _ = self._html(False)
        par = s["overview"]["parallel"]
        self.assertEqual((par["running"], par["max"], par["mahler_active"],
                          par["mahler_total"]), (1, 64, 1, self.cfg["concurrency"]["total"]))
        for phone in (False, True):
            html = self._html(phone)[1]
            self.assertIn(f'Mahler-wide: 1 of {self.cfg["concurrency"]["total"]} in use', html)
            self.assertIn('data-act="set_max_parallel" data-project="mahler" data-value="63"'
                          ' aria-label="Fewer parallel jobs">', html)
            self.assertRegex(html, r'data-value="65" aria-label="More parallel jobs" disabled')
            self.assertIn('data-act="pause_project"', html)

    def test_min_boundary_and_paused_project_stays_visible(self):
        self.cfg["projects"]["mahler"]["max_parallel"] = 1
        self.led.set_kv(config.project_pause_key("mahler"), "1")
        s, _ = self._html(False)
        self.assertEqual(next(o for o in s["scope_options"] if o["name"] == "mahler")["status"], "paused")
        self.assertTrue(s["overview"]["project_paused"])
        for phone in (False, True):
            html = self._html(phone)[1]
            self.assertRegex(html, r'data-value="0" aria-label="Fewer parallel jobs" disabled')
            self.assertIn('data-act="resume_project"', html)
            self.assertIn("Resume project", html)

    def test_stepper_action_preserves_other_config_changed_after_render(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(config.dumps_toml({"concurrency": {"total": 3}, "projects": {
                "mahler": {"enabled": True, "repo": "m/m", "path": "/tmp/m", "max_parallel": 2,
                           "allow_self_parallel": True,
                           "allow_self_parallel_until": "2999-01-01T00:00:00Z"}}}))
            cfg = config.load(path)
            _ = page._project_desktop_head(state.build(cfg, self.led, project_scope="mahler"), "overview")
            path.write_text(path.read_text().replace("total = 3", "total = 4"))  # edited elsewhere
            with mock.patch.object(config, "CONFIG_PATH", path):
                out = actions.run(cfg, self.led, "set_max_parallel", {"project": "mahler", "value": 3})
                again = actions.run(config.load(path), self.led, "set_max_parallel",
                                    {"project": "mahler", "value": 3})
            self.assertEqual(out["max_parallel"], 3)
            self.assertTrue(again["deduplicated"])
            loaded = config.load(path)
            self.assertEqual(loaded["concurrency"]["total"], 4)
            self.assertEqual(loaded["projects"]["mahler"]["max_parallel"], 3)
            self.assertEqual(len(self.led.q("SELECT 1 FROM events WHERE kind='max_parallel_set'")), 1)
            for bad in ({"project": "ghost", "value": 2}, {"project": "mahler", "value": 65},
                        {"project": "mahler", "value": True}, {"project": "mahler", "value": 0}):
                with self.assertRaises(actions.ActionError):
                    actions.run(cfg, self.led, "set_max_parallel", bad)

    def test_pause_resume_idempotent_and_validated(self):
        run = lambda n, p: actions.run(self.cfg, self.led, n, {"project": p})
        self.assertNotIn("deduplicated", run("pause_project", "mahler"))
        self.assertTrue(run("pause_project", "mahler")["deduplicated"])
        self.assertNotIn("deduplicated", run("resume_project", "mahler"))
        self.assertTrue(run("resume_project", "mahler")["deduplicated"])
        kinds = [r["kind"] for r in self.led.q(
            "SELECT kind FROM events WHERE kind LIKE 'project_%' AND project='mahler' ORDER BY id")]
        self.assertEqual(kinds, ["project_pause", "project_resume"])
        self.assertFalse(self.led.paused())
        for name in ("pause_project", "resume_project"):
            with self.assertRaises(actions.ActionError):
                run(name, "ghost")


class WaitingStateTests(unittest.TestCase):
    def test_waiting_item_renders_and_is_not_a_needs_you(self):
        from test_serve import make_cfg

        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("mahler", 7, title="held", state="waiting")
        snapshot = state.build(make_cfg(), led)
        self.assertEqual(snapshot["needs_count"], 0)
        self.assertEqual([n for n in snapshot["needs"] if n["number"] == 7], [])
        for layout, selection in (("desktop", {"view": "backlog"}), ("phone", {"tab": "backlog"})):
            page.app(snapshot, layout, **selection)

    def test_world_group_both_layouts_and_scope(self):
        from test_serve import make_cfg
        from mahler import waits
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("mahler", 7, title="Held <change>")
        waits.hold(led, "mahler", 7, "github", "unavailable", resume="ready")
        for scope in (None, "mahler"):
            snapshot = state.build(make_cfg(), led, project_scope=scope)
            self.assertEqual(snapshot["needs_count"], 0)
            row = snapshot["conductor_waits"][0]
            self.assertEqual(row["cause"], "github")
            self.assertTrue(row["since"])
            self.assertTrue(row["next_at"])
            for layout in ("phone", "desktop"):
                selection = {"tab" if layout == "phone" else "view": "overview" if scope else "now"}
                html = page.app(snapshot, layout, **selection)
                self.assertIn("Waiting on the world", html)
                self.assertIn("Retry now", html)
                self.assertIn('data-text="/mahler go"', html)
                self.assertIn("Held &lt;change&gt;", html)
                self.assertIn("github", html)

    def test_stuck_rate_state_and_render(self):
        from test_serve import make_cfg
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.event("state", "mahler", 1, "working -> failed (CI red)")
        led.event("state", "mahler", 2, "working -> done")
        led.event("state", "other", 3, "working -> done")
        led.event("state", "mahler", 4, "working -> needs_you ([product] Pick?)")
        snap = state.build(make_cfg(), led)
        rate = snap["stuck_rate"]
        self.assertEqual((rate["stuck"], rate["done"], rate["percent"]), (1, 2, 50))
        self.assertEqual(rate["causes"], {"ci_failed": 1})
        scoped = state.build(make_cfg(), led, project_scope="mahler")["stuck_rate"]
        self.assertEqual(scoped["done"], 1)
        for layout, sel in (("desktop", {"view": "running"}), ("phone", {"tab": "running"})):
            html = page.app(snap, layout, **sel)
            self.assertIn("1 stuck / 2 done = 50%", html)
            self.assertIn("target &lt; 5%", html)
            self.assertIn("ci_failed 1", html)
            self.assertIn("asks for you: 1", html)
            self.assertIn("recovered: 0", html)

    def test_wait_retry_uses_existing_answer_path_and_rejects_other_text(self):
        from test_serve import make_cfg
        from mahler.console import outbox
        from types import SimpleNamespace
        from unittest.mock import Mock
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("mahler", 7, state="waiting")
        cfg = make_cfg()
        body = {"project": "mahler", "number": 7, "text": "/mahler go"}
        actions.answer(cfg, led, body)
        ctx = SimpleNamespace(cfg=cfg, led=led, gh=Mock())
        row = led.pending_actions("answer")[0]
        self.assertEqual(outbox.answer(ctx, row, body)[0], "done")
        ctx.gh.return_value.comment.assert_called_once_with(7, "/mahler go", agent=False)
        for text in ("arbitrary answer", "/mahler park"):
            with self.assertRaises(actions.ActionError):
                actions.answer(cfg, led, {**body, "text": text})
            self.assertEqual(outbox.answer(ctx, row, {"text": text})[0], "skipped")


def _atlas_rec(key, phase, touched, **kw):
    rec = {"key": key, "name": key, "managed": False, "project": None, "work": False,
           "path": "/p/" + key, "phase": phase, "first_seen": "2026-09-01T00:00:00Z",
           "last_touched": touched, "sessions": 0, "commits": None, "desc": "d " + key,
           "open": None, "done": None, "runs7": None}
    rec.update(kw)
    return rec


class ProjectsAtlasStateTests(unittest.TestCase):
    """Console Projects view (mahler#1533): a read-only view over the atlas cache."""

    def setUp(self):
        self.now = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)
        import copy
        user = {"projects": {"mg": {"enabled": True, "repo": "o/mg", "path": "/x"}}}
        self.cfg = config.resolve_platforms(
            config._merge(copy.deepcopy(config.DEFAULTS), user))

    def seed(self, recs):
        self.led.set_kv("atlas:scan", json.dumps(
            {"scanned_at": iso(self.now), "projects": recs}))

    def test_rows_counts_and_order(self):
        d = lambda n: iso(self.now - timedelta(days=n))
        self.led.upsert_item("mg", 7, title="open one", state="ready")
        self.seed([
            _atlas_rec("steady1", "steady", d(1), managed=True, project="mg", open=0, done=3, runs7=0),
            _atlas_rec("idea-old", "idea", d(60)),
            _atlas_rec("idea-new", "idea", d(2), work=True),
            _atlas_rec("proto", "prototype", d(20)),
            _atlas_rec("onb", "onboarded", d(8), managed=True, project="mg", open=1, done=0, runs7=0),
            _atlas_rec("build", "building", None, managed=True, project="mg", open=1, done=1, runs7=2),
        ])
        out = state._projects(self.cfg, self.led, self.now)
        self.assertFalse(out["empty"])
        self.assertEqual([r["key"] for r in out["rows"]],
                         ["idea-new", "idea-old", "proto", "onb", "build", "steady1"])
        self.assertEqual(out["counts"], {"idea": 2, "prototype": 1, "onboarded": 1,
                                         "building": 1, "steady": 1})
        self.assertEqual(out["early"], 4)
        by = {r["key"]: r for r in out["rows"]}
        self.assertEqual(by["idea-new"]["fresh"], "green")
        self.assertEqual(by["proto"]["fresh"], "amber")
        self.assertEqual(by["idea-old"]["fresh"], "old")
        self.assertEqual(by["build"]["fresh"], "old")
        self.assertTrue(by["idea-new"]["work"])
        self.assertEqual([i["number"] for i in by["onb"]["items"]], [7])
        self.assertNotIn("items", by["idea-old"])
        self.assertTrue(out["scanned_at"])

    def test_no_cache_is_empty(self):
        out = state._projects(self.cfg, self.led, self.now)
        self.assertTrue(out["empty"])
        self.assertEqual(out["message"],
                         "No scan yet. It runs hourly, or run `mahler atlas scan`.")
        self.assertEqual(out["early"], 0)

    def test_corrupt_cache_is_empty(self):
        self.led.set_kv("atlas:scan", "{not json")
        self.assertTrue(state._projects(self.cfg, self.led, self.now)["empty"])

    def test_never_scans(self):
        from mahler import atlas
        self.seed([_atlas_rec("a", "idea", None)])
        with mock.patch.object(atlas, "scan", side_effect=AssertionError("scan")):
            out = state.build(self.cfg, self.led)
        self.assertEqual(out["projects_atlas"]["early"], 1)


class OwnerAttentionTests(unittest.TestCase):
    """One canonical owner_attention collection (mahler#2049)."""
    TAGS = {"Question", "Stuck", "Idea on hold", "Paused by you"}

    def setUp(self):
        from test_serve import make_cfg
        self.cfg = make_cfg()
        self.now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)

    def seed_all_kinds(self):
        led = self.led
        led.upsert_item("mahler", 1, title="Pick a scope", state="needs_you")
        led.set_state("mahler", 1, "needs_you", "Drive scope: drive.readonly or drive.file?")
        led.upsert_item("mahler", 2, title="Verify broke", state="failed")
        led.set_state("mahler", 2, "failed", "verify failed after build")
        led.upsert_item("mahler", 3, title="Set aside", state="parked")
        led.set_state("mahler", 3, "parked", "you parked it")
        led.set_kv(config.project_pause_key("mahler"), "1")
        led.set_kv("atlas:scan", json.dumps({"scanned_at": iso(self.now), "projects": [
            {"key": "idea1", "name": "idea1", "managed": False, "project": None, "work": False,
             "path": "/p/idea1", "phase": "idea", "first_seen": iso(self.now),
             "last_touched": iso(self.now), "sessions": 0, "commits": None, "desc": "d",
             "open": None, "done": None, "runs7": None}]}))
        from mahler import atlas
        atlas.set_state(led, "idea1", "parked", iso(self.now))

    def build(self):
        self.cfg["projects"]["mahler"]["hot_hold"] = True
        with mock.patch.object(state.presence, "last_claude_edit",
                               return_value=state.presence.Activity(
                                   self.now - timedelta(minutes=4), "/repo/ops")):
            return state.build(self.cfg, self.led)

    def test_every_kind_one_collection_and_badge_matches_cards(self):
        self.seed_all_kinds()
        s = self.build()
        cards = s["owner_attention"]
        self.assertEqual({c["tag"] for c in cards}, self.TAGS)
        self.assertEqual(s["needs"], cards)
        self.assertEqual(s["needs_count"], len(cards))
        self.assertEqual(len({c["id"] for c in cards}), len(cards))
        for c in cards:
            self.assertTrue(c["what"] and c["why"], "card copy missing")
            self.assertTrue(2 <= len(c["actions"]) <= 4, "two to four controls")
        for layout, sel in (("desktop", {"view": "needs"}), ("phone", {"tab": "needs"})):
            html = page.app(s, layout, **sel)
            self.assertEqual(html.count('data-need="'), len(cards))
            self.assertIn("need-details", html)

    def test_twelve_stuck_items_all_render(self):
        for n in range(1, 13):
            st = "failed" if n % 2 else "parked"
            self.led.upsert_item("mahler", n, title=f"Stuck {n}", state=st)
            self.led.set_state("mahler", n, st, "ci failed")
        s = state.build(self.cfg, self.led)   # hot_hold stays off here
        self.assertEqual({c["tag"] for c in s["needs"]}, {"Stuck"}, [c["id"] for c in s["needs"]])
        self.assertEqual(s["needs_count"], 12)
        self.assertEqual(sum(c["tag"] == "Stuck" for c in s["needs"]), 12)
        self.assertEqual(s["stuck_rate"]["open"], 12)

    def test_scoped_stuck_open_matches_scoped_cards(self):
        self.cfg["projects"]["other"] = {"enabled": True, "repo": "mkny13/other",
                                         "path": "/nonexistent/other", "hot_hold": False}
        for project in ("mahler", "other"):
            self.led.upsert_item(project, 1, title=f"{project} stuck", state="failed")
            self.led.set_state(project, 1, "failed", "ci failed")
        s = state.build(self.cfg, self.led, project_scope="mahler")
        stuck_cards = [c for c in s["needs"] if c["kind"] == "stuck"]
        self.assertEqual(len(stuck_cards), 1)
        self.assertEqual(s["needs_count"], 1)
        self.assertEqual(s["stuck_rate"]["open"], 1)
        unscoped = state.build(self.cfg, self.led)
        self.assertEqual(unscoped["stuck_rate"]["open"], 2)
        self.assertIn("stuck and waiting on you now: 1",
                      page.app(s, "desktop", view="overview"))

    def test_duplicate_signals_for_one_item_collapse(self):
        card = {"id": "mahler#2", "kind": "stuck"}
        self.assertEqual(state._dedupe_attention([card, dict(card), {"id": "x"}]),
                         [card, {"id": "x"}])

    def test_stuck_actions_queue_with_undo_stale_and_idempotent_event(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from mahler.console import outbox
        self.seed_all_kinds()
        card = next(c for c in self.build()["needs"] if c["id"] == "mahler#2")
        ops = [a.get("op") for a in card["actions"]]
        self.assertTrue({"retry", "accept", "drop"} <= set(ops))
        self.assertTrue(any(a.get("talk") for a in card["actions"]))
        body = {"project": "mahler", "number": 2, "op": "retry", "expect": "failed"}
        res = actions.attention(self.cfg, self.led, body)
        row = self.led.pending_actions("attention")[0]
        self.assertEqual(row["due_at"], iso(self.now + timedelta(seconds=60)))
        self.assertEqual(self.led.item("mahler", 2)["state"], "failed")   # nothing yet
        pending = next(c for c in self.build()["needs"] if c["id"] == "mahler#2")["pending"]
        self.assertEqual(pending["undo"], "attention_undo")
        actions.attention_undo(self.cfg, self.led, {"id": res["id"]})
        self.assertEqual(self.led.pending_actions("attention"), [])
        with self.assertRaises(actions.ActionError):
            actions.attention_undo(self.cfg, self.led, {"id": res["id"]})
        with self.assertRaises(actions.ActionError):                     # stale at queue time
            actions.attention(self.cfg, self.led, {**body, "expect": "parked"})
        actions.attention(self.cfg, self.led, body)
        row = self.led.pending_actions("attention")[0]
        ctx = SimpleNamespace(cfg=self.cfg, led=self.led, gh=Mock())
        self.assertEqual(outbox.attention(ctx, row, json.loads(row["payload"]))[0], "done")
        self.assertEqual(self.led.item("mahler", 2)["state"], "ready")
        # replay is stale now: skipped, no second event
        self.assertEqual(outbox.attention(ctx, row, json.loads(row["payload"]))[0], "skipped")
        evs = self.led.q("SELECT * FROM events WHERE kind='attention_applied'")
        self.assertEqual(len(evs), 1)
        # drop closes on GitHub; accept hides the card until the state changes
        actions.attention(self.cfg, self.led, {"project": "mahler", "number": 3,
                                               "op": "accept", "expect": "parked"})
        row = self.led.pending_actions("attention")[-1]
        self.assertEqual(outbox.attention(ctx, row, json.loads(row["payload"]))[0], "done")
        self.assertNotIn("mahler#3", {c["id"] for c in self.build()["needs"]})
        actions.attention(self.cfg, self.led, {"project": "mahler", "number": 1,
                                               "op": "drop", "expect": "needs_you"})
        row = self.led.pending_actions("attention")[-1]
        self.assertEqual(outbox.attention(ctx, row, json.loads(row["payload"]))[0], "done")
        ctx.gh.return_value.close_issue.assert_called_once()

    def test_talk_it_through_is_non_mutating_chat_control(self):
        self.seed_all_kinds()
        html = page.app(self.build(), "desktop", view="needs")
        self.assertIn("data-discuss", html)
        self.assertEqual(self.led.pending_actions(), [])

    def test_template_copy_without_provider_and_with_bad_cache(self):
        from mahler.console import live_text
        self.seed_all_kinds()
        with mock.patch.object(live_text.GatewayGenerator, "__call__",
                               side_effect=AssertionError("provider call")), \
             mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            first = self.build()
            page.app(first, "desktop", view="needs")
        for c in first["needs"]:      # poison every cache slot with unusable text
            for kind in (live_text.NEEDS_WHAT, live_text.NEEDS_WHY):
                self.led.set_kv(live_text.cache_key(kind, live_text.input_hash(
                    kind, live_text._needs_facts(c))), json.dumps(
                        {"kind": kind, "text": "<script>bad</script>"}))
        second = self.build()
        key = lambda s: [(c["id"], c["what"], c["why"], c["actions"]) for c in s["needs"]]
        self.assertEqual(key(first), key(second))
        self.assertEqual(first["needs_count"], second["needs_count"])


class BottleneckTests(unittest.TestCase):
    FAMILIES = {"hold", "idle", "stuck", "backlog", "dependency", "quota", "maintenance"}

    def setUp(self):
        from test_serve import make_cfg
        self.cfg = make_cfg()
        self.now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)

    def seed(self):
        led = self.led
        led.upsert_item("mahler", 1, title="Blocker", state="working")
        led.upsert_item("mahler", 2, title="Waits", state="ready", depends=json.dumps([1]))
        led.upsert_item("mahler", 3, title="Waits too", state="ready", depends=json.dumps([1]))
        for n in (2, 3):
            led.con.execute("UPDATE items SET state_changed_at=? WHERE number=?",
                            (iso(self.now - timedelta(days=5)), n))
        for i in range(4):
            led.event("state", "mahler", 10 + i, "working -> failed (CI red)")
        led.event("state", "mahler", 20, "working -> done")
        led.record_backlog("mahler", 10, at=self.now - timedelta(days=6))
        led.record_backlog("mahler", 20, at=self.now)
        led.set_kv("schedule_holds", json.dumps({"at": iso(self.now), "holds": [
            {"kind": "overlap", "project": "mahler", "number": 2, "area": "console"},
            {"kind": "overlap", "project": "mahler", "number": 3, "area": "console"}]}))
        led.set_kv(config.project_pause_key("mahler"), "1")
        led.set_kv("maintenance:mahler:guidance:last_filed_at",
                   iso(self.now - timedelta(days=90)))

    def rows(self):
        from mahler.console import state
        return state.build(self.cfg, self.led)["bottleneck_rows"]

    def test_scheduler_holds_have_plain_causes_without_duplicate_idle_rows(self):
        fixtures = [
            ({"kind": "area", "area": "console"}, "same area"),
            ({"kind": "files", "files": ["console.py"]}, "same files"),
            ({"kind": "deps", "on": [2]}, "other issues"),
            ({"kind": "no_platform", "role": "build", "size": "m", "blockers": {}},
             "platform"),
            ({"kind": "settling", "until": iso(self.now + timedelta(minutes=5))},
             "just sorted"),
            ({"kind": "project_paused"}, "paused"),
        ]
        self.led.upsert_item("mahler", 1, title="Waiting change", state="ready")
        for hold, phrase in fixtures:
            with self.subTest(kind=hold["kind"]):
                self.led.set_kv("schedule_holds", json.dumps({"at": iso(self.now), "holds": [
                    dict(hold, project="mahler", number=1)]}))
                s = state.build(self.cfg, self.led)
                rows = s["bottleneck_all"]
                held = [r for r in rows if r["family"] == "hold"]
                self.assertEqual(len(held), 1)
                self.assertIn(phrase, held[0]["text"])
                duplicates = state._hold_reasons(
                    self.cfg, [dict(hold, project="mahler", number=1)],
                    {"mahler": self.led.items("mahler")}, [], self.now, led=self.led)
                self.assertFalse(any(r["family"] == "idle" and r["text"] == d["text"]
                                     for r in rows for d in duplicates))
                # Unrelated idle evidence must survive deduplication.
                self.assertTrue(any(r["family"] == "idle" for r in rows))

    def test_bounded_deterministic_and_valid_actions(self):
        self.seed()
        rows = self.rows()
        self.assertTrue(1 <= len(rows) <= 6)
        self.assertLessEqual({r["family"] for r in rows}, self.FAMILIES)
        self.assertGreaterEqual(len({r["family"] for r in rows}), 4)
        self.assertEqual(rows, self.rows())
        for r in rows:
            self.assertTrue(r["text"])
            self.assertTrue(1 <= len(r["actions"]) <= 2, "one or two controls")
            self.assertIsInstance(r["details"], list)
        ranks = [(-r["severity"], -r["recency"], -r["affected"], r["id"]) for r in rows]
        self.assertEqual(ranks, sorted(ranks))
        dup = [r["id"] for r in rows]
        self.assertEqual(len(dup), len(set(dup)))

    def test_every_family_has_a_producer(self):
        self.seed()
        from mahler.console import state
        s = state.build(self.cfg, self.led)
        self.assertGreaterEqual(len({r["family"] for r in s["bottleneck_all"]}), 5)

    def test_text_cannot_change_rank_or_actions_and_no_provider(self):
        from mahler.console import live_text
        self.seed()
        base = self.rows()
        for r in base:
            self.led.set_kv(live_text.cache_key(live_text.BOTTLENECK, live_text.input_hash(
                live_text.BOTTLENECK, {"text": r["template"]})), json.dumps(
                    {"kind": live_text.BOTTLENECK, "text": "Totally different words."}))
        with mock.patch.object(live_text.GatewayGenerator, "__call__",
                               side_effect=AssertionError("provider")):
            changed = self.rows()
        strip = lambda rows: [(r["id"], r["family"], r["actions"]) for r in rows]
        self.assertEqual(strip(base), strip(changed))
        self.assertTrue(any(r["text"] == "Totally different words." for r in changed))

    def test_renders_on_both_layouts(self):
        self.seed()
        s = state.build(self.cfg, self.led)
        for layout, sel in (("desktop", {"view": "bottlenecks"}), ("phone", {"tab": "bottlenecks"})):
            html = page.app(s, layout, **sel)
            self.assertEqual(html.count('data-bottleneck="'), len(s["bottleneck_rows"]))
