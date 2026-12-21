"""On-demand attempt outcomes for D33; late evidence can change old scores."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import math
import json
import re
import statistics


def _time(value):
    if not value:
        return None
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _json(value, default):
    try:
        result = json.loads(value or "null")
    except (ValueError, TypeError):
        return default
    return result if isinstance(result, type(default)) else default


def _exclusion(run):
    if run['role'] == 'design':
        return 'design run'
    outcome = run['outcome'] or ''
    if outcome.startswith('launch failed'):
        return 'launch failed'
    if outcome == 'setup failed' or run['stop_reason'] == 'setup-failed':
        return 'setup failed'
    if outcome == 'not claimed':
        return 'not claimed'
    if run['stop_reason'] in {'quota', 'no_credit', 'preempted', 'closed', 'parked', 'model_unavailable',
                             'auth_denied'}:
        return run['stop_reason']
    if outcome.split(' ', 1)[0] == 'MERGED':
        return 'agent merged'
    if outcome.split(' ', 1)[0] in {'BLOCKED', 'NEEDS-YOU', 'WAITING'}:
        return outcome.split(' ', 1)[0]
    return None


def _never_started(run, run_start_ids):
    """True for a launch that never happened: no pid, no run_start event, no status line."""
    return (run['pid'] is None and run['id'] not in run_start_ids
            and (run['outcome'] or '') in ('', 'no status line'))


DEFECT_WINDOW = timedelta(days=14)


class _LinkPattern:
    """Compiled whole-token matcher with a plain substring prefilter: most
    bodies mention none of the numbers, and the lookbehind regex is far
    slower than `in` on bodies that large."""

    def __init__(self, nums):
        self._needles = tuple('#' + n for n in nums)
        self._regex = re.compile(r'(?<![\w/#])#(?:' + '|'.join(nums) + r')(?!\w)')

    def search(self, text):
        if not any(n in text for n in self._needles):
            return None
        return self._regex.search(text)


def link_pattern(refs):
    """Whole-token #N references to any of an item's issue or PR numbers."""
    nums = [str(n) for n in refs if n is not None]
    if not nums:
        return None
    return _LinkPattern(nums)


def linked_bug(bugs, filed_bug, filed_number, refs, merged):
    """The one definition of a linked defect (D33), shared with the lifecycle.

    A `type:bug` created in [merged, merged + 14 days] that names the issue or
    PR as a whole #N token, or the bug a failed check filed. Returns the bug
    row or None."""
    pattern = link_pattern(refs)
    candidates = list(bugs)
    if filed_bug and filed_bug not in candidates:
        candidates.append(filed_bug)
    for bug in candidates:
        created = _time(bug['created_at'])
        if (created and merged <= created <= merged + DEFECT_WINDOW
                and ((filed_number is not None and bug['number'] == filed_number)
                     or (pattern and pattern.search(bug['issue_body'] or '')))):
            return bug
    return None


def _attempt_indexes(led):
    """Read runs, items and events into the lookup tables attempts() classifies with."""
    runs = [dict(r) for r in led.q('SELECT * FROM runs ORDER BY started_at, id')]
    items = {(r['project'], r['number']): dict(r) for r in led.q('SELECT * FROM items')}
    by_item, events, children = defaultdict(list), defaultdict(list), defaultdict(list)
    bugs = defaultdict(list)
    for r in runs:
        by_item[r['project'], r['number']].append(r)
    for key, item in items.items():
        if item['parent'] is not None:
            children[item['project'], item['parent']].append(key)
        if 'type:bug' in _json(item['labels'], []):
            bugs[item['project']].append(item)
    run_start_ids = set()
    for row in led.q('SELECT * FROM events ORDER BY at, id'):
        event = dict(row)
        event['raw'] = event['detail'] or ''
        event['detail'] = _json(event['detail'], {})
        events[event['project'], event['number']].append(event)
        if event['kind'] == 'run_start' and isinstance(event['detail'], dict):
            run_start_ids.add(event['detail'].get('run'))
    return runs, items, by_item, children, bugs, events, run_start_ids


