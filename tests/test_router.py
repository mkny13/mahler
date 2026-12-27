"""Explicit review tier floors agree across routing and capacity diagnostics."""
import ast
import copy
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import tests
from mahler import config, model_availability, platforms, resets, router, usage
from mahler.ledger import Ledger, iso


class PlanCheckRouteTests(unittest.TestCase):
    def work_config(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['platforms']['work-copilot'] = copy.deepcopy(cfg['platforms']['cline-free'])
        cfg['platforms']['work-copilot']['account'] = 'work'
        cfg['platforms']['work-copilot']['enabled'] = True
        return cfg

    def test_priority_plan_check_falls_back_to_account_scoped_sort(self):
        cfg = self.work_config()
        route = {'sort': ['claude', 'work-copilot']}
        self.assertEqual(router.candidates_for_priority(cfg, 'plan-check', ['work'], route),
                         ['work-copilot'])
        self.assertEqual(router.candidates_for_priority(cfg, 'plan-check', ['other'], route),
                         [])

    def test_explicit_plan_check_route_never_falls_back(self):
        cfg = self.work_config()
        cfg['platforms']['work-review'] = copy.deepcopy(cfg['platforms']['work-copilot'])
        route = {'sort': ['work-copilot'], 'plan-check': ['work-review']}
        self.assertEqual(router.candidates_for_priority(cfg, 'plan-check', ['work'], route),
                         ['work-review'])
        route = {'sort': ['work-copilot'], 'plan-check': ['claude']}
        self.assertEqual(router.candidates_for_priority(cfg, 'plan-check', ['work'], route), [])

    def test_empty_project_route_has_reason(self):
        cfg = self.work_config()
        led = Ledger(':memory:')
        self.addCleanup(led.close)
        pol = {'name': 'work', 'accounts': ['work'], 'account_mode': 'priority',
               'routing': {'sort': ['claude']}}
        chosen, reasons = router.pick_for_project(cfg, led, pol, 'plan-check')
        self.assertIsNone(chosen)
        self.assertTrue(reasons)

    def test_plan_check_uses_own_route_default_and_is_read_only(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['routing']['build'] = ['claude']
        self.assertEqual(router.candidates(cfg, 'plan-check'),
                         [n for n in cfg['routing']['plan-check']
                          if cfg['platforms'][n]['enabled']])
        self.assertNotIn('plan-check', router.GH_WRITE_ROLES)
        self.assertNotEqual(router.candidates(cfg, 'plan-check'), router.candidates(cfg, 'build'))

    def test_priority_project_omitting_plan_check_gets_default(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        got = router.candidates_for_priority(cfg, 'plan-check', [config.DEFAULT_ACCOUNT],
                                             {'build': ['claude']})
        self.assertTrue(got)
        self.assertEqual(got, [n for n in router.candidates(cfg, 'plan-check')])

    def test_unknown_slot_in_plan_check_route_rejected(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['accounts'] = {}
        cfg['projects'] = {'app': {'account_mode': 'priority',
                                   'routing': {'plan-check': ['nope']}}}
        with self.assertRaises(ValueError):
            config.validate_accounts(cfg)


class ReviewTierTests(unittest.TestCase):
    def test_review_floor_default_and_explicit_pin(self):
        now = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['routing']['review'] = ['agy-gemini', 'agy-claude']
        cfg['platforms']['agy-gemini']['tier'] = 1
        cfg['platforms']['agy-claude']['tier'] = 2
        pol = config.project_policy(cfg, 'x')
        led = Ledger(':memory:', clock=lambda: now)
        self.addCleanup(led.close)
        with mock.patch.object(platforms, 'available', return_value=True):
            for name in cfg['routing']['review']:
                for window in ('5h', 'weekly'):
                    led.record_usage(name, window, 10, iso(now + timedelta(days=3)))
            for tier, pin, expected in ((0, None, 'agy-gemini'),
                                        (2, None, 'agy-claude'),
                                        (2, 'agy-gemini', 'agy-gemini')):
                with self.subTest(tier=tier, pin=pin):
                    kwargs = dict(min_tier=tier, pin=pin)
                    chosen, _ = router.pick_for_project(cfg, led, pol, 'review', **kwargs)
                    self.assertEqual(chosen, expected)
                    diag = router.diagnose(cfg, led, pol, 'review', **kwargs)
                    names, _, _ = router.capacity_recovery(cfg, led, pol, 'review', **kwargs)
                    self.assertIn(expected, names)
                    self.assertEqual(diag[expected], ['eligible'])
                    if tier and not pin:
                        self.assertNotIn('agy-gemini', names)
                        self.assertIn('tier', diag['agy-gemini'])


class ReviewSoftFallbackTests(unittest.TestCase):
    def test_soft_quota_is_admitted_only_when_explicitly_requested(self):
        now = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['routing']['review'] = ['agy-claude']
        pol = config.project_policy(cfg, 'x')
        led = Ledger(':memory:', clock=lambda: now)
        self.addCleanup(led.close)
        for window in ('5h', 'weekly'):
            led.record_usage('agy-claude', window, 86, iso(now + timedelta(days=3)))
        with mock.patch.object(platforms, 'available', return_value=True):
            ordinary, _ = router.pick_for_project(cfg, led, pol, 'review')
            escalated, _ = router.pick_for_project(
                cfg, led, pol, 'review', allow_soft_quota=True)
        self.assertIsNone(ordinary)
        self.assertEqual(escalated, 'agy-claude')

    def test_soft_fallback_never_admits_hard_stale_or_held_usage(self):
        now = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['routing']['review'] = ['agy-claude']
        pol = config.project_policy(cfg, 'x')
        led = Ledger(':memory:', clock=lambda: now)
        self.addCleanup(led.close)
        with mock.patch.object(platforms, 'available', return_value=True):
            for state in ('hard', 'stale', 'blocked'):
                with self.subTest(state=state), mock.patch(
                        'mahler.router.usage_state', return_value=(state, 'fixture')):
                    chosen, _ = router.pick_for_project(
                        cfg, led, pol, 'review', allow_soft_quota=True)
                    self.assertIsNone(chosen)

    def test_soft_fallback_keeps_busy_tier_project_model_and_fix_size_gates(self):
        now = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['routing']['fix'] = ['agy-claude']
        cfg['platforms']['agy-claude']['min_size'] = 'm'
        pol = config.project_policy(cfg, 'x')
        led = Ledger(':memory:', clock=lambda: now)
        self.addCleanup(led.close)
        for window in ('5h', 'weekly'):
            led.record_usage('agy-claude', window, 86, iso(now + timedelta(days=3)))
        with mock.patch.object(platforms, 'available', return_value=True):
            for kwargs in (
                    {'busy': {'agy-claude'}},
                    {'min_tier': 3},
                    {'size': 's'}):
                with self.subTest(kwargs=kwargs):
                    options = {'size': 'm', **kwargs}
                    chosen, _ = router.pick_for_project(
                        cfg, led, pol, 'fix', allow_soft_quota=True, **options)
                    self.assertIsNone(chosen)
            with mock.patch('mahler.router.project_hold',
                            return_value=now + timedelta(hours=1)):
                chosen, _ = router.pick_for_project(
                    cfg, led, pol, 'fix', size='m', allow_soft_quota=True)
                self.assertIsNone(chosen)
            with mock.patch('mahler.model_availability.blocked',
                            return_value={'available_models': 'unavailable'}):
                chosen, _ = router.pick_for_project(
                    cfg, led, pol, 'fix', size='m', allow_soft_quota=True)
                self.assertIsNone(chosen)


class StaleCandidatesTests(unittest.TestCase):
    def test_stale_candidates_skip_fresh_and_excluded_slots(self):
        now = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['routing']['review'] = ['agy-gemini', 'agy-claude', 'claude']
        pol = config.project_policy(cfg, 'x')
        led = Ledger(':memory:', clock=lambda: now)
        self.addCleanup(led.close)
        for window in ('5h', 'weekly'):
            led.record_usage('agy-gemini', window, 10, iso(now + timedelta(days=1)))
        with mock.patch.object(platforms, 'available', return_value=True):
            got = router.stale_candidates(cfg, led, pol, 'review', exclude={'claude'})
        self.assertEqual(got, ['agy-claude'])    # fresh skipped, builder slot never widened in


class GhWritesTests(unittest.TestCase):
    def _setup(self, route):
        now = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['routing']['sort'] = route
        cfg['routing']['build'] = route
        pol = config.project_policy(cfg, 'x')
        led = Ledger(':memory:', clock=lambda: now)
        self.addCleanup(led.close)
        for name, windows in (('copilot', ('monthly',)), ('agy-gemini', ('5h', 'weekly'))):
            for window in windows:
                led.record_usage(name, window, 10, iso(now + timedelta(days=3)))
        return cfg, led, pol

    def test_sort_skips_copilot_but_build_keeps_it(self):
        cfg, led, pol = self._setup(['copilot', 'agy-gemini'])
        with mock.patch.object(platforms, 'available', return_value=True):
            for role in ('sort', 'plan'):
                cfg['routing'][role] = ['copilot', 'agy-gemini']
                chosen, reasons = router.pick_for_project(cfg, led, pol, role)
                self.assertEqual(chosen, 'agy-gemini', role)
                self.assertTrue(any('no GitHub write' in r for r in reasons))
            chosen, _ = router.pick_for_project(cfg, led, pol, 'build', size='s')
            self.assertEqual(chosen, 'copilot')

    def test_only_copilot_holds_with_reason(self):
        cfg, led, pol = self._setup(['copilot'])
        with mock.patch.object(platforms, 'available', return_value=True):
            chosen, reasons = router.pick_for_project(cfg, led, pol, 'sort')
            self.assertIsNone(chosen)
            self.assertTrue(any('copilot' in r and 'no GitHub write' in r for r in reasons))
            self.assertIn('no_gh_writes', router.diagnose(cfg, led, pol, 'sort')['copilot'])

    def test_declared_gh_writes_allows_copilot(self):
        cfg, led, pol = self._setup(['copilot'])
        cfg['platforms']['copilot']['gh_writes'] = True
        with mock.patch.object(platforms, 'available', return_value=True):
            chosen, _ = router.pick_for_project(cfg, led, pol, 'sort')
            self.assertEqual(chosen, 'copilot')


class GithubReadRoutingTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg['routing']['build'] = ['copilot', 'agy-gemini']
        self.cfg['platforms']['agy-gemini']['reads_github'] = True
        self.pol = config.project_policy(self.cfg, 'x')
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.led.record_usage('copilot', 'monthly', 10, iso(self.now + timedelta(days=3)))
        for window in ('5h', 'weekly'):
            self.led.record_usage('agy-gemini', window, 10, iso(self.now + timedelta(days=3)))

    def test_needs_github_read_filters_candidates_and_keeps_unlabelled_route(self):
        item = self.led.upsert_item('x', 1, state='ready', labels='[]')
        with mock.patch.object(platforms, 'available', return_value=True), \
                mock.patch.object(router, 'usage_state', return_value=('ok', 'fixture')):
            ordinary, _ = router.pick_for_project(
                self.cfg, self.led, self.pol, 'build', size='s', item=item)
            self.assertEqual(ordinary, 'copilot')

            item = self.led.upsert_item(
                'x', 2, state='ready', labels='["needs:gh-read"]')
            selected, _ = router.pick_for_project(
                self.cfg, self.led, self.pol, 'build', size='s', item=item)
        self.assertEqual(selected, 'agy-gemini')

    def test_needs_github_read_respects_pin_and_holds_when_no_reader_is_eligible(self):
        pinned = self.led.upsert_item(
            'x', 1, state='ready', pin='copilot', labels='["needs:gh-read"]')
        pinned_reader = self.led.upsert_item(
            'x', 3, state='ready', pin='agy-gemini', labels='["needs:gh-read"]')
        only_non_reader = self.led.upsert_item(
            'x', 2, state='ready', labels='["needs:gh-read"]')
        self.cfg['routing']['build'] = ['copilot']
        with mock.patch.object(platforms, 'available', return_value=True), \
                mock.patch.object(router, 'usage_state', return_value=('ok', 'fixture')):
            selected, _ = router.pick_for_project(
                self.cfg, self.led, self.pol, 'build',
                pin=pinned_reader['pin'], size='s', item=pinned_reader)
            self.assertEqual(selected, 'agy-gemini')
            for item in (pinned, only_non_reader):
                with self.subTest(number=item['number']):
                    selected, reasons = router.pick_for_project(
                        self.cfg, self.led, self.pol, 'build',
                        pin=item['pin'], size='s', item=item)
                    self.assertIsNone(selected)
                    self.assertTrue(any('needs:gh-read' in reason for reason in reasons))

    def items(self):
        """(labelled, unlabelled) items; agy-gemini reads GitHub, copilot does not."""
        self.cfg['routing']['review'] = ['copilot', 'agy-gemini']
        return (self.led.upsert_item('x', 1, state='ready', labels='["size:s", "needs:gh-read"]'),
                self.led.upsert_item('x', 2, state='ready', labels='["size:s"]'))

    def test_preference_check_applies_the_github_read_gate(self):
        labelled, unlabelled = self.items()

        def preferred(name, item, **kwargs):
            return router.preferred_for_project(
                self.cfg, self.led, self.pol, 'review', name, size='s', item=item, **kwargs)

        with mock.patch.object(platforms, 'available', return_value=True):
            for mode in ('order', 'priority'):
                self.pol.update(account_mode=mode, routing={'review': ['copilot', 'agy-gemini']})
                with self.subTest(mode=mode):
                    self.assertIsNone(preferred('copilot', labelled))
                    self.assertIsNone(preferred('copilot', labelled, pin='copilot'))
                    self.assertEqual(preferred('agy-gemini', labelled), 'agy-gemini')
                    for item in (unlabelled, None):
                        self.assertEqual(preferred('copilot', item), 'copilot')
                        self.assertEqual(preferred('agy-gemini', item), 'agy-gemini')

    def test_capacity_recovery_counts_only_github_readers(self):
        labelled, unlabelled = self.items()
        soon, later = self.now + timedelta(hours=1), self.now + timedelta(hours=4)
        self.led.record_usage('copilot', router.HOLD, 100, iso(soon))
        self.led.record_usage('agy-gemini', router.HOLD, 100, iso(later))

        def recovery(role, item, pin=None):
            return router.capacity_recovery(
                self.cfg, self.led, self.pol, role, pin, size='s', item=item)

        with mock.patch.object(platforms, 'available', return_value=True):
            for role in ('build', 'fix', 'review'):
                with self.subTest(role=role):
                    # The hold that lifts first is on a platform that can never serve the item.
                    self.assertEqual(recovery(role, labelled), (['agy-gemini'], later, later))
                    self.assertEqual(recovery(role, labelled, 'copilot'), ([], None, None))
                    self.assertEqual(recovery(role, labelled, 'agy-gemini'),
                                     (['agy-gemini'], later, later))
                    for item in (unlabelled, None):
                        self.assertEqual(recovery(role, item),
                                         (['copilot', 'agy-gemini'], soon, soon))
                        self.assertEqual(recovery(role, item, 'copilot'),
                                         (['copilot'], soon, soon))

    def test_stale_candidates_are_only_github_readers(self):
        labelled, unlabelled = self.items()
        self.led.clear_usage('copilot', ['monthly'])
        self.led.clear_usage('agy-gemini', ['5h', 'weekly'])

        def stale(item, pin=None):
            return router.stale_candidates(
                self.cfg, self.led, self.pol, 'review', pin, size='s', item=item)

        with mock.patch.object(platforms, 'available', return_value=True):
            self.assertEqual(stale(labelled), ['agy-gemini'])
            self.assertEqual(stale(labelled, 'copilot'), [])
            self.assertEqual(stale(labelled, 'agy-gemini'), ['agy-gemini'])
            for item in (unlabelled, None):
                self.assertEqual(stale(item), ['copilot', 'agy-gemini'])
                self.assertEqual(stale(item, 'copilot'), ['copilot'])

    def test_every_production_caller_passes_the_item(self):
        """An omitted item silently skips the gate, so no caller may leave it out."""
        names = ('preferred_for_project', 'capacity_recovery', 'stale_candidates')
        seen = set()
        for path in sorted(Path(router.__file__).parent.rglob('*.py')):
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, 'attr', getattr(node.func, 'id', None))
                if name in names:
                    seen.add(name)
                    with self.subTest(call=f'{path.name}:{node.lineno}', function=name):
                        self.assertIn('item', [k.arg for k in node.keywords])
        self.assertEqual(seen, set(names))


class FailedSortRoutingTests(unittest.TestCase):
    def test_failed_sort_routes_to_alternative_or_falls_back(self):
        now = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['routing']['sort'] = ['platform_a', 'platform_b']
        cfg['platforms']['platform_a'] = {'kind': 'claude', 'enabled': True, 'account': 'personal', 'gh_writes': True}
        cfg['platforms']['platform_b'] = {'kind': 'claude', 'enabled': True, 'account': 'personal', 'gh_writes': True}
        pol = config.project_policy(cfg, 'x')
        led = Ledger(':memory:', clock=lambda: now)
        self.addCleanup(led.close)
        for window in ('5h', 'weekly'):
            led.record_usage('platform_a', window, 10, iso(now + timedelta(days=3)))
            led.record_usage('platform_b', window, 10, iso(now + timedelta(days=3)))

        item = led.upsert_item('x', 1, state='inbox', attempts=0)
        with mock.patch.object(platforms, 'available', return_value=True):
            chosen, _ = router.pick_for_project(cfg, led, pol, 'sort', item=item)
            self.assertEqual(chosen, 'platform_a')

            # Simulate a failed sort run on platform_a
            led.create_run(project='x', number=1, role='sort', platform='platform_a',
                           status='ended', outcome='no status line', exit_code=1, epoch=1)
            item = led.upsert_item('x', 1, state='inbox', attempts=1)

            # When platform_b is available, routes to platform_b
            chosen, _ = router.pick_for_project(cfg, led, pol, 'sort', item=item)
            self.assertEqual(chosen, 'platform_b')

            # When platform_a is the sole available route, falls back to platform_a
            chosen, _ = router.pick_for_project(cfg, led, pol, 'sort', busy={'platform_b'}, item=item)
            self.assertEqual(chosen, 'platform_a')

    def test_pinned_platform_stays_on_pin_even_after_failure(self):
        now = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['routing']['sort'] = ['platform_a', 'platform_b']
        cfg['platforms']['platform_a'] = {'kind': 'claude', 'enabled': True, 'account': 'personal', 'gh_writes': True}
        cfg['platforms']['platform_b'] = {'kind': 'claude', 'enabled': True, 'account': 'personal', 'gh_writes': True}
        pol = config.project_policy(cfg, 'x')
        led = Ledger(':memory:', clock=lambda: now)
        self.addCleanup(led.close)
        for window in ('5h', 'weekly'):
            led.record_usage('platform_a', window, 10, iso(now + timedelta(days=3)))
            led.record_usage('platform_b', window, 10, iso(now + timedelta(days=3)))

        item = led.upsert_item('x', 1, state='inbox', attempts=1, pin='platform_a')
        led.create_run(project='x', number=1, role='sort', platform='platform_a',
                       status='ended', outcome='no status line', exit_code=1, epoch=1)
        with mock.patch.object(platforms, 'available', return_value=True):
            chosen, _ = router.pick_for_project(cfg, led, pol, 'sort', pin=item['pin'], item=item)
            self.assertEqual(chosen, 'platform_a')


class AccountBoundaryAndFailClosedTests(unittest.TestCase):
    """Protective guards for pre-existing account-boundary behavior.

    These four tests pass against the pre-D25 base
    c01dee624dd8e33983cc1397d8ca358bc2b95b74 by design; they do not by
    themselves detect the D25 credential fail-closed fix. The fix-detecting
    credential regression tests are ConfigTests.test_work_github_identity_requires_account_scoped_auth,
    ConfigTests.test_work_claude_account_requires_its_own_config_dir, and
    SlotAndUsageTests.test_work_claude_without_config_dir_is_never_probed in
    tests/test_accounts.py; those fail on c01dee6 and pass on HEAD.
    """

    def setUp(self):
        self.now = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg['accounts'] = {'work': {'env': {'CLAUDE_CONFIG_DIR': '/tmp/work'}}}
        self.cfg['platforms']['work-claude'] = copy.deepcopy(self.cfg['platforms']['claude'])
        self.cfg['platforms']['work-claude']['account'] = 'work'
        self.cfg['platforms']['work-claude']['quota_group'] = 'claude@work'
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)

    # Guards pre-existing refusal of pins that cross account boundaries.
    def test_cross_account_pin_refused_with_reason(self):
        pol = {'name': 'p1', 'account': 'personal'}
        with mock.patch.object(platforms, 'available', return_value=True):
            for window in ('5h', 'weekly'):
                self.led.record_usage('work-claude', window, 10, iso(self.now + timedelta(days=3)))
            chosen, reasons = router.pick_for_project(self.cfg, self.led, pol, 'build', pin='work-claude')
            self.assertIsNone(chosen)
            self.assertTrue(any('spends the work account, not personal' in r for r in reasons))

    # Guards pre-existing filtering of undeclared accounts in priority mode.
    def test_priority_mode_refuses_undeclared_account_platforms(self):
        cands = router.candidates_for_priority(
            self.cfg, 'build', ['personal'],
            {'build': ['work-claude', 'agy-claude']}
        )
        self.assertNotIn('work-claude', cands)
        self.assertIn('agy-claude', cands)

    # Guards pre-existing fail-closed behavior for stale quota samples.
    def test_fail_closed_on_stale_quota_sample(self):
        pol = {'name': 'p1', 'account': 'personal'}
        self.led.record_usage('claude', '5h', 10, iso(self.now - timedelta(hours=1)))
        chosen, reasons = router.pick_for_project(self.cfg, self.led, pol, 'build', pin='claude')
        self.assertIsNone(chosen)
        self.assertTrue(any('stale' in r for r in reasons))

    # Guards pre-existing max-size bounds for unpinned candidates.
    def test_max_size_refuses_oversized_candidate_without_pin(self):
        pol = {'name': 'p1', 'account': 'personal'}
        self.cfg['routing']['build'] = ['claude-low']
        with mock.patch.object(platforms, 'available', return_value=True):
            for window in ('5h', 'weekly'):
                self.led.record_usage('claude-low', window, 10, iso(self.now + timedelta(days=3)))
            chosen, reasons = router.pick_for_project(self.cfg, self.led, pol, 'build', pin='claude-low', size='m')
            # Pin overrides size limit
            self.assertEqual(chosen, 'claude-low')

            # Without pin, size:m is refused on claude-low (max_size: s)
            chosen, reasons = router.pick_for_project(self.cfg, self.led, pol, 'build', size='m')
            self.assertTrue(any('claude-low: only takes size:s' in r for r in reasons))




class ArgonSharedPoolTests(unittest.TestCase):
    """mahler#1789: agy 1.5.18 folds Argon into the Gemini Models pool."""

    USAGE = {"command": {"data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"window": "5h", "remaining_fraction": 0.93, "reset_time": "2026-11-23T15:01:41Z"},
            {"window": "weekly", "remaining_fraction": 0.66, "reset_time": "2026-11-28T09:11:25Z"}]},
    ]}}}

    def setUp(self):
        self.now = datetime(2026, 11, 23, 14, 30, tzinfo=timezone.utc)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        # Explicit legacy owner overrides still share the Gemini pool; shipped
        # defaults now retain only a disabled compatibility definition (#1872).
        self.cfg['platforms']['agy-argon'].update(
            enabled=True, model='gemini-4-argon-medium',
            variants=['gemini-4-argon-medium', 'gemini-4-argon-high'])
        config.resolve_platforms(self.cfg)
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)

    def record(self, pools):
        for name, pconf in self.cfg['platforms'].items():
            for window, pct, resets in pools.get(pconf.get('pool'), []):
                self.led.record_usage(name, window, pct, resets)

    def test_shared_pool_readings_are_headroom_not_stale(self):
        pools = platforms.parse_agy_usage(self.USAGE)
        self.assertNotIn('Gemini 4 Argon', pools)
        self.record(pools)
        for name in ('agy-argon', 'agy-argon/gemini-4-argon-high/default'):
            with self.subTest(platform=name):
                state, detail = router.usage_state(
                    self.led, name, self.cfg['platforms'][name])
                self.assertEqual(state, 'ok', detail)
                readings = self.led.usage(name)
                self.assertEqual(set(readings), {'5h', 'weekly'})
                self.assertAlmostEqual(readings['5h']['used_pct'], 7)
                self.assertAlmostEqual(readings['weekly']['used_pct'], 34)

    def test_shared_pool_lines_apply_to_both_windows(self):
        for window in ('5h', 'weekly'):
            for pct, expected in ((84, 'ok'), (86, 'soft'), (95, 'hard')):
                with self.subTest(window=window, pct=pct):
                    payload = copy.deepcopy(self.USAGE)
                    for bucket in payload['command']['data']['groups'][0]['buckets']:
                        if bucket['window'] == window:
                            bucket['remaining_fraction'] = 1 - pct / 100
                    self.record(platforms.parse_agy_usage(payload))
                    for name in ('agy-argon', 'agy-argon/gemini-4-argon-high/default'):
                        state, detail = router.usage_state(
                            self.led, name, self.cfg['platforms'][name])
                        self.assertEqual(state, expected, detail)

    def test_no_reading_is_stale(self):
        state, _ = router.usage_state(self.led, 'agy-argon',
                                      self.cfg['platforms']['agy-argon'])
        self.assertEqual(state, 'stale')


class AgyInactiveWindowTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 27, tzinfo=timezone.utc)
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.pconf = dict(config.DEFAULTS['platforms']['agy-claude'], windows=['weekly'])

    def test_unused_payload_through_ledger_is_available(self):
        pools = platforms.parse_agy_usage({"command": {"data": {"groups": [
            {"name": "Claude and GPT models", "buckets": [
                {"window": "weekly", "remaining_fraction": 1,
                 "reset_time": "1970-01-01T00:00:00Z"}]}]}}})
        for window, pct, reset in pools['Claude and GPT models']:
            self.led.record_usage('agy-claude', window, pct, reset)
        self.assertEqual(router.usage_state(self.led, 'agy-claude', self.pconf),
                         ('ok', 'weekly 0%'))

    def test_reset_sentinel_and_real_rollover(self):
        for reset, expected in ((None, ('ok', 'weekly 0%')),
                                ('1970-01-01T00:00:00Z', ('ok', 'weekly 0%')),
                                ('2026-11-26T23:59:00Z',
                                 ('stale', 'weekly: reset since sample'))):
            with self.subTest(reset=reset):
                self.led.record_usage('agy-claude', 'weekly', 0, reset)
                self.assertEqual(router.usage_state(self.led, 'agy-claude', self.pconf), expected)

    def test_no_reset_still_enforces_age_and_usage(self):
        self.led.record_usage('agy-claude', 'weekly', 100, None)
        self.assertEqual(router.usage_state(self.led, 'agy-claude', self.pconf)[0], 'hard')
        self.led.record_usage('agy-claude', 'weekly', 0, None,
                              sampled_at='2026-11-26T00:00:00Z')
        state, detail = router.usage_state(self.led, 'agy-claude', self.pconf)
        self.assertEqual(state, 'stale')
        self.assertIn('sample older than', detail)


