"""Hermetic long-wait comment lifecycle tests."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import tests
from mahler import capacity, github_wait_status as status
from mahler.ledger import Ledger, iso


class WaitStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = datetime(2026, 11, 1, tzinfo=timezone.utc)
        self.led = Ledger(self.tmp.name + '/ledger.db', clock=lambda: self.now)
        self.addCleanup(lambda: self.led.close())
        self.comments = {}
        self.gh = Mock()
        self.gh.find_comment.side_effect = lambda n, marker: next(
            (k for k, (issue, body) in self.comments.items() if issue == n and marker in body), None)
        self.gh.comment_create.side_effect = self.create
        self.gh.comment_edit.side_effect = self.edit
        self.ctx = SimpleNamespace(led=self.led, dry_run=False, gh=lambda p: self.gh,
                                   say=Mock())
        self.led.upsert_item('p', 1, state='ready')
        self.kind = 'project_slots'

    def create(self, n, body):
        cid = max(self.comments, default=0) + 1
        self.comments[cid] = (n, body)
        return cid

    def edit(self, cid, body):
        if cid not in self.comments:
            raise RuntimeError('HTTP 404')
        self.comments[cid] = (self.comments[cid][0], body)

    def tick(self, minutes=0):
        self.now += timedelta(minutes=minutes)
        obs = capacity.Observer(self.ctx)
        if self.kind:
            obs.observe('p', 1, 'review' if self.kind == 'shipping_wait' else 'build',
                        blockers=[self.kind])
        obs.flush()
        self.led.set_kv('schedule_holds', json.dumps({'at': iso(self.now), 'holds': [
            {'kind': 'slot', 'project': 'p', 'verifying': [42]}]}))
        status.reconcile(self.ctx, 'p')

    def publish(self):
        self.tick()
        for _ in range(8):
            self.tick(15)

    def body(self):
        return next(iter(self.comments.values()))[1]

    def test_threshold_rate_limit_and_no_unchanged_writes(self):
        self.tick()
        for _ in range(7):
            self.tick(15)
        self.assertFalse(self.comments)
        self.tick(15)
        self.assertIn('project', self.body())
        self.assertIn('automatically', self.body())
        with unittest.mock.patch.object(self.led, 'items', wraps=self.led.items) as scan:
            status.reconcile(self.ctx, 'p')
            scan.assert_not_called()
        self.tick(15)
        self.gh.comment_create.assert_called_once()
        self.gh.comment_edit.assert_not_called()

    def test_global_and_slot_reasons(self):
        self.kind = 'global_slots'
        self.publish()
        self.assertIn('global', self.body())
        self.kind = 'in_flight'
        self.tick(15)
        self.assertIn('resolved', self.body())
        for _ in range(8):
            self.tick(15)
        self.assertIn('#42', self.body())
        self.assertIn('merge', self.body())
        self.gh.comment_create.assert_called_once()

    def test_review_known_timing_updates_in_place(self):
        self.kind = 'shipping_wait'
        self.led.set_state('p', 1, 'verifying', 'test')
        key = 'review-wait:p#1'
        self.led.set_kv(key, json.dumps({'state': 'capacity_wait', 'retry_at': iso(self.now + timedelta(hours=4))}))
        self.publish()
        self.assertIn('review', self.body())
        self.assertIn('04:00:00 UTC', self.body())
        self.led.set_kv(key, json.dumps({'state': 'capacity_wait', 'recovery_at': iso(self.now + timedelta(hours=4))}))
        self.tick(15)
        self.assertIn('Waiting for review capacity', self.body())
        self.assertIn('Expected capacity recovery: 2026-11-01 06:00:00 UTC', self.body())
        self.assertIn('06:00:00 UTC', self.body())
        self.tick(15)
        self.gh.comment_create.assert_called_once()
        self.gh.comment_edit.assert_called_once()

    def test_wait_record_fix_and_nonpublished_state(self):
        from mahler import waits
        self.kind = None
        waits.hold(self.led, 'p', 1, 'capacity', 'private diagnostic', resume='verifying', wake={'role': 'fix'})
        self.publish()
        self.assertIn('fix', self.body())
        self.assertNotIn('private diagnostic', self.body())
        self.led.set_state('p', 1, 'parked', 'test')
        self.tick(15)
        self.assertIn('resolved', self.body())
        self.assertIn('UTC', self.body())
        self.tick(15)
        self.gh.comment_edit.assert_called_once()

    def test_restart_and_marker_recovery_and_deleted_comment(self):
        self.tick()
        self.led.close()
        self.led = Ledger(self.tmp.name + '/ledger.db', clock=lambda: self.now)
        self.ctx.led = self.led
        for _ in range(8):
            self.tick(15)
        rec = json.loads(self.led.get_kv('github-wait-status:p'))
        cid = rec['items']['1']['comment_id']
        body = self.body()
        rec['items']['1'].pop('comment_id')
        self.led.set_kv('github-wait-status:p', json.dumps(rec))
        self.tick(15)
        self.gh.comment_create.assert_called_once()
        self.gh.comment_edit.assert_not_called()
        recovered = json.loads(self.led.get_kv('github-wait-status:p'))
        self.assertEqual(recovered['items']['1']['comment_id'], cid)
        self.assertEqual(self.body(), body)
        self.comments.clear()
        self.tick(15)
        self.assertEqual(self.gh.comment_create.call_count, 2)
        self.tick(15)
        self.assertEqual(self.gh.comment_create.call_count, 2)

    def test_failures_retry_without_duplicate_and_other_project_runs(self):
        self.gh.find_comment.side_effect = RuntimeError('lookup failed')
        self.publish()
        self.ctx.say.assert_called()
        self.assertFalse(self.comments)
        self.gh.find_comment.side_effect = lambda n, marker: next(
            (k for k, (issue, body) in self.comments.items() if issue == n and marker in body), None)
        self.gh.comment_create.side_effect = RuntimeError('create failed')
        self.tick(15)
        self.assertFalse(self.comments)
        self.gh.comment_create.side_effect = self.create
        self.tick(15)
        self.kind = None
        self.gh.comment_edit.side_effect = RuntimeError('edit failed')
        self.tick(15)
        status.reconcile(self.ctx, 'other')
        self.assertTrue(self.led.get_kv('github-wait-status:other'))
        self.gh.comment_edit.side_effect = self.edit
        self.gh.find_comment.return_value = 1
        self.tick(15)
        self.assertIn('resolved', self.body())

    def test_excluded_wait_and_dry_run(self):
        self.kind = 'hot_hold'
        self.publish()
        self.assertFalse(self.comments)
        self.ctx.dry_run = True
        self.kind = 'project_slots'
        self.publish()
        self.assertFalse(self.comments)

    def test_deleted_between_lookup_and_edit_recreated_once(self):
        self.publish()
        self.kind = None
        def deleted(cid, body):
            self.comments.pop(cid, None)
            raise RuntimeError('HTTP 404')
        self.gh.comment_edit.side_effect = deleted
        self.tick(15)
        self.assertEqual(len(self.comments), 1)
        self.assertIn('resolved', self.body())
        self.assertEqual(self.gh.comment_create.call_count, 2)
        self.tick(15)
        self.assertEqual(self.gh.comment_create.call_count, 2)

    def test_short_reason_episode_resets_clock(self):
        self.tick()
        self.tick(105)
        self.kind = 'global_slots'
        self.tick(15)
        self.assertFalse(self.comments)
        self.tick(105)
        self.assertFalse(self.comments)
        self.tick(15)
        self.assertIn('global', self.body())

    def test_fix_shipping_record_and_stale_records(self):
        self.led.set_state('p', 1, 'verifying', 'test')
        self.led.set_kv('reviewfix-status:p#1', json.dumps({'state': 'capacity_wait'}))
        for _ in range(9):
            obs = capacity.Observer(self.ctx)
            obs.observe('p', 1, 'fix', blockers=['shipping_wait'])
            obs.flush()
            status.reconcile(self.ctx, 'p')
            self.now += timedelta(minutes=15)
        self.assertIn('fix', self.body())
        self.now += timedelta(minutes=1)
        status.reconcile(self.ctx, 'p')
        self.assertIn('resolved', self.body())

    def test_tick_orders_publication_after_flush_before_labels(self):
        from mahler import scheduler
        from unittest.mock import patch
        self.ctx.cfg = {}
        self.ctx.lines = []
        self.ctx.capacity = Mock()
        events = []
        self.ctx.capacity.flush.side_effect = lambda: events.append('flush')
        def run(ctx, name, action, **kwargs):
            if name.startswith('github_wait_status:') or name.startswith('mirror_labels:'):
                action()
            else:
                events.append(name)
        with patch.object(scheduler.config, 'enabled_projects', return_value=[{'name': 'p'}]), \
             patch.object(scheduler, '_project_ok', return_value=True), \
             patch.object(scheduler, 'run_pass', side_effect=run), \
             patch.object(scheduler, 'record_holds', side_effect=lambda ctx: events.append('holds')), \
             patch.object(status, 'reconcile', side_effect=lambda ctx, p: events.append('publish')), \
             patch.object(scheduler, 'mirror_labels', side_effect=lambda ctx, p: events.append('labels')):
            scheduler.tick(self.ctx)
        self.assertLess(events.index('holds'), events.index('publish'))
        self.assertLess(events.index('ship'), events.index('flush'))
        self.assertLess(events.index('flush'), events.index('publish'))
        self.assertLess(events.index('publish'), events.index('labels'))

    def test_short_following_episode_does_not_resolve_old_comment_again(self):
        self.publish()
        self.kind = 'global_slots'
        self.tick(15)
        self.gh.comment_edit.assert_called_once()
        self.kind = None
        self.tick(15)
        self.gh.comment_edit.assert_called_once()
