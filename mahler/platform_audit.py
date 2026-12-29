"""Periodic self-audit of Mahler's own platform tier/capability assumptions
(mahler#206) — distinct from a managed project's D20 maintenance passes: this
audits `config.py`'s own tier/max_size/min_size judgment calls and each
platform's DESIGN.md "verified" annotation, not a managed project's codebase.

It reuses D20's cadence/threshold checkpoint machinery (`Ledger.maintenance_due`,
`last_filed_at` + `merged_since`) instead of inventing a second scheduler, and
files its finding the same way a maintenance pass does: as an issue for a
human (or a future pass) to act on. It never changes `config.py` itself —
tier ordering is a judgment call, not a mechanical recalibration like time
estimates (mahler#59).
"""

import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timedelta

from . import cline_free, config, model_availability, platforms, router
from .gh import GHError

TITLE = "Platform Tier/Capability Assumptions Audit"

# A "verified ... 2026-09-13"-shaped mention anywhere within a short window of
# text is read as that window's evidence date. DESIGN.md is prose, not a table
# Mahler owns mechanically, so this is an approximate signal for a human
# reviewer, not a precise citation.
VERIFIED_RE = re.compile(r"verified[^.\n]{0,120}?(\d{4}-\d{2}-\d{2})", re.IGNORECASE)

# Prose names DESIGN.md uses for each platform config key — they don't match
# 1:1, so an alias list is needed to associate a "verified" mention with the
# platform it's about.
PLATFORM_ALIASES = {
    "claude-low": ["claude code", "claude-low", "haiku"],
    "claude": ["claude code"],
    "claude-opus": ["claude code", "claude-opus"],
    "agy-claude": ["antigravity: claude", "agy-claude"],
    "agy-gemini": ["antigravity: gemini", "agy-gemini"],
    "agy-argon": ["antigravity: gemini 4 argon", "agy-argon"],
    "cline-free": ["cline"],
    "kilo": ["kilo"],
    "kiro": ["kiro cli", "kiro"],
    "vibe": ["mistral vibe", "vibe cli", "mistral-vibe"],
    "copilot": ["copilot cli", "copilot"],
    "copilot-high": ["copilot-high"],
    "codex-low": ["codex cli", "codex-low", "gpt-5.6-luna"],
    "codex": ["codex cli", "codex"],
    "codex-high": ["codex-high"],
    "claude-api": ["claude-api", "team api credits"],
}


def _design_md_text():
    path = os.path.join(config.REPO_ROOT, "DESIGN.md")
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def verified_dates(text):
    """{platform: latest 'verified YYYY-MM-DD' date found near an alias}."""
    lower = text.lower()
    out = {}
    for platform, aliases in PLATFORM_ALIASES.items():
        best = None
        for alias in aliases:
            start = 0
            while True:
                idx = lower.find(alias, start)
                if idx == -1:
                    break
                window = text[max(0, idx - 150):idx + 700]
                m = VERIFIED_RE.search(window)
                if m and (best is None or m.group(1) > best):
                    best = m.group(1)
                start = idx + len(alias)
        if best:
            out[platform] = best
    return out


def _age_days(date_str, now):
    return (now.date() - datetime.fromisoformat(date_str).date()).days


def _root_platform(cfg, name):
    """Walk `slot` (D33) then `from` (D25) provenance to its root.
    A variant copies its owner's `from`, so `slot` must take precedence.
    Returns the
    root platform's name for a platform that is actually derived through a
    valid acyclic chain, or `None` if the platform isn't derived, or the
    chain cycles or names an unknown base. Never mutates `cfg` or raises."""
    plats = cfg.get("platforms", {})
    seen = {name}
    current = name
    while True:
        pconf = plats.get(current)
        if pconf is None:
            return None
        base = pconf.get("slot") or pconf.get("from")
        if not base:
            return current if current != name else None
        if base in seen or base not in plats:
            return None
        seen.add(base)
        current = base


