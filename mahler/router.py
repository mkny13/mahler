"""Quota-aware routing (DESIGN D8). Deterministic — no LLM in the control plane.

A platform is usable for a new run only if every quota window has a fresh
sample under its *soft* line. Unknown or stale usage counts as over the line,
so a missing reading can never push Claude into paid extra usage. Running
work is stopped at the *hard* line (see watchdog.py).
"""

import hashlib
import json
from statistics import median

from datetime import timedelta
from itertools import zip_longest
from math import ceil
from zoneinfo import ZoneInfo

from .config import DEFAULT_ACCOUNT, account_of, account_mode_of, accounts_of, expand_route, is_enabled
from .ledger import parse, row_get
from . import cline_free, model_availability

WINDOWS = ("5h", "weekly")   # default window set; a platform can override via pconf["windows"]
HOLD = "hold"      # pseudo-window in the usage table: resets_at = when the hold lifts
PEAK_OVERRIDE = "peak_override_until"   # kv: an ISO time the peak window is overridden until
PEAK_MANUAL = "manual"   # PEAK_OVERRIDE value: overridden until switched back (the console, D27)

# short chip labels for countdowns (mahler#52): "5h" reads fine as-is, but
# "weekly" is shortened to "wk" to keep the CLI/web chips compact.
WINDOW_LABELS = {"5h": "5h", "weekly": "wk"}

SIZES = {"s": 1, "m": 2, "l": 3}
COST_CLASS_RANK = {"free": 0, "paid": 1}


def route_role(role):
    """The design execution role uses the higher-tier planning route."""
    return "plan" if role == "design" else role


def needs_plan(labels_json):
    """True when the labels indicate this item needs Opus planning (DESIGN D21):
    type:goal, size:l, or any pass:* label."""
    if isinstance(labels_json, (list, tuple)):
        labels = labels_json
    else:
        try:
            labels = json.loads(labels_json or "[]")
        except json.JSONDecodeError:
            return False
    for label in labels:
        if label == "type:goal" or label == "size:l" or label.startswith("pass:"):
            return True
    return False


def _needs_github_read(item):
    return bool(item and "needs:gh-read" in json.loads(row_get(item, "labels", "[]") or "[]"))


def github_read_blocked(pconf, item):
    """Whether `item` is labelled `needs:gh-read` and this platform does not
    declare `reads_github`. No wait, reset or pin lifts this gate."""
    return _needs_github_read(item) and not pconf.get("reads_github")


GH_WRITE_ROLES = ("sort", "plan")


def gh_writes(pconf):
    """Whether a platform's runs hold a GitHub write identity (mahler#1547).

    Copilot runs keep only their own `copilot login` (runner.keep_copilot_login),
    so by default they cannot `gh issue edit`. A platform may declare
    `gh_writes = true/false` to override the per-kind default."""
    declared = pconf.get("gh_writes")
    if declared is not None:
        return bool(declared)
    return pconf.get("kind") != "copilot"


def cost_class(pconf):
    """Whether a platform spends scarce personal quota (DESIGN D33).

    Personal Claude slots are paid by default. Everything else, including a
    Claude slot on a work account, is free unless the operator explicitly
    overrides it. Synthetic variants inherit this field from their slot.
    """
    explicit = pconf.get("cost_class")
    if explicit in COST_CLASS_RANK:
        return explicit
    return ("paid" if pconf.get("kind") == "claude"
            and account_of(pconf) == DEFAULT_ACCOUNT else "free")


def _ts(value):
    """ledger.parse() that treats an unparseable timestamp as missing.

    Usage rows come from probes and run logs; a malformed timestamp must
    degrade to "unknown" (D8: unknown counts as over the soft line), never
    raise out of the router and break the tick.
    """
    try:
        return parse(value)
    except (TypeError, ValueError):
        return None


def peak_state(cfg, led):
    """Claude's peak window (DESIGN D22): is it active right now?

    Active when `claude_peak.enabled`, the local weekday is listed, the local
    time is in [start, end), and there is no live override (kv
    `peak_override_until`, an ISO time in the future). Pinned items bypass the
    window — the caller decides that, not this helper.

    -> (active: bool, until: datetime|None)
    `until` is today's end time, converted to UTC. When the window is not
    active, `until` is None.
    """
    pc = cfg.get("claude_peak") or {}
    if not pc.get("enabled", True):
        return False, None
    now = led.now()
    tz = ZoneInfo(pc.get("tz", "America/Los_Angeles"))
    local = now.astimezone(tz)
    if local.weekday() not in pc.get("weekdays", [0, 1, 2, 3, 4]):
        return False, None
    try:
        sh, sm = (int(x) for x in pc.get("start", "05:00").split(":"))
        eh, em = (int(x) for x in pc.get("end", "11:00").split(":"))
    except (ValueError, AttributeError):
        return False, None
    start = local.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end = local.replace(hour=eh, minute=em, second=0, microsecond=0)
    if not (start <= local < end):
        return False, None
    if peak_overridden(led):
        return False, None
    return True, end.astimezone(now.tzinfo)


def peak_overridden(led):
    """True while an override of the peak window is live: a manual one (set
    from the console, held until switched back) or a timed one (`mahler peak
    --off`) that hasn't run out yet."""
    raw = led.get_kv(PEAK_OVERRIDE)
    if raw == PEAK_MANUAL:
        return True
    override = _ts(raw)
    return bool(override and override > led.now())


def local_time_label(dt):
    """Short zone label for a system-local display time, including DST names."""
    local = dt.astimezone()
    name = local.tzname()
    # Abbreviations are not unique: CST at UTC+8 is China, not US Central.
    labels = {("PST", -8): "PT", ("PDT", -7): "PT",
              ("EST", -5): "ET", ("EDT", -4): "ET",
              ("CST", -6): "CT", ("CDT", -5): "CT",
              ("MST", -7): "MT", ("MDT", -6): "MT"}
    return labels.get((name, local.utcoffset() / timedelta(hours=1)), name)


def peak_status_line(cfg, led):
    """One-line human-readable peak state for `mahler status` / the web page.

    -> str or None. "peak hours: Claude paused until 11:00 PT (in 2h 10m)" or
    "peak hours: overridden until 09:30" or None when the window is off.
    """
    pc = cfg.get("claude_peak") or {}
    if not pc.get("enabled", True):
        return None
    now = led.now()
    raw = led.get_kv(PEAK_OVERRIDE)
    if raw == PEAK_MANUAL:
        return "peak hours: overridden until you switch back"
    override = _ts(raw)
    if override and override > now:
        return (f"peak hours: overridden until {override.astimezone():%H:%M} "
                f"{local_time_label(override)} "
                f"({fmt_countdown(override - now)})")
    active, until = peak_state(cfg, led)
    if not active:
        return None
    return (f"peak hours: Claude paused until {until.astimezone():%H:%M} "
            f"{local_time_label(until)} "
            f"(in {fmt_countdown(until - now)})")


def burst_config_for(cfg, group):
    """Return the effective burst settings for one Claude quota group."""
    burst = cfg.get("burst", {})
    groups = burst.get("groups", [])
    if not groups or group in groups:
        return burst
    base = burst.copy()
    for path, change in cfg.get("_burst_override", {}).get("changes", {}).items():
        if path.startswith("burst."):
            base[change["key"]] = change["before"]
    return base


