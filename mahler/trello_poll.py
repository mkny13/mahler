"""One bounded outbound Trello intake cycle, without scheduling or model calls."""
import json
from datetime import timedelta

from . import board_events, config, trello
from .console import outbox
from .ledger import iso, parse


class _CatchupLimit(Exception):
    pass


def poll(ctx):
    if ctx.dry_run:
        return
    from . import scheduler
    lock = scheduler.take_trello_poll_lock()
    if lock is None:
        ctx.say("mahler: another trello poll is running; exiting")
        return False
    try:
        try:
            _poll(ctx)
        except _CatchupLimit:
            raise trello.TrelloError("Trello catch-up exceeds 10 pages; cursor retained") from None
        except Exception:
            # Neither server responses nor unexpected exceptions are safe to log.
            raise trello.TrelloError("Trello poll failed; cursor retained where possible") from None
    finally:
        lock.close()
    return True


def _poll(ctx):
    settings = config.trello_policy(ctx.cfg)
    if settings is None:
        return
    client = trello.Client(settings, write_recorder=ctx.led.record_trello_write)
    resolved = client.resolve()
    ctx.trello_client = client
    board_id = resolved["board_id"]
    key = "trello_poll_cursor:" + board_id
    baseline_key = "trello_poll_baseline:" + board_id
    cursor = ctx.led.get_kv(key) or ctx.led.board_action_cursor(board_id)
    if cursor is None:
        started = iso(ctx.led.now())
        newest = client.board_actions(limit=1)
        if len(newest) > 1:
            raise trello.TrelloError("Trello baseline invalid")
        if newest:
            _validate(newest[0], board_id)
            started = iso(parse(newest[0]["date"]))
        with ctx.led._tx():
            ctx.led.set_kv(key, started)
            ctx.led.set_kv(baseline_key, json.dumps([started, newest[0]["id"] if newest else ""]))
    else:
        since = iso(parse(cursor) - timedelta(seconds=1))
        before = None
        staged = []
        for page_number in range(10):
            page = client.board_actions(since=since, before=before, limit=1000)
            if len(page) > 1000:
                raise trello.TrelloError("Trello page invalid")
            for action in page:
                _validate(action, board_id)
            staged.extend(page)
            if len(page) < 1000:
                break
            if page_number == 9:
                raise _CatchupLimit()
            before = page[-1]["id"]
        baseline = ctx.led.get_kv(baseline_key)
        if baseline:
            baseline_date, baseline_id = json.loads(baseline)
            cutoff = (parse(baseline_date), baseline_id)
            staged = [a for a in staged if (parse(a["date"]), a["id"]) > cutoff]
        with ctx.led._tx():
            for action in sorted(staged, key=lambda a: (parse(a["date"]), a["id"])):
                ctx.led.insert_board_event(action)
            if staged:
                cursor = iso(max(parse(cursor), *(parse(a["date"]) for a in staged)))
            ctx.led.set_kv(key, cursor)
    board_events.route_pending(ctx)
    outbox.drain(ctx, kind="answer")


def _validate(action, board_id):
    if (not isinstance(action, dict) or not isinstance(action.get("id"), str)
            or not action["id"] or not isinstance(action.get("type"), str)
            or not action["type"] or not isinstance(action.get("data"), dict)
            or (action["data"].get("board") or {}).get("id") != board_id
            or not parse(action.get("date"))):
        raise trello.TrelloError("Trello action invalid")
