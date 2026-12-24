"""Quota readings: what each platform has left, and the burst window (D21–D23).

Usage is recorded from two places — a run's own log as it finishes, and the
periodic probe below — so both live here rather than in the tick that calls
them.
"""

import os
import json
import tempfile
from datetime import timedelta

from . import config, notify, platforms, presence, router
from .ledger import iso, parse


def quota_peers(cfg, platform):
    """Platforms that draw on the same login and quota as `platform` (D21, D25)."""
    source = cfg["platforms"].get(platform, {})
    group = source.get("quota_group", platform)
    account = config.account_of(source)
    return [p for p, pc in cfg["platforms"].items()
            if pc.get("quota_group", p) == group and config.account_of(pc) == account]


def _recent_warmup_fire(cfg, led, group, within=timedelta(hours=2)):
    """True when a warm-up nudge fired on `group` recently: its own small turn
    raises usage, which must never be mistaken for human use (mahler#536)."""
    for t in cfg.get("warmup", {}).get("targets", []):
        if group_of_target(cfg, t) != group:
            continue
        last = parse(led.get_kv(f"warmup:{t['name']}:last"))
        if last and led.now() - last < within:
            return True
    return False


def group_of_target(cfg, target):
    pc = cfg["platforms"].get(target["platform"], {})
    return pc.get("quota_group", target["platform"])


def note_human_rise(cfg, led, platform, pct=None):
    """A 5h usage rise (or a ≥90% reading) on `platform`'s login with no live
    Mahler run means Mike is using the account elsewhere. Sets the quota
    group's `human:` flag and emits the `human-use` / `human-out` events the
    warm-up relearn learns from (mahler#536) — per group only, never let a
    personal reading flag a work group (D25)."""
    group = cfg["platforms"].get(platform, {}).get("quota_group", platform)
    peers = quota_peers(cfg, platform)
    if any(r["platform"] in peers for r in led.active_runs()):
        return
    if _recent_warmup_fire(cfg, led, group):
        return
    led.set_kv(f"human:{group}", iso(led.now()))
    led.event("human-use", detail=group)
    if pct is not None and pct >= 90:
        led.event("human-out", detail=group)


def record_claude_usage(ctx, samples, backoff_until=None, check_human=False,
                         platform="claude"):
    """Record usage across the platforms that share `platform`'s Claude login.

    When check_human is True (the periodic probe path, not a run's own log), a
    5h usage increase with no live Claude run is treated as human use of the
    account elsewhere (Claude app on phone, the web UI, another session) and
    sets a quota-group flag that suppresses that login's D23 burst.
    """
    peers = quota_peers(ctx.cfg, platform)
    group = ctx.cfg["platforms"].get(platform, {}).get("quota_group", platform)
    for pname in peers:
        if isinstance(samples, platforms.ClaudeUsage):
            # banked reset grants (mahler#1598, D35); never the grant ids
            ctx.led.set_kv(f"claude:quota:{pname}", json.dumps({
                "reset_credits": samples.metadata.get("reset_credits", 0),
                "credit_expiries": samples.metadata.get("credit_expiries", []),
                "sampled_at": iso(ctx.led.now())}))
        prev_5h = ctx.led.usage(pname).get("5h", {}).get("used_pct")
        for w, pct, resets in samples:
            if check_human and w == "5h" and prev_5h is not None and pct > prev_5h:
                note_human_rise(ctx.cfg, ctx.led, pname, pct)
            ctx.led.record_usage(pname, w, pct, resets)
        if backoff_until:
            pconf = ctx.cfg["platforms"][pname]
            for w in pconf.get("windows", router.WINDOWS):
                ctx.led.record_usage(pname, w, 100.0, backoff_until)