class CreditsFirstRoutingTests(unittest.TestCase):
    """mahler#1927: eligible Team API credits go before Claude subscriptions."""
    ROLES = ('build', 'fix', 'review', 'sort', 'plan')
    CREDITS = 'work-claude-api'

    def setUp(self):
        self.now = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg['accounts'] = {'work': {'env': {'CLAUDE_CONFIG_DIR': '/tmp/work'}}}
        plats = self.cfg['platforms']
        plats['work-claude'] = copy.deepcopy(plats['claude'])
        plats['work-claude']['account'] = 'work'
        plats['work-claude']['quota_group'] = 'claude@work'
        plats[self.CREDITS] = copy.deepcopy(plats['claude-api'])
        plats[self.CREDITS].update(enabled=True, account='work')
        self.personal = ['claude', 'claude-low']
        for role in ('build', 'review', 'sort', 'plan'):
            self.cfg['routing'][role] = list(self.personal)
        self.cfg['accounts']['work']['routing'] = {
            r: ['work-claude'] for r in ('build', 'review', 'sort', 'plan')}
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.pool = 'ok'
        for name in ('claude', 'claude-low', 'work-claude', 'agy-gemini'):
            for window in ('5h', 'weekly'):
                self.led.record_usage(name, window, 10, iso(self.now + timedelta(days=3)))
        patches = (mock.patch.object(platforms, 'available', return_value=True),
                   mock.patch('mahler.api_credits.usage_state',
                              side_effect=lambda *a: (self.pool, 'x')))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def pol(self, mode='order', accounts=('personal', 'work'), **extra):
        pol = {'name': 'p', 'accounts': list(accounts), 'account_mode': mode}
        if mode == 'priority':
            pol['routing'] = {r: ['claude', 'work-claude', 'claude-low']
                              for r in ('build', 'review', 'sort', 'plan')}
        pol.update(extra)
        return pol

    def pick(self, role, mode='order', routing='list', pol=None, **kw):
        self.cfg['routing_mode'] = routing
        return router.pick_for_project(self.cfg, self.led, pol or self.pol(mode), role, **kw)[0]

    def test_credits_beat_subscriptions_everywhere(self):
        burst = {'5h': (100, 100), 'weekly': (100, 100)}
        for role in self.ROLES:
            for routing in ('list', 'measured'):
                for mode in ('order', 'equal', 'priority'):
                    for bl in (None, burst):
                        with self.subTest(role=role, routing=routing, mode=mode, burst=bool(bl)):
                            self.assertEqual(
                                self.pick(role, mode, routing, burst_lines=bl), self.CREDITS)

    def test_direct_merged_pick_and_candidates(self):
        names, _ = router.pick(self.cfg, self.led, 'build', accounts=['personal', 'work'],
                               candidate_order=None)
        self.assertEqual(names, self.CREDITS)
        cands = router.candidates_for_accounts(self.cfg, 'build', ['personal', 'work'])
        self.assertEqual(cands.index(self.CREDITS), 0)
        self.assertEqual(cands.count(self.CREDITS), 1)

    def test_dual_account_route_with_only_personal_claude(self):
        self.cfg['accounts']['work']['routing'] = {}
        self.cfg['routing']['build'] = ['agy-gemini', 'claude']
        cands = router.candidates_for_accounts(self.cfg, 'build', ['personal', 'work'])
        self.assertEqual(cands, ['agy-gemini', self.CREDITS, 'claude'])

    def test_diagnose_dual_account_route_with_only_personal_claude(self):
        self.cfg['accounts']['work']['routing'] = {}
        self.cfg['routing']['build'] = ['agy-gemini', 'claude']
        diag = router.diagnose(self.cfg, self.led, self.pol('equal'), 'build')
        self.assertEqual(diag[self.CREDITS], ['eligible'])

    def test_measured_order_inserts_credits_from_allowed_account_without_own_route(self):
        self.cfg['accounts']['work']['routing'] = {}
        self.cfg['routing']['build'] = ['claude', 'claude-low']

        self.assertEqual(self.pick('build', 'order', 'measured'), self.CREDITS)
        self.assertEqual(
            self.pick('build', 'order', 'measured', pol=self.pol(accounts=('personal',))),
            'claude')

    def test_no_insertion_cases(self):
        self.assertNotIn(self.CREDITS, router.candidates(self.cfg, 'build'))  # personal only
        self.assertNotIn(self.CREDITS, router.candidates(self.cfg, 'build', pin='claude'))
        self.cfg['routing']['build'] = ['agy-gemini', 'kilo']             # no Claude slot
        self.cfg['accounts']['work']['routing']['build'] = ['work-claude']
        self.assertNotIn(self.CREDITS, router.candidates_for_accounts(
            self.cfg, 'build', ['personal']))
        self.assertEqual(router.candidates_for_priority(
            self.cfg, 'build', ['personal', 'work'], {'build': ['agy-gemini']}), ['agy-gemini'])
        self.assertEqual(router.candidates_for_priority(
            self.cfg, 'sort', ['personal', 'work'], {'build': ['claude']}), [])
        self.assertNotIn(self.CREDITS, router.candidates_for_priority(
            self.cfg, 'build', ['personal', 'work'], {'build': ['claude']}, pin='agy-gemini'))
        self.cfg['platforms'][self.CREDITS]['enabled'] = False
        self.assertNotIn(self.CREDITS, router.candidates_for_accounts(
            self.cfg, 'build', ['personal', 'work']))

    def test_dedup_and_stable_order(self):
        second = copy.deepcopy(self.cfg['platforms'][self.CREDITS])
        self.cfg['platforms']['work-claude-api2'] = second
        self.cfg['routing']['build'] = ['agy-gemini', 'claude', self.CREDITS]
        cands = router.candidates_for_priority(
            self.cfg, 'build', ['personal', 'work'],
            {'build': ['agy-gemini', 'claude', self.CREDITS]})
        self.assertEqual(cands, ['agy-gemini', 'work-claude-api2', 'claude', self.CREDITS])
        pol = self.pol('priority')
        pol['routing']['build'] = ['agy-gemini', 'claude']
        self.assertEqual(self.pick('build', 'priority', pol=pol), 'agy-gemini')
        self.assertEqual(self.pick('sort', 'equal', 'measured'), self.CREDITS)

    def test_non_claude_ahead_of_claude_stays_first(self):
        self.cfg['routing']['build'] = ['agy-gemini', 'claude']
        self.assertEqual(self.pick('build', 'equal'), 'agy-gemini')

    def test_unavailable_credits_fall_back(self):
        self.pool = 'hard'
        self.assertEqual(self.pick('build'), 'claude')
        self.pool = 'ok'
        self.assertEqual(self.pick('build', busy=(self.CREDITS,)), 'claude')
        self.assertEqual(self.pick('review', exclude=(self.CREDITS,)), 'claude')
        self.assertEqual(self.pick('build', min_tier=4), None)   # floor above every tier
        self.assertEqual(self.pick('build', min_tier=3), self.CREDITS)
        self.cfg['platforms'][self.CREDITS]['max_size'] = 's'
        self.assertNotEqual(self.pick('build', size='l'), self.CREDITS)
        self.assertEqual(self.pick('sort', size='m'), 'claude')
        self.cfg['platforms'][self.CREDITS]['enabled'] = False
        self.assertEqual(self.pick('build'), 'claude')

    def test_project_hold_blocks_credits(self):
        with mock.patch.object(router, 'project_hold',
                               side_effect=lambda led, proj, name: self.now if name == self.CREDITS else None):
            self.assertEqual(self.pick('build'), 'claude')

    def test_personal_only_cannot_use_work_credits_even_pinned(self):
        pol = self.pol(accounts=('personal',))
        self.assertEqual(self.pick('build', pol=pol), 'claude')
        self.assertIsNone(self.pick('build', pol=pol, pin=self.CREDITS))

    def test_pin_preserved(self):
        self.assertEqual(self.pick('build', pin='claude'), 'claude')

    def test_preferred_subset_not_broadened(self):
        got = router.preferred_for_project(self.cfg, self.led, self.pol(), 'build', 'claude')
        self.assertEqual(got, 'claude')

    def test_default_claude_api_takes_size_l(self):
        self.assertEqual(config.DEFAULTS['platforms']['claude-api']['max_size'], 'l')
        self.assertFalse(config.DEFAULTS['platforms']['claude-api']['enabled'])
        for role in ('build', 'fix'):
            self.assertEqual(self.pick(role, size='l'), self.CREDITS)