def _bounced_run_ids(by_item, events):
    """Consecutive inbox -> inbox bounces of one item+variant count as one attempt:
    a run following a bounced run (same identity) is a repeat."""
    bounced_run_ids = set()
    for key, item_runs in by_item.items():
        bounces = [_time(e['at']) for e in events.get(key, [])
                   if e['kind'] == 'state' and e['raw'].startswith('inbox -> inbox')]
        if not bounces:
            continue
        starts = [_time(r['started_at']) for r in item_runs]
        last_ready = {}
        for r in item_runs:
            if r['role'] not in {'sort', 'plan'} or r['outcome'] != 'READY':
                continue
            ident = tuple(r[k] for k in ('role', 'size', 'platform', 'model', 'effort'))
            prev = last_ready.get(ident)
            if prev is not None and prev['_bounced']:
                bounced_run_ids.add(r['id'])
            began = _time(r['started_at'])
            ended = _time(r['ended_at']) or began
            nxt = min((t for t in starts if began and t and t > began), default=None)
            r['_bounced'] = bool(ended) and any(
                ended <= t and (nxt is None or t < nxt) for t in bounces)
            last_ready[ident] = r
    return bounced_run_ids


def _review_links(events):
    """Latest adjudication per review run, and the review runs behind each fix run."""
    latest_adjudications = {}
    fix_triggers = defaultdict(set)
    for key, ev_list in events.items():
        for e in ev_list:
            if e['kind'] == 'review_adjudication':
                r_id = e['detail'].get('review_run')
                classification = e['detail'].get('classification')
                if r_id is not None and classification:
                    latest_adjudications[key, r_id] = classification
                for f_id in e['detail'].get('fix_runs', []):
                    if r_id is not None:
                        fix_triggers[key, f_id].add(r_id)
            elif e['kind'] == 'review_fix_trigger':
                f_id = e['detail'].get('fix_run')
                r_id = e['detail'].get('review_run')
                if f_id is not None and r_id is not None:
                    fix_triggers[key, f_id].add(r_id)
    return latest_adjudications, fix_triggers