def stale_report(cfg, dates, now, stale_days):
    """One row per enabled platform: (name, date_or_None, age_or_None, stale).
    A variant (`slot`, D33) or derived platform (`from`, D25) with no own annotation
    inherits its root base's date, since that date is evidence about the CLI
    and model it shares (mahler#227)."""
    rows = []
    for name, pconf in cfg["platforms"].items():
        if not pconf.get("enabled", True):
            continue
        date = dates.get(name)
        if date is None:
            root = _root_platform(cfg, name)
            if root:
                date = dates.get(root)
        age = _age_days(date, now) if date else None
        stale = date is None or age >= stale_days
        rows.append((name, date, age, stale))
    return sorted(rows, key=lambda r: (r[3] is False, r[0]))


def _pct(n, d):
    return round(100.0 * n / d, 1) if d else None


def size_gate(pconf):
    """Item sizes admitted by the router's ordinary builder size bounds."""
    minimum = pconf.get("min_size")
    maximum = pconf.get("max_size")
    return {size for size, rank in router.SIZES.items()
            if (not minimum or rank >= router.SIZES[minimum])
            and (not maximum or rank <= router.SIZES[maximum])}


def _slot_models(cfg):
    """Every model a slot or variant pins, per platform name.

    Issue #421 (D33): the audit proposes new models as candidates, so it needs
    to know what's already pinned. A `kind: claude` slot pins `sort_model`
    and/or `build_model`; every other kind pins `model`. Synthetic variants
    (expanded by `config.expand_variants`) carry `slot`, so they're skipped —
    a variant's model is already covered by its slot's entry.
    """
    out = {}
    for name, pconf in cfg.get("platforms", {}).items():
        if "slot" in pconf:
            continue
        models = set()
        if pconf.get("kind") == "claude":
            for key in ("sort_model", "build_model"):
                if pconf.get(key):
                    models.add(pconf[key])
        elif pconf.get("model"):
            models.add(pconf["model"])
        if models:
            out[name] = models
    return out


def _pinned_models(cfg):
    """The union of every model any slot or variant pins."""
    pinned = set()
    for models in _slot_models(cfg).values():
        pinned |= models
    return pinned


def _unpriced_pinned(cfg, prices):
    """Pinned models missing from `[prices]` — candidates for a price entry.

    A model is "unpriced" only when it's pinned AND has no price row; runs
    under it that reported no CLI cost are then priced as unknown by the
    scorecard (never zero), which is the signal the audit surfaces.
    """
    return sorted(m for m in _pinned_models(cfg) if m not in prices)


def model_candidates(cfg, led, pol, prices=None, cli_models=None):
    """The audit's "Model candidates" section (mahler#421, D33).

    Three candidate lists, all read-only — the audit never edits config:

    1. **unpinned models**: models seen in `runs.model` that no slot or
       variant pins. A model appears in a run because the CLI chose it (an
       alias resolved, or a slot's pin was overridden at dispatch), so these
       are models the operator should consider pinning explicitly.
    2. **unpriced pins**: pinned models missing from `[prices]`, when their
       runs carry no CLI-reported cost. Without a price row the scorecard
       treats their cost as unknown, which is a real gap in the one currency
       that compares free and paid pools.
    3. **dominated variants**: variants the scorecard marks dominated —
       costlier and less successful than another proven variant of the same
       role and size. Candidates to retire.

    `cli_models` is the optional zero-cost model list from a CLI (point 3 of
    the plan); it adds models no slot offers. It is None unless the operator
    opts in via `platform_audit.model_list_cli`, so the audit never spends
    quota on a survey nobody asked for.
    """
    since = led.now() - timedelta(days=pol.get("candidate_window_days", 180))
    try:
        seen = led.platform_models(since=since)
    except (AttributeError, TypeError):
        # A test ledger (or a future one without this method) must not break
        # the audit — candidates simply have no run-model data to read.
        seen = {}
    if not isinstance(seen, dict):
        seen = {}
    seen = {k: set(v) if isinstance(v, (list, set, tuple)) else set()
            for k, v in seen.items()}
    try:
        cli_priced = led.models_with_cli_cost(since=since)
    except (AttributeError, TypeError):
        cli_priced = set()
    if not isinstance(cli_priced, (set, list, tuple)):
        cli_priced = set()
    cli_priced = set(cli_priced)
    pinned = _pinned_models(cfg)
    prices = prices if prices is not None else cfg.get("prices", {})

    unpinned = sorted({m for models in seen.values() for m in models} - pinned)

    unpriced = [m for m in _unpriced_pinned(cfg, prices)
                if any(m in models for models in seen.values())
                and m not in cli_priced]

    dominated = []
    try:
        from . import scorecard
        rows = scorecard.table(led, cfg)
        for row in rows:
            if row["dominated"]:
                dominated.append((row["platform"], row["model"], row["effort"],
                                  row["role"], row["size"]))
    except Exception:
        dominated = []

    extra = sorted((cli_models or set()) - pinned - set(unpinned))

    return {"unpinned": unpinned, "unpriced": unpriced,
            "dominated": dominated, "extra": extra}