class PickReasonCreditsFirstTests(unittest.TestCase):
    """mahler#1929: credit-platform explanations name the policy and grant source."""

    def setUp(self):
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg['platforms']['claude-api'].update(enabled=True)

    def test_credits_first_with_each_source_without_measurements(self):
        for source, text in (('synthesized', 'synthesized grant'),
                             ('hand-entered', 'hand-entered grant')):
            r = router.pick_reason(self.cfg, [], 'build', 'm', 'claude-api',
                                   snapshot={'grant_source': source})
            self.assertIn('unproven (no matching measurements)', r)
            self.assertIn('credits first', r)
            self.assertIn(text, r)

    def test_no_active_grant_assigns_no_source(self):
        r = router.pick_reason(self.cfg, [], 'build', 'm', 'claude-api')
        self.assertIn('credits first · no active grant', r)
        self.assertNotIn('synthesized', r)
        self.assertNotIn('hand-entered', r)

    def test_measured_credit_reason_keeps_cost_and_adds_source(self):
        row = {'cost_per_success': 0.04, 'effort': None, 'successes': 3, 'n': 3, 'status': 'ok'}
        with mock.patch.object(router, 'measured_rows', return_value={'claude-api': row}):
            r = router.pick_reason(self.cfg, [], 'build', 'm', 'claude-api',
                                   snapshot={'grant_source': 'hand-entered'})
        self.assertIn('$0.04 per success', r)
        self.assertIn('credits first · hand-entered grant', r)

    def test_non_credit_platform_unchanged(self):
        self.assertEqual(router.pick_reason(self.cfg, [], 'build', 'm', 'claude'),
                         'claude: unproven (no matching measurements)')