class _Classifier:
    """Classifies one ended run against the full current ledger evidence."""

    def __init__(self, led):
        (self.runs, self.items, self.by_item, self.children, self.bugs,
         self.events, self.run_start_ids) = _attempt_indexes(led)
        self.bounced_run_ids = _bounced_run_ids(self.by_item, self.events)
        # Older console reverts predate revert_requested; completed outbox rows
        # retain their item and completion time. Merely queued/cancelled actions do
        # not establish a defect.
        for row in led.q("SELECT * FROM console_actions WHERE kind='revert' AND status='done'"):
            self.events[row['project'], row['number']].append({
                'kind': 'revert_requested', 'at': row['done_at'] or row['created_at'],
                'detail': {}})
        self.uat = {(r['project'], r['number']): dict(r) for r in led.q('SELECT * FROM uat')}
        self.releases = {(r['project'], r['number']): dict(r)
                         for r in led.q('SELECT * FROM release_items')}
        self.latest_adjudications, self.fix_triggers = _review_links(self.events)

    @staticmethod
    def later(run, other):
        return (_time(other['started_at']), other['id']) > (
            _time(run['ended_at'] or run['started_at']), run['id'])

    def _adverse_review_or_fix(self, run, key, history):
        # Needing a fix is adverse evidence even if that fix's own attempt
        # is excluded (for example, it later stops for quota).
        # Disregard a later fix only when its exact durable trigger links
        # solely to a false review verdict.
        later_fixes = [r for r in self.by_item[key] if r['role'] == 'fix' and self.later(run, r)]
        for f in later_fixes:
            triggers = self.fix_triggers.get((key, f['id']))
            if not triggers:
                return 'later fix run'
            if not all(self.latest_adjudications.get((key, r_id)) == 'false' for r_id in triggers):
                return 'later fix run'

        # Disregard a failed review verdict only when its latest valid
        # adjudication is false, in both the event path and legacy fallback.
        fail_verdict_events = [
            e for e in history
            if e['kind'] == 'review_verdict' and e['detail'].get('verdict') == 'fail'
        ]
        for e in fail_verdict_events:
            r_id = e['detail'].get('review_run')
            if r_id is None or self.latest_adjudications.get((key, r_id)) != 'false':
                return 'failed review'

        legacy_fail_reviews = [
            r for r in self.by_item[key]
            if r['role'] == 'review' and r['outcome'] == 'REVIEW-FAIL' and self.later(run, r)
        ]
        for r in legacy_fail_reviews:
            if self.latest_adjudications.get((key, r['id'])) != 'false':
                return 'failed review'
        return None

    def _linked_bug_after_merge(self, run, key, history, end, check):
        # Shipping events cover items without historical shipment rows; release snapshots cover sync's
        # externally merged path. Do not infer a merge from mutable item state.
        releases, items = self.releases, self.items
        merges = [_time(e['at']) for e in history
                  if e['kind'] == 'shipped' and e['detail'].get('merged') is not False]
        for source in (check, releases.get(key, {})):
            stamp = _time(source.get('shipped_at'))
            if stamp and stamp >= end:
                merges.append(stamp)
        if not merges:
            return None
        merged = min(merges)
        refs = {run['number'], items.get(key, {}).get('pr'), check.get('pr'),
                releases.get(key, {}).get('pr')}
        refs.update(e['detail'].get('pr') for e in history if e['kind'] == 'shipped')
        if linked_bug(self.bugs[run['project']], items.get((run['project'], check.get('bug'))),
                      check.get('bug'), refs, merged):
            return 'bug within 14 days'
        return None

    def defect(self, run, review=False):
        key = run['project'], run['number']
        end = _time(run['ended_at'] or run['started_at'])
        history = [e for e in self.events[key] if _time(e['at']) >= end]
        if not review:
            why = self._adverse_review_or_fix(run, key, history)
            if why:
                return why
        if any(e['kind'] == 'revert_requested' for e in history):
            return 'revert'
        check = self.uat.get(key, {})
        if (not review and check.get('verdict') == 'fail'
                and _time(check.get('verdict_at')) and _time(check['verdict_at']) >= end):
            return 'reported failure'
        return self._linked_bug_after_merge(run, key, history, end, check)

    def first_build(self, key):
        for r in self.by_item[key]:
            if r['role'] == 'build' and not _exclusion(r):
                return self.classify(r)
        return 'pending', 'awaiting first build'

    def split_again(self, key, run=None):
        return bool(self.children[key]) or any(
            r['outcome'] == 'SPLIT' and (run is None or self.later(run, r))
            for r in self.by_item[key])

    def _plan_check(self, run, key, outcome):
        # PASS: success once the item built first try. REVISE: success when
        # its findings were acted on, i.e. the revision round changed the plan.
        if outcome == 'PASS':
            return self.first_build(key)
        if outcome == 'REVISE':
            revised = any(
                e['kind'] == 'plan_revised' and e['detail'].get('changed', True)
                and _time(e['at']) >= _time(run['ended_at'] or run['started_at'])
                for e in self.events[key] if isinstance(e['detail'], dict))
            return ('success', 'revision changed the plan') if revised else (
                'failure', 'findings not acted on')
        return None

    def _sort_or_plan(self, run, key, outcome):
        if outcome == 'READY':
            if self.split_again(key, run):
                return 'failure', 'item split again'
            if self.items.get(key, {}).get('esc_tier', 0) > 0:
                return 'failure', 'item escalated'
            return self.first_build(key)
        if outcome == 'SPLIT':
            subs = self.children[key]
            if any(self.split_again(sub) for sub in subs):
                return 'failure', 'child split again'
            results = [self.first_build(sub)[0] for sub in subs]
            if not results or 'pending' in results:
                return 'pending', 'awaiting child builds'
            ok = results.count('success') * 4 >= len(results) * 3
            if ok:
                return 'success', 'child first-build success at least 75%'
            return 'failure', 'child first-build success below 75%'
        return None

    def classify(self, run):
        excluded = _exclusion(run)
        if excluded:
            return 'excluded', excluded
        if _never_started(run, self.run_start_ids):
            return 'excluded', 'launch failed'
        if run['role'] in {'sort', 'plan'} and run['id'] in self.bounced_run_ids:
            return 'excluded', 'repeated rejection'
        if run['status'] != 'ended':
            return 'pending', 'build running'
        if run['exit_code'] not in (None, 0):
            return 'failure', 'nonzero exit'
        outcome = run['outcome'] or ''
        key = run['project'], run['number']
        if run['role'] in {'build', 'fix'} and outcome == 'DONE':
            why = self.defect(run)
            return ('failure', why) if why else ('success', 'DONE with no adverse evidence')
        if run['role'] == 'review' and outcome in {'REVIEW-PASS', 'REVIEW-FAIL'}:
            why = self.defect(run, review=True)
            return ('failure', why) if why else ('success', 'review with no missed defect')
        verdict = None
        if run['role'] == 'plan-check':
            verdict = self._plan_check(run, key, outcome)
        elif run['role'] in {'sort', 'plan'}:
            verdict = self._sort_or_plan(run, key, outcome)
        return verdict or ('failure', outcome or 'no status line')

    def merged_at(self, run):
        key = run["project"], run["number"]
        merges = [e["at"] for e in self.events.get(key, [])
                  if e["kind"] == "shipped" and isinstance(e["detail"], dict)
                  and e["detail"].get("merged") is not False]
        for source in (self.uat.get(key, {}), self.releases.get(key, {})):
            if source.get("shipped_at"):
                merges.append(source["shipped_at"])
        return min(merges, key=_time) if merges else None