def _usage_needs_refresh(led, name, pconf):
    """True when usage data is stale or approaching stale — needs a refresh.

    A metered platform needs refresh when:
    - usage_state reports 'stale', or
    - any window's sample age exceeds stale_minutes - 3 (proactive), or
    - for claude platforms, oauth_usage hasn't been checked in >5 minutes.
    """
    if not pconf.get("metered", True):
        return False
    if pconf.get("kind") == "copilot":
        checked = parse(led.get_kv(f"copilot:no-quota:{name}"))
        if checked:
            return led.now() - checked >= timedelta(minutes=pconf.get("stale_minutes", 15))
    if led.get_kv(f"auth:signed_out:{name}"):
        return True      # cheap auth re-check, so a fresh login is noticed (#2054)
    state, _ = router.usage_state(led, name, pconf)
    if state == "stale":
        return True
    stale_after = timedelta(minutes=pconf.get("stale_minutes", 15))
    proactive_threshold = stale_after - timedelta(minutes=3)
    now = led.now()
    usage = led.usage(name)
    for w in router.target_windows(led, name, pconf):
        u = usage.get(w)
        if u is None:
            continue
        sampled = parse(u.get("sampled_at"))
        if sampled and now - sampled > proactive_threshold:
            return True
    if pconf.get("kind") == "claude":
        oauth_last = parse(led.get_kv(f"probe:oauth:{name}"))
        if not oauth_last or now - oauth_last > timedelta(minutes=5):
            return True
    return False


def claude_oauth_source(cfg, pconf):
    """Where a Claude platform's login keeps its OAuth token (D25): this
    machine's own login is Claude Code's default keychain entry; another
    account's is whatever its config names, or the credentials file in its
    CLAUDE_CONFIG_DIR. None when there's nothing to read (use the probe)."""
    account = config.account_of(pconf)
    if account == config.DEFAULT_ACCOUNT:
        return {"keychain_service": "Claude Code-credentials"}
    acct = cfg.get("accounts", {}).get(account) or {}
    creds = acct.get("claude_credentials_file")
    if not creds and (acct.get("env") or {}).get("CLAUDE_CONFIG_DIR"):
        guess = os.path.join(os.path.expanduser(acct["env"]["CLAUDE_CONFIG_DIR"]),
                             ".credentials.json")
        creds = guess if os.path.exists(guess) else None
    if creds:
        return {"keychain_service": None, "credentials_file": os.path.expanduser(creds)}
    if acct.get("claude_keychain_service"):
        return {"keychain_service": acct["claude_keychain_service"]}
    return None


def _has_own_github_login(cfg, account):
    env = (cfg.get("accounts", {}).get(account) or {}).get("env") or {}
    return any(k in env for k in ("GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN"))


def codex_env(cfg, account):
    """The environment for reading or spending one Codex login (D25), or None
    when that login has no usable CLI home or auth. Personal means the default
    login, not whichever CODEX_HOME the calling agent inherited; API billing
    keys never reach a subscription read."""
    own_env = (cfg.get("accounts", {}).get(account) or {}).get("env") or {}
    if account != config.DEFAULT_ACCOUNT and not own_env.get("CODEX_HOME"):
        return None
    try:
        env = dict(config.run_env(cfg, account) or os.environ)
    except ValueError:
        return None
    home = os.path.expanduser(str(own_env.get("CODEX_HOME") or "~/.codex"))
    env["CODEX_HOME"] = home
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY"):
        env.pop(key, None)
    if not os.path.isfile(os.path.join(home, "auth.json")):
        return None
    return env


def signed_out_peers(cfg, name):
    return [p for p in quota_peers(cfg, name)]


def note_auth(cfg, led, name, kind, account, signed_out, fix):
    """Record/clear the signed-out state for a login and alert once per
    sign-out (mahler#2054). Cleared when the login recovers."""
    peers = signed_out_peers(cfg, name)
    notified = f"notified:signed-out:{kind}:{account}"
    if not signed_out:
        for peer in peers:
            led.set_kv(f"auth:signed_out:{peer}", "")
        led.set_kv(notified, "")
        return
    for peer in peers:
        led.set_kv(f"auth:signed_out:{peer}", led.get_kv(f"auth:signed_out:{peer}") or iso(led.now()))
    if not led.get_kv(notified):
        notify.send(cfg, f"{kind.title()} login signed out ({account})",
                    f"{name} ({account}) has no usable {kind} login, so it has no usage "
                    f"reading and Mahler treats it as full. Fix: {fix}",
                    priority="high", tags="warning")
        led.set_kv(notified, iso(led.now()))


def _claude_fix(cfg, account):
    d = ((cfg.get("accounts", {}).get(account) or {}).get("env") or {}).get("CLAUDE_CONFIG_DIR")
    return (f"run `CLAUDE_CONFIG_DIR={d} claude`" if d else "run `claude`") + ", then `/login`"