def _sizes_text(sizes):
    return "+".join(sorted(sizes, key=router.SIZES.get)) or "none"


def _outcome_counts(stats):
    """Shared started-run denominator for configured and historical names."""
    runs = stats.get("runs", 0)
    return (runs, _pct(stats.get("done", 0), runs),
            _pct(stats.get("needs_you", 0), runs), stats.get("not_started", 0))


def outcome_report(cfg, outcomes, escalations):
    """One row per enabled platform, ordered by declared tier (`router.tier_of`):
    (name, tier, runs, done_pct, needs_you_pct, escalated_from, sizes, by_size, not_started)."""
    rows = []
    for name, pconf in cfg["platforms"].items():
        if not pconf.get("enabled", True):
            continue
        stats = outcomes.get(name, {})
        runs, done_pct, needs_you_pct, not_started = _outcome_counts(stats)
        rows.append((name, router.tier_of(pconf), runs, done_pct, needs_you_pct,
                     escalations.get(name, 0), size_gate(pconf),
                     stats.get("by_size", {}), not_started))
    return sorted(rows, key=lambda r: (r[1], r[0]))


def tier_inversions(rows, min_runs=3, margin=15.0):
    """Flag a lower-tier platform whose done-rate beats a higher-tier one by
    at least `margin` points, both with at least `min_runs` observed runs —
    with overlapping size gates. This is a mechanical signal, not a conclusion:
    the finding still needs a human judgment call (mahler#206 proposal item 3)."""
    found = []
    for lo in rows:
        for hi in rows:
            if hi[1] > lo[1]:
                common_sizes = lo[6] & hi[6]
                if not common_sizes:
                    continue
                lo_runs = sum(lo[7].get(sz, {}).get("runs", 0) for sz in common_sizes)
                hi_runs = sum(hi[7].get(sz, {}).get("runs", 0) for sz in common_sizes)
                if lo_runs >= min_runs and hi_runs >= min_runs:
                    lo_done = sum(lo[7].get(sz, {}).get("done", 0) for sz in common_sizes)
                    hi_done = sum(hi[7].get(sz, {}).get("done", 0) for sz in common_sizes)
                    lo_pct = round(100.0 * lo_done / lo_runs, 1) if lo_runs else 0.0
                    hi_pct = round(100.0 * hi_done / hi_runs, 1) if hi_runs else 0.0
                    if lo_pct - hi_pct >= margin:
                        found.append((lo[0], lo[1], lo_pct, hi[0], hi[1], hi_pct))
    return found