def _attempt_row(run, outcome, why, merged_at):
    row = dict(run=run['id'], **{k: run[k] for k in (
        'project', 'number', 'role', 'size', 'platform', 'model', 'configured_model', 'effort', 'cost_usd', 'tokens_in',
        'tokens_cached', 'tokens_out', 'tokens_reasoning', 'actual_mins')},
        result=outcome, why=why)
    row["role"] = run["routing_role"] or run["role"]
    row["run_role"] = run["role"]
    row["recipe_sha"] = run["recipe_sha"]
    row["started_at"] = run["started_at"]
    row["ended_at"] = run["ended_at"] or run["started_at"]
    row["merged_at"] = merged_at
    return row


def attempts(led, since, until=None):
    """Return ended runs in [since, until), selected by end time.

    Bounds accept ISO timestamps or datetimes (None means unbounded). Evidence
    always uses the full current ledger, including outside the reporting window.
    Legacy ended rows without an end time use their start time. Excluded builds
    do not consume the first model attempt; until one exists planning is pending.
    DONE is provisionally successful immediately, without a 14-day waiting period.
    """
    since, until = _time(since), _time(until)
    ctx = _Classifier(led)
    result = []
    for run in ctx.runs:
        end = _time(run['ended_at'] or run['started_at'])
        if run['status'] != 'ended' or (since and end < since) or (until and end >= until):
            continue
        outcome, why = ctx.classify(run)
        result.append(_attempt_row(run, outcome, why, ctx.merged_at(run)))
    return result


KEYS = ("role", "size", "platform", "model", "effort")


def identity(row):
    return tuple(row[k] for k in KEYS)


def policy(cfg):
    from .config import DEFAULT_MEASURE, _merge
    return _merge(DEFAULT_MEASURE, cfg.get("measure", {}))


def wilson(successes, n):
    """Lower endpoint of the two-sided 80% Wilson interval."""
    if not n:
        return 0.0
    p, z = successes / n, 1.2816
    return (p + z*z/(2*n) - z*math.sqrt(p*(1-p)/n + z*z/(4*n*n))) / (1 + z*z/n)


def _weighted_cost(attempt, cfg):
    """An attempt's cost scaled by its quota group's weight; None if unpriced."""
    if attempt["cost_usd"] is None:
        return None
    slot = cfg.get("platforms", {}).get(attempt["platform"], {})
    group = slot.get("quota_group") or attempt["platform"]
    return attempt["cost_usd"] * cfg.get("quota_groups", {}).get(
        group, {}).get("cost_weight", 1.0)