def _codex_fix(cfg, account):
    d = ((cfg.get("accounts", {}).get(account) or {}).get("env") or {}).get("CODEX_HOME")
    return f"run `CODEX_HOME={d} codex login`" if d else "run `codex login`"


def _clear_codex_alert(led, account):
    for key in (f"codex:unsupported-shape:{account}",
                f"codex:unsupported-shape:first:{account}",
                f"codex:unsupported-shape:shape:{account}",
                f"codex:unsupported-shape:last:{account}",
                f"notified:codex-unsupported:{account}"):
        led.set_kv(key, "")


def refresh_codex(cfg, led, name, force=False):
    """One bounded probe per login, including failures; never fall back accounts."""
    pc = cfg["platforms"][name]
    if not pc.get("metered", True):
        return
    last = parse(led.get_kv(f"probe:{name}"))
    if not force and last and led.now() - last < timedelta(minutes=pc.get("stale_minutes", 15)):
        return
    account = config.account_of(pc)
    alert_key = f"codex:unsupported-shape:{account}"
    env = codex_env(cfg, account)
    own_env = (cfg.get("accounts", {}).get(account) or {}).get("env") or {}
    if env is None and (account == config.DEFAULT_ACCOUNT or own_env.get("CODEX_HOME")):
        home = os.path.expanduser(str(own_env.get("CODEX_HOME") or "~/.codex"))
        note_auth(cfg, led, name, "codex", account,
                  platforms.codex_auth_status(home) == "signed_out", _codex_fix(cfg, account))
    elif env is not None and env.get("CODEX_HOME"):
        signed_out = platforms.codex_auth_status(env["CODEX_HOME"]) == "signed_out"
        note_auth(cfg, led, name, "codex", account, signed_out, _codex_fix(cfg, account))
        if signed_out:
            return
    if env is None:
        return
    samples = platforms.probe_codex(env=env)
    prev_5h = led.usage(name).get("5h", {}).get("used_pct")
    for peer in quota_peers(cfg, name):
        peer_pc = cfg["platforms"][peer]
        if config.account_of(peer_pc) != account or not peer_pc.get("metered", True):
            continue
        led.set_kv(f"probe:{peer}", iso(led.now()))
        if isinstance(samples, platforms.CodexUsage):
            led.set_kv(f"codex:quota:{peer}", json.dumps({
                **samples.metadata, "sampled_at": iso(led.now())}))
        for w, pct, resets in samples:
            led.record_usage(peer, w, pct, resets)
    if not isinstance(samples, platforms.CodexUsage):
        _clear_codex_alert(led, account)
        return
    raw_windows = samples.metadata.get("windows", [])
    if router.is_supported_codex_shape(raw_windows):
        _clear_codex_alert(led, account)
    else:
        shape_label = ", ".join(w["window"] for w in raw_windows) if raw_windows else "none"
        # one record: first/last sighting, shape, and when the alert was sent
        try:
            state = json.loads(led.get_kv(alert_key) or "{}")
        except ValueError:
            state = {}
        if not state:
            # carry over an in-flight condition recorded under the old four keys
            legacy = {"first": f"codex:unsupported-shape:first:{account}",
                      "shape": f"codex:unsupported-shape:shape:{account}",
                      "last": f"codex:unsupported-shape:last:{account}",
                      "notified": f"notified:codex-unsupported:{account}"}
            state = {k: v for k, key in legacy.items() if (v := led.get_kv(key))}
            for key in legacy.values():
                led.set_kv(key, "")
        if not isinstance(state, dict):
            state = {}
        last_probe_time = parse(state.get("last"))
        max_gap = timedelta(minutes=pc.get("stale_minutes", 15) * 5)
        if state.get("shape") != shape_label or (last_probe_time and led.now() - last_probe_time > max_gap):
            state = {"first": iso(led.now()), "shape": shape_label}
        first_time = parse(state.get("first"))
        if first_time is None:
            first_time = led.now()
            state.update(first=iso(first_time), shape=shape_label)
        state["last"] = iso(led.now())
        if led.now() - first_time >= timedelta(hours=4) and not state.get("notified"):
            notify.send(cfg, f"Codex ({account}) unsupported quota shape: {shape_label}",
                        f"Codex platform {name} ({account}) reported unsupported quota shape '{shape_label}' continuously for 4 hours.",
                        priority="high", tags="warning")
            state["notified"] = iso(led.now())
        led.set_kv(alert_key, json.dumps(state))
    if isinstance(samples, platforms.CodexUsage):
        new_5h = next((pct for w, pct, _ in samples if w == "5h"), None)
        if prev_5h is not None and new_5h is not None and new_5h > prev_5h:
            note_human_rise(cfg, led, name, new_5h)
        is_exhausted = bool(samples.metadata.get("blocked") or any(pct >= 100.0 for _, pct, _ in samples))
        notified_key = f"notified:codex-exhausted:{account}"
        if is_exhausted:
            if not led.get_kv(notified_key):
                credits = samples.metadata.get("reset_credits")
                if credits:
                    msg = (f"Codex ({account}) reached 100% quota ({credits} reset credit"
                           f"{'s' if credits != 1 else ''} available). Hit reset in ChatGPT to refresh.")
                elif credits == 0:
                    msg = f"Codex ({account}) reached 100% quota (no reset credits remaining)."
                else:
                    msg = f"Codex ({account}) reached 100% quota."
                notify.send(cfg, f"Codex ({account}) quota exhausted", msg,
                            priority="high", tags="warning,hourglass")
                led.set_kv(notified_key, iso(led.now()))
        else:
            if led.get_kv(notified_key):
                led.set_kv(notified_key, "")


