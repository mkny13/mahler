"""Advisory, bounded GitHub publication of persisted long waits.

Only fixed public wording is rendered: routing diagnostics can contain private
account details. The project KV owns both the scan clock and item episodes.
"""
import json
import re
from datetime import timedelta, timezone

from .ledger import iso, parse

INTERVAL = timedelta(minutes=15)
THRESHOLD = timedelta(hours=2)
MARKER = '<!-- mahler:wait-status -->'
PREFIX = '<!-- mahler:agent -->\n' + MARKER + '\n'


def _read(led, key):
    value = json.loads(led.get_kv(key) or '{}')
    return value if isinstance(value, dict) else {}


def _utc(value):
    return parse(value).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')


def _current(ctx, project):
    led, now = ctx.led, ctx.led.now()
    items = {i['number']: i for i in led.items(project)}
    active = {r['number'] for r in led.active_runs() if r['project'] == project}
    snapshot = _read(led, 'schedule_holds')
    holds = snapshot.get('holds', []) if snapshot.get('at') and (
        timedelta(0) <= now - parse(snapshot['at']) <= INTERVAL) else []
    slot = next((h for h in holds if h.get('project') == project and h.get('kind') == 'slot'), {})
    result = {}
    # Read open rows directly: a bounded historical query can omit current rows
    # after a busy project's retained history grows beyond its limit.
    rows = led.q('SELECT number, role, blockers, last_seen FROM capacity_intervals '
                 'WHERE project=? AND open=1', (project,))
    for row in rows:
        n, role = row['number'], row['role']
        item = items.get(n)
        if not item or n in active or now - parse(row['last_seen']) > INTERVAL:
            continue
        blockers = set(json.loads(row['blockers']))
        reason = text = None
        timing = {}
        if item['state'] in ('ready', 'inbox'):
            if blockers == {'project_slots'}:
                reason = 'project_capacity'
                text = 'Waiting for project run capacity. A running item must release a project run slot.'
            elif blockers == {'global_slots'}:
                reason = 'global_capacity'
                text = 'Waiting for global run capacity. A running item must release a run slot.'
            elif blockers == {'in_flight'} and role == 'build':
                numbers = sorted(slot.get('verifying') or [i['number'] for i in items.values()
                                                         if i['state'] == 'verifying'])
                refs = ', '.join(f'#{n}' for n in numbers)
                reason = 'slot:' + ','.join(map(str, numbers))
                text = ('Waiting for a build slot occupied by an in-flight change'
                        + (f' ({refs})' if refs else '') + '. The slot opens when that change merges or leaves the in-flight queue.')
        elif item['state'] == 'verifying' and blockers == {'shipping_wait'} and role in ('review', 'fix'):
            prefix = 'review-wait' if role == 'review' else 'reviewfix-status'
            timing = _read(led, f'{prefix}:{project}#{n}')
            if timing.get('state') == 'capacity_wait':
                reason = role + '_capacity'
                text = f'Waiting for {role} capacity. An eligible {role} worker and run slot must become available.'
        if reason:
            result[str(n)] = (reason, text, timing)
    for n, item in items.items():
        if item['state'] != 'waiting' or n in active:
            continue
        wait = _read(led, f'wait:{project}#{n}')
        if wait.get('cause') != 'capacity' or wait.get('bound_at') != item['state_changed_at']:
            continue
        role = (wait.get('wake') or {}).get('role', 'fix')
        if role not in ('review', 'fix'):
            continue
        result[str(n)] = (role + '_capacity',
                         f'Waiting for {role} capacity. An eligible {role} worker and run slot must become available.',
                         {'retry_at': wait.get('next_at')})
    return result


def _publish(ctx, project, n, record, body):
    gh = ctx.gh(project)
    # A marker lookup also detects deletion when the desired body is unchanged.
    # This is bounded by the project scan clock, never done each tick.
    found = gh.find_comment(int(n), MARKER)
    if found is None:
        cid = gh.comment_create(int(n), body)
    else:
        cid = found
        if record.get('comment_id') != cid or record.get('body') != body:
            try:
                gh.comment_edit(cid, body)
            except Exception as exc:
                if not re.search(r"\bHTTP 404\b", str(exc)):
                    raise
                # Deletion can race the marker lookup. Recover once; all other
                # failures retain the episode for the next bounded scan.
                cid = gh.find_comment(int(n), MARKER)
                if cid is None:
                    cid = gh.comment_create(int(n), body)
                else:
                    gh.comment_edit(cid, body)
    record.update(comment_id=cid, body=body)


def _project(ctx, project):
    led, now = ctx.led, ctx.led.now()
    key = f'github-wait-status:{project}'
    state = _read(led, key)
    if state.get('scanned_at') and now - parse(state['scanned_at']) < INTERVAL:
        return
    state['scanned_at'] = iso(now)
    state.setdefault('items', {})
    # Latch before reads/API calls: failures must not turn into per-tick traffic.
    led.set_kv(key, json.dumps(state))
    current = _current(ctx, project)
    for n in state['items'].keys() | current.keys():
        record = state['items'].setdefault(n, {})
        try:
            wait = current.get(n)
            reason = wait[0] if wait else None
            if record.get('reason') and record['reason'] != reason:
                if record.get('published'):
                    record.setdefault('resolved_at', iso(now))
                    _publish(ctx, project, n, record, PREFIX + 'Mahler wait resolved at '
                             + _utc(record['resolved_at']) + '.')
                record.pop('published', None)
                record.pop('reason', None)
                record.pop('since', None)
                record.pop('resolved_at', None)
            if wait:
                if record.get('reason') != reason:
                    record.update(reason=reason, since=iso(now))
                if now - parse(record['since']) >= THRESHOLD:
                    timing = wait[2]
                    when = timing.get('retry_at') or timing.get('recovery_at')
                    suffix = (' Next automatic retry: ' if timing.get('retry_at') else
                              ' Expected capacity recovery: ') + _utc(when) + '.' if when else ''
                    _publish(ctx, project, n, record, PREFIX + wait[1] + suffix
                             + ' Mahler checks again automatically.')
                    record['published'] = True
            elif not record.get('reason'):
                # Keep the comment identity for reuse, but no active episode.
                if not record.get('body'):
                    state['items'].pop(n, None)
        except Exception as exc:  # one item's GitHub failure cannot block others
            ctx.say(f'{project}#{n}: wait status publication failed — {type(exc).__name__}')
        finally:
            led.set_kv(key, json.dumps(state))


def reconcile(ctx, project):
    """Run after scheduler holds and shipping capacity observations are flushed."""
    if ctx.dry_run:
        return
    try:
        _project(ctx, project)
    except Exception as exc:  # advisory; labels, shipping and other projects proceed
        ctx.say(f'{project}: wait status reconciliation failed — {type(exc).__name__}')