def _downstream_costs(all_attempts, cfg):
    """Fix/review spend charged to the latest earlier build run on the same item.

    Runs that ended after the item merged are not charged (cost until merge).
    Maps build run id -> priced downstream dollars.
    """
    by_item = defaultdict(list)
    for a in all_attempts:
        by_item[a["project"], a["number"]].append(a)
    charged = defaultdict(float)
    for runs in by_item.values():
        builder = None
        for a in sorted(runs, key=lambda r: r["run"]):
            if a["run_role"] == "build":
                builder = a
            elif a["run_role"] in ("fix", "review") and builder is not None:
                if a["merged_at"] and _time(a["ended_at"]) > _time(a["merged_at"]):
                    continue
                cost = _weighted_cost(a, cfg)
                if cost is not None:
                    charged[builder["run"]] += cost
    return charged


def _cost_per_merged(raw, role, downstream, cfg):
    """Build spend plus downstream fix/review spend, per merged item (D33).

    Informational only; ranked() does not use it. None when role is not build
    or nothing is priced; inf when no item merged.
    """
    if role != "build":
        return None
    builds = [a for a in raw if a["run_role"] == "build"]
    costs = [_weighted_cost(a, cfg) for a in builds]
    if not any(c is not None for c in costs):
        return None
    total = sum(c for c in costs if c is not None) + sum(
        downstream.get(a["run"], 0.0) for a in builds)
    merged = len({(a["project"], a["number"]) for a in builds if a["merged_at"]})
    return total / merged if merged else math.inf


def by_recipe(led, cfg, project=None, since=None, until=None):
    """Report the same resolved attempts as the scorecard, grouped by template."""
    since = since if since is not None else led.now() - timedelta(days=policy(cfg)["window_days"])
    groups = defaultdict(list)
    for attempt in attempts(led, since, until):
        if project is None or attempt["project"] == project:
            groups[(attempt["role"], attempt["size"], attempt["recipe_sha"] or "untracked")].append(attempt)
    rows = []
    for (role, size, sha), raw in groups.items():
        sample = [a for a in raw if a["result"] in {"success", "failure"}]
        n = len(sample)
        successes = sum(a["result"] == "success" for a in sample)
        rate = successes / n if n else 0.0
        costs = [_weighted_cost(a, cfg) for a in sample]
        costs = [cost for cost in costs if cost is not None]
        avg_cost = sum(costs) / len(costs) if costs else None
        mins = [a["actual_mins"] for a in sample if a["actual_mins"] is not None]
        rows.append(dict(role=role, size=size, recipe_sha=sha,
                         first_seen=min(_time(a["started_at"]) for a in raw).date().isoformat(),
                         n=n, items=len({(a["project"], a["number"]) for a in sample}),
                         successes=successes, rate=rate, lower=wilson(successes, n),
                         avg_cost=avg_cost,
                         cost_per_success=(avg_cost / rate if rate else math.inf)
                         if avg_cost is not None else None,
                         median_mins=statistics.median(mins) if mins else None))
    return sorted(rows, key=lambda r: (r["role"], r["size"] or "", r["first_seen"], r["recipe_sha"]))


def format_by_recipe(rows):
    lines = ["Recipe scorecard · API-equivalent dollars (weighted)",
             "Role | Size | Recipe | First seen | Attempts | Items | Success | 80% lower | Avg cost | Cost/success | Median min"]
    for row in rows:
        def money(value):
            return "unknown" if value is None else "no successes" if math.isinf(value) else f"${value:.2f}"
        mins = "unknown" if row["median_mins"] is None else f'{row["median_mins"]:.1f}'
        lines.append(f'{row["role"]} | {row["size"] or "unknown"} | {row["recipe_sha"]} | '
                     f'{row["first_seen"]} | {row["n"]} | {row["items"]} | '
                     f'{row["successes"]}/{row["n"]} ({row["rate"]:.1%}) | {row["lower"]:.1%} | '
                     f'{money(row["avg_cost"])} | {money(row["cost_per_success"])} | {mins}')
    if not rows:
        lines.append("No attempts in this window.")
    return "\n".join(lines)