def refresh_agy(cfg, led, accounts, wanted):
    """Check each active account at most every 15 minutes, or when quota is stale."""
    for account in sorted(accounts):
        names = [name for name, pc in cfg["platforms"].items()
                 if pc.get("kind") == "agy" and config.is_enabled(pc)
                 and config.account_of(pc) == account]
        if not names:
            continue
        last = parse(led.get_kv(f"agy:contract:checked:{account}"))
        stale = any(name in wanted and router.usage_state(
            led, name, cfg["platforms"][name])[0] == "stale" for name in names)
        if last and led.now() - last < timedelta(minutes=15) and not stale:
            continue
        # Agy's only established login is the machine's personal one (D25).
        # An arbitrary account env does not prove a separate agy login exists.
        if account != config.DEFAULT_ACCOUNT:
            pools = platforms.AgyUsage()
        else:
            pools = platforms.probe_agy(env=config.run_env(cfg, account))
        led.set_kv(f"agy:contract:checked:{account}", iso(led.now()))
        status = getattr(pools, "status", "unavailable")
        if status == "ok":
            expected = {cfg["platforms"][name].get("pool") for name in names}
            if any(not pool or {w for w, _, _ in pools.get(pool, [])} != {"5h", "weekly"}
                   for pool in expected):
                status = "drift"
        led.set_kv(f"agy:contract:status:{account}", status)
        alert_key = f"notified:agy-contract:{account}"
        if status == "drift" and not led.get_kv(alert_key):
            notify.send(cfg, f"Antigravity ({account}) quota contract drift",
                        "Antigravity usage output no longer matches the expected quota contract.",
                        priority="high", tags="warning")
            led.set_kv(alert_key, iso(led.now()))
        elif status == "ok" and led.get_kv(alert_key):
            led.set_kv(alert_key, "")
        # A failed contract cannot safely refresh routing with partial readings.
        # Plain dictionaries remain supported for existing probe mocks.
        if status == "ok" or not isinstance(pools, platforms.AgyUsage):
            for name in names:
                pc = cfg["platforms"][name]
                prev_5h = led.usage(name).get("5h", {}).get("used_pct")
                for w, pct, resets in pools.get(pc.get("pool"), []):
                    if w == "5h" and prev_5h is not None and pct > prev_5h:
                        note_human_rise(cfg, led, name, pct)
                    led.record_usage(name, w, pct, resets)


def note_quota_contract(cfg, led, service, account, status, counted):
    """Record one scheduled Claude or Kiro read and alert on the second
    consecutive 'drift' (mahler#2347). 'ok' clears the count and the latch;
    'unavailable' leaves both. `counted` holds the logins whose drift this pass
    already counted: platforms sharing a login are one read, not several. The
    alert names the service and account only, never reply content."""
    led.set_kv(f"{service}:contract:status:{account}", status)
    count_key = f"{service}:contract:drifts:{account}"
    alert_key = f"notified:{service}-contract:{account}"
    if status == "ok":
        led.set_kv(count_key, "")
        led.set_kv(alert_key, "")
    elif status == "drift" and (service, account) not in counted:
        counted.add((service, account))
        drifts = int(led.get_kv(count_key) or 0) + 1
        led.set_kv(count_key, str(drifts))
        if drifts >= 2 and not led.get_kv(alert_key):
            notify.send(cfg, f"{service.title()} ({account}) quota contract drift",
                        f"{service.title()} usage output for account {account} no longer "
                        "matches the expected quota contract.",
                        priority="high", tags="warning")
            led.set_kv(alert_key, iso(led.now()))