def burst_status(cfg, led, name="claude"):
    """Detect an active Claude burst window (D23) and return the burst lines.

    The reserve (D8) keeps Claude quota back for you. In the last lead-time
    before a window resets, that reserve expires unused, so the burst raises
    Claude's soft/hard lines to the burst lines (default 90%/97%, still below
    100%) so the expiring quota turns into work instead of going to waste.

    Returns None when burst is off, usage is stale/unknown, or no window is in
    its lead period. Otherwise returns {window: (soft_pct, hard_pct)} for the
    windows currently in a burst:
      - weekly burst (within weekly_lead_hours of the weekly reset): both "5h"
        and "weekly" get burst lines
      - session burst (within session_lead_minutes of the 5h reset, but no
        weekly burst): only "5h" gets burst lines; "weekly" keeps its normal
        reserve lines so the weekly reserve stays yours
    """
    group = cfg.get("platforms", {}).get(name, {}).get("quota_group", name)
    bconf = burst_config_for(cfg, group)
    if not bconf.get("enabled", False):
        return None
    now = led.now()
    usage = led.usage(name)
    weekly = usage.get("weekly")
    fiveh = usage.get("5h")
    if not weekly or not fiveh:
        return None
    sw = _ts(weekly.get("sampled_at"))
    sf = _ts(fiveh.get("sampled_at"))
    if not sw or not sf:
        return None
    stale_after = timedelta(
        minutes=cfg.get("platforms", {}).get(name, {}).get("stale_minutes", 15))
    if sw < now - stale_after or sf < now - stale_after:
        return None
    weekly_reset = _ts(weekly.get("resets_at"))
    fiveh_reset = _ts(fiveh.get("resets_at"))
    if not weekly_reset or not fiveh_reset:
        return None
    bsoft = bconf.get("soft", 90)
    bhard = bconf.get("hard", 97)
    lines = {}
    weekly_burst = weekly_reset > now and \
        (weekly_reset - now) < timedelta(hours=bconf.get("weekly_lead_hours", 5))
    session_burst = fiveh_reset > now and \
        (fiveh_reset - now) < timedelta(minutes=bconf.get("session_lead_minutes", 60))
    if weekly_burst:
        lines["5h"] = (bsoft, bhard)
        lines["weekly"] = (bsoft, bhard)
    elif session_burst:
        lines["5h"] = (bsoft, bhard)
    return lines or None


def all_bursts(cfg, led):
    """Burst windows keyed by quota group; never borrow another login's reset."""
    out = {}
    for name, pc in cfg["platforms"].items():
        if pc.get("kind") != "claude":
            continue
        lines = burst_status(cfg, led, name)
        if lines:
            out[pc.get("quota_group", name)] = lines
    return out or None


def platform_burst(name, pconf, burst_lines):
    if pconf.get("kind") != "claude" or not burst_lines:
        return None
    # The original flat API denotes the personal Claude pool only.
    if "5h" in burst_lines:
        return burst_lines if account_of(pconf) == DEFAULT_ACCOUNT else None
    return burst_lines.get(pconf.get("quota_group", name))


def effective_lines(led, name, pconf, window, burst_lines=None):
    """Shared quota thresholds for routing, watchdog and display.

    Unknown progressive reset times get day one's allowance. Expired samples
    remain stale in usage_state; no allowance is inferred for a new cycle.
    """
    fallback_soft = 70 if pconf.get("kind") == "codex" else 100
    fallback_hard = 90 if pconf.get("kind") == "codex" else 100
    soft = (pconf.get("soft") or {}).get(window, fallback_soft)
    hard = (pconf.get("hard") or {}).get(window, fallback_hard)
    if window == "weekly" and window in pconf.get("progressive", []):
        reset = _ts(led.usage(name).get(window, {}).get("resets_at"))
        day = (min(7, max(1, ceil(7 - (reset - led.now()).total_seconds() / 86400)))
               if reset else 1)
        soft, hard = soft * day / 7, hard * day / 7
    lines = platform_burst(name, pconf, burst_lines)
    if lines and window in lines:
        soft, hard = lines[window]
    return soft, hard


def burst_kind(burst_lines):
    """'weekly' / 'session' / None — for human-readable status display."""
    if not burst_lines:
        return None
    return "weekly" if ("weekly" in burst_lines or any(
        isinstance(v, dict) and "weekly" in v for v in burst_lines.values())) else "session"