def table(led, cfg, project=None, since=None):
    """Aggregate resolved attempts; retain pending/excluded runs for drill-down.

    Means exclude pending/excluded runs. Token and cost means use the priced
    sample; missing prices remain unknown, never zero. Duration uses known
    durations in the resolved sample. Pricing completeness covers all raw runs,
    including pending/excluded ones. Review uses the build bar by default.
    """
    measure = policy(cfg)
    since = since if since is not None else led.now() - timedelta(days=measure["window_days"])
    groups = defaultdict(list)
    all_attempts = attempts(led, since)
    downstream = _downstream_costs(all_attempts, cfg)
    for attempt in all_attempts:
        if project is None or attempt["project"] == project:
            groups[identity(attempt)].append(attempt)
    rows = []
    for key, raw in sorted(groups.items(), key=lambda pair: tuple(v or "" for v in pair[0])):
        row = dict(zip(KEYS, key))
        sample = [a for a in raw if a["result"] in {"success", "failure"}]
        n = len(sample)
        successes = sum(a["result"] == "success" for a in sample)
        rate = successes / n if n else 0.0
        lower = wilson(successes, n)
        priced = [a for a in sample if a["cost_usd"] is not None]
        slot = cfg.get("platforms", {}).get(row["platform"], {})
        group = slot.get("quota_group") or row["platform"]
        weight = cfg.get("quota_groups", {}).get(group, {}).get("cost_weight", 1.0)
        avg_cost = sum(a["cost_usd"] * weight for a in priced) / len(priced) if priced else None
        totals = [sum(a[f"tokens_{k}"] or 0 for k in ("in", "cached", "out", "reasoning"))
                  for a in priced if any(a[f"tokens_{k}"] is not None
                                        for k in ("in", "cached", "out", "reasoning"))]
        mins = [a["actual_mins"] for a in sample if a["actual_mins"] is not None]
        bar = measure["bars"].get(row["role"], measure["bars"]["build"])
        items = len({(a["project"], a["number"]) for a in sample}) if sample else 0
        merged = _cost_per_merged(raw, row["role"], downstream, cfg)
        row.update(cost_per_merged=merged, unpriced_runs=sum(
                       a["cost_usd"] is None for a in raw),
                   n=n, successes=successes, rate=rate, lower=lower,
                   avg_tokens=sum(totals)/len(totals) if totals else None,
                   avg_cost=avg_cost,
                   cost_per_success=(avg_cost/rate if rate else math.inf)
                   if avg_cost is not None else None,
                   avg_mins=sum(mins)/len(mins) if mins else None,
                   items=items,
                   status="unproven" if n < measure["min_attempts"] or items < measure["min_attempts"] else
                          "good" if lower >= bar else "below",
                   priced=all(a["cost_usd"] is not None for a in raw),
                   attempts=raw, dominated=False)
        rows.append(row)
    for row in rows:
        row["dominated"] = any(
            other["status"] == "good" and other["role"] == row["role"]
            and other["size"] == row["size"]
            and other["cost_per_success"] is not None
            and row["cost_per_success"] is not None
            and other["cost_per_success"] < row["cost_per_success"]
            and other["rate"] > row["rate"] for other in rows)
    return rows


def ranked(rows, role, size):
    """Deterministic preference order, with unknown costs last in each status."""
    return sorted((r for r in rows if r["role"] == role and r["size"] == size),
                  key=lambda r: ({"good": 0, "unproven": 1, "below": 2}[r["status"]],
                                 r["cost_per_success"] if r["cost_per_success"] is not None else math.inf,
                                 tuple(v or "" for v in identity(r))))


def summary(row):
    """Shared readable measurement text for CLI, console state and digest."""
    cost = "cost unknown" if row["avg_cost"] is None else f'~${row["avg_cost"]:.2f} each'
    cps = row["cost_per_success"]
    success = ("cost per success unknown" if cps is None else
               "no successes yet" if math.isinf(cps) else f'${cps:.2f} per success')
    mins = "time unknown" if row["avg_mins"] is None else f'{row["avg_mins"]:.0f} min'
    cpm = row.get("cost_per_merged")
    merged = ("" if cpm is None else "no merged item yet" if math.isinf(cpm)
              else f"${cpm:.2f} per merged item incl. fixes/reviews")
    tokens = "tokens unknown" if row["avg_tokens"] is None else f'{row["avg_tokens"]:,.0f} tokens'
    flags = row["status"] + (" · dominated" if row["dominated"] else "")
    if not row["priced"]:
        flags += " · unpriced"
        if row.get("unpriced_runs"):
            flags += f' ({row["unpriced_runs"]} of {len(row["attempts"])} runs without a cost)'
    n = row["n"]
    items = row.get("items")
    item_text = (f' ({n} run{"s" if n != 1 else ""} on {items} item{"s" if items != 1 else ""})'
                 if items is not None else '')
    return (f'{row["model"] or "Unknown model"} · {row["effort"] or "default effort"} '
            f'({row["platform"]}) — {row["successes"]} of {n} done first try{item_text} · '
            f'{cost} · {success} · {mins}{" · " + merged if merged else ""} · {tokens} · {flags}')