def refresh_usage(ctx, projects):
    led, cfg = ctx.led, ctx.cfg
    # D41: Team API credit pools — key checks, cached org spend, expiry
    # warnings. Exception-safe per pool; costs nothing when none is enabled.
    from . import api_credits
    api_credits.refresh(ctx)
    wanted = set()
    for p in projects:
        queued = led.items(p["name"], ["inbox", "ready", "verifying"])
        if queued:
            # a pinned platform may sit in no route (metered opt-in, e.g. kiro);
            # without a probe its usage stays stale and the router skips it (#708)
            accounts = config.accounts_of(p)
            wanted |= {pin for it in queued if (pin := it["pin"]) in cfg["platforms"]
                       and config.account_of(cfg["platforms"][pin]) in accounts}
            for account in accounts:
                routing = router.routing_for(cfg, account)
                wanted |= {n for role in ("sort", "build", "plan", "review") for n in routing.get(role, [])}
            if config.account_mode_of(p) == "priority":
                for role, route in (p.get("routing") or {}).items():
                    if isinstance(route, (list, tuple)):
                        wanted |= {n for n in config.expand_route(cfg, route)
                                   if n in cfg["platforms"]
                                   and config.account_of(cfg["platforms"][n]) in accounts}
    wanted |= {r["platform"] for r in led.active_runs()}
    # A review wait that recorded stale candidates (ship._review_wait_followup)
    # re-probes exactly those platforms; each kind's own probe throttle still applies.
    for p in projects:
        for it in led.items(p["name"], ["verifying"]):
            try:
                wait = json.loads(led.get_kv(f"review-wait:{p['name']}#{it['number']}") or "{}")
            except ValueError:
                continue
            if isinstance(wait, dict) and isinstance(wait.get("stale"), list):
                wanted |= {n for n in wait["stale"] if isinstance(n, str)}
    wanted = {n for n in wanted if n in cfg["platforms"]}
    accounts = {account for p in projects for account in config.accounts_of(p)}
    accounts.update(config.account_of(cfg["platforms"][n]) for n in wanted)
    refresh_agy(cfg, led, accounts, wanted)
    # A copilot probe without an account's own GitHub login reads this
    # machine's own login, so it only ever feeds its own platforms (D25).
    own = {n for n, pc in cfg["platforms"].items()
           if config.account_of(pc) == config.DEFAULT_ACCOUNT}
    refresh_cline_holds(cfg, led)
    drift_counted = set()
    for name in wanted:
        pconf = cfg["platforms"][name]
        account = config.account_of(pconf)
        if not _usage_needs_refresh(led, name, pconf):
            continue
        if pconf.get("kind") == "codex":
            refresh_codex(cfg, led, name)
            continue
        if pconf.get("kind") == "copilot":
            if name not in own and not _has_own_github_login(cfg, account):
                continue
            last = parse(led.get_kv(f"probe:{name}"))
            if last and led.now() - last < timedelta(minutes=pconf.get("stale_minutes", 15)):
                continue
            # Fan the one AI-credits reading out to every platform sharing this
            # account's Copilot quota_group (e.g. copilot-high) — same account,
            # same credits, one `gh api` call — mirroring record_claude_usage's
            # peer fan-out below.
            samples = platforms.probe_copilot(pconf.get("monthly_cap_credits", 1500),
                                              env=config.run_env(cfg, account))
            for peer in quota_peers(cfg, name):
                if not cfg["platforms"][peer].get("metered", True):
                    continue
                no_quota = isinstance(samples, platforms.CopilotNoQuota)
                led.set_kv(f"copilot:no-quota:{peer}", iso(led.now()) if no_quota else "")
                if no_quota and led.get_kv(f"probe:{peer}"):
                    led.set_kv(f"probe:{peer}", "")
                for w, pct, resets in samples:
                    led.record_usage(peer, w, pct, resets)
                if samples:
                    led.set_kv(f"probe:{peer}", iso(led.now()))
            continue
        if pconf.get("kind") == "kiro":
            # kiro-cli reads its own login from the macOS keychain, so only
            # this machine's own account can be probed (D25).
            if name not in own:
                continue
            last = parse(led.get_kv(f"probe:{name}"))
            if last and led.now() - last < timedelta(minutes=pconf.get("stale_minutes", 15)):
                continue
            samples = platforms.probe_kiro(env=config.run_env(cfg, account))
            note_quota_contract(cfg, led, "kiro", account,
                                getattr(samples, "status", "unavailable"), drift_counted)
            for peer in quota_peers(cfg, name):
                if not cfg["platforms"][peer].get("metered", True):
                    continue
                for w, pct, resets in samples:
                    led.record_usage(peer, w, pct, resets)
                if samples:
                    led.set_kv(f"probe:{peer}", iso(led.now()))
            continue
        if pconf.get("kind") != "claude":
            continue
        if account != config.DEFAULT_ACCOUNT:
            acct = cfg.get("accounts", {}).get(account)
            if acct is None:
                raise ValueError(f"account {account!r} is not defined under [accounts]")
            claude_config_dir = (acct.get("env") or {}).get("CLAUDE_CONFIG_DIR")
            if not str(claude_config_dir or "").strip():
                continue
        # D22: during the peak window, keep the zero-token OAuth reading and skip
        # the lean Claude probe (`probe_claude`, which costs tokens) — the window
        # is a headroom rule, not a quota rule, so a stale reading is still "over
        # the line" and Claude simply won't start.
        peak_active, _ = router.peak_state(cfg, led)
        source = claude_oauth_source(cfg, pconf)
        if source:
            auth = platforms.claude_oauth_status(**source)
            if auth != "unavailable":
                note_auth(cfg, led, name, "claude", account, auth == "signed_out",
                          _claude_fix(cfg, account))
        free = platforms.oauth_usage(**source) if source else []   # zero tokens
        note_quota_contract(cfg, led, "claude", account,
                            getattr(free, "status", "unavailable"), drift_counted)
        if free:
            # A successful usage response proves that this login is usable even
            # when the separate keychain read was transiently unavailable.
            # Clear both the routing block and its notification latch so a
            # later real sign-out can alert again.
            note_auth(cfg, led, name, "claude", account, False,
                      _claude_fix(cfg, account))
            record_claude_usage(ctx, free, check_human=True, platform=name)
            # The reading covers the whole login, so its other names skip theirs.
            for cname in quota_peers(cfg, name):
                led.set_kv(f"probe:oauth:{cname}", iso(led.now()))
            continue
        if peak_active:
            continue
        last = parse(led.get_kv(f"probe:{name}"))
        if last and led.now() - last < timedelta(minutes=pconf.get("stale_minutes", 15)):
            continue
        probed = platforms.probe_claude(env=config.run_env(cfg, account))
        if probed:
            record_claude_usage(ctx, probed, check_human=True, platform=name)
            for cname in quota_peers(cfg, name):
                led.set_kv(f"probe:{cname}", iso(led.now()))


