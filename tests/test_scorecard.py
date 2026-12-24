"""Synthetic history tests: no production state or external services."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

import tests
from mahler.ledger import Ledger, iso
from mahler.scorecard import attempts, table


class AttemptTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)

    def advance(self, days=1):
        self.now += timedelta(days=days)

    def run_attempt(self, number=1, role='build', outcome='DONE', project='p', **cols):
        self.led.upsert_item(project, number)
        args = dict(project=project, number=number, role=role, platform='slot',
                    model='model', effort='medium', size='s', epoch=1,
                    status='ended', outcome=outcome, exit_code=0,
                    ended_at=iso(self.now), pid=123)
        args.update(cols)
        return self.led.create_run(**args)

    def assert_result(self, rid, result, why=None):
        row = next(r for r in attempts(self.led, None) if r['run'] == rid)
        self.assertEqual(row['result'], result, row)
        if why:
            self.assertEqual(row['why'], why)
        return row

    def ship(self):
        self.advance()
        self.led.upsert_item('p', 1, pr=50)
        self.led.event('shipped', 'p', 1, {'pr': 50})

    def bug(self, days=1, body='Breaks #1.', project='p', labels='["type:bug"]'):
        self.advance(days)
        self.led.upsert_item(project, 100, issue_body=body, labels=labels,
                             created_at=iso(self.now))

    def test_recipe_report_groups_resolved_attempts_without_changing_identity(self):
        from mahler import scorecard
        cfg = {'platforms': {'slot': {'quota_group': 'g'}},
               'quota_groups': {'g': {'cost_weight': 2}}}
        self.run_attempt(number=1, recipe_sha=None, cost_usd=1, actual_mins=2)
        self.advance()
        self.run_attempt(number=2, recipe_sha='bbbbbbbbbbbb', cost_usd=2, actual_mins=4)
        self.advance()
        self.run_attempt(number=3, recipe_sha='bbbbbbbbbbbb', outcome='FAILED',
                         cost_usd=4, actual_mins=10)
        self.advance()
        self.run_attempt(number=4, recipe_sha='aaaaaaaaaaaa', cost_usd=None, actual_mins=None)
        rows = scorecard.by_recipe(self.led, cfg, since=self.now - timedelta(days=10))
        self.assertEqual([r['recipe_sha'] for r in rows],
                         ['untracked', 'bbbbbbbbbbbb', 'aaaaaaaaaaaa'])
        middle = rows[1]
        self.assertEqual((middle['first_seen'], middle['n'], middle['items'],
                          middle['successes'], middle['rate'], middle['median_mins']),
                         ('2026-01-02', 2, 2, 1, .5, 7))
        self.assertAlmostEqual(middle['lower'], scorecard.wilson(1, 2))
        self.assertEqual((middle['avg_cost'], middle['cost_per_success']), (6, 12))
        self.assertIsNone(rows[2]['avg_cost'])
        self.assertEqual(scorecard.KEYS, ('role', 'size', 'platform', 'model', 'effort'))
        attempt = self.assert_result(2, 'success')
        self.assertEqual(scorecard.identity(attempt), ('build', 's', 'slot', 'model', 'medium'))
        self.assertEqual(attempt['recipe_sha'], 'bbbbbbbbbbbb')

    def test_plan_check_pass_succeeds_when_item_builds_first_try(self):
        check = self.run_attempt(role='plan-check', outcome='PASS')
        self.assert_result(check, 'pending', 'awaiting first build')
        self.advance()
        self.run_attempt(role='build', outcome='DONE')
        self.assert_result(check, 'success')

    def test_plan_check_pass_fails_when_first_build_fails(self):
        check = self.run_attempt(role='plan-check', outcome='PASS')
        self.advance()
        self.run_attempt(role='build', outcome='DONE')
        self.advance()
        self.run_attempt(role='fix', outcome='DONE')
        self.assert_result(check, 'failure', 'later fix run')

    def test_plan_check_revise_needs_changed_plan(self):
        acted = self.run_attempt(number=1, role='plan-check', outcome='REVISE')
        ignored = self.run_attempt(number=2, role='plan-check', outcome='REVISE')
        self.assert_result(acted, 'failure', 'findings not acted on')
        self.advance()
        self.led.event('plan_revised', 'p', 1, {'changed': True})
        self.led.event('plan_revised', 'p', 2, {'changed': False})
        self.assert_result(acted, 'success', 'revision changed the plan')
        self.assert_result(ignored, 'failure', 'findings not acted on')

    def test_plan_check_is_not_scored_as_sort_or_plan(self):
        # READY is a sort/plan outcome; a plan-check run must not take that path
        rid = self.run_attempt(role='plan-check', outcome='READY')
        self.advance()
        self.run_attempt(role='build', outcome='DONE')
        self.assert_result(rid, 'failure', 'READY')

    def test_plan_check_listed_per_variant_and_size(self):
        self.run_attempt(role='plan-check', outcome='REVISE', size='m')
        self.led.event('plan_revised', 'p', 1, {'changed': True})
        rows = table(self.led, {'platforms': {}}, since=self.now - timedelta(days=5))
        got = [(r['role'], r['size'], r['platform'], r['successes']) for r in rows]
        self.assertEqual(got, [('plan-check', 'm', 'slot', 1)])

    def test_clean_and_metadata(self):
        rid = self.run_attempt()
        row = self.assert_result(rid, 'success')
        self.assertEqual({k: row[k] for k in ('project', 'number', 'role', 'size',
                         'platform', 'model', 'effort')}, dict(project='p', number=1,
                         role='build', size='s', platform='slot', model='model', effort='medium'))
        self.ship()
        self.advance(30)
        self.assert_result(rid, 'success')

    def test_historical_pass_does_not_resolve_pending_plan(self):
        rid = self.run_attempt(role='plan', outcome='READY')
        self.assert_result(rid, 'pending')
        self.led.add_uat('p', 1, 50, 'sha', 'Title', 'Historical checklist')
        self.advance()
        self.led.set_uat_verdict('p', 1, 'pass')
        self.assert_result(rid, 'pending')

    def test_completion_kind_does_not_override_adverse_attempt_evidence(self):
        for kind in ('smoke', 'quiet'):
            with self.subTest(kind=kind):
                self.setUp()
                rid = self.run_attempt()
                self.ship()
                self.led.set_state('p', 1, 'shipped')
                self.led.add_uat('p', 1, 50, 'sha', 'Title', '')
                merged = iso(self.now)
                self.advance(14 if kind == 'quiet' else 1)
                if kind == 'quiet':
                    self.assertTrue(self.led.complete_quiet('p', 1, merged))
                else:
                    self.assertTrue(self.led.accept_evidence('p', 1, dict(
                        source='report:1', author='bot', created_at=iso(self.now),
                        kind='smoke', body='Smoke: PASS report=1')))
                self.assert_result(rid, 'success')
                self.led.event('revert_requested', 'p', 1, {'pr': 50})
                self.assert_result(rid, 'failure', 'revert')

    def test_later_fix_including_running_fix(self):
        rid = self.run_attempt()
        self.advance()
        fix = self.run_attempt(role='fix', status='running', ended_at=None)
        self.assert_result(rid, 'failure', 'later fix run')
        self.assertNotIn(fix, [r['run'] for r in attempts(self.led, None)])
        self.led.update_run(fix, status='ended', ended_at=iso(self.now))
        self.assert_result(fix, 'success')

    def test_review_fail_persists_after_kv_overwrite(self):
        rid = self.run_attempt()
        self.advance()
        self.led.event('review_verdict', 'p', 1,
                       {'verdict': 'fail', 'review_run': 2, 'reviewed_sha': 'sha'})
        self.led.set_kv('review:p#1', '{"verdict":"pass"}')
        self.assert_result(rid, 'failure', 'failed review')

    def test_legacy_review_failure(self):
        rid = self.run_attempt()
        self.advance()
        self.run_attempt(role='review', outcome='REVIEW-FAIL')
        self.assert_result(rid, 'failure', 'failed review')

    def test_false_review_adjudication_recomputes_builder_without_mutating_runs(self):
        start_time = self.now
        builder_id = self.run_attempt(number=1, role='build', outcome='DONE')
        self.advance()
        rev_id = self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.led.event('review_verdict', 'p', 1, {
            'verdict': 'fail', 'review_run': rev_id, 'reviewed_sha': 'sha123',
        })
        self.advance()
        fix_id = self.run_attempt(number=1, role='fix', outcome='DONE')
        self.led.event('review_fix_trigger', 'p', 1, {
            'fix_run': fix_id, 'review_run': rev_id, 'reviewed_sha': 'sha123', 'pr': 50,
        })

        score_window_end = self.now + timedelta(days=1)

        # Observes failure before adjudication
        self.assert_result(builder_id, 'failure', 'later fix run')

        # Snapshot builder run row and operational counters
        builder_row_before = dict(self.led.run(builder_id))
        item_before = dict(self.led.item('p', 1))
        counters_before = (item_before['attempts'], item_before['esc_tier'], item_before['esc_fails'])

        # Advance after score window and append false adjudication
        self.now = score_window_end + timedelta(days=5)
        self.led.event('review_adjudication', 'p', 1, {
            'version': 1, 'review_run': rev_id, 'sha': 'sha123',
            'classification': 'false', 'evidence': 'https://example.com/issue/1',
            'reason': 'false positive blocker',
        })

        # Observes corrected builder score inside original score window
        window_attempts = attempts(self.led, since=start_time, until=score_window_end)
        builder_attempt = next(r for r in window_attempts if r['run'] == builder_id)
        self.assertEqual(builder_attempt['result'], 'success')
        self.assertEqual(builder_attempt['why'], 'DONE with no adverse evidence')

        # Byte-for-byte equivalent run-row values
        builder_row_after = dict(self.led.run(builder_id))
        self.assertEqual(builder_row_before, builder_row_after)

        # Unchanged operational counters
        item_after = dict(self.led.item('p', 1))
        counters_after = (item_after['attempts'], item_after['esc_tier'], item_after['esc_fails'])
        self.assertEqual(counters_before, counters_after)

    def test_builder_failed_for_separate_justified_review(self):
        builder_id = self.run_attempt(number=1, role='build', outcome='DONE')
        self.advance()
        rev1 = self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.led.event('review_verdict', 'p', 1, {'verdict': 'fail', 'review_run': rev1, 'reviewed_sha': 'sha1'})
        self.advance()
        fix1 = self.run_attempt(number=1, role='fix', outcome='DONE')
        self.led.event('review_fix_trigger', 'p', 1, {'fix_run': fix1, 'review_run': rev1})
        self.led.event('review_adjudication', 'p', 1, {
            'review_run': rev1, 'sha': 'sha1', 'classification': 'false',
        })
        self.advance()
        rev2 = self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.led.event('review_verdict', 'p', 1, {'verdict': 'fail', 'review_run': rev2, 'reviewed_sha': 'sha2'})
        self.led.event('review_adjudication', 'p', 1, {
            'review_run': rev2, 'sha': 'sha2', 'classification': 'justified',
        })
        self.assert_result(builder_id, 'failure', 'failed review')

    def test_builder_failed_for_unresolved_adjudication(self):
        builder_id = self.run_attempt(number=1, role='build', outcome='DONE')
        self.advance()
        rev = self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.led.event('review_verdict', 'p', 1, {'verdict': 'fail', 'review_run': rev, 'reviewed_sha': 'sha1'})
        self.led.event('review_adjudication', 'p', 1, {
            'review_run': rev, 'sha': 'sha1', 'classification': 'unresolved',
        })
        self.assert_result(builder_id, 'failure', 'failed review')

    def test_builder_failed_for_unlinked_legacy_fix(self):
        builder_id = self.run_attempt(number=1, role='build', outcome='DONE')
        self.advance()
        rev = self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.led.event('review_verdict', 'p', 1, {'verdict': 'fail', 'review_run': rev, 'reviewed_sha': 'sha1'})
        self.led.event('review_adjudication', 'p', 1, {
            'review_run': rev, 'sha': 'sha1', 'classification': 'false',
        })
        self.advance()
        # Fix without review_fix_trigger
        self.run_attempt(number=1, role='fix', outcome='DONE')
        self.assert_result(builder_id, 'failure', 'later fix run')

    def test_builder_failed_for_ci_or_base_conflict_fix(self):
        builder_id = self.run_attempt(number=1, role='build', outcome='DONE')
        self.advance()
        rev = self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.led.event('review_verdict', 'p', 1, {'verdict': 'fail', 'review_run': rev, 'reviewed_sha': 'sha1'})
        self.advance()
        fix1 = self.run_attempt(number=1, role='fix', outcome='DONE')
        self.led.event('review_fix_trigger', 'p', 1, {'fix_run': fix1, 'review_run': rev})
        self.led.event('review_adjudication', 'p', 1, {
            'review_run': rev, 'sha': 'sha1', 'classification': 'false',
        })
        self.advance()
        # Second fix run, unlinked (e.g. CI fix or base conflict fix)
        self.run_attempt(number=1, role='fix', outcome='DONE')
        self.assert_result(builder_id, 'failure', 'later fix run')

    def test_builder_failed_for_nonzero_exit_despite_false_review(self):
        builder_id = self.run_attempt(number=1, role='build', outcome='DONE', exit_code=1)
        self.advance()
        rev = self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.led.event('review_verdict', 'p', 1, {'verdict': 'fail', 'review_run': rev, 'reviewed_sha': 'sha1'})
        self.led.event('review_adjudication', 'p', 1, {
            'review_run': rev, 'sha': 'sha1', 'classification': 'false',
        })
        self.assert_result(builder_id, 'failure', 'nonzero exit')

    def test_builder_failed_for_revert_despite_false_review(self):
        builder_id = self.run_attempt(number=1, role='build', outcome='DONE')
        self.advance()
        rev = self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.led.event('review_verdict', 'p', 1, {'verdict': 'fail', 'review_run': rev, 'reviewed_sha': 'sha1'})
        self.advance()
        fix = self.run_attempt(number=1, role='fix', outcome='DONE')
        self.led.event('review_fix_trigger', 'p', 1, {'fix_run': fix, 'review_run': rev})
        self.led.event('review_adjudication', 'p', 1, {
            'review_run': rev, 'sha': 'sha1', 'classification': 'false',
        })
        self.advance()
        self.led.event('revert_requested', 'p', 1, {'pr': 50})
        self.assert_result(builder_id, 'failure', 'revert')

    def test_builder_failed_for_uat_failure_despite_false_review(self):
        builder_id = self.run_attempt(number=1, role='build', outcome='DONE')
        self.advance()
        rev = self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.led.event('review_verdict', 'p', 1, {'verdict': 'fail', 'review_run': rev, 'reviewed_sha': 'sha1'})
        self.advance()
        fix = self.run_attempt(number=1, role='fix', outcome='DONE')
        self.led.event('review_fix_trigger', 'p', 1, {'fix_run': fix, 'review_run': rev})
        self.led.event('review_adjudication', 'p', 1, {
            'review_run': rev, 'sha': 'sha1', 'classification': 'false',
        })
        self.ship()
        self.led.add_uat('p', 1, 50, 'sha', 'Title', 'Check')
        self.advance()
        self.led.set_uat_verdict('p', 1, 'fail')
        self.assert_result(builder_id, 'failure', 'reported failure')

    def test_builder_failed_for_linked_bug_despite_false_review(self):
        builder_id = self.run_attempt(number=1, role='build', outcome='DONE')
        self.advance()
        rev = self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.led.event('review_verdict', 'p', 1, {'verdict': 'fail', 'review_run': rev, 'reviewed_sha': 'sha1'})
        self.advance()
        fix = self.run_attempt(number=1, role='fix', outcome='DONE')
        self.led.event('review_fix_trigger', 'p', 1, {'fix_run': fix, 'review_run': rev})
        self.led.event('review_adjudication', 'p', 1, {
            'review_run': rev, 'sha': 'sha1', 'classification': 'false',
        })
        self.ship()
        self.bug(days=2, body='Breaks #1.')
        self.assert_result(builder_id, 'failure', 'bug within 14 days')

    def test_false_verdict_cannot_suppress_legacy_fallback_for_another_review_run(self):
        builder_id = self.run_attempt(number=1, role='build', outcome='DONE')
        self.advance()
        # Review 1 has verdict event and false adjudication
        rev1 = self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.led.event('review_verdict', 'p', 1, {'verdict': 'fail', 'review_run': rev1, 'reviewed_sha': 'sha1'})
        self.led.event('review_adjudication', 'p', 1, {
            'review_run': rev1, 'sha': 'sha1', 'classification': 'false',
        })
        self.advance()
        # Review 2 is a legacy review run with outcome REVIEW-FAIL and no adjudication
        self.run_attempt(number=1, role='review', outcome='REVIEW-FAIL')
        self.assert_result(builder_id, 'failure', 'failed review')

    def test_revert(self):
        rid = self.run_attempt()
        self.advance()
        self.led.event('revert_requested', 'p', 1, {'pr': 50})
        self.assert_result(rid, 'failure', 'revert')

    def test_uat_fail(self):
        rid = self.run_attempt()
        self.ship()
        self.led.add_uat('p', 1, 50, 'sha', 'Title', 'Check')
        self.advance()
        self.led.set_uat_verdict('p', 1, 'fail')
        self.assert_result(rid, 'failure', 'reported failure')

    def test_bug_window_and_whole_tokens(self):
        for days, body, project, labels, expected in (
            (1, 'Breaks #1.', 'p', '["type:bug"]', 'failure'),
            (14, 'Breaks (#50)', 'p', '["type:bug"]', 'failure'),
            (15, 'Breaks #1', 'p', '["type:bug"]', 'success'),
            (-1, 'Breaks #1', 'p', '["type:bug"]', 'success'),
            (1, 'Breaks #10 #500 #1abc abc#1', 'p', '["type:bug"]', 'success'),
            (1, 'Breaks #1', 'other', '["type:bug"]', 'success'),
            (1, 'Breaks #1', 'p', '["type:feature"]', 'success'),
        ):
            with self.subTest(days=days, body=body, project=project, labels=labels):
                self.led.con.execute('DELETE FROM items')
                self.led.con.execute('DELETE FROM runs')
                self.led.con.execute('DELETE FROM events')
                rid = self.run_attempt()
                self.ship()
                self.bug(days, body, project, labels)
                self.assert_result(rid, expected)

    def test_linked_uat_bug_without_label_or_reference(self):
        rid = self.run_attempt(role='review', outcome='REVIEW-PASS')
        self.ship()
        self.led.add_uat('p', 1, 50, 'sha', 'Title', 'Check')
        self.bug(body='', labels='[]')
        self.led.set_uat_verdict('p', 1, 'fail', bug=100)
        self.assert_result(rid, 'failure', 'bug within 14 days')

    def test_review_clean_and_missed_defects(self):
        for outcome in ('REVIEW-PASS', 'REVIEW-FAIL'):
            rid = self.run_attempt(role='review', outcome=outcome)
            self.assert_result(rid, 'success')
        self.ship()
        self.bug()
        for row in attempts(self.led, None):
            self.assertEqual(row['result'], 'failure')

    def test_crashes(self):
        for cols in ({'outcome': None}, {'outcome': 'no status line'},
                     {'exit_code': 1}, {'outcome': 'YIELDED', 'stop_reason': 'timeout'}):
            with self.subTest(cols=cols):
                self.assert_result(self.run_attempt(**cols), 'failure')

    def test_each_exclusion(self):
        for outcome, reason, why in (
            ('launch failed: executable missing', None, 'launch failed'),
            ('setup failed', 'setup-failed', 'setup failed'),
            ('not claimed', None, 'not claimed'),
            ('BLOCKED missing credentials', None, 'BLOCKED'),
            ('NEEDS-YOU', None, 'NEEDS-YOU'),
            *[('YIELDED', reason, reason) for reason in ('quota', 'preempted', 'closed', 'parked')],
        ):
            with self.subTest(why=why):
                rid = self.run_attempt(outcome=outcome, stop_reason=reason, exit_code=1)
                self.assert_result(rid, 'excluded', why)

    def test_design_run_is_not_scored_as_a_plan_or_build_attempt(self):
        rid = self.run_attempt(role='design', outcome='DESIGNED', routing_role='plan')
        result = self.assert_result(rid, 'excluded', 'design run')
        self.assertEqual(result['role'], 'plan')

    def test_model_unavailable_excluded_from_variant_and_parent_scores(self):
        parent = self.run_attempt(role='plan', outcome='SPLIT')
        self.advance()
        rejected = self.run_attempt(number=2, outcome='no status line',
                                    stop_reason='model_unavailable', exit_code=1)
        self.led.upsert_item('p', 2, parent=1)
        self.assert_result(rejected, 'excluded', 'model_unavailable')
        self.assert_result(parent, 'pending')
        self.advance()
        self.run_attempt(number=2)
        self.assert_result(parent, 'success')
        build = next(row for row in table(self.led, {}, since=None)
                     if row['role'] == 'build')
        self.assertEqual((build['n'], build['successes'], build['rate']), (1, 1, 1.0))

    def test_ready_first_build_success_failure_pending_and_exclusions(self):
        for role in ('sort', 'plan'):
            rid = self.run_attempt(role=role, outcome='READY')
            self.assert_result(rid, 'pending')
        self.advance()
        self.run_attempt(outcome='launch failed: missing')
        self.assert_result(rid, 'pending')
        build = self.run_attempt(status='running', ended_at=None)
        self.assert_result(rid, 'pending')
        self.led.update_run(build, status='ended', ended_at=iso(self.now))
        self.assert_result(rid, 'success')
        self.led.update_run(build, outcome='exit 1', exit_code=1)
        self.advance()
        self.run_attempt()
        self.assert_result(rid, 'failure')

    def test_never_started_run_is_launch_failed_but_started_is_failure(self):
        for outcome in (None, '', 'no status line'):
            with self.subTest(outcome=outcome):
                rid = self.run_attempt(outcome=outcome, pid=None, exit_code=None)
                self.assert_result(rid, 'excluded', 'launch failed')
        started = self.run_attempt(outcome='no status line', pid=None, exit_code=None)
        self.led.event('run_start', 'p', 1, {'run': started, 'role': 'build'})
        self.assert_result(started, 'failure', 'no status line')
        with_pid = self.run_attempt(outcome='no status line')
        self.assert_result(with_pid, 'failure', 'no status line')

    def test_consecutive_inbox_bounces_count_as_one_attempt(self):
        runs = []
        for _ in range(3):
            self.advance()
            runs.append(self.run_attempt(role='sort', outcome='READY',
                                         started_at=iso(self.now)))
            self.led.event('state', 'p', 1, 'inbox -> inbox (plan check failed)')
            self.now += timedelta(hours=1)
        self.assert_result(runs[0], 'pending')
        self.assert_result(runs[1], 'excluded', 'repeated rejection')
        self.assert_result(runs[2], 'excluded', 'repeated rejection')
        other = self.run_attempt(number=2, role='sort', outcome='READY')
        self.assert_result(other, 'pending')

    def test_ready_escalated_or_split(self):
        rid = self.run_attempt(role='sort', outcome='READY')
        self.advance()
        self.run_attempt()
        self.led.upsert_item('p', 1, esc_tier=1)
        self.assert_result(rid, 'failure', 'item escalated')
        self.led.upsert_item('p', 1, esc_tier=0)
        self.run_attempt(role='sort', outcome='SPLIT')
        self.assert_result(rid, 'failure', 'item split again')

    def test_split_threshold_pending_and_resplit(self):
        rid = self.run_attempt(role='plan', outcome='SPLIT')
        self.assert_result(rid, 'pending')
        builds = []
        for n in range(2, 6):
            self.led.upsert_item('p', n, parent=1)
        for n in range(2, 6):
            self.assert_result(rid, 'pending')
            self.advance()
            builds.append(self.run_attempt(number=n))
        self.assert_result(rid, 'success')
        self.led.update_run(builds[0], outcome='no status line')
        self.assert_result(rid, 'success')  # exactly 75%
        self.led.update_run(builds[1], outcome='no status line')
        self.assert_result(rid, 'failure')
        self.run_attempt(number=2, role='sort', outcome='SPLIT')
        self.assert_result(rid, 'failure', 'child split again')

    def test_bounds_only_limit_report_not_evidence(self):
        rid = self.run_attempt()
        start = self.now
        self.advance()
        end = self.now
        fix = self.run_attempt(role='fix')
        rows = attempts(self.led, iso(start), end)
        self.assertEqual([r['run'] for r in rows], [rid])
        self.assertEqual(rows[0]['result'], 'failure')
        self.assertEqual([r['run'] for r in attempts(self.led, end)], [fix])

    def test_old_and_other_project_evidence_does_not_blame_new_run(self):
        self.led.event('review_verdict', 'p', 1, {'verdict': 'fail'})
        self.led.event('revert_requested', 'p', 1)
        self.advance()
        rid = self.run_attempt()
        self.advance()
        self.led.event('revert_requested', 'other', 1)
        self.run_attempt(project='other', role='fix')
        self.assert_result(rid, 'success')

    def test_historical_revert_outbox_and_unexecuted_actions(self):
        rid = self.run_attempt()
        self.advance()
        self.led.con.execute(
            "INSERT INTO console_actions(kind,project,number,created_at,due_at) "
            "VALUES ('revert','p',1,?,?)", (iso(self.now), iso(self.now)))
        self.assert_result(rid, 'success')
        self.led.con.execute("UPDATE console_actions SET status='cancelled'")
        self.assert_result(rid, 'success')
        self.led.con.execute("UPDATE console_actions SET status='done',done_at=?",
                             (iso(self.now),))
        self.assert_result(rid, 'failure', 'revert')

    def test_excluded_fix_remains_defect_evidence(self):
        for number, (outcome, reason, why) in enumerate((
            ('launch failed: missing', None, 'launch failed'),
            ('setup failed', 'setup-failed', 'setup failed'),
            ('not claimed', None, 'not claimed'),
            ('BLOCKED missing credentials', None, 'BLOCKED'),
            ('NEEDS-YOU', None, 'NEEDS-YOU'),
            *[('YIELDED', reason, reason)
              for reason in ('quota', 'preempted', 'closed', 'parked')],
        ), start=1):
            with self.subTest(why=why):
                for role in ('build', 'fix'):
                    with self.subTest(role=role):
                        rid = self.run_attempt(number=number, role=role)
                        self.assert_result(rid, 'success')
                        self.advance()
                        fix = self.run_attempt(number=number, role='fix',
                                               status='running', ended_at=None)
                        self.assert_result(rid, 'failure', 'later fix run')
                        self.led.update_run(fix, status='ended', ended_at=iso(self.now),
                                            outcome=outcome, stop_reason=reason, exit_code=1)
                        self.assert_result(fix, 'excluded', why)
                        self.assert_result(rid, 'failure', 'later fix run')
                        self.advance()

    def test_uat_shipping_timestamp_supports_bug_evidence(self):
        rid = self.run_attempt()
        self.advance()
        self.led.add_uat('p', 1, 50, 'sha', 'Title', 'Check')
        self.bug(body='Regression in #50')
        self.assert_result(rid, 'failure', 'bug within 14 days')

    def test_release_shipping_timestamp_supports_bug_evidence(self):
        rid = self.run_attempt()
        self.advance()
        self.led.con.execute(
            "INSERT INTO release_items(project,number,pr,shipped_at) VALUES ('p',1,50,?)",
            (iso(self.now),))
        self.bug(body='Regression in #50')
        self.assert_result(rid, 'failure', 'bug within 14 days')

    def test_unmerged_close_does_not_open_the_bug_window(self):
        rid = self.run_attempt()
        self.advance()
        self.led.upsert_item('p', 1, pr=50)
        self.led.event('shipped', 'p', 1, {'pr': 50, 'merged': False})
        self.bug(body='Regression in #50')
        self.assert_result(rid, 'success')

    def test_delayed_merge_discovery(self):
        rid = self.run_attempt()
        self.advance()  # Monday
        merge_time = self.now
        self.advance()  # Tuesday
        self.bug(body='Regression in #50', days=0)
        self.advance()  # Wednesday
        # Sync discovers merge on Wednesday but records actual merge time (Monday)
        self.led.add_uat('p', 1, 50, 'sha', 'Title', 'Check', shipped_at=iso(merge_time))
        self.assert_result(rid, 'failure', 'bug within 14 days')

    def test_read_only_repeatable_and_late_evidence_reclassifies(self):
        rid = self.run_attempt()
        before = self.led.con.total_changes
        self.assertEqual(attempts(self.led, None), attempts(self.led, None))
        self.assertEqual(self.led.con.total_changes, before)
        self.assert_result(rid, 'success')
        self.ship()
        self.bug()
        self.assert_result(rid, 'failure')


class TableTests(unittest.TestCase):
    def setUp(self):
        from mahler import scorecard
        self.scorecard = scorecard
        self.now = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.cfg = {"platforms": {"slot": {"quota_group": "pool"}},
                    "quota_groups": {"pool": {"cost_weight": 2}}}
        self.number = 0

    def seed(self, model='model', successes=9, n=10, **cols):
        for i in range(n):
            self.number += 1
            self.led.upsert_item('p', self.number)
            args = dict(project='p', number=self.number, role='build',
                        size='s', platform='slot', model=model, effort='low',
                        epoch=1, status='ended', ended_at=iso(self.now),
                        outcome='DONE' if i < successes else 'no status line',
                        exit_code=0, cost_usd=.04, tokens_in=100,
                        tokens_cached=20, tokens_out=30, tokens_reasoning=10,
                        actual_mins=6, pid=123)
            args.update(cols)
            self.led.create_run(**args)

    def rows(self):
        return self.scorecard.table(self.led, self.cfg)

    def test_wilson_hand_computed(self):
        # z² = 1.64249856; for n=10 the denominator is 1.164249856.
        for successes, n, expected in (
            (0, 0, 0), (0, 10, 0), (5, 10, .312198349),
            (9, 10, .717547124), (10, 10, .858922159),
        ):
            with self.subTest(successes=successes, n=n):
                self.assertAlmostEqual(self.scorecard.wilson(successes, n),
                                       expected, places=7)

    def test_weighted_cost_success_tokens_and_minutes(self):
        self.seed()
        row, = self.rows()
        self.assertEqual((row['n'], row['successes'], row['rate']), (10, 9, .9))
        self.assertAlmostEqual(row['avg_cost'], .08)
        self.assertAlmostEqual(row['cost_per_success'], .0888888889)
        self.assertEqual(row['avg_tokens'], 160)
        self.assertEqual(row['avg_mins'], 6)
        self.assertEqual(row['status'], 'good')
        self.assertTrue(row['priced'])

    def test_items_gate_status_and_summary_shows_coverage(self):
        for i in range(8):
            self.led.create_run(project='p', number=1, role='build', size='s',
                                platform='slot', model='loop', effort='low',
                                epoch=1, status='ended', ended_at=iso(self.now),
                                outcome='no status line', exit_code=0, pid=123)
        self.led.upsert_item('p', 1)
        row, = self.rows()
        self.assertEqual((row['n'], row['items'], row['status']), (8, 1, 'unproven'))
        self.assertIn('0 of 8 done first try (8 runs on 1 item)',
                      self.scorecard.summary(row))
        self.seed('wide')
        wide = next(r for r in self.rows() if r['model'] == 'wide')
        self.assertEqual((wide['items'], wide['status']), (10, 'good'))

    def test_status_minimum_and_role_bars(self):
        self.seed('small', successes=7, n=7)
        self.seed('below', successes=8)
        self.seed('good')
        self.seed('review', role='review', outcome='REVIEW-PASS')
        rows = {r['model']: r for r in self.rows()}
        self.assertEqual({m: r['status'] for m, r in rows.items()},
                         dict(small='unproven', below='below', good='good', review='good'))
        self.cfg['measure'] = {'bars': {'build': .75}, 'min_attempts': 7}
        rows = {r['model']: r for r in self.rows()}
        self.assertEqual(rows['good']['status'], 'below')
        self.assertEqual(rows['small']['status'], 'good')

    def test_unpriced_sample_and_zero_success(self):
        self.seed(n=1, successes=0)
        row, = self.rows()
        self.assertEqual(row['cost_per_success'], float('inf'))
        self.seed(n=1, cost_usd=None)
        row, = self.rows()
        self.assertFalse(row['priced'])
        self.assertAlmostEqual(row['avg_cost'], .08)
        self.assertAlmostEqual(row['cost_per_success'], .16)
        self.seed('unknown', n=1, cost_usd=None)
        unknown = next(r for r in self.rows() if r['model'] == 'unknown')
        self.assertIsNone(unknown['avg_cost'])
        self.assertIsNone(unknown['cost_per_success'])

    def test_cost_per_merged_charges_fix_and_review_until_merge(self):
        def run(role, model, cost, offset):
            self.led.create_run(
                project='p', number=1, role=role, size='s', platform='slot',
                model=model, effort='low', epoch=1, status='ended',
                ended_at=iso(self.now + timedelta(hours=offset)),
                outcome='DONE', exit_code=0, cost_usd=cost, pid=123)
        self.led.upsert_item('p', 1)
        run('build', 'builder', .10, 0)
        run('fix', 'fixer', .30, 1)
        run('review', 'reviewer', .05, 2)
        self.now += timedelta(hours=2, minutes=30)
        self.led.event('shipped', 'p', 1, {'pr': 5, 'merged': True})
        self.now -= timedelta(hours=2, minutes=30)
        run('fix', 'late', 9.0, 3)  # after the merge: not charged
        rows = {r['model']: r for r in self.rows()}
        builder = rows['builder']
        # build $.10 + fix $.30 + review $.05, weighted x2, one merged item
        self.assertAlmostEqual(builder['cost_per_merged'], .90)
        self.assertEqual(builder['cost_per_success'], float('inf'))  # a fix followed
        self.assertIsNone(rows['fixer']['cost_per_merged'])
        text = self.scorecard.summary(builder)
        self.assertIn('no successes yet', text)
        self.assertIn('$0.90 per merged item', text)

    def test_cost_per_merged_uses_durable_shipment_boundaries(self):
        for source in ('release', 'uat'):
            with self.subTest(source=source):
                self.seed(source, n=1, number=1)
                self.now += timedelta(hours=1)
                shipped = iso(self.now)
                if source == 'release':
                    self.led.con.execute(
                        "INSERT INTO release_items(project,number,pr,shipped_at) "
                        "VALUES ('p',1,50,?)", (shipped,))
                else:
                    self.led.add_uat('p', 1, 50, 'sha', 'Title', '',
                                     shipped_at=shipped)
                self.now += timedelta(hours=1)
                self.seed('late-' + source, n=1, number=1, role='fix', cost_usd=9)
                row = next(r for r in self.rows() if r['model'] == source)
                self.assertAlmostEqual(row['cost_per_merged'], .08)
                self.assertIn('$0.08 per merged item', self.scorecard.summary(row))
                # A later event must not move the durable merge boundary.
                self.led.event('shipped', 'p', 1, {'merged': True})
                row = next(r for r in self.rows() if r['model'] == source)
                self.assertAlmostEqual(row['cost_per_merged'], .08)
                self.led.con.execute("DELETE FROM events")
                self.led.con.execute("DELETE FROM release_items")
                self.led.con.execute("DELETE FROM uat")
                self.led.con.execute("DELETE FROM runs")

    def test_cost_per_merged_unmerged_and_not_in_ranking(self):
        self.seed('a', successes=10, n=10)
        row = next(r for r in self.rows() if r['model'] == 'a')
        self.assertEqual(row['cost_per_merged'], float('inf'))
        self.assertIn('no merged item yet', self.scorecard.summary(row))
        self.assertNotIn('cost_per_merged', self.scorecard.ranked.__code__.co_names)

    def test_summary_explains_unpriced_runs(self):
        self.seed(n=2, cost_usd=None)
        self.seed(n=1)
        row, = self.rows()
        self.assertEqual(row['unpriced_runs'], 2)
        self.assertIn('unpriced (2 of 3 runs without a cost)',
                      self.scorecard.summary(row))

    def test_pending_excluded_pricing_and_no_resolved_statistics(self):
        for role, outcome in [('plan', 'READY'), ('build', 'BLOCKED')]:
            for cost in (.04, None):
                self.seed(str((role, cost)), n=1, role=role, outcome=outcome,
                          cost_usd=cost)
        for row in self.rows():
            self.assertEqual(row['n'], 0)
            self.assertEqual(row['status'], 'unproven')
            self.assertIsNone(row['avg_cost'])
            self.assertIsNone(row['avg_tokens'])
            self.assertIsNone(row['avg_mins'])
            self.assertEqual(row['priced'], row['attempts'][0]['cost_usd'] is not None)
        self.seed('mixed', n=1)
        self.seed('mixed', n=1, outcome='BLOCKED', cost_usd=None)
        mixed = next(r for r in self.rows() if r['model'] == 'mixed')
        self.assertFalse(mixed['priced'])
        self.assertEqual(mixed['n'], 1)
        self.assertEqual(len(mixed['attempts']), 2)

    def test_dominance_requires_both_strict_comparisons_and_same_role_size(self):
        self.seed('winner', successes=10, cost_usd=.02)
        self.seed('dominated')
        self.seed('equal-rate', successes=10, cost_usd=.04)
        self.seed('equal-cost', successes=5, cost_usd=.01)
        self.seed('other-size', size='m')
        self.seed('other-role', role='fix')
        self.seed('unproven-cheap', n=1, cost_usd=.001, size='l')
        self.seed('no-good-peer', size='l')
        rows = {r['model']: r for r in self.rows()}
        self.assertAlmostEqual(rows['winner']['cost_per_success'], .04)
        self.assertAlmostEqual(rows['equal-cost']['cost_per_success'], .04)
        self.assertEqual([m for m, r in rows.items() if r['dominated']], ['dominated'])

    def test_ranked_status_cost_ties_filters_and_input_unchanged(self):
        def row(model, status, cost, **kw):
            return dict(role='build', size='s', platform='slot', model=model,
                        effort='low', status=status, cost_per_success=cost, **kw)
        rows = [row('below', 'below', .01), row('unknown', 'good', None),
                row('b', 'good', .1), row('unproven', 'unproven', .001),
                row('a', 'good', .1), row('cheap', 'good', .05)]
        rows += [dict(rows[0], role='plan'), dict(rows[0], size='m')]
        before = list(rows)
        ranked = self.scorecard.ranked(rows, 'build', 's')
        self.assertEqual([r['model'] for r in ranked],
                         ['cheap', 'a', 'b', 'unknown', 'unproven', 'below'])
        self.assertEqual(rows, before)
        self.assertEqual(self.scorecard.ranked(rows, 'build', None), [])

    def test_project_and_window_filters(self):
        self.seed('recent', n=1)
        self.seed('old', n=1, ended_at=iso(self.now - timedelta(days=61)))
        self.seed('other', n=1, project='other')
        self.assertEqual([r['model'] for r in self.scorecard.table(
            self.led, self.cfg, project='p')], ['recent'])
        self.assertEqual([r['model'] for r in self.scorecard.table(
            self.led, self.cfg, project='p', since=self.now - timedelta(days=90))],
                         ['old', 'recent'])


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.led = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(self.led.close)

    def start(self, number, project='p', kind='auto'):
        self.led.upsert_item(project, number)
        self.led.claim(project, number, 'agent', kind, 30)
        self.led.set_state(project, number, 'working')

    def finish(self, number, project='p'):
        self.led.set_state(project, number, 'done')

    def result(self, **kwargs):
        from mahler.scorecard import completion_rate
        return completion_rate(self.led, {}, **kwargs)

    def test_signals_and_handoffs(self):
        for n, kind in enumerate(('auto', 'interactive', 'primary', 'auto', 'auto'), 1):
            self.start(n, kind=kind)
        self.led.set_state('p', 4, 'needs_you')
        self.led.set_state('p', 4, 'ready')
        self.led.event('answered', 'p', 5, {'via': 'console'})
        self.now += timedelta(days=40)
        self.led.claim('p', 1, 'next agent', 'auto', 30, platform='other')
        for n in range(1, 6):
            self.finish(n)
        self.led.upsert_item('p', 6, state='done')
        result = self.result(since=self.now)
        self.assertEqual({k: result[k] for k in ('autonomous', 'human_assisted', 'unknown', 'denominator', 'completed', 'percentage')},
                         dict(autonomous=1, human_assisted=4, unknown=1, denominator=5, completed=6, percentage=20))

    def test_latest_completion_and_project_window(self):
        self.start(1)
        self.finish(1)
        first = self.now
        self.now += timedelta(days=1)
        self.led.set_state('p', 1, 'ready')
        self.finish(1)
        self.start(1, project='q')
        self.finish(1, project='q')
        for _ in range(3):
            self.led.create_run(project='p', number=1, role='build', platform='slot',
                                epoch=1, status='ended', outcome='DONE', ended_at=iso(self.now))
        self.assertEqual(self.result()['completed'], 2)
        self.assertEqual(self.result(project='p', since=self.now)['autonomous'], 1)
        self.assertEqual(self.result(until=self.now)['completed'], 0)
        self.assertEqual(self.result(since=self.now + timedelta(seconds=1))['completed'], 0)
        self.assertEqual(self.result(since=first)['completed'], 2)

    def test_github_answer_resuming_failed_item_counts_as_assistance(self):
        from mahler.sync import _process_comments

        self.start(1)
        self.led.set_state('p', 1, 'failed', attempts=3)
        ctx = SimpleNamespace(led=self.led, say=lambda message: None)
        _process_comments(ctx, 'p', self.led.item('p', 1), [{
            'createdAt': iso(self.now), 'body': 'The PR is ready to retry',
            'authorAssociation': 'OWNER',
        }])
        self.assertEqual(self.led.item('p', 1)['state'], 'ready')
        self.assertEqual(self.led.q("SELECT * FROM events WHERE kind='answered'"), [])
        self.now += timedelta(hours=1)
        self.led.claim('p', 1, 'next agent', 'auto', 30, platform='other')
        self.led.set_state('p', 1, 'working')
        self.finish(1)

        # An automated retry and platform handoff remain hands-off.
        self.start(2)
        self.led.set_state('p', 2, 'failed')
        self.led.set_state('p', 2, 'ready', 'automatic retry')
        self.now += timedelta(hours=1)
        self.led.claim('p', 2, 'next agent', 'auto', 30, platform='other')
        self.led.set_state('p', 2, 'working')
        self.finish(2)
        result = self.result()
        self.assertEqual({k: result[k] for k in (
            'autonomous', 'human_assisted', 'unknown', 'denominator', 'completed', 'percentage')},
            dict(autonomous=1, human_assisted=1, unknown=0, denominator=2,
                 completed=2, percentage=50))

    def test_incomplete_history_and_empty_denominator(self):
        self.led.upsert_item('p', 1, state='working')
        self.finish(1)
        self.start(2)
        self.finish(2)
        self.led.con.execute("DELETE FROM events WHERE kind='lease'")
        self.start(3)
        self.led.event('state', 'p', 3, 'unparseable legacy transition')
        self.finish(3)
        result = self.result()
        self.assertEqual(result['unknown'], 3)
        self.assertEqual(result['denominator'], 0)
        self.assertIsNone(result['percentage'])
        self.assertIsNone(self.result(project='missing')['percentage'])

    def test_assistance_after_completion_is_not_counted(self):
        self.start(1)
        self.finish(1)
        self.led.event('answered', 'p', 1, {})  # same timestamp, later event
        self.assertEqual(self.result()['autonomous'], 1)

    def test_partial_human_history_is_sufficient(self):
        self.led.upsert_item('p', 1, state='needs_you')
        self.finish(1)
        self.assertEqual(self.result()['human_assisted'], 1)

    def test_shipped_and_run_done_are_not_completion(self):
        self.start(1)
        self.led.set_state('p', 1, 'shipped')
        self.led.create_run(project='p', number=1, role='build', platform='slot',
                            epoch=1, status='ended', outcome='DONE', ended_at=iso(self.now))
        self.assertEqual(self.result()['completed'], 0)


class LinkPatternTests(unittest.TestCase):
    def test_prefilter_keeps_whole_token_semantics(self):
        from mahler.scorecard import link_pattern
        pattern = link_pattern({12, None, 345})
        self.assertTrue(pattern.search("fixes #12 today"))
        self.assertTrue(pattern.search("see #345"))
        self.assertIsNone(pattern.search("issue #123 and a/#12 and ##12"))
        self.assertIsNone(pattern.search("no references"))
        self.assertIsNone(link_pattern({None}))


class AttemptsCharacterizationTests(unittest.TestCase):
    """Pins the exact output of attempts() across a mixed ledger (mahler#2283)."""
    setUp = AttemptTests.setUp
    advance = AttemptTests.advance
    run_attempt = AttemptTests.run_attempt
    ship = AttemptTests.ship
    bug = AttemptTests.bug

    def build_fixture(self):
        # item 1: bounced sort pair, then a build shipped and later bug-linked
        for _ in range(2):
            self.advance()
            self.run_attempt(role='sort', outcome='READY', started_at=iso(self.now))
            self.led.event('state', 'p', 1, 'inbox -> inbox (plan check failed)')
            self.now += timedelta(hours=1)
        self.advance()
        self.run_attempt(role='build', outcome='DONE', started_at=iso(self.now), cost_usd=1.5)
        self.ship()
        self.bug()
        # item 2: parent split into children 3 and 4
        self.advance()
        self.run_attempt(number=2, role='plan', outcome='SPLIT', started_at=iso(self.now))
        self.led.upsert_item('p', 3, parent=2)
        self.led.upsert_item('p', 4, parent=2)
        self.advance()
        self.run_attempt(number=3, outcome='DONE', started_at=iso(self.now))
        self.advance()
        self.run_attempt(number=4, outcome='FAILED', exit_code=1, started_at=iso(self.now))
        # item 5: legacy ended run with no end time, excluded build
        self.advance()
        legacy = self.run_attempt(number=5, role='build', outcome='DONE',
                                  started_at=iso(self.now))
        self.led.con.execute('UPDATE runs SET ended_at=NULL WHERE id=?', (legacy,))
        self.advance()
        self.run_attempt(number=6, role='build', outcome='BLOCKED need key',
                         started_at=iso(self.now))
        self.advance()
        self.run_attempt(number=7, role='review', outcome='REVIEW-PASS',
                         started_at=iso(self.now))

    def test_exact_attempts_output(self):
        self.build_fixture()
        since = datetime(2026, 1, 3, tzinfo=timezone.utc)
        until = datetime(2026, 1, 8, tzinfo=timezone.utc)
        self.assertEqual(attempts(self.led, None), EXPECTED_FULL)
        self.assertEqual(attempts(self.led, since, until),
                         [r for r in EXPECTED_FULL if r['run'] in (2, 3, 4)])


EXPECTED_FULL = [{'run': 1,
  'project': 'p',
  'number': 1,
  'role': 'sort',
  'size': 's',
  'platform': 'slot',
  'model': 'model',
  'configured_model': None,
  'effort': 'medium',
  'cost_usd': None,
  'tokens_in': None,
  'tokens_cached': None,
  'tokens_out': None,
  'tokens_reasoning': None,
  'actual_mins': None,
  'result': 'failure',
  'why': 'bug within 14 days',
  'run_role': 'sort',
  'recipe_sha': None,
  'started_at': '2026-01-02T00:00:00+00:00',
  'ended_at': '2026-01-02T00:00:00+00:00',
  'merged_at': '2026-01-05T02:00:00+00:00'},
 {'run': 2,
  'project': 'p',
  'number': 1,
  'role': 'sort',
  'size': 's',
  'platform': 'slot',
  'model': 'model',
  'configured_model': None,
  'effort': 'medium',
  'cost_usd': None,
  'tokens_in': None,
  'tokens_cached': None,
  'tokens_out': None,
  'tokens_reasoning': None,
  'actual_mins': None,
  'result': 'excluded',
  'why': 'repeated rejection',
  'run_role': 'sort',
  'recipe_sha': None,
  'started_at': '2026-01-03T01:00:00+00:00',
  'ended_at': '2026-01-03T01:00:00+00:00',
  'merged_at': '2026-01-05T02:00:00+00:00'},
 {'run': 3,
  'project': 'p',
  'number': 1,
  'role': 'build',
  'size': 's',
  'platform': 'slot',
  'model': 'model',
  'configured_model': None,
  'effort': 'medium',
  'cost_usd': 1.5,
  'tokens_in': None,
  'tokens_cached': None,
  'tokens_out': None,
  'tokens_reasoning': None,
  'actual_mins': None,
  'result': 'failure',
  'why': 'bug within 14 days',
  'run_role': 'build',
  'recipe_sha': None,
  'started_at': '2026-01-04T02:00:00+00:00',
  'ended_at': '2026-01-04T02:00:00+00:00',
  'merged_at': '2026-01-05T02:00:00+00:00'},
 {'run': 4,
  'project': 'p',
  'number': 2,
  'role': 'plan',
  'size': 's',
  'platform': 'slot',
  'model': 'model',
  'configured_model': None,
  'effort': 'medium',
  'cost_usd': None,
  'tokens_in': None,
  'tokens_cached': None,
  'tokens_out': None,
  'tokens_reasoning': None,
  'actual_mins': None,
  'result': 'failure',
  'why': 'child first-build success below 75%',
  'run_role': 'plan',
  'recipe_sha': None,
  'started_at': '2026-01-07T02:00:00+00:00',
  'ended_at': '2026-01-07T02:00:00+00:00',
  'merged_at': None},
 {'run': 5,
  'project': 'p',
  'number': 3,
  'role': 'build',
  'size': 's',
  'platform': 'slot',
  'model': 'model',
  'configured_model': None,
  'effort': 'medium',
  'cost_usd': None,
  'tokens_in': None,
  'tokens_cached': None,
  'tokens_out': None,
  'tokens_reasoning': None,
  'actual_mins': None,
  'result': 'success',
  'why': 'DONE with no adverse evidence',
  'run_role': 'build',
  'recipe_sha': None,
  'started_at': '2026-01-08T02:00:00+00:00',
  'ended_at': '2026-01-08T02:00:00+00:00',
  'merged_at': None},
 {'run': 6,
  'project': 'p',
  'number': 4,
  'role': 'build',
  'size': 's',
  'platform': 'slot',
  'model': 'model',
  'configured_model': None,
  'effort': 'medium',
  'cost_usd': None,
  'tokens_in': None,
  'tokens_cached': None,
  'tokens_out': None,
  'tokens_reasoning': None,
  'actual_mins': None,
  'result': 'failure',
  'why': 'nonzero exit',
  'run_role': 'build',
  'recipe_sha': None,
  'started_at': '2026-01-09T02:00:00+00:00',
  'ended_at': '2026-01-09T02:00:00+00:00',
  'merged_at': None},
 {'run': 7,
  'project': 'p',
  'number': 5,
  'role': 'build',
  'size': 's',
  'platform': 'slot',
  'model': 'model',
  'configured_model': None,
  'effort': 'medium',
  'cost_usd': None,
  'tokens_in': None,
  'tokens_cached': None,
  'tokens_out': None,
  'tokens_reasoning': None,
  'actual_mins': None,
  'result': 'success',
  'why': 'DONE with no adverse evidence',
  'run_role': 'build',
  'recipe_sha': None,
  'started_at': '2026-01-10T02:00:00+00:00',
  'ended_at': '2026-01-10T02:00:00+00:00',
  'merged_at': None},
 {'run': 8,
  'project': 'p',
  'number': 6,
  'role': 'build',
  'size': 's',
  'platform': 'slot',
  'model': 'model',
  'configured_model': None,
  'effort': 'medium',
  'cost_usd': None,
  'tokens_in': None,
  'tokens_cached': None,
  'tokens_out': None,
  'tokens_reasoning': None,
  'actual_mins': None,
  'result': 'excluded',
  'why': 'BLOCKED',
  'run_role': 'build',
  'recipe_sha': None,
  'started_at': '2026-01-11T02:00:00+00:00',
  'ended_at': '2026-01-11T02:00:00+00:00',
  'merged_at': None},
 {'run': 9,
  'project': 'p',
  'number': 7,
  'role': 'review',
  'size': 's',
  'platform': 'slot',
  'model': 'model',
  'configured_model': None,
  'effort': 'medium',
  'cost_usd': None,
  'tokens_in': None,
  'tokens_cached': None,
  'tokens_out': None,
  'tokens_reasoning': None,
  'actual_mins': None,
  'result': 'success',
  'why': 'review with no missed defect',
  'run_role': 'review',
  'recipe_sha': None,
  'started_at': '2026-01-12T02:00:00+00:00',
  'ended_at': '2026-01-12T02:00:00+00:00',
  'merged_at': None}]