def review_precision(led, cfg=None, project=None, since=None, until=None):
    """Aggregate review precision over ended failed review runs in [since, until).

    Grouped by recorded platform, model, effort. Each failed verdict is counted
    once despite duplicate finalization events.
    """
    since, until = _time(since), _time(until)
    events = defaultdict(list)
    for row in led.q("SELECT * FROM events ORDER BY at, id"):
        e = dict(row)
        e["detail"] = _json(e["detail"], {})
        events[e["project"], e["number"]].append(e)

    latest_adjudications = {}
    for key, ev_list in events.items():
        for e in ev_list:
            if e["kind"] == "review_adjudication":
                r_id = e["detail"].get("review_run")
                classification = e["detail"].get("classification")
                if r_id is not None and classification:
                    latest_adjudications[key, r_id] = classification

    runs = [dict(r) for r in led.q(
        "SELECT * FROM runs WHERE role='review' AND outcome='REVIEW-FAIL' AND status='ended' ORDER BY started_at, id"
    )]

    groups = defaultdict(lambda: {"justified": 0, "false": 0, "unresolved": 0, "unadjudicated": 0})
    for run in runs:
        end = _time(run["ended_at"] or run["started_at"])
        if project is not None and run["project"] != project:
            continue
        if since and end < since:
            continue
        if until and end >= until:
            continue

        key = (run["project"], run["number"])
        classification = latest_adjudications.get((key, run["id"]), "unadjudicated")
        grp_key = (run["platform"], run["model"], run["effort"])
        if classification in ("justified", "false", "unresolved"):
            groups[grp_key][classification] += 1
        else:
            groups[grp_key]["unadjudicated"] += 1

    rows = []
    for grp_key in sorted(groups.keys(), key=lambda k: tuple(v or "" for v in k)):
        counts = groups[grp_key]
        denom = counts["justified"] + counts["false"]
        precision = (counts["justified"] / denom) if denom > 0 else None
        false_fail_share = (counts["false"] / denom) if denom > 0 else None
        rows.append({
            "platform": grp_key[0],
            "model": grp_key[1],
            "effort": grp_key[2],
            "justified": counts["justified"],
            "false": counts["false"],
            "unresolved": counts["unresolved"],
            "unadjudicated": counts["unadjudicated"],
            "precision": precision,
            "false_fail_share": false_fail_share,
        })
    return rows


def format_review_precision(rows):
    if not rows:
        return "No failed reviews in this window."
    lines = ["Reviewer precision · failed verdict adjudications"]
    for r in rows:
        model_str = r["model"] or "Unknown model"
        effort_str = r["effort"] or "default effort"
        denom = r["justified"] + r["false"]
        if denom > 0:
            prec_str = f"precision {r['justified']}/{denom} ({r['precision']:.1%})"
            share_str = f"false-fail {r['false']}/{denom} ({r['false_fail_share']:.1%})"
        else:
            prec_str = "precision unknown"
            share_str = "false-fail unknown"
        lines.append(
            f"{r['platform']} · {model_str} · {effort_str}: "
            f"{prec_str} · {share_str} "
            f"({r['unresolved']} unresolved, {r['unadjudicated']} unadjudicated)"
        )
    return "\n".join(lines)


COMPLETION_LIMITATION = (
    "Measures recorded Mahler history only; unrecorded outside-Mahler work is not measured. "
    "Unknown histories are excluded from the denominator."
)