def compute_burst(ctx, projects):
    """D23 burst lines for Claude routing (cached per tick).

    In the last lead-time before a window resets, Claude's reserve expires
    unused, so burst lines (default 90%/97%) let Claude build first with higher
    headroom. Suppressed while you're actively using Claude: the 5h-usage-rise
    flag set by record_claude_usage during the probe, or recent Claude Code
    transcript activity in a managed project. Returns the cached value on
    repeated calls within one tick. Logs the burst state once per tick.
    """
    if ctx.burst_lines is not None:
        return ctx.burst_lines
    lines = router.all_bursts(ctx.cfg, ctx.led)
    suppressed = []
    if lines and ctx.hot_hold:
        for group in list(lines):
            quiet = timedelta(minutes=router.burst_config_for(ctx.cfg, group).get(
                "human_quiet_minutes", 20))
            flag = router._ts(ctx.led.get_kv(f"human:{group}"))
            if flag and ctx.led.now() - flag < quiet:
                suppressed.append(f"{group}: 5h usage rose with no live Claude run")
                del lines[group]
        for group in presence.human_claude_groups(ctx.cfg, projects):
            if group in lines:
                suppressed.append(f"{group}: Claude in use (recent transcript activity)")
                del lines[group]
        lines = lines or None
    if suppressed:
        ctx.say(f"D23: burst window open — deferring ({'; '.join(suppressed)})")
    if lines:
        kind = router.burst_kind(lines)
        scope = "5h and weekly" if kind == "weekly" else "5h only"
        ctx.say(f"D23: {kind} burst active — Claude builds first, lines 90/97 (scope: {scope})")
    ctx.burst_lines = lines
    return lines