def fmt_countdown(delta):
    """timedelta -> '1h 26m' / '2d 5h' / '35m', biggest two non-zero units."""
    total_minutes = max(int(delta.total_seconds() // 60), 0)
    days, rem = divmod(total_minutes, 1440)
    hours, mins = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def window_countdowns(led, name, pconf):
    """-> [(label, 'in <countdown>'), ...] for each metered window with a
    known, still-future reset time, in config order (mahler#52)."""
    now = led.now()
    usage = led.usage(name)
    out = []
    for w in target_windows(led, name, pconf):
        u = usage.get(w)
        if u is None:
            continue
        resets = _ts(u.get("resets_at"))
        if not resets or resets <= now:
            continue
        out.append((WINDOW_LABELS.get(w, w), f"in {fmt_countdown(resets - now)}"))
    return out


def is_metered(led, name, pconf):
    """Configured meter, unless a fresh Copilot report has no quota signal."""
    if not pconf.get("metered", True):
        return False
    if pconf.get("kind") == "copilot":
        checked = _ts(led.get_kv(f"copilot:no-quota:{name}"))
        if checked and led.now() - checked < timedelta(minutes=pconf.get("stale_minutes", 15)):
            return False
    return True


def claude_quota(led, name, pconf):
    """The last banked-reset reading for a Claude login (mahler#1598)."""
    if pconf.get("kind") != "claude":
        return {}
    try:
        quota = json.loads(led.get_kv(f"claude:quota:{name}") or "{}")
    except (ValueError, TypeError):
        return {}
    return quota if isinstance(quota, dict) else {}


def claude_detail(led, name, pconf):
    """'2 banked resets (next expires 1d 0h)' for the Capacity row, or ''."""
    quota = claude_quota(led, name, pconf)
    count = quota.get("reset_credits")
    if type(count) is not int or count <= 0:
        return ""
    now = led.now()
    expiries = [e for e in (_ts(x) for x in quota.get("credit_expiries") or [])
                if e and e > now]
    text = f"{count} banked reset{'s' if count != 1 else ''}"
    if expiries:
        text += f" (next expires {fmt_countdown(min(expiries) - now)})"
    sampled = _ts(quota.get("sampled_at"))
    if not sampled or now - sampled >= timedelta(minutes=pconf.get("stale_minutes", 15)):
        text += " · last reset reading is stale"
    return text


def codex_quota(led, name, pconf):
    if pconf.get("kind") != "codex":
        return {}
    try:
        return json.loads(led.get_kv(f"codex:quota:{name}") or "{}")
    except (ValueError, TypeError):
        return {}


def codex_detail(led, name, pconf):
    quota = codex_quota(led, name, pconf)
    if not quota:
        return ""
    parts = []
    for w in quota.get("windows", []):
        parts.append(f"{w['window']} {w['used_pct']:.0f}%" +
                     (f" resets {w['resets_at']}" if w.get("resets_at") else " reset unknown"))
    if quota.get("blocked"):
        parts.append("account usage blocked")
    count = quota.get("reset_credits")
    if count is not None:
        # Credits with a known expiry are the banked (free) kind (mahler#557);
        # the rest are counted as "other" without claiming what they are.
        expiries = [e for e in (_ts(x) for x in quota.get("credit_expiries") or []) if e]
        now = led.now()
        expiries = [e for e in expiries if e > now]
        if expiries:
            nxt = min(expiries)
            parts.append(f"{len(expiries)} banked reset{'s' if len(expiries) != 1 else ''}"
                         f" (next expires {fmt_countdown(nxt - now)})")
            if count > len(expiries):
                parts.append(f"{count - len(expiries)} other reset credits")
        else:
            parts.append(f"{count} reset credits available")
    sampled = _ts(quota.get("sampled_at"))
    if not sampled or led.now() - sampled >= timedelta(minutes=pconf.get("stale_minutes", 15)):
        parts.append("last reading is stale")
    return " · ".join(parts)


def is_long_codex_window(w):
    """True if window label represents minutes > 10080 (the weekly window duration)."""
    if isinstance(w, str) and w.endswith("m"):
        try:
            return int(w[:-1]) > 10080
        except ValueError:
            return False
    return False


def is_supported_codex_shape(windows):
    """Supported Codex shapes: exact 5h + weekly pair, or exactly one window longer than weekly."""
    names = {w["window"] for w in windows} if windows else set()
    if names == set(WINDOWS):
        return True
    if len(windows) == 1:
        return is_long_codex_window(windows[0].get("window", ""))
    return False


def target_windows(led, name, pconf):
    """The quota windows evaluated for a platform: dynamically adopts a single
    long Codex window when reported, otherwise falling back to configured windows."""
    if pconf.get("kind") == "codex":
        quota = codex_quota(led, name, pconf)
        windows = quota.get("windows", [])
        if len(windows) == 1 and is_long_codex_window(windows[0].get("window", "")):
            return [windows[0]["window"]]
    return pconf.get("windows", WINDOWS)


# Why a HOLD window is active, keyed off finalize.py's `hold_reason:<name>` kv
# — distinct wording per cause, so the router and console describe it
# accurately instead of a generic catch-all (issue #420).
HOLD_REASON_TEXT = {
    "silent": "a run never started",
    "model_unavailable": "the CLI rejected its model",
    "no_credit": "the platform is out of credits",
    "auth": "the CLI requires re-authentication",
}


def hold_label(led, name):
    return HOLD_REASON_TEXT.get(led.get_kv(f"hold_reason:{name}"), "a run never started")


def project_hold_key(project, name):
    """kv key for a hold on one platform for one project only (mahler#1211)."""
    return f"auth_hold:{project}:{name}"


def project_hold(led, project, name):
    """When a project-scoped hold on `name` lifts, or None when none is active.

    A platform whose login a project's run environment can't use (Copilot's
    "Access denied by policy settings") is held for that project alone: the
    same platform keeps serving projects whose runs it can authenticate in.
    """
    if not project:
        return None
    until = _ts(led.get_kv(project_hold_key(project, name)))
    return until if until and until > led.now() else None


def usage_state(led, name, pconf, burst_lines=None, role=None):
    block = model_availability.blocked(led, name, pconf, role)
    state, detail = _quota_usage_state(led, name, pconf, burst_lines, role)
    if cline_free.managed(pconf) and not cline_free.candidates(led, pconf):
        return "hard", "no free model: Cline's free list has no model that has not billed"
    if cline_free.managed(pconf) and cline_free.broken_install(led):
        return "hard", "Cline CLI install is broken (could not find its binary); reinstall cline"
    if cline_free.managed(pconf) and cline_free.unusable_until(led):
        return "hard", "no free model passed its probe; retrying in a few minutes"
    if block:
        # Block new launches without stopping productive siblings. Genuine
        # hard quota limits still apply to already-running work (D8).
        # A sign-out or empty credit balance is the more specific blocker.
        if state in ("blocked", "no_credit"):
            return state, detail
        return ("hard" if state == "hard" else "soft"), model_availability.GUIDANCE
    return state, detail


def _quota_usage_state(led, name, pconf, burst_lines=None, role=None):
    """-> ('ok'|'soft'|'hard'|'stale', detail). Worst window wins.

    During an active D23 burst, `burst_lines` overrides the soft/hard lines for
    the windows in the burst — but only for Claude platforms (kind == "claude"),
    so free-tier platforms are never affected.
    """
    now = led.now()
    # A D33 synthetic variant shares its slot's login, so quota, holds and
    # sign-in state are the slot's: nothing is ever recorded under the variant.
    name = pconf.get("slot") or name
    usage = led.usage(name)
    hold = usage.pop(HOLD, None)
    hold_until = _ts(hold.get("resets_at")) if hold else None
    if led.get_kv(f"auth:signed_out:{name}"):
        return "blocked", "signed out: sign in again"
    if hold_until and hold_until > now:
        # not a quota reading: the platform can't start runs right now (a run
        # sat silent at startup, or its model was rejected). Soft, so a run
        # already making progress keeps going.
        until = hold_until
        if led.get_kv(f"hold_reason:{name}") == "auth":
            fix = {"copilot": "copilot login", "kilo": "kilo auth login"}.get(pconf.get("kind"), "cline auth")
            return "blocked", (f"login expired: run `{fix}`, then `mahler usage --probe` "
                               "or `mahler unhold " + name + "`")
        if led.get_kv(f"hold_reason:{name}") == "no_credit":
            return "no_credit", (f"out of credits, next try {until.astimezone():%H:%M} "
                                  f"(in {fmt_countdown(until - now)})")
        return "soft", (f"on hold until {until.astimezone():%H:%M} "
                        f"(in {fmt_countdown(until - now)}) ({hold_label(led, name)})")
    if pconf.get("api_credits"):
        # D41: dollars against the cycle's firm allowance cap, not a
        # percentage window; holds above still apply first.
        from . import api_credits
        return api_credits.usage_state(led, name, pconf, role)
    if not is_metered(led, name, pconf):
        # no meter: fine unless a quota error put it in the penalty box
        for u in usage.values():
            until = _ts(u.get("resets_at"))
            if u["used_pct"] >= 100 and until and until > now:
                return "hard", f"backing off until {until.astimezone():%H:%M} (in {fmt_countdown(until - now)})"
        return "ok", "unknown limit (platform reports no quota signal)"
    stale_after = timedelta(minutes=pconf.get("stale_minutes", 15))
    quota = codex_quota(led, name, pconf)
    sampled = _ts(quota.get("sampled_at"))
    if quota.get("blocked") and sampled and now - sampled < stale_after:
        return "hard", codex_detail(led, name, pconf)
    if quota and not is_supported_codex_shape(quota.get("windows", [])):
        return "stale", "unrecognized or incomplete quota windows · " + codex_detail(led, name, pconf)
    worst, detail = "ok", []
    rank = {"ok": 0, "soft": 1, "hard": 2, "stale": 3}
    for w in target_windows(led, name, pconf):
        u = usage.get(w)
        if u is None:
            state = "stale"
            detail.append(f"{w}: no sample")
        else:
            resets = _ts(u.get("resets_at"))
            sampled = _ts(u.get("sampled_at"))
            # Older Antigravity samples can still contain the inactive-window
            # epoch sentinel, even after the reader starts normalizing it.
            if pconf.get("kind") == "agy" and resets and resets.timestamp() <= 0:
                resets = None
            if resets and resets <= now:
                state = "stale"          # window rolled over — re-probe rather than guess
                detail.append(f"{w}: reset since sample")
            elif not sampled or sampled < now - stale_after:
                # an unreadable sample is as good as no sample: unknown counts
                # as over the soft line (D8), it never crashes the tick
                state = "stale"
                detail.append(f"{w}: sample older than {stale_after}"
                              if sampled else f"{w}: unreadable sample")
            else:
                pct = u["used_pct"]
                soft_w, hard_w = effective_lines(led, name, pconf, w, burst_lines)
                state = ("hard" if pct >= hard_w
                         else "soft" if pct >= soft_w else "ok")
                detail.append(f"{w} {pct:.0f}%")
        if rank[state] > rank[worst]:
            worst = state
    extra = codex_detail(led, name, pconf)
    return worst, ", ".join(detail) + (" · " + extra if extra else "")


def routing_for(cfg, account):
    """The per-role routing table for `account` (DESIGN D25): this machine's own
    account uses the top-level [routing]; another account uses only its own."""
    if account == DEFAULT_ACCOUNT:
        table = cfg["routing"]
    else:
        table = (cfg.get("accounts", {}).get(account) or {}).get("routing") or {}
    return {role: expand_route(cfg, route) for role, route in table.items()}


def _credit_names(cfg, accounts):
    """Enabled API-credits platforms on the pool's account, within `accounts`."""
    from . import api_credits
    pool = api_credits.policy(cfg).get("account")
    return [n for n, pc in cfg["platforms"].items()
            if pc.get("api_credits") and is_enabled(pc)
            and account_of(pc) == pool and account_of(pc) in accounts]


def _is_claude(cfg, name):
    return cfg["platforms"].get(name, {}).get("kind") == "claude"


def _with_credits(cfg, order, accounts):
    """Insert missing credits candidates just before the first permitted Claude
    subscription slot (D41). Routes without one gain nothing. Independent of
    pool state, so capacity callers keep permanent candidates."""
    accounts = set(accounts)
    first = next((i for i, n in enumerate(order)
                  if n in cfg["platforms"] and _is_claude(cfg, n)
                  and is_enabled(cfg["platforms"][n])
                  and account_of(cfg["platforms"][n]) in accounts), None)
    if first is None:
        return order
    extra = [n for n in _credit_names(cfg, accounts) if n not in order]
    return order[:first] + extra + order[first:]


def spend_credits_first(cfg, led, order, project=None):
    """Stable reorder: eligible credits with pool state `ok` move immediately
    before the first Claude subscription candidate (D41)."""
    first = next((i for i, n in enumerate(order) if _is_claude(cfg, n)), None)
    if first is None:
        return order
    moved = []
    for n in order[first:]:
        pc = cfg["platforms"][n]
        if (pc.get("api_credits") and is_enabled(pc) and not project_hold(led, project, n)
                and _quota_usage_state(led, n, pc)[0] == "ok"):
            moved.append(n)
    if not moved:
        return order
    return order[:first] + moved + [n for n in order[first:] if n not in moved]


def candidates(cfg, role, pin=None, burst_lines=None, account=DEFAULT_ACCOUNT,
               _credits=True):
    role = route_role(role)
    # a fix run routes like a build (DESIGN D18): same platforms, same order
    routing = routing_for(cfg, account)
    if pin:
        order = [pin]
    else:
        order = expand_route(cfg, routing.get(role) or routing.get("build") or [])
    if not pin and burst_lines and role == "build":
        bursting = [n for n in order if platform_burst(n, cfg["platforms"].get(n, {}), burst_lines)]
        order = bursting + [n for n in order if n not in bursting]
    if not pin and _credits:
        order = _with_credits(cfg, order, [account])
    # a project only ever spends its own account's logins, pins included (D25)
    return [n for n in order if n in cfg["platforms"] and is_enabled(cfg["platforms"][n])
            and account_of(cfg["platforms"][n]) == account]


def candidates_for_accounts(cfg, role, accounts, pin=None, burst_lines=None):
    """Merged candidates across several accounts (DESIGN D26 "equal" mode):
    a round-robin interleave of each account's own candidate list — first
    candidate from the first account, then the second, then the first
    account's second candidate, and so on — so no one account's list is
    exhausted before another account gets a turn. Each account's internal
    preference order is preserved; tier values across accounts are not
    compared."""
    if pin:
        for account in accounts:
            found = candidates(cfg, role, pin, burst_lines, account)
            if found:
                return found
        return []
    per_account = [candidates(cfg, role, None, burst_lines, account, _credits=False)
                   for account in accounts]
    merged = []
    for group in zip_longest(*per_account):
        merged.extend(name for name in group if name is not None)
    return _with_credits(cfg, merged, accounts)


def candidates_for_priority(cfg, role, accounts, routing, pin=None, burst_lines=None):
    """An exact project route spanning its declared accounts (D26 priority mode).

    Unlike equal mode this does not merge account routes.  The project route is
    already the operator's complete preference order.  Filtering by account
    membership here preserves D25's credential boundary even if this helper is
    called with unvalidated in-memory config.
    """
    role = route_role(role)
    if pin:
        order = [pin]
    else:
        # D26 priority routes are exact and role-independent: an omitted role
        # has no candidates. Fix (D18) and review are the deliberate aliases:
        # both fall back to the project's builder route, as in equal mode.
        route = (routing.get("build") if role == "fix" else
                 routing.get(role) or (routing.get("build") if role == "review" else None)
                 or (cfg.get("routing", {}).get("plan-check") if role == "plan-check" else None))
        order = expand_route(cfg, route or [])
    if not pin and burst_lines and role == "build":
        bursting = [n for n in order
                    if platform_burst(n, cfg["platforms"].get(n, {}), burst_lines)]
        order = bursting + [n for n in order if n not in bursting]
    allowed = set(accounts)
    kept = [n for n in order if n in cfg["platforms"] and is_enabled(cfg["platforms"][n])
            and account_of(cfg["platforms"][n]) in allowed]
    if not pin and role == "plan-check" and "plan-check" not in routing and not kept:
        route = routing.get("sort") or []
        kept = [n for n in expand_route(cfg, route)
                if n in cfg["platforms"] and is_enabled(cfg["platforms"][n])
                and account_of(cfg["platforms"][n]) in allowed]
    if not pin and route:
        kept = _with_credits(cfg, kept, allowed)
    return kept


def permanent_candidates(cfg, pol, role):
    """Unpinned route candidates independent of temporary capacity and quota."""
    accounts = accounts_of(pol)
    if account_mode_of(pol) == "priority":
        names = candidates_for_priority(cfg, role, accounts, pol.get("routing") or {})
    else:
        names = candidates_for_accounts(cfg, role, accounts)
    return [name for name in names if not cfg["platforms"][name].get("approval")]


def tier_of(pconf):
    return pconf.get("tier", 1)


def cap_escalation(cfg, pol, tier, size=None, *, role="fix", pin=None):
    """Bound escalation by permanent route eligibility, not transient quota.

    Match the scheduler's size promotion and fix sizing. Pins retain their
    normal size override, but never cross the project's account boundary.
    Approval-gated platforms count toward the cap; selection still needs a pin.
    An empty route has no escalation tier; routing still refuses to start.
    """
    accts = accounts_of(pol)
    names = (candidates_for_priority(cfg, role, accts, pol.get("routing") or {}, pin)
             if account_mode_of(pol) == "priority" else
             candidates_for_accounts(cfg, role, accts, pin))
    tiers = []
    for name in names:
        pconf = cfg["platforms"][name]
        candidate_tier = min(tier, tier_of(pconf))
        effective_size = "m" if (role == "fix" and size == "l"
                                  or candidate_tier >= 2 and size == "s") else size
        rank = SIZES.get(effective_size or "m", 2)
        if not pin and (rank < SIZES.get(pconf.get("min_size"), 1)
                        or rank > SIZES.get(pconf.get("max_size"), 3)):
            continue
        tiers.append(tier_of(pconf))
    return min(tier, max(tiers, default=0))


RISK_KEYWORDS = (
    "recipes/", "agents.md", "claude.md", "prompt context",
    "meta-programming", "credentials", "credential boundary",
    "database migration", "schema migration", "concurrency",
    "lease protocol"
)


def risk_min_tier(text):
    """Keywords in title or description that require a stronger platform (tier 2+)
    rather than free tier models like Kilo or Cline."""
    if not text:
        return 0
    lower = text.lower()
    if any(kw in lower for kw in RISK_KEYWORDS):
        return 2
    return 0


def routing_mode(cfg, pol=None):
    return (pol or {}).get("routing_mode", cfg.get("routing_mode", "list"))


def platform_slot(cfg, name):
    """The configured platform slot behind a route candidate.

    D33 represents model/effort variants as synthetic platform names, but
    those variants are still the same platform for D11's independent-review
    boundary.
    """
    return cfg["platforms"].get(name, {}).get("slot", name)


def measured_rows(cfg, rows, role, size):
    """Match proof to the current model and effort, never an obsolete slot pin."""
    from . import platforms, scorecard
    result = {}
    role = route_role(role)
    run_role = "sort" if role == "plan" else role
    for row in scorecard.ranked(rows, role, size or "m"):
        pc = cfg["platforms"].get(row["platform"], {})
        model = pc.get("sort_model" if run_role == "sort" else "build_model") or pc.get("model")
        effort = platforms.effort_value(pc, run_role) or "default"
        if row["model"] == model and (row["effort"] or "default") == effort:
            result[row["platform"]] = row
    return result


def measured_order(cfg, order, rows, role, size, burst_lines=None):
    proof = measured_rows(cfg, rows, role, size)

    def key(name):
        class_rank = COST_CLASS_RANK[cost_class(cfg["platforms"][name])]
        row = proof.get(name, {})
        status = row.get("status", "unproven")
        cost = row.get("cost_per_success")
        return (class_rank, {"good": 0, "unproven": 1, "below": 2}[status],
                cost if status == "good" and cost is not None else float("inf"))
    order = sorted(order, key=key)  # stable: fallback candidates retain list order
    if burst_lines and role == "build":
        order = sorted(order, key=lambda n: not bool(
            platform_burst(n, cfg["platforms"][n], burst_lines)))
    return order


def pick_reason(cfg, rows, role, size, name, snapshot=None):
    """Why `name` leads. For a credits platform, name the credits-first policy
    and the snapshot's authoritative grant source (`snapshot` = its
    api_credits.snapshot); other platforms are explained as before."""
    tag = ""
    if (cfg.get("platforms", {}).get(name) or {}).get("api_credits"):
        from . import api_credits
        tag = f" · {api_credits.policy_text(snapshot)}"
    row = measured_rows(cfg, rows, role, size).get(name)
    if not row:
        return f"{name}: unproven (no matching measurements){tag}"
    cost = row["cost_per_success"]
    price = ("cost unknown" if cost is None else "no successes yet" if cost == float("inf")
             else f"${cost:.2f} per success")
    return (f'{name} · {row["effort"] or "default"}: '
            f'{row["successes"]}/{row["n"]} first try, {price} · {row["status"]}{tag}')


def pick(cfg, led, role, pin=None, busy=(), size=None, burst_lines=None,
         account=DEFAULT_ACCOUNT, min_tier=0, accounts=None, candidate_order=None,
         exclude=(), explore=False, scorecard_rows=None, routing_mode=None,
         project=None, exclude_reason=None, allow_soft_quota=False, item=None):
    """First platform in routing order with headroom. -> (name|None, reasons).

    During an active burst (burst_lines from burst_status), build routing puts
    Claude first and Claude platforms use the burst soft/hard lines.

    During Claude's peak window (D22), a candidate whose `kind == "claude"` is
    skipped with the reason `peak hours until HH:MM (in Xh Ym) — mahler peak --off
    to override`, unless the item is pinned to it (`pin` is not None). Running
    Claude runs are unaffected — this only gates new starts.

    `accounts`, when given, routes across several accounts at once (DESIGN
    D26). Equal mode supplies their round-robin merge; priority mode supplies
    `candidate_order`, the project's exact cross-account route.

    `exclude` skips whole platform slots, same as `busy` — for DESIGN D11's
    "review by a different platform than the builder". A D33 synthetic
    model/effort variant cannot review another variant on its underlying
    builder slot. This applies even to a pinned platform, since a pinned
    reviewer identical to the builder would defeat the point.

    `project`, when given, also applies that project's own platform holds
    (`project_hold`), pins included.

    An item labelled `needs:gh-read` is eligible only on platforms declaring
    `reads_github = true`; pins do not bypass this gate.
    """
    role = route_role(role)
    reasons = []
    accts = list(accounts) if accounts is not None else [account]
    if pin and pin in cfg["platforms"]:
        if account_of(cfg["platforms"][pin]) not in accts:
            target = accts[0] if len(accts) == 1 else ", ".join(accts)
            reasons.append(f"{pin}: pinned, but it spends the "
                           f"{account_of(cfg['platforms'][pin])} account, not {target}")
        elif not is_enabled(cfg["platforms"][pin]):
            reasons.append(f"{pin}: {cfg['platforms'][pin].get('disabled_reason') or 'disabled'}")
    if not pin and candidate_order is None:
        routing_table = (cfg.get("accounts", {}).get(account, {}) if account != DEFAULT_ACCOUNT else cfg).get("routing", {})
        raw_order = expand_route(cfg, routing_table.get(role) or routing_table.get("build") or [])
        for name in raw_order:
            if name in cfg["platforms"] and not is_enabled(cfg["platforms"][name]) and account_of(cfg["platforms"][name]) in accts:
                disabled_reason = cfg["platforms"][name].get("disabled_reason") or "disabled"
                msg = f"{name}: {disabled_reason}"
                if msg not in reasons:
                    reasons.append(msg)
    peak_active, peak_until = peak_state(cfg, led)
    measured = (routing_mode or cfg.get("routing_mode", "list")) == "measured"
    # In measured mode burst promotion happens after ranking, including when
    # direct callers merge several account routes round-robin.
    route_burst = None if measured else burst_lines
    cand = (candidate_order if candidate_order is not None else
            candidates_for_accounts(cfg, role, accts, pin, route_burst)
            if accounts is not None else candidates(cfg, role, pin, route_burst, account))
    if not cand and not reasons:
        reasons.append(f"no {role} route within project accounts ({', '.join(accts)})")
    if not pin and measured:
        cand = measured_order(cfg, cand, scorecard_rows or [], role, size, burst_lines)
    if not pin:
        # D41: eligible Team API credits go before Claude subscriptions.
        cand = spend_credits_first(cfg, led, cand, project)
    # Recovery stays inside the original base slot and configured variant order.
    recovery = {}
    expanded = []
    for name in cand:
        expanded.append(name)
        for sibling in model_availability.recovery_candidates(cfg, led, name, role):
            recovery[sibling] = name
            expanded.append(sibling)
    cand = list(dict.fromkeys(expanded))
    excluded_slots = {platform_slot(cfg, name) for name in exclude}
    for name in cand:
        if name in busy or platform_slot(cfg, name) in excluded_slots:
            reasons.append(f"{name}: busy" if name in busy else f"{name}: excluded ({exclude_reason or 'same platform as the builder'})")
            continue
        pconf = cfg["platforms"][name]
        base = recovery.get(name)
        if base:
            group = pconf.get("quota_group", base)
            if any(platform_slot(cfg, b) == base or
                   cfg["platforms"].get(b, {}).get("quota_group", b) == group for b in busy):
                reasons.append(f"{name}: busy")
                continue
            state, detail = _quota_usage_state(led, base, cfg["platforms"][base])
            if state != "ok" or project_hold(led, project, base):
                reasons.append(f"{name}: base slot unavailable ({detail})")
                continue
        if github_read_blocked(pconf, item):
            reasons.append(f"{name}: item requires needs:gh-read but platform does not declare reads_github")
            continue
        if not is_enabled(pconf):
            reasons.append(f"{name}: {pconf.get('disabled_reason') or 'disabled'}")
            continue
        if pconf.get("approval") and name != pin:
            reasons.append(f"{name}: requires owner approval via a platform pin")
            continue
        if role in GH_WRITE_ROLES and not gh_writes(pconf):
            reasons.append(f"{name}: its runs have no GitHub write access (cannot edit issues for {role})")
            continue
        held = project_hold(led, project, name)
        if held:
            reasons.append(f"{name}: on hold for {project} until {held.astimezone():%H:%M} "
                           f"(in {fmt_countdown(held - led.now())}) (its login was refused here)")
            continue
        # Explicit tier floors apply to build, fix, review, sort and plan; pins retain their override.
        if min_tier and not pin and role in ("build", "fix", "review", "plan-check", "sort", "plan"):
            t = tier_of(pconf)
            if t < min_tier:
                reasons.append(f"{name}: tier {t} below escalation tier {min_tier}")
                continue
        # Sorters respect an explicit size's ceiling, even during exploration
        # (D21). Unlabelled items stay open; pins still override size limits.
        limit = pconf.get("max_size")
        if role == "sort" and size and limit and not pin and SIZES.get(size, 2) > SIZES[limit]:
            reasons.append(f"{name}: only takes size:{limit}")
            continue
        # min_size and the exploration allowance remain builder-only. Plan
        # and review are exempt: a reviewer need not be able to build the PR.
        if role not in ("sort", "plan", "review", "plan-check"):
            limit = pconf.get("max_size")
            if (limit and not pin and SIZES.get(size or "m", 2) >
                    SIZES[limit] + (1 if explore and not is_metered(led, name, pconf) else 0)):
                reasons.append(f"{name}: only takes size:{limit}")
                continue
            min_limit = pconf.get("min_size")
            if min_limit and not pin and SIZES.get(size or "m", 2) < SIZES[min_limit]:
                reasons.append(f"{name}: requires size:{min_limit}")
                continue
        if peak_active and pconf.get("kind") == "claude" and not pin:
            reasons.append(
                f"{name}: peak hours until {peak_until.astimezone():%H:%M} "
                f"(in {fmt_countdown(peak_until - led.now())}) "
                f"— mahler peak --off to override")
            continue
        claude_lines = burst_lines if pconf.get("kind") == "claude" else None
        state, detail = usage_state(led, name, pconf, burst_lines=claude_lines, role=role)
        if state == "ok":
            return name, reasons
        if state == "soft" and allow_soft_quota:
            usage = led.usage(name)
            held = _ts(usage.get(HOLD, {}).get("resets_at"))
            quota_state, _ = _quota_usage_state(led, name, pconf, claude_lines)
            if (quota_state == "soft" and not (held and held > led.now())
                    and not model_availability.blocked(led, name, pconf, role)
                    and not project_hold(led, project, name)
                    and not (cline_free.managed(pconf)
                             and (not cline_free.candidates(led, pconf)
                                  or cline_free.unusable_until(led)))):
                return name, reasons
        reasons.append(f"{name}: {state} ({detail})")
    return None, reasons


def _hold_active(led, name):
    hold = led.usage(name).get(HOLD)
    until = _ts(hold.get("resets_at")) if hold else None
    return bool(until and until > led.now())


def diagnose(cfg, led, pol, role, pin=None, busy=(), size=None, burst_lines=None,
             min_tier=0, exclude=()):
    """Read-only per-platform eligibility for one candidate (mahler#734).

    -> {platform: [code, ...]} over every configured platform; ["eligible"]
    when nothing blocks it, else every blocker that applies (they are not
    short-circuited like `pick`). Codes: disabled, unavailable, account, pin,
    route, excluded, slots_busy, tier, size, peak, quota, no_credit, hold,
    unknown (stale or unreadable usage — never counted as quota). It mirrors
    `pick`'s gates but never starts exploration, advances routing state or
    probes a platform.
    """
    accts = accounts_of(pol)
    route = set()
    if account_mode_of(pol) == "priority":
        route.update(candidates_for_priority(cfg, role, accts, pol.get("routing") or {}))
    else:
        route.update(candidates_for_accounts(cfg, role, accts))
    peak_active, _ = peak_state(cfg, led)
    excluded_slots = {platform_slot(cfg, name) for name in exclude}
    from . import platforms
    out = {}
    for name, pconf in cfg["platforms"].items():
        why = []
        if not is_enabled(pconf):
            why.append("disabled")
        else:
            try:
                if not platforms.available(pconf):
                    why.append("unavailable")
            except Exception:                              # noqa: BLE001 — diagnostic only
                why.append("unavailable")
        if account_of(pconf) not in accts:
            why.append("account")
        elif pin and name != pin:
            why.append("pin")
        elif name not in route and name != pin:
            why.append("route")
        if platform_slot(cfg, name) in excluded_slots:
            why.append("excluded")
        if role in GH_WRITE_ROLES and not gh_writes(pconf):
            why.append("no_gh_writes")
        if name in busy and "unavailable" not in why:
            why.append("slots_busy")
        is_pin = pin == name
        if min_tier and not is_pin and role in ("build", "fix", "review", "plan-check", "sort", "plan") and tier_of(pconf) < min_tier:
            why.append("tier")
        limit = pconf.get("max_size")
        rank = SIZES.get(size or "m", 2)
        if not is_pin:
            if pconf.get("approval"):
                why.append("approval")
            if role == "sort":
                if size and limit and SIZES.get(size, 2) > SIZES[limit]:
                    why.append("size")
            elif role not in ("plan", "review", "plan-check"):
                min_limit = pconf.get("min_size")
                if (limit and rank > SIZES[limit]) or (min_limit and rank < SIZES[min_limit]):
                    why.append("size")
            if peak_active and pconf.get("kind") == "claude":
                why.append("peak")
        claude_lines = burst_lines if pconf.get("kind") == "claude" else None
        state, _ = usage_state(led, name, pconf, burst_lines=claude_lines, role=role)
        if state == "no_credit":
            why.append("no_credit")
        elif model_availability.blocked(led, name, pconf, role) or project_hold(led, pol.get("name"), name):
            why.append("hold")
        elif state == "blocked":
            why.append("hold")
        elif state in ("soft", "hard"):
            why.append("hold" if _hold_active(led, name) else "quota")
        elif state == "stale":
            why.append("unknown")
        out[name] = why or ["eligible"]
    return out


def retry_roles_for(role):
    run_role = "sort" if role == "plan" else role
    return ("build", "fix") if run_role in ("build", "fix") else (run_role,)


def last_failed_platform(led, project, item, role):
    """Platform of the previous failed attempt for the same role, or None.

    When the previous attempt for the same role failed on platform P, P is
    excluded from the next attempt's candidates if another route can serve it,
    falling back to P only when nothing else can (mahler#1548).
    """
    if not item or not project:
        return None
    from .ledger import row_get
    number = row_get(item, "number")
    if not number:
        return None
    roles = retry_roles_for(role)
    if role in ("build", "fix"):
        from . import no_change
        claim = no_change.read(led, project, number)
        if claim.get("phase") == "rejected":
            refusals = claim.get("refusals") or []
            if refusals and refusals[-1].get("platform"):
                return refusals[-1]["platform"]
            run = led.run(claim["claim_run"]) if claim.get("claim_run") else None
            if run:
                return run["platform"]
    from .finalize import NO_ATTEMPT
    runs = led.q("SELECT * FROM runs WHERE project=? AND number=? AND role IN (" +
                 ",".join("?" for _ in roles) + ") ORDER BY id DESC LIMIT 5",
                 (project, number, *roles))
    for r in runs:
        if r["status"] != "ended":
            continue
        if r["stop_reason"] in NO_ATTEMPT:
            continue
        outcome = (r["outcome"] or "").split(" ", 1)[0].upper()
        if outcome in ("READY", "SPLIT", "DONE", "MERGED", "REVIEW-PASS", "REVIEW-FAIL", "WAITING"):
            continue
        return r["platform"]
    return None


def _pick_for_project(cfg, led, pol, role, pin=None, busy=(), size=None,
                      burst_lines=None, min_tier=0, exclude=(), scorecard_rows=None,
                      exclude_reason=None, allow_soft_quota=False, item=None):
    role = route_role(role)
    accts = accounts_of(pol)
    mode = account_mode_of(pol)
    measured = routing_mode(cfg, pol) == "measured"
    if measured:
        if mode == "priority":
            order = candidates_for_priority(cfg, role, accts, pol.get("routing") or {}, pin)
        elif mode == "equal":
            order = candidates_for_accounts(cfg, role, accts, pin)
        else:
            order = [n for account in accts
                     for n in candidates(cfg, role, pin, account=account, _credits=False)]
            if not pin:
                order = _with_credits(cfg, order, accts)
        return pick(cfg, led, role, pin, busy, size=size, burst_lines=burst_lines,
                    min_tier=min_tier, accounts=accts, candidate_order=order,
                    exclude=exclude, scorecard_rows=scorecard_rows, routing_mode="measured",
                    project=pol.get("name"), exclude_reason=exclude_reason,
                    allow_soft_quota=allow_soft_quota, item=item)
    if mode == "equal":
        return pick(cfg, led, role, pin, busy, size=size, burst_lines=burst_lines,
                    min_tier=min_tier, accounts=accts, exclude=exclude, routing_mode="list",
                    project=pol.get("name"), exclude_reason=exclude_reason,
                    allow_soft_quota=allow_soft_quota, item=item)
    if mode == "priority":
        order = candidates_for_priority(
            cfg, role, accts, pol.get("routing") or {}, pin, burst_lines)
        return pick(cfg, led, role, pin, busy, size=size, burst_lines=burst_lines,
                    min_tier=min_tier, accounts=accts, candidate_order=order, exclude=exclude,
                    routing_mode="list", project=pol.get("name"), exclude_reason=exclude_reason,
                    allow_soft_quota=allow_soft_quota, item=item)
    if len(accts) > 1 and not pin:
        # Account order is kept, but eligible work credits beat a personal Claude.
        order = _with_credits(
            cfg, [n for account in accts
                  for n in candidates(cfg, role, burst_lines=burst_lines,
                                      account=account, _credits=False)], accts)
        return pick(cfg, led, role, pin, busy, size=size, burst_lines=burst_lines,
                    min_tier=min_tier, accounts=accts, candidate_order=order,
                    exclude=exclude, routing_mode="list", project=pol.get("name"),
                    exclude_reason=exclude_reason, allow_soft_quota=allow_soft_quota,
                    item=item)
    reasons = []
    for account in accts:
        platform, why = pick(cfg, led, role, pin, busy, size=size, burst_lines=burst_lines,
                             account=account, min_tier=min_tier, exclude=exclude, routing_mode="list",
                             project=pol.get("name"), exclude_reason=exclude_reason,
                             allow_soft_quota=allow_soft_quota, item=item)
        reasons += why
        if platform:
            return platform, reasons
    return None, reasons


def repeated_zero_work_quota_platforms(led, project, item, role, threshold=3):
    """Platforms that ended `threshold` times in a row on this item with a
    quota/no_credit stop reason and zero work done."""
    if not item or not project or led is None:
        return set()
    from .ledger import row_get
    number = row_get(item, "number")
    if not number:
        return set()
    excluded = set()
    try:
        kv = json.loads(led.get_kv(f"zero_work_quota:{project}#{number}") or "{}")
    except (TypeError, ValueError):
        kv = {}
    if isinstance(kv, dict):
        excluded.update(p for p in (kv.get("excluded") or []) if isinstance(p, str))
    roles = retry_roles_for(role)
    runs = led.q(
        "SELECT platform, stop_reason, outcome, cost_usd, tokens_out "
        "FROM runs WHERE project=? AND number=? AND status='ended' AND role IN ("
        + ",".join("?" for _ in roles) + ") ORDER BY id DESC LIMIT ?",
        (project, number, *roles, threshold),
    )
    if len(runs) >= threshold:
        plats = {r["platform"] for r in runs}
        if len(plats) == 1 and all(
            r["stop_reason"] in ("quota", "no_credit")
            and (r["cost_usd"] or 0) <= 0
            and (r["tokens_out"] or 0) <= 0
            and (r["outcome"] or "").split(" ", 1)[0].upper()
            not in ("READY", "SPLIT", "DONE", "MERGED", "REVIEW-PASS", "REVIEW-FAIL", "DESIGNED")
            for r in runs
        ):
            excluded.update(plats)
    return excluded


def pick_for_project(cfg, led, pol, role, pin=None, busy=(), size=None,
                      burst_lines=None, min_tier=0, exclude=(), scorecard_rows=None,
                      *, item=None, exclude_reason=None, allow_soft_quota=False):
    """Route within a project's declared accounts (DESIGN D26).

    Default ("order"): tries each account in turn, spending the first with
    headroom — reasons pool across the misses. "equal": merges every
    account's candidates round-robin. "priority": follows the project's own
    routing table as one exact cross-account order.

    When ``item`` is provided and the previous attempt for the same role failed
    on platform P, P is excluded if another route can serve it, falling back to P
    only when nothing else can (mahler#1548). Items labelled `needs:gh-read`
    are restricted to platforms declaring `reads_github = true`.
    """
    from .ledger import row_get
    proj = (pol.get("name") if pol else None) or row_get(item, "project")
    loop_excluded = (repeated_zero_work_quota_platforms(led, proj, item, role)
                     if item is not None and led is not None else set())
    base_exclude = set(exclude) | {p for p in loop_excluded if p != pin}
    failed_p = last_failed_platform(led, proj, item, role) if item is not None and led is not None else None
    if (failed_p and failed_p != pin
            and platform_slot(cfg, failed_p) not in {platform_slot(cfg, x) for x in base_exclude}):
        platform, reasons = _pick_for_project(
            cfg, led, pol, role, pin=pin, busy=busy, size=size,
            burst_lines=burst_lines, min_tier=min_tier,
            exclude=base_exclude | {failed_p}, scorecard_rows=scorecard_rows,
            exclude_reason="previous attempt failed on this platform",
            allow_soft_quota=allow_soft_quota, item=item)
        if platform:
            return platform, reasons
    return _pick_for_project(
        cfg, led, pol, role, pin=pin, busy=busy, size=size,
        burst_lines=burst_lines, min_tier=min_tier, exclude=base_exclude,
        scorecard_rows=scorecard_rows, exclude_reason=exclude_reason,
        allow_soft_quota=allow_soft_quota, item=item)


def preferred_for_project(cfg, led, pol, role, preferred, pin=None, busy=(),
                          size=None, burst_lines=None, min_tier=0, exclude=(), *, item=None):
    """Check a preference through ordinary gates, without making it a pin.

    ``item`` applies its `needs:gh-read` gate, as in `pick`."""
    role = route_role(role)
    accts = accounts_of(pol)
    names = (candidates_for_priority(cfg, role, accts, pol.get("routing") or {}, pin, burst_lines)
             if account_mode_of(pol) == "priority" else
             candidates_for_accounts(cfg, role, accts, pin, burst_lines))
    if preferred not in names:
        return None
    return pick(cfg, led, role, pin, busy, size=size, burst_lines=burst_lines,
                min_tier=min_tier, accounts=accts, candidate_order=[preferred], exclude=exclude,
                project=pol.get("name"), item=item)[0]


def capacity_recovery(cfg, led, pol, role, pin=None, busy=(), size=None,
                      min_tier=0, exclude=(), burst_lines=None, *, item=None):
    """Return (eligible names, earliest recovery, safe routing retry time).

    Permanent eligibility matches review/fix routing. Unknown candidates must
    still be probed each tick even if another candidate has a known reset.
    All blocking windows on one platform must recover before it can run.
    ``item`` applies its `needs:gh-read` gate, pins included.
    """
    role = route_role(role)
    accts = accounts_of(pol)
    names = (candidates_for_priority(cfg, role, accts, pol.get("routing") or {}, pin)
             if account_mode_of(pol) == "priority" else
             candidates_for_accounts(cfg, role, accts, pin))
    excluded = {platform_slot(cfg, name) for name in exclude}
    eligible, recoveries = [], []
    now = led.now()
    peak, peak_until = peak_state(cfg, led)
    for name in names:
        pc = cfg["platforms"][name]
        rank = SIZES.get(size or "m", 2)
        if pc.get("approval") and name != pin:
            continue
        if platform_slot(cfg, name) in excluded:
            continue
        if github_read_blocked(pc, item):
            continue
        if not pin and role in ("review", "plan-check") and tier_of(pc) < min_tier:
            continue
        if not pin and role == "fix" and (tier_of(pc) < min_tier
                or rank < SIZES.get(pc.get("min_size"), 1)
                or rank > SIZES.get(pc.get("max_size"), 3)):
            continue
        if model_availability.blocked(led, name, pc, role):
            continue
        eligible.append(name)
        if name in busy:
            recoveries.append(None)
            continue
        usage = led.usage(name)
        hold = _ts(usage.pop(HOLD, {}).get("resets_at"))
        held = project_hold(led, pol.get("name"), name)
        if held and not (hold and hold > held):
            hold = held
        # Holds (including no-credit retries) are explicit retry promises,
        # independent of the freshness of quota samples beneath them.
        if hold and hold > now:
            recoveries.append(max(hold, peak_until) if peak and pc.get("kind") == "claude"
                              and not pin else hold)
            continue
        state, _ = usage_state(led, name, pc, burst_lines)
        if pc.get("api_credits"):
            from . import api_credits
            snap = api_credits.snapshot(led, name, pc)
            if snap["state"] == "no_credit":
                recoveries.append(parse(snap["spend_limit_until"]) if snap.get("spend_limit_until")
                                  else parse(snap["cycle_end"]))
                continue
            if snap["state"] == "hard":
                recoveries.append(parse(snap["cycle_end"]) if snap.get("remaining_usd", 0) <= 0 else None)
                continue
            if snap["state"] in ("ok", "soft"):
                recoveries.append(None)
                continue
        times = [peak_until] if peak and pc.get("kind") == "claude" and not pin else []
        quota = codex_quota(led, name, pc)
        if quota.get("blocked"):
            # Blocked accounts can expose nonstandard windows only in the
            # Codex metadata. Preserve their resets, but never infer recovery
            # from a stale reading or an unexplained account block.
            sampled = _ts(quota.get("sampled_at"))
            exhausted = [w for w in quota.get("windows", []) if w["used_pct"] >= 100]
            blocking = [w for w in quota.get("windows", [])
                        if w["used_pct"] >= effective_lines(
                            led, name, pc, w["window"], burst_lines)[0]]
            resets = [_ts(w.get("resets_at")) for w in blocking]
            if (sampled and now - sampled < timedelta(minutes=pc.get("stale_minutes", 15))
                    and exhausted and resets and all(t and t > now for t in resets)):
                recoveries.append(max(times + resets))
            else:
                recoveries.append(None)
            continue
        if state == "stale":
            recoveries.append(None)
            continue
        unknown = False
        for window, row in usage.items():
            soft, _ = effective_lines(led, name, pc, window, burst_lines)
            if row["used_pct"] < (soft if is_metered(led, name, pc) else 100):
                continue
            reset = _ts(row.get("resets_at"))
            if reset and reset > now:
                times.append(reset)
            elif state != "ok":
                unknown = True
        recoveries.append(None if unknown or not times else max(times))
    known = [t for t in recoveries if t is not None]
    recovery = min(known) if known else None
    retry = recovery if known and len(known) == len(recoveries) else None
    return eligible, recovery, retry


def busy_only_candidate(cfg, led, pol, role, pin=None, busy=(), size=None,
                        min_tier=0, exclude=(), burst_lines=None, *, item=None):
    """Return a normally-routable platform whose sole current blocker is occupancy.

    Re-running ordinary routing without occupancy preserves quota, account,
    hold, permission, pin, size/tier, availability and item-specific gates.
    """
    occupied = set(busy)
    if not occupied:
        return None
    platform, _ = pick_for_project(
        cfg, led, pol, role, pin=pin, busy=(), size=size,
        burst_lines=burst_lines, min_tier=min_tier, exclude=exclude, item=item)
    return platform if platform in occupied else None


def stale_candidates(cfg, led, pol, role, pin=None, busy=(), size=None,
                     min_tier=0, exclude=(), burst_lines=None, *, item=None):
    """Non-excluded candidates whose only blocker is an unknown (stale or
    missing) usage sample — the platforms a re-probe could unblock. Uses the
    same exclusion and eligibility gates as `capacity_recovery`, so an
    excluded builder slot is never widened in (D11), nor a platform that
    cannot serve a `needs:gh-read` ``item``."""
    role = route_role(role)
    accts = accounts_of(pol)
    names = (candidates_for_priority(cfg, role, accts, pol.get("routing") or {}, pin)
             if account_mode_of(pol) == "priority" else
             candidates_for_accounts(cfg, role, accts, pin))
    excluded = {platform_slot(cfg, name) for name in exclude}
    out = []
    for name in names:
        pc = cfg["platforms"][name]
        if (pc.get("approval") and name != pin) or platform_slot(cfg, name) in excluded:
            continue
        if github_read_blocked(pc, item):
            continue
        if not pin and role in ("review", "plan-check") and tier_of(pc) < min_tier:
            continue
        if model_availability.blocked(led, name, pc, role) or name in busy:
            continue
        if project_hold(led, pol.get("name"), name):
            continue
        if usage_state(led, name, pc, burst_lines)[0] == "stale":
            out.append(name)
    return out


def reason_groups(reasons):
    """Group router diagnostics by blocker, keeping each platform once."""
    groups = {}
    for reason in reasons:
        name, _, detail = reason.partition(": ")
        if detail == "busy":
            kind = "busy"
        elif detail.startswith(("only takes size:", "requires size:")):
            kind = "size"
        elif detail.startswith("tier "):
            kind = "tier"
        elif detail.startswith("peak hours"):
            kind = "peak"
        elif detail.startswith(("soft (", "hard (")):
            kind = "over"
        elif detail.startswith("stale ("):
            kind = "stale"
        elif "account" in detail:
            kind = "account"
        else:
            kind = "other"
        names = groups.setdefault(kind, [])
        if name not in names:
            names.append(name)
    return groups


def explore_for_project(cfg, led, pol, item, role, busy=(), size=None,
                        burst_lines=None, min_tier=0, scorecard_rows=None):
    """Choose the cheapest eligible unproven variant for D33 exploration."""
    from . import platforms, run_usage, scorecard
    from .ledger import row_get

    if (_needs_github_read(item)
            or not pol.get("explore", DEFAULT_ACCOUNT in accounts_of(pol))
            or row_get(item, "pin") or risk_min_tier(row_get(item, "title"))):
        return None
    share = scorecard.policy(cfg)["explore_share"].get(role, 0)
    project = item["project"]
    key = f"{project}#{item['number']}:{role}:{item['attempts']}"
    if int(hashlib.sha1(key.encode()).hexdigest(), 16) % 1000 >= share * 1000:
        return None

    # An exploration failure preserves attempts, so its deterministic hash is
    # unchanged. Force the immediate retry onto the normal route instead of
    # repeatedly exploring the same item. Build and fix share this guard because
    # failed fixes re-enter the ready queue as builds.
    run_role = "sort" if role == "plan" else role
    retry_roles = ("build", "fix") if run_role in ("build", "fix") else (run_role,)
    last = led.last_run(project, item["number"], roles=retry_roles)
    if last and last["explore"]:
        return None

    accts = accounts_of(pol)
    if account_mode_of(pol) == "priority":
        order = candidates_for_priority(cfg, role, accts, pol.get("routing") or {},
                                        burst_lines=burst_lines)
    elif account_mode_of(pol) == "equal":
        order = candidates_for_accounts(cfg, role, accts, burst_lines=burst_lines)
    else:
        order = [name for account in accts
                 for name in candidates(cfg, role, burst_lines=burst_lines, account=account)]

    # Proof does not exhaust a free slot. Paid exploration is permitted only
    # within the slot ordinary routing actually reaches, before filtering out
    # proven candidates.
    selected, _ = pick_for_project(
        cfg, led, pol, role, busy=busy, size=size, burst_lines=burst_lines,
        min_tier=min_tier, scorecard_rows=scorecard_rows, item=item)
    selected_slot = platform_slot(cfg, selected) if selected else None
    expanded = []
    for name in order:
        if (cost_class(cfg["platforms"][name]) == "paid"
                and platform_slot(cfg, name) != selected_slot):
            continue
        expanded.append(name)
        if cost_class(cfg["platforms"][name]) == "paid" and _is_claude(cfg, name):
            base = cfg["platforms"][name]
            bmodel = base.get("sort_model" if run_role == "sort" else "build_model")
            beffort = platforms.effort_value(base, run_role) or "default"
            for vname, vconf in cfg["platforms"].items():
                if vconf.get("slot") != name or vname in order:
                    continue
                vmodel = vconf.get("sort_model" if run_role == "sort" else "build_model")
                if (vmodel, platforms.effort_value(vconf, run_role) or "default") != (bmodel, beffort):
                    expanded.append(vname)
    order = list(dict.fromkeys(expanded))

    rows = scorecard.table(led, cfg) if scorecard_rows is None else scorecard_rows
    effective_size = size or "m"
    matching = [r for r in rows if r["role"] == role and r["size"] == effective_size]
    samples = [attempt for row in matching for attempt in row["attempts"]]
    # Before usage history exists, equal input/output estimates rank known
    # prices. Unpriced variants remain behind every priced variant.
    tokens = {}
    for kind in ("in", "cached", "out", "reasoning"):
        values = [attempt[f"tokens_{kind}"] for attempt in samples
                  if attempt[f"tokens_{kind}"] is not None]
        tokens[kind] = median(values) if values else (
            1e6 if kind in ("in", "out") else 0)

    choices = []
    for name in order:
        pconf = cfg["platforms"][name]
        model = pconf.get("sort_model" if run_role == "sort" else "build_model") or pconf.get("model")
        effort = platforms.effort_value(pconf, run_role) or "default"
        # Runtime accounting records the actual model, which can change on
        # every auto/free run. Proof belongs to the configured routing identity.
        # Legacy runs lack that snapshot: known auto streams pool their runtime
        # models; pinned models still require an exact historical match.
        dynamic = not model or model in {"auto", "kilo/kilo-auto/free"}
        resolved = sum(
            attempt["result"] in {"success", "failure"}
            and (attempt["configured_model"] == (model or "")
                 if attempt["configured_model"] is not None else
                 dynamic or attempt["model"] == model)
            for row in matching
            if row["platform"] == name and row["effort"] == effort
            for attempt in row["attempts"])
        if resolved >= scorecard.policy(cfg)["min_attempts"]:
            continue
        failed_p = last_failed_platform(led, project, item, role)
        if failed_p and platform_slot(cfg, name) == platform_slot(cfg, failed_p):
            continue
        candidate, _ = pick(cfg, led, role, busy=busy, size=size,
                            burst_lines=burst_lines, min_tier=min_tier,
                            accounts=accts, candidate_order=[name], explore=True,
                            project=project)
        if candidate:
            cost = run_usage.columns({"tokens": tokens}, {"model": model}, cfg)["cost_usd"]
            group = pconf.get("quota_group", name)
            weight = cfg.get("quota_groups", {}).get(group, {}).get("cost_weight", 1)
            choices.append(((COST_CLASS_RANK[cost_class(pconf)],
                             cost * weight if cost is not None else float("inf")), name))
    return min(choices, key=lambda choice: choice[0])[1] if choices else None


def lease_label(led, lease):
    """Plain description of item ownership, including local run details when known."""
    row = dict(lease)
    ref = f"{row['project']}#{row['number']}"
    holder = row["holder"]
    if holder == "conductor" or holder.endswith("/conductor"):
        item = led.item(row["project"], row["number"])
        pr = item["pr"] if item else None
        if pr:
            detail = f"conductor (watching PR #{pr})"
        else:
            from . import no_change
            detail = ("conductor (no-change claim)"
                      if item and no_change.read(led, row["project"], row["number"])
                      else "conductor (opening PR)")
    elif row.get("run_id") and (holder.startswith("run:") or "/" not in holder):
        run = led.run_for_lease(row)
        if run:
            minutes = max(0, int((led.now() - parse(run["started_at"])).total_seconds() // 60))
            detail = f"{run['platform']} {run['role']} run {run['id']}, {minutes}m"
        else:
            detail = f"{row.get('platform') or 'unknown platform'} auto run {row['run_id']}"
    else:
        detail = f"{row.get('kind', 'unknown')} {holder}"
        if row.get("platform"):
            detail += f" ({row['platform']})"
    return f"{ref} — {detail}"