def completion_rate(led, cfg, project=None, since=None, until=None):
    """Count each issue's latest done transition in [since, until).

    Positive human evidence suffices even with partial history. Otherwise require
    a state chain beginning at inbox (or creation), and an unbroken lease epoch
    sequence from 1. Neither run DONE nor a shipment establishes item completion.
    """
    since = _time(since if since is not None else
                  led.now() - timedelta(days=policy(cfg)["window_days"]))
    until = _time(until)
    histories = defaultdict(list)
    for row in led.q('SELECT * FROM events ORDER BY at, id'):
        if row['number'] is not None and (project is None or row['project'] == project):
            histories[row['project'], row['number']].append(dict(row))
    items = {(r['project'], r['number']): dict(r) for r in led.items(project)}
    leases = {(r['project'], r['number']): dict(r) for r in led.q('SELECT * FROM leases')}
    counts = dict(autonomous=0, human_assisted=0, unknown=0)
    transition = re.compile(r'^(None|\w+) -> (\w+)(?: \((.*)\))?$', re.DOTALL)
    for key in items.keys() | histories.keys():
        events = histories[key]
        states = [(e, transition.fullmatch(e['detail'] or ''))
                  for e in events if e['kind'] == 'state']
        completions = [e for e, m in states if m and m[2] == 'done' and m[1] != 'done']
        item = items.get(key, {})
        # Legacy done snapshots still belong in the total, but are not proof of
        # an autonomous lifecycle when their transition history is absent.
        snapshot = _time(item.get('state_changed_at')) if item.get('state') == 'done' else None
        end = max((_time(e['at']) for e in completions), default=None)
        fallback = snapshot is not None and (end is None or snapshot > end)
        if fallback:
            end = snapshot
        if end is None or (since and end < since) or (until and end >= until):
            continue
        cutoff_id = max((e['id'] for e in completions if _time(e['at']) == end), default=math.inf)
        history = [e for e in events if (_time(e['at']), e['id']) <= (end, cutoff_id)]
        assisted, valid = False, not fallback
        previous, epochs = None, []
        for e in history:
            detail = _json(e['detail'], {})
            if e['kind'] == 'answered':
                assisted = True
            elif e['kind'] == 'lease':
                assisted |= detail.get('kind') in {'interactive', 'primary'}
                valid &= detail.get('kind') in {'auto', 'interactive', 'primary'}
                epochs.append(detail.get('epoch'))
            elif e['kind'] == 'state':
                m = transition.fullmatch(e['detail'] or '')
                if not m:
                    valid = False
                    continue
                # GitHub replies on failed items resume with this reason, without
                # an answered event. Automated retries use their own reasons.
                assisted |= ('needs_you' in (m[1], m[2])
                             or m[3] == 'you said go'
                             or 'you answered' in (m[3] or ''))
                valid &= m[1] in {'None', 'inbox'} if previous is None else m[1] == previous
                previous = m[2]
        lease = leases.get(key)
        if lease and _time(lease['acquired_at']) <= end:
            assisted |= lease['kind'] in {'interactive', 'primary'}
        # Missing overwritten leases must not silently look autonomous.
        valid &= all(type(epoch) is int and epoch == i for i, epoch in enumerate(epochs, 1))
        if item.get('state') == 'done' and snapshot == end:
            valid &= item.get('epoch', 0) == len(epochs)
        result = 'human_assisted' if assisted else 'autonomous' if valid and previous == 'done' else 'unknown'
        counts[result] += 1
    denominator = counts['autonomous'] + counts['human_assisted']
    return dict(counts, denominator=denominator, completed=sum(counts.values()),
                percentage=100 * counts['autonomous'] / denominator if denominator else None,
                limitation=COMPLETION_LIMITATION)


def format_completion_rate(result):
    percentage = 'unknown' if result['percentage'] is None else f"{result['percentage']:.1f}%"
    return (f"Hands-off completion: {result['autonomous']}/{result['denominator']} ({percentage}) · "
            f"{result['autonomous']} autonomous · {result['human_assisted']} human-assisted · "
            f"{result['unknown']} unknown\n{result['limitation']}")