def discussion_capacity(cfg, led):
    """Operator turns may spend the reserve, but never unknown/exhausted quota.

    Read-only: returns (platform_name, samples), or (None, None). It records
    nothing; call record_discussion_probe_usage to fan the samples out.
    No build route, burst policy, API credits or build-run statistics participate.
    """
    import math
    candidates = [(name, pc) for name, pc in cfg['platforms'].items()
                  if pc.get('kind') == 'claude' and config.account_of(pc) == config.DEFAULT_ACCOUNT
                  and not pc.get('api_credits') and config.is_enabled(pc)]
    if not candidates:
        return None, None
    name, pc = candidates[0]
    try:
        samples = platforms.oauth_usage(**claude_oauth_source(cfg, pc))
    except Exception:
        return None, None
    by_window = {w: (pct, reset) for w, pct, reset in samples}
    for window in ('5h', 'weekly'):
        pct, reset = by_window.get(window, (None, None))
        try:
            resets = parse(reset) if reset else None
        except (ValueError, TypeError):
            return None, None
        if (not isinstance(pct, (int, float)) or not math.isfinite(pct)
                or not 0 <= pct < 100 or not resets or resets <= led.now()):
            return None, None
    return name, samples


def record_discussion_probe_usage(ctx, samples, platform):
    """Explicitly record a discussion OAuth probe for every quota peer of `platform`."""
    record_claude_usage(ctx, samples, check_human=False, platform=platform)


def record_discussion_usage(cfg, led, platform, turn_id):
    """Operator activity suppresses autonomous reserve bursts, even during a build."""
    group = cfg['platforms'][platform].get('quota_group', platform)
    led.set_kv(f'human:{group}', iso(led.now()))
    led.event('human-use', detail=group)
    led.event('discussion-usage', detail={'turn_id': turn_id, 'platform': platform,
                                         'usage_kind': 'operator'})


def refresh_cline_holds(cfg, led, force=False):
    """Probe each Cline, Copilot or Kilo platform held for a login failure (mahler#1485, #1506); lift
    the hold only when the probe shows the login works. A failed or unclear
    probe leaves it. Throttled per platform unless forced."""
    from . import holds
    for name, pconf in cfg["platforms"].items():
        if pconf.get("kind") not in ("cline", "copilot", "kilo") or led.get_kv(f"hold_reason:{name}") != "auth":
            continue
        last = parse(led.get_kv(f"probe:{name}"))
        if not force and last and led.now() - last < timedelta(minutes=pconf.get("stale_minutes", 60)):
            continue
        led.set_kv(f"probe:{name}", iso(led.now()))
        account = config.account_of(pconf)
        if pconf.get("kind") == "copilot" and account == config.DEFAULT_ACCOUNT:
            # Match App-backed runs: ambient gh credentials must not make a
            # missing Copilot login look healthy and prematurely lift the hold.
            base_env = {k: v for k, v in os.environ.items()
                        if k not in config.CREDENTIAL_VARS}
            env = config.run_env(cfg, account, base=base_env) or base_env
            # App-backed runs also drop GitHub identity vars the account env
            # sets (runner.run_env, keep_copilot_login), so a configured
            # GH_TOKEN must not authenticate the probe either (#1514).
            for var in config.GH_IDENTITY_VARS:
                env.pop(var, None)
            with tempfile.TemporaryDirectory(prefix="mahler-copilot-probe-") as gh_dir:
                env["GH_CONFIG_DIR"] = gh_dir
                probe = platforms.probe_copilot_login(env)
        else:
            env = config.run_env(cfg, account)
            probe = (platforms.probe_copilot_login(env) if pconf.get("kind") == "copilot"
                     else platforms.probe_kilo(pconf, env=env) if pconf.get("kind") == "kilo"
                     else platforms.probe_cline(pconf, env=env))
        if probe is True:
            holds.clear(cfg, led, name, by="probe")
