"""Token-free routing of durable Trello actions into local Mahler behavior."""
import json

from . import handoff
from .board import SESSION_MARK


def route_board_event(ctx, event):
    """Apply and complete a stored action atomically, including stale-row replays.

    No remote reads: list IDs come from configuration or an already resolved client;
    session identity is used only when the action includes the existing marker.
    """
    if ctx.dry_run:
        return
    led = ctx.led
    with led._tx():
        event = led.q1('SELECT * FROM board_events WHERE action_id=?',
                       (event['action_id'],))
        if event is None or event['routed_at'] is not None:
            return
        if not event['self_caused']:
            _apply(ctx, event)
        led.complete_board_event(event['action_id'])


def _apply(ctx, event):
    led = ctx.led
    data = json.loads(event['raw_json'])['data']
    mapping = led.q1('SELECT project,root_issue FROM trello_cards WHERE card_id=?',
                     (event['card_id'],))
    item = led.item(mapping['project'], mapping['root_issue']) if mapping else None
    kind = event['action_type']
    move = kind == 'updateCard:idList' or (
        kind == 'updateCard' and 'idList' in (data.get('old') or {}))
    if move:
        if item is not None:
            lists = (ctx.cfg.get('trello') or {}).get('lists') or getattr(
                getattr(ctx, 'trello_client', None), 'lists', {})
            names = {v: k for k, v in lists.items() if k in handoff.ORDER}
            before = names.get((data.get('listBefore') or {}).get('id')
                               or (data.get('old') or {}).get('idList'))
            after = names.get(event['list_id'])
            if before and after and handoff.ORDER.index(after) < handoff.ORDER.index(before):
                handoff._owner_moved_back(ctx, item, after)
                rec = handoff._load(led, item['project'], item['number'])
                rec.update(list=after, pin=after)
                rec.pop('expect', None)
                handoff._save(led, item['project'], item['number'], rec)
                return
        elif SESSION_MARK in ((data.get('card') or {}).get('desc') or '').splitlines():
            led.event('board_session_moved', detail={
                'action_id': event['action_id'], 'card_id': event['card_id'],
                'list_id': event['list_id']})
            return
    elif kind == 'updateCheckItemStateOnCard' and item is not None:
        # A ticked required step: the next reconcile reads the checklist and moves the
        # card to Done once every required step is ticked (mahler#2065). No remote reads here.
        return
    elif kind == 'commentCard' and item is not None:
        text = event['text']
        if (item['state'] in ('needs_you', 'failed') and isinstance(text, str)
                and 1 <= len(text) <= 4000 and text.strip()):
            led.queue_action('answer', item['project'], item['number'],
                             {'text': text, 'trello_action_id': event['action_id']})
            return
    ctx.say(f"unhandled board event {event['action_id']} {kind}")


def route_pending(ctx, *, limit=100):
    """Bounded oldest-first pass; a failed transaction stays retryable."""
    if ctx.dry_run:
        return
    for event in ctx.led.unrouted_board_events(limit=limit):
        try:
            route_board_event(ctx, event)
        except Exception:
            # Event text and exception payloads may contain private comment content.
            ctx.say(f"board event {event['action_id']} routing failed; will retry")
