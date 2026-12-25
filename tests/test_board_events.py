"""Deterministic board routing: synthetic events, no remote clients."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

import tests
from mahler import config, handoff, scheduler
from mahler.ledger import Ledger


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(':memory:')
        self.addCleanup(self.led.close)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['projects'] = {'x': {'repo': 'x/y', 'path': '/unused', 'enabled': True}}
        cfg['trello'] = {'lists': dict(zip(handoff.ORDER, ('l1', 'l2', 'l3', 'l4')))}
        self.ctx = scheduler.Ctx(cfg, self.led)
        self.ctx.gh = Mock(side_effect=AssertionError('no remote routing'))
        self.led.upsert_item('x', 1, state='needs_you')
        self.led.remember_trello_card('x', 1, 'c')

    def event(self, id='a', kind='commentCard', text='Yes', card='c', **data):
        self.led.insert_board_event({'id': id, 'date': '2026-12-08T12:00:00Z',
            'type': kind, 'data': {'board': {'id': 'b'}, 'card': {'id': card},
                                  'text': text, **data}})
        return self.led.q1('SELECT * FROM board_events WHERE action_id=?', (id,))

    def route(self):
        from mahler import board_events
        board_events.route_pending(self.ctx)

    def test_answer_original_text_immediate_and_deduplicated(self):
        from mahler import board_events
        for state, text in [('needs_you', ' Yes\n'), ('failed', 'x' * 4000)]:
            self.led.set_state('x', 1, state)
            row = self.event(state, text=text)
            self.route()
            board_events.route_board_event(self.ctx, row)  # stale replay
            actions = self.led.due_actions()
            payload = json.loads(actions[-1]['payload'])
            self.assertEqual(payload, {'text': text, 'trello_action_id': state})
            self.assertEqual(actions[-1]['kind'], 'answer')
            self.assertEqual(actions[-1]['project'], 'x')
            self.assertEqual(actions[-1]['number'], 1)
        self.assertEqual(len(self.led.due_actions()), 2)
        self.ctx.gh.assert_not_called()

    def test_unmapped_and_ineligible_comments_do_not_answer(self):
        for i, (state, text, card) in enumerate([
            ('ready', 'yes', 'c'), ('needs_you', '', 'c'),
            ('failed', 'x' * 4001, 'c'), ('needs_you', 'yes', 'foreign'),
            ('needs_you', '   ', 'c')]):
            self.led.set_state('x', 1, state)
            self.event(str(i), text=text, card=card)
            self.route()
        self.assertEqual(self.led.due_actions(), [])
        self.assertEqual(len(self.ctx.lines), 5)
        self.assertTrue(all('unhandled board event' in s for s in self.ctx.lines))
        self.assertFalse(self.led.unrouted_board_events())

    def test_backward_move_once_and_self_caused_silent(self):
        self.led.set_state('x', 1, 'shipped')
        self.event('self', kind='commentCard')
        self.led.con.execute("UPDATE board_events SET self_caused=1 WHERE action_id='self'")
        self.route()
        self.assertEqual(self.led.item('x', 1)['state'], 'shipped')
        self.assertFalse(self.led.unrouted_board_events())
        self.assertEqual(self.led.due_actions(), [])
        self.assertEqual(self.ctx.lines, [])
        self.event('move', kind='updateCard', listBefore={'id': 'l4'}, listAfter={'id': 'l2'}, old={'idList': 'l4'})
        with patch.object(handoff, '_owner_moved_back', wraps=handoff._owner_moved_back) as move:
            self.route()
            self.route()
        move.assert_called_once()
        self.assertEqual(self.led.item('x', 1)['state'], 'needs_you')
        self.assertEqual(self.led.due_actions(), [])
        self.assertEqual(self.ctx.lines, [])

    def test_session_forward_and_unknown(self):
        self.event('session', kind='updateCard:idList', card='session',
                   listBefore={'id': 'l1'}, listAfter={'id': 'l2'})
        row = self.led.q1("SELECT raw_json FROM board_events WHERE action_id='session'")
        raw = json.loads(row[0])
        raw['data']['card']['desc'] = 'Mahler session card\nSource: test'
        self.led.con.execute("UPDATE board_events SET raw_json=? WHERE action_id='session'", (json.dumps(raw),))
        self.event('forward', kind='updateCard:idList', listBefore={'id': 'l1'}, listAfter={'id': 'l4'})
        self.event('unknown', kind='syntheticUnknown', text='private content')
        self.route()
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='board_session_moved'")), 1)
        self.assertEqual(self.ctx.lines, ['unhandled board event forward updateCard:idList',
                                         'unhandled board event unknown syntheticUnknown'])

    def test_completion_failure_rolls_back_queue_and_retries_in_order_with_bound(self):
        for id in ('c', 'b', 'a'):
            self.event(id)
        from mahler import board_events
        complete = self.led.complete_board_event
        def fail(id):
            if id == 'a':
                raise RuntimeError('private failure')
            return complete(id)
        with patch.object(self.led, 'complete_board_event', side_effect=fail):
            board_events.route_pending(self.ctx, limit=2)
        self.assertEqual([r['action_id'] for r in self.led.unrouted_board_events()], ['a', 'c'])
        self.assertEqual([json.loads(r['payload'])['trello_action_id'] for r in self.led.due_actions()], ['b'])
        self.route()
        self.assertEqual(len(self.led.due_actions()), 3)
        self.assertFalse(any('private failure' in s for s in self.ctx.lines))

    def test_dry_run_preserves_pending(self):
        self.event()
        self.ctx.dry_run = True
        self.route()
        self.assertEqual(len(self.led.unrouted_board_events()), 1)
        self.assertEqual(self.led.due_actions(), [])

    def test_queued_answer_uses_existing_unmarked_human_path(self):
        from mahler.console import outbox
        self.event(text='Original answer')
        self.route()
        gh = Mock()
        self.ctx.gh = Mock(return_value=gh)
        outbox.drain(self.ctx)
        gh.comment.assert_called_once_with(1, 'Original answer', agent=False)
        self.assertEqual(self.led.q1('SELECT status FROM console_actions')[0], 'done')

    def test_tick_on_mapped_card_is_routed_quietly(self):
        self.led.set_state('x', 1, 'shipped')
        self.event('t', kind='updateCheckItemStateOnCard', text=None,
                   checkItem={'id': 'i', 'name': '#1: Set it', 'state': 'complete'},
                   checklist={'id': 'k'})
        self.route()
        self.assertEqual(self.ctx.lines, [])
        self.assertFalse(self.led.unrouted_board_events())