def build_body(cfg, led, pol):
    now = led.now()
    dates = verified_dates(_design_md_text())
    stale_days = pol["stale_verified_days"]
    stale_rows = stale_report(cfg, dates, now, stale_days)
    since = now - timedelta(days=180)
    outcomes = led.platform_outcomes(since=since)
    escalations = led.platform_escalations(since=since)
    out_rows = outcome_report(cfg, outcomes, escalations)
    min_runs = pol["inversion_min_runs"]
    inversions = tier_inversions(out_rows, min_runs=min_runs,
                                margin=pol["inversion_margin_pct"])
    by_name = {row[0]: row for row in out_rows}

    lines = [
        "Periodic self-audit of `config.py`'s platform tier/capability assumptions "
        "(mahler#206) — mechanical data only, no tier/size change applied. Tier "
        "ordering stays a judgment call for whoever picks this up.",
        "",
        f"## DESIGN.md verified-date staleness (flag threshold: {stale_days} days)",
        "",
        "| Platform | Last verified mention | Age (days) | Flag |",
        "|---|---|---|---|",
    ]
    for name, date, age, stale in stale_rows:
        flag = "**STALE**" if stale and date else ("**NO ANNOTATION FOUND**" if stale else "ok")
        root = _root_platform(cfg, name) if date and dates.get(name) is None else None
        platform_cell = f"`{name}` (via `{root}`)" if root else name
        lines.append(f"| {platform_cell} | {date or '—'} | "
                     f"{age if age is not None else '—'} | {flag} |")

    lines += [
        "",
        "## Observed ledger outcomes (build/fix runs, last 180 days; done-rate over runs "
        "that actually started; launch failures and unclaimed runs counted separately)",
        "",
        "| Platform | Tier | Runs started | Didn't start | Done % | Needs-you % | Escalated away from (count) | Sizes |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, tier, runs, done_pct, needs_you_pct, esc, sizes, by_size, not_started in out_rows:
        lines.append(f"| {name} | {tier} | {runs} | {not_started} | "
                     f"{done_pct if done_pct is not None else '—'} | "
                     f"{needs_you_pct if needs_you_pct is not None else '—'} | {esc} | {_sizes_text(sizes)} |")

    orphaned = sorted(outcomes.keys() - by_name.keys())
    if orphaned:
        lines += [
            "", "## Outcomes under names no longer configured", "",
            "These runs belong to renamed, removed, or disabled slots. If a slot was "
            "renamed, its evidence belongs to its successor; attribution is a human "
            "judgment call. The audit does not fold this history into configured "
            "slots or tier comparisons.",
            "",
            "| Platform | Runs started | Didn't start | Done % | Needs-you % |",
            "|---|---|---|---|---|",
        ]
        for name in orphaned:
            runs, done_pct, needs_you_pct, not_started = _outcome_counts(outcomes[name])
            lines.append(f"| {name} | {runs} | {not_started} | "
                         f"{done_pct if done_pct is not None else '—'} | "
                         f"{needs_you_pct if needs_you_pct is not None else '—'} |")
    else:
        lines += ["", "Outcomes under names no longer configured: None found."]

    lines += ["", "## Possible tier inconsistencies"]
    if inversions:
        lines.append("")
        for lo_name, lo_tier, lo_pct, hi_name, hi_tier, hi_pct in inversions:
            lo, hi = by_name[lo_name], by_name[hi_name]
            lines.append(f"- `{lo_name}` (tier {lo_tier}, sizes {_sizes_text(lo[6])}, "
                         f"{lo_pct}% of {lo[2]} runs) outperforms "
                         f"`{hi_name}` (tier {hi_tier}, sizes {_sizes_text(hi[6])}, "
                         f"{hi_pct}% of {hi[2]} runs) by "
                         f"{round(lo_pct - hi_pct, 1)} points — worth a look.")
    else:
        lines.append(f"None found (comparisons require overlapping size gates and at least "
                     f"{min_runs} runs on both sides, with a done-rate gap of at least "
                     f"{pol['inversion_margin_pct']} points).")

    catalog = agy_catalog(pol)
    cli_models = _optional_cli_models(cfg, pol, catalog)
    cand = model_candidates(cfg, led, pol, cli_models=cli_models)
    lines += ["", "## Model candidates (mahler#421, D33)", "",
              "Read-only: the audit proposes, it never edits config. Slot and "
              "variant pins come from `config._slot_models` in `config.py`; "
              "models seen in `runs.model` come from the ledger; dominated comes "
              "from the scorecard. Newer isn't assumed better — a candidate "
              "replaces a pin only when the numbers say so.",
              ""]
    if cand["unpinned"]:
        lines += ["", "### Models seen in runs that no slot or variant pins", ""]
        lines.append("These appeared in `runs.model` because the CLI chose them — an "
                     "alias resolved, or a slot's pin was overridden at dispatch. "
                     "Consider pinning them explicitly if they're wanted:")
        lines.append("")
        lines.append("| Model |")
        lines.append("|---|")
        for m in cand["unpinned"]:
            lines.append(f"| `{m}` |")
    else:
        lines.append("Unpinned models seen in runs: none.")

    if cand["unpriced"]:
        lines += ["", "### Pinned models with no `[prices]` entry (unpriced)", ""]
        lines.append("Their runs carry no CLI-reported cost, so the scorecard treats "
                     "their cost as unknown — a gap in the one currency that "
                     "compares free and paid pools. Add a price row or accept the "
                     "gap:")
        lines.append("")
        lines.append("| Model |")
        lines.append("|---|")
        for m in cand["unpriced"]:
            lines.append(f"| `{m}` |")
    else:
        lines.append("Unpriced pinned models: none.")

    if cand["dominated"]:
        lines += ["", "### Variants the scorecard marks dominated", ""]
        lines.append("Costlier and less successful than another proven variant of the "
                     "same role and size. Candidates to retire:")
        lines.append("")
        lines.append("| Platform | Model | Effort | Role | Size |")
        lines.append("|---|---|---|---|---|")
        for platform, model, effort, role, size in cand["dominated"]:
            lines.append(f"| `{platform}` | `{model}` | `{effort or 'default'}` | "
                         f"`{role}` | `{size or '—'}` |")
    else:
        lines.append("Dominated variants: none.")

    if cand["extra"]:
        lines += ["", "### Models a CLI offers that no slot pins", ""]
        lines.append("Listed only when `platform_audit.model_list_cli` is enabled and "
                     "the CLI offered a zero-cost, non-interactive model list. Off by "
                     "default: the audit never spends quota on a survey nobody asked "
                     "for.")
        lines.append("")
        lines.append("| Model |")
        lines.append("|---|")
        for m in cand["extra"]:
            lines.append(f"| `{m}` |")
    elif pol.get("model_list_cli"):
        lines.append("CLI model list: none offered, or the CLI was skipped.")

    lines += _availability_lines(cfg, led, pol, catalog)

    return "\n".join(lines)


AGY_PROBE_TIMEOUT = 30
AGY_PROBE_MAX_BYTES = 256 * 1024
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")


def parse_agy_models(text):
    """`agy models` output -> set of canonical IDs (first tab-separated field).

    Lines without a tab (the "Fetching ..." banner) are ignored. Returns an
    empty set when nothing parses, which the caller treats as unknown — never
    as a catalog that supports nothing.
    """
    ids = set()
    for line in (text or "").splitlines():
        if "\t" not in line:
            continue
        model = line.split("\t", 1)[0].strip()
        if _MODEL_ID_RE.match(model):
            ids.add(model)
    return ids


class ProbeOutputTooLarge(Exception):
    """A probed process wrote more than the allowed bytes to a stream."""


def bounded_run(cmd, timeout, max_bytes, **kw):
    """subprocess.run lookalike that caps stdout and stderr at `max_bytes` each.

    Output goes to temp files (never into memory) that are polled while the
    process runs; the process is killed on overflow (ProbeOutputTooLarge) or
    timeout (subprocess.TimeoutExpired). Returns a CompletedProcess with at
    most max_bytes of text per stream.
    """
    with tempfile.TemporaryFile() as fo, tempfile.TemporaryFile() as fe:
        proc = subprocess.Popen(cmd, stdout=fo, stderr=fe, **kw)
        deadline = time.monotonic() + timeout
        try:
            while True:
                if (os.fstat(fo.fileno()).st_size > max_bytes
                        or os.fstat(fe.fileno()).st_size > max_bytes):
                    raise ProbeOutputTooLarge()
                if proc.poll() is not None:
                    break
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                time.sleep(0.02)
            if (os.fstat(fo.fileno()).st_size > max_bytes
                    or os.fstat(fe.fileno()).st_size > max_bytes):
                raise ProbeOutputTooLarge()
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        fo.seek(0)
        out = fo.read(max_bytes).decode("utf-8", "replace")
        fe.seek(0)
        err = fe.read(max_bytes).decode("utf-8", "replace")
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def agy_catalog(pol, run=None, exe=None):
    """Bounded, noninteractive `agy models` probe for the personal agy login.

    Returns {"status": "off"|"ok"|"unknown"|"skipped", "models": set,
    "context": "personal", "detail": str}. Only "ok" with a nonempty catalog
    can establish availability; every failure is "unknown" with a reason.
    """
    result = {"status": "off", "models": set(), "context": config.DEFAULT_ACCOUNT,
              "detail": "model_list_cli is off"}
    if not pol.get("model_list_cli"):
        return result
    exe = exe or platforms.agy_exe()
    run = run or (lambda cmd, **k: bounded_run(
        cmd, k.pop("timeout"), AGY_PROBE_MAX_BYTES, **k))
    if not exe:
        return dict(result, status="skipped", detail="agy executable not found")
    try:
        r = run([exe, "models"], timeout=AGY_PROBE_TIMEOUT, cwd=platforms.HOME,
                stdin=subprocess.DEVNULL)
    except ProbeOutputTooLarge:
        return dict(result, status="unknown", detail="`agy models` output exceeded the size limit")
    except subprocess.TimeoutExpired:
        return dict(result, status="unknown",
                    detail=f"`agy models` timed out after {AGY_PROBE_TIMEOUT}s")
    except (subprocess.SubprocessError, OSError) as e:
        return dict(result, status="unknown", detail=f"`agy models` failed to run: {type(e).__name__}")
    if r.returncode != 0:
        return dict(result, status="unknown", detail=f"`agy models` exited {r.returncode}")
    out = r.stdout or ""
    if len(out) > AGY_PROBE_MAX_BYTES:
        return dict(result, status="unknown", detail="`agy models` output exceeded the size limit")
    models = parse_agy_models(out)
    if not models:
        return dict(result, status="unknown", detail="`agy models` output was empty or malformed")
    return dict(result, status="ok", models=models, detail="ok")


def _optional_cli_models(cfg, pol, catalog=None):
    """Point 3 of the plan: a CLI's zero-cost, non-interactive model list.

    Returns a set of model IDs, or None when the audit shouldn't ask or the
    probe didn't yield a catalog. The audit never calls a CLI unless the
    operator opts in; failures degrade to "unknown" in the issue body.
    """
    catalog = catalog if catalog is not None else agy_catalog(pol)
    return catalog["models"] if catalog["status"] == "ok" else None


def agy_pins(cfg):
    """Enabled agy slot and expanded-variant pins: [(platform, model, account)]."""
    out = []
    for name, pconf in sorted(cfg.get("platforms", {}).items()):
        if pconf.get("kind") != "agy" or pconf.get("enabled") is False:
            continue
        if pconf.get("model"):
            out.append((name, pconf["model"], config.account_of(pconf)))
    return out


def missing_pins(cfg, catalog):
    """Compare agy pins with a probed catalog.

    Returns (missing, skipped): `missing` is [(platform, model, evidence)] for
    personal-context pins absent from a successful nonempty catalog; `skipped`
    is [(platform, model, reason)] for pins that can't be judged. With no
    successful catalog nothing is flagged missing.
    """
    missing, skipped = [], []
    if catalog["status"] != "ok" or not catalog["models"]:
        return missing, skipped
    for name, model, account in agy_pins(cfg):
        if account != catalog["context"]:
            skipped.append((name, model, f"account context `{account}` unsupported"))
        elif model not in catalog["models"]:
            missing.append((name, model, f"`agy models` ({catalog['context']} login)"))
    return missing, skipped


def codex_variant_pins(cfg):
    """Codex variant platforms: [(name, model, account, slot)]."""
    out = []
    for name, pconf in sorted(cfg.get("platforms", {}).items()):
        if pconf.get("kind") != "codex":
            continue
        if pconf.get("slot"):
            out.append((name, pconf.get("model") or "", config.account_of(pconf), pconf["slot"]))
    return out


def codex_missing_variants(cfg):
    """Compare Codex variants against each login's models_cache.json.

    Returns skipped: [(platform, model, reason)].
    """
    skipped = []
    account_caches = {}
    for name, model, account, slot in codex_variant_pins(cfg):
        if account not in account_caches:
            account_caches[account] = platforms.codex_offered_models(account=account, cfg=cfg)
        offered = account_caches[account]
        if offered is not None:
            if model and model not in offered:
                skipped.append((name, model, f"model not in login's models_cache.json ({account})"))
    return skipped


def current_rejections(cfg, led):
    """Rejected-model records whose fingerprint still matches current config."""
    found = []
    for name, pconf in sorted(cfg.get("platforms", {}).items()):
        if pconf.get("enabled") is False:
            continue
        try:
            record = model_availability.blocked(led, name, pconf, migrate=False)
        except Exception:
            record = None
        if record:
            found.append((name, record))
    return found


def _availability_lines(cfg, led, pol, catalog):
    lines = ["", "### Configured models flagged by availability evidence", ""]
    rejections = current_rejections(cfg, led)
    missing, skipped = missing_pins(cfg, catalog)
    skipped.extend(codex_missing_variants(cfg))
    for pconf in cfg.get("platforms", {}).values():
        if pconf.get("enabled") is not False and cline_free.managed(pconf):
            cline_free.refresh(cfg, led, pconf)        # probe the list; failure keeps the cache
    unfree = [(name, model) for name, pconf in sorted(cfg.get("platforms", {}).items())
              if pconf.get("enabled") is not False and cline_free.managed(pconf)
              for model in cline_free.flagged(led, pconf)]
    for name, model in unfree:
        missing.append((name, model, "Cline's published free list (recommended-models)"))
    if rejections:
        lines += ["| Platform | Configured ID | Evidence source |", "|---|---|---|"]
        for name, rec in rejections:
            effort = f", effort `{rec.get('effort')}`" if rec.get("effort") else ""
            lines.append(f"| `{name}` | `{rec.get('model') or 'default'}` | "
                         f"CLI rejected this selection{effort} (rejection record) |")
    if missing:
        if not rejections:
            lines += ["| Platform | Configured ID | Evidence source |", "|---|---|---|"]
        for name, model, evidence in missing:
            lines.append(f"| `{name}` | `{model}` | absent from {evidence} |")
    if not rejections and not missing:
        lines.append("Missing or rejected configured models: none found.")
    status = catalog["status"]
    if status == "off":
        lines.append("")
        lines.append("agy catalog check: off (`platform_audit.model_list_cli` not enabled); "
                     "only rejection records were consulted.")
    elif status != "ok":
        lines.append("")
        lines.append(f"agy catalog check: **{status}** — {catalog['detail']}. "
                     "No pin was judged unsupported on absent evidence.")
    for name, model, reason in skipped:
        lines.append(f"- skipped `{name}` (`{model}`): {reason}")
    return lines


def _has_open_pass(led, project):
    """D20 discipline (mahler#204): at most one pass in flight per project,
    across every pass kind — including this one."""
    for it in led.items(project):
        if it["state"] == "done":
            continue
        labels = json.loads(it["labels"] or "[]")
        if any(l.startswith("pass:") for l in labels):
            return True
        if (it["title"] or "").strip().lower() == TITLE.strip().lower():
            return True
    return False


def queue(ctx, projects):
    """File the due platform-tier/capability self-audit as an issue, deduped
    and cadenced the same way a D20 maintenance pass is."""
    led = ctx.led
    pol = config.platform_audit_policy(ctx.cfg)
    if not pol["enabled"]:
        return
    project = pol["project"]
    if project not in {p["name"] for p in projects}:
        return
    if project in ctx.passes_filed or _has_open_pass(led, project):
        return
    if not led.maintenance_due(project, config.PLATFORM_AUDIT_PASS, policy=pol):
        return

    label = f"pass:{config.PLATFORM_AUDIT_PASS}"
    body = build_body(ctx.cfg, led, pol)
    ctx.say(f"{project}: queuing {config.PLATFORM_AUDIT_PASS} pass")
    if ctx.dry_run:
        ctx.passes_filed.add(project)
        return
    try:
        ctx.gh(project).ensure_pass_label(config.PLATFORM_AUDIT_PASS)
        ctx.gh(project).create_issue(TITLE, body, ["type:chore", "size:s", "p2", label])
        ctx.passes_filed.add(project)
        led.reset_maintenance(project, config.PLATFORM_AUDIT_PASS)
    except GHError as e:
        ctx.say(f"{project}: failed to file {config.PLATFORM_AUDIT_PASS} pass — {e}")