class ModelBlockUsageStateTests(unittest.TestCase):
    """A model block must not mask a signed-out or out-of-credits login."""

    def setUp(self):
        self.now = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.pconf = config.DEFAULTS["platforms"]["claude"]
        self.record(10)
        model_availability.reject(self.led, "claude", self.pconf, {"role": "build"}, {})

    def record(self, pct):
        for window in ("5h", "weekly"):
            self.led.record_usage("claude", window, pct,
                                  iso(self.now + timedelta(hours=2)))

    def state(self):
        return router.usage_state(self.led, "claude", self.pconf)

    def test_signed_out_stays_blocked(self):
        self.led.set_kv("auth:signed_out:claude", "1")
        self.assertEqual(self.state()[0], "blocked")

    def test_no_credit_hold_stays_no_credit(self):
        self.led.record_usage("claude", router.HOLD, 100,
                              iso(self.now + timedelta(hours=1)))
        self.led.set_kv("hold_reason:claude", "no_credit")
        self.assertEqual(self.state()[0], "no_credit")

    def test_ok_quota_stays_soft_so_siblings_keep_running(self):
        self.assertEqual(self.state(), ("soft", model_availability.GUIDANCE))

    def test_hard_quota_stays_hard(self):
        self.record(100)
        self.assertEqual(self.state()[0], "hard")


