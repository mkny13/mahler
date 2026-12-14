"""CI duration tripwire: detect steady climb in median CI run time.

During `mahler tick`, computes the median duration of successful runs of the
project's CI workflow over the last 7 days and the last 30 days, using the
GitHub runs API that `gh.py` already wraps.

When the 7-day median is more than `threshold_pct`% above the 30-day median
(and there are at least `min_runs` runs in each window), it sends one
`mahler notify` and files at most one open `CI slowdown` issue per project
(deduplicated by marker).

Threshold and minimum sample size are config values with defaults:
  threshold_pct: 25
  min_runs: 10
  window_short_days: 7
  window_long_days: 30
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, List, Tuple

from mahler import config, gh, ledger, notify, scheduler

log = logging.getLogger(__name__)


def _iso_7d_30d(now: datetime) -> Tuple[str, str]:
    """Return ISO format strings for 7-day and 30-day windows ending at *now*."""
    since_7d = (now - timedelta(days=7)).date().isoformat()
    since_30d = (now - timedelta(days=30)).date().isoformat()
    return since_7d, since_30d


def _median(durations: List[float]) -> float:
    """Return the median of a sorted list of durations; 0 if empty."""
    if not durations:
        return 0.0
    sorted_d = sorted(durations)
    n = len(sorted_d)
    mid = n // 2
    if n % 2 == 1:
        return sorted_d[mid]
    return (sorted_d[mid - 1] + sorted_d[mid]) / 2.0


def _check(ctx: scheduler.Ctx, project: Dict[str, Any]) -> None:
    """Run the CI duration check for one project.

    This is the core logic called per-tick.  It is wrapped in try/except by
    the scheduler so that a failure never propagates out of the tick.
    """
    # Skip if disabled in policy
    policy = config.ci_duration_policy(ctx.cfg, project["name"])
    if not policy.get("enabled", True):
        ctx.say(f"ci_duration: disabled for project {project['name']}")
        return

    # Daily throttle: skip if we already recorded a result less than 24h ago
    throttle_key = f"ci_duration:{project['name']}:last"
    try:
        last_str = ctx.led.get_kv(throttle_key)
        if last_str:
            last_time = datetime.fromisoformat(last_str)
            if (ctx.led.now() - last_time).total_seconds() < 24 * 3600:
                ctx.say(f"ci_duration: throttled for project {project['name']} (last run {last_str})")
                return
    except Exception as e:
        ctx.say(f"ci_duration: throttle read failed for {project['name']}: {e}")

    # Fetch runs via gh.py
    try:
        workflow = policy.get("workflow", "ci")
        now = ctx.led.now()
        since_7d, since_30d = _iso_7d_30d(now)

        # 7-day window
        runs_7d = ctx.gh(project).workflow_runs_since(workflow, since_7d)
        # 30-day window (includes the 7-day runs)
        runs_30d = ctx.gh(project).workflow_runs_since(workflow, since_30d)

        # Compute durations: (run_started_at -> updated_at) in seconds
        durations_7d: List[float] = []
        for created, updated, duration in runs_7d:
            durations_7d.append(duration)

        durations_30d: List[float] = []
        for created, updated, duration in runs_30d:
            durations_30d.append(duration)

        min_runs = policy.get("min_runs", 10)
        threshold_pct = policy.get("threshold_pct", 25)

        # Check sample counts
        if len(durations_7d) < min_runs or len(durations_30d) < min_runs:
            ctx.say(
                f"ci_duration: insufficient runs for project {project['name']}"
                f" 7d={len(durations_7d)} 30d={len(durations_30d)} min={min_runs}"
            )
            # Record throttle timestamp even on insufficient data
            ctx.led.set_kv(throttle_key, now.isoformat())
            return

        median_7d = _median(durations_7d)
        median_30d = _median(durations_30d)

        # Alert if 7-day median > 30-day median * (1 + threshold_pct/100)
        threshold_multiplier = 1 + threshold_pct / 100.0
        if median_7d > median_30d * threshold_multiplier:
            # Check for existing open issue with marker
            marker = "<!-- mahler:ci-slowdown -->"
            try:
                existing_issue = ctx.gh(project).issue_by_marker(marker)
            except Exception:
                existing_issue = None

            if existing_issue:
                ctx.say(
                    f"ci_duration: open CI slowdown issue already exists for "
                    f"project {project['name']} ({existing_issue})"
                )
                # Still record throttle timestamp
                ctx.led.set_kv(throttle_key, now.isoformat())
                return

            # Send notify
            body = (
                f"<!-- mahler:ci-slowdown -->\n"
                f"**CI slowdown detected** for project `{project['name']}`\n"
                f"- 7-day median: {median_7d:,.1f} s (based on {len(durations_7d)} runs)\n"
                f"- 30-day median: {median_30d:,.1f} s (based on {len(durations_30d)} runs)\n"
                f"- threshold: {threshold_pct}%\n"
                f"- workflow: `{workflow}`\n"
            )
            if ctx.dry_run:
                ctx.say("ci_duration: (dry-run) would send notify and create issue")
                ctx.led.set_kv(throttle_key, now.isoformat())
                return
            ctx.ping(
                title=f"CI slowdown: {project['name']}",
                message=body,
                priority="default",
                tags=["ci-slowdown"],
            )
            # Create the CI slowdown issue
            issue_body = body.strip() + "\n\n"
            try:
                ctx.gh(project).create_issue(
                    title="CI slowdown",
                    body=issue_body,
                    labels=("ci-slowdown",),
                )
            except Exception as e:
                ctx.say(f"ci_duration: failed to create issue for {project['name']}: {e}")

            # Record throttle timestamp after successful alert
            ctx.led.set_kv(throttle_key, now.isoformat())
        else:
            ctx.say(
                f"ci_duration: within threshold for project {project['name']}"
                f" 7d median={median_7d:,.1f}s 30d median={median_30d:,.1f}s"
            )
            # Record throttle timestamp even when no alert
            ctx.led.set_kv(throttle_key, now.isoformat())

    except Exception as e:
        ctx.say(f"ci_duration: unexpected error for project {project['name']}: {e}")
        # Still record throttle timestamp so errors wait a day
        try:
            ctx.led.set_kv(throttle_key, now.isoformat())
        except Exception:
            pass


def check(ctx: scheduler.Ctx, projects: List[Dict[str, Any]]) -> List[str]:
    """Tick pass: compute 7-day / 30-day median CI durations and alert on climb.

    Returns a list of logged lines (for ctx.lines accumulation).
    """
    lines: List[str] = []
    now = ctx.led.now()

    for project in projects:
        try:
            _check(ctx, project)
        except Exception as e:
            ctx.say(f"ci_duration: project {project['name']} failed: {e}")
            lines.append(f"ci_duration: project {project['name']} failed: {e}")

    return lines