class IsEnabledTests(unittest.TestCase):
    def test_missing_means_off(self):
        self.assertFalse(config.is_enabled({}))
        self.assertFalse(config.is_enabled({"enabled": False}))
        self.assertTrue(config.is_enabled({"enabled": True}))

    def test_logins_skip_platforms_without_enabled(self):
        for kind, logins in (("codex", resets._codex_logins),
                             ("claude", resets._claude_logins)):
            with self.subTest(kind=kind):
                cfg = {"platforms": {"off": {"kind": kind},
                                     "on": {"kind": kind, "enabled": True,
                                            "quota_group": "other"}}}
                self.assertEqual([name for name, _ in logins(cfg)], ["on"])

    def test_agy_without_enabled_is_not_probed(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        cfg = {"platforms": {"agy-gemini": {"kind": "agy"}}}
        with mock.patch("mahler.platforms.probe_agy", return_value={}) as probe:
            usage.refresh_agy(cfg, led, {config.DEFAULT_ACCOUNT},
                              {"agy-gemini"})
        probe.assert_not_called()


class RejectedNoChangeRouteTests(unittest.TestCase):
    def test_next_build_avoids_platform_that_made_rejected_claim(self):
        from mahler import no_change
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("p", 3, state="ready", title="t")
        rid = led.create_run(project="p", number=3, role="build", platform="claude-api", epoch=0)
        led.update_run(rid, status="ended", outcome="DONE no change needed")
        item = led.item("p", 3)
        self.assertIsNone(router.last_failed_platform(led, "p", item, "build"))
        no_change.save(led, "p", 3, {"phase": "rejected", "claim_run": rid})
        self.assertEqual(router.last_failed_platform(led, "p", item, "build"), "claude-api")
        self.assertIsNone(router.last_failed_platform(led, "p", item, "review"))
        no_change.save(led, "p", 3, {"phase": "waiting", "claim_run": rid})
        self.assertIsNone(router.last_failed_platform(led, "p", item, "build"))
        no_change.save(led, "p", 3, {"phase": "rejected", "claim_run": rid,
                                     "refusals": [{"run": 99, "platform": "cline-free"}]})
        self.assertEqual(router.last_failed_platform(led, "p", item, "build"), "cline-free")


class ZeroWorkQuotaBackstopTests(unittest.TestCase):
    def test_repeated_zero_work_quota_excludes_platform_without_fallback(self):
        now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["routing"]["build"] = ["kilo"]
        cfg["platforms"]["kilo"]["enabled"] = True
        pol = config.project_policy(cfg, "p")
        led = Ledger(":memory:", clock=lambda: now)
        self.addCleanup(led.close)
        led.upsert_item("p", 7, state="ready", title="t")
        item = led.item("p", 7)

        with mock.patch.object(platforms, "available", return_value=True):
            for i in range(2):
                rid = led.create_run(project="p", number=7, role="build", platform="kilo", epoch=0)
                led.update_run(rid, status="ended", stop_reason="quota", outcome="no status line",
                               cost_usd=0.0, tokens_out=0)
            # After 2 failures, kilo is still eligible as fallback when nothing else exists
            chosen, _ = router.pick_for_project(cfg, led, pol, "build", size="s", item=item)
            self.assertEqual(chosen, "kilo")

            # After 3rd consecutive zero-work quota failure, kilo is excluded without fallback
            rid = led.create_run(project="p", number=7, role="build", platform="kilo", epoch=0)
            led.update_run(rid, status="ended", stop_reason="quota", outcome="no status line",
                           cost_usd=0.0, tokens_out=0)
            chosen, reasons = router.pick_for_project(cfg, led, pol, "build", size="s", item=item)
            self.assertIsNone(chosen)
            self.assertTrue(any("kilo" in r for r in reasons))


class LongHorizonCapacityWaitTests(unittest.TestCase):
    def test_known_recovery_exceeding_max_hours_frees_slot_into_capacity_wait(self):
        import json
        from mahler import review_gate
        now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        cfg = copy.deepcopy(config.DEFAULTS)
        pol = config.project_policy(cfg, "p")
        led = Ledger(":memory:", clock=lambda: now)
        self.addCleanup(led.close)
        led.upsert_item("p", 9, state="verifying", title="t", pr=42)
        item = led.item("p", 9)
        ctx = mock.MagicMock(cfg=cfg, led=led)
        ctx.policy.return_value = pol
        far_recovery = now + timedelta(hours=100)

        review_gate._capacity_wait(
            ctx, "p", item, "reviewfix-status:p#9", "sha1",
            "workspace API usage limit", "fix",
            (["work-claude-api"], far_recovery, far_recovery),
        )
        self.assertEqual(led.item("p", 9)["state"], "waiting")
        wait = json.loads(led.get_kv("wait:p#9"))
        self.assertEqual(wait["cause"], "capacity")
        self.assertEqual(wait["resume"], "verifying")
