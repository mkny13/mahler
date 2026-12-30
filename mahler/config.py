"""Paths and configuration.

Global config lives at ~/.mahler/config.toml and is overlaid on DEFAULTS, so a
config file only needs to name what it changes. Nothing is managed unless a
[projects.<name>] entry says enabled = true — the same load-bearing opt-in as
dispatch (DESIGN D2).
"""

import copy
import contextvars
import logging
import math
import os
import re
import tempfile
import tomllib
from datetime import date, datetime, time, timezone
from contextlib import contextmanager
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import api_credits

HOME = os.path.expanduser("~")
STATE = os.environ.get("MAHLER_HOME", os.path.join(HOME, ".mahler"))
CONFIG_PATH = os.path.join(STATE, "config.toml")
DB_PATH = os.path.join(STATE, "mahler.db")
# `[storage] runs_dir` overrides this via apply_storage(); MAHLER_RUNS_DIR
# reaches agents and their hooks (runner.launch).
DEFAULT_RUNS_DIR = os.path.join(STATE, "runs")
RUNS_DIR = os.environ.get("MAHLER_RUNS_DIR") or DEFAULT_RUNS_DIR
WORKTREES = os.path.join(STATE, "worktrees")
ATTACHMENTS_DIR = os.path.join(STATE, "attachments")
LOCK_PATH = os.path.join(STATE, "tick.lock")
TRELLO_POLL_LOCK_PATH = os.path.join(STATE, "trello-poll.lock")
OUTBOX_LOCK_PATH = os.path.join(STATE, "outbox.lock")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAHLER_BIN = os.path.join(REPO_ROOT, "bin", "mahler")

SETTING_TIMERS = (
    "settle_minutes", "max_attempts", "verify_timeout_minutes", "capacity_wait_max_hours", "wait_escalate_hours",
    "run_timeout_minutes", "progress_timeout_minutes", "startup_timeout_minutes",
    "auto_lease_minutes", "interactive_lease_minutes", "hot_hold_minutes",
    "yield_grace_seconds",
)
SETTING_ROLES = ("sort", "plan", "build", "plan-check")
PLATFORM_KINDS = ("agent-sdk", "agy", "claude", "cline", "codex", "copilot", "kilo", "kiro", "vibe")
HOST_MAX_CONCURRENT_CEILING = 6


def ensure_private_dir(path, mode=0o700):
    """Create `path` (and missing parents) user-only (issue #75, following
    backup.py's pattern: dirs 0700, files 0600). os.makedirs' `mode` is masked
    by the process umask — fine for newly created dirs at 0o700, but a
    directory that already exists keeps its old, possibly loose mode, so every
    level from STATE down is chmod'ed explicitly afterwards. Paths outside
    STATE (e.g. a custom worktree_root) get their leaf tightened only —
    ancestors there are not ours to chmod."""
    os.makedirs(path, mode=mode, exist_ok=True)
    state = os.path.abspath(STATE)
    p = os.path.abspath(path)
    while True:
        try:
            os.chmod(p, mode)
        except OSError:
            pass
        if p == state or not p.startswith(state + os.sep):
            break
        p = os.path.dirname(p)

MAINTENANCE_PASSES = ("security", "health", "drift", "tests", "token-economy", "guidance",
                      "backlog", "bugs", "docs", "gate-coverage", "escapes", "lessons")
DEFAULT_MAINTENANCE = {
    "enabled": True,
    "cadence_days": 30,
    "merged_threshold": 20,
    "cooldown_days": 14,
    "max_in_flight": 1,
    "passes": list(MAINTENANCE_PASSES),
}

# Periodic self-audit of Mahler's own platform tier/capability assumptions
# (mahler#206) — distinct from the per-managed-project D20 passes above: this
# is about mahler/config.py's own tier/max_size/min_size judgment calls and
# each platform's DESIGN.md "verified" annotation, not a managed project's
# codebase. It reuses D20's checkpoint machinery (`Ledger.maintenance_due`,
# keyed on `project`'s own merged-PR throughput) rather than a second
# scheduler, so it shares the same cadence/threshold shape, but it is its own
# pass — not one of the built-ins in a project's `maintenance.passes` list.
PLATFORM_AUDIT_PASS = "platform-audit"
DEFAULT_PLATFORM_AUDIT = {
    "enabled": True,
    "project": "mahler",        # whose merged-PR throughput anchors the checkpoint
    "cadence_days": 30,
    "merged_threshold": 20,
    "cooldown_days": 14,
    "stale_verified_days": 90,  # DESIGN.md "verified" date older than this is flagged
    # Gate tier comparisons by samples on each side and done-rate gap in points.
    "inversion_min_runs": 10,
    "inversion_margin_pct": 15.0,
    # Issue #421 (D33): model candidates. `model_list_cli` lets the audit ask
    # a CLI for its model list (point 3 of the plan). On by default since
    # mahler#1706: the only such probe is `agy models`, which costs no quota
    # and is bounded (#1018), and leaving it off let a retired agy pin
    # (gemini-3.1-pro-high) and the Gemini 4 catalog go unnoticed.
    "model_list_cli": True,
    "candidate_window_days": 180,  # runs newer than this back the candidates
}

# D39: global cross-project proposals, separate from per-project maintenance.
# These identifiers are durable deduplication keys, not configurable pass names.
PRACTICES_AUDIT_PASS = "practices-audit"
PRACTICES_AUDIT_CHECKS = (
    "ci-tests", "agent-instructions", "mahler-guidance", "verify-command",
    "tracked-secrets", "branch-protection", "quality-gates",
)
DEFAULT_PRACTICES_AUDIT = {
    "enabled": True,
    "project": "mahler",  # anchor report and merged-PR throughput
    "cadence_days": 30,
    "merged_threshold": 20,
    "cooldown_days": 14,
}

DEFAULT_CI_DURATION = {
    "enabled": True,
    "workflow": "ci",
    "threshold_pct": 25,
    "min_runs": 10,
    "window_short_days": 7,
    "window_long_days": 30,
}

DEFAULT_MEASURE = {
    "min_attempts": 8,
    "bars": {"build": 0.70, "fix": 0.70, "sort": 0.80, "plan": 0.75,
             "plan-check": 0.80},
    "window_days": 60,
    "explore_share": {"build": 0.15, "fix": 0.15, "sort": 0.15, "plan": 0.05,
                      "plan-check": 0.10},
}

DEFAULT_POST_MERGE = {
    "enabled": False,
    "deploy_strategy": "watch",
    "deploy_command": "",
    "live_strategy": "command",
    "live_command": "",
    "environment": "staging",
    "timeout_seconds": 1800,
    "auto_revert": False,
}

DEFAULTS = {
    "host": {"max_concurrent_runs": 4, "max_load": None, "volume_slow_seconds": 2.0},
    "tick": {"max_minutes": 10},
    "routing_mode": "list",
    "measure": DEFAULT_MEASURE,
    "plan_check": {"min_size": "m"},
    "warmup": {"enabled": True, "targets": []},
    "quota_groups": {},  # optional cost_weight per shared quota pool

    # Issue #416: announced list prices, 2026-09-23, USD per million tokens.
    # Issue #421 (D33): the built-in Claude slots now pin exact model IDs, so
    # their prices are listed here too. `cached_in` defaults to `in`;
    # reasoning tokens use `out`.
    "prices": {
        # API-equivalent scoring, not Copilot billing. Evidence 2026-10-10 (#908).
        # https://developers.openai.com/api/docs/changelog
        "gpt-6.1-sol": {"in": 2.00, "cached_in": 0.10, "out": 10.00},
        # https://www.anthropic.com/claude-sonnet-5-5
        "claude-sonnet-5.5": {"in": 2.00, "cached_in": 0.20, "out": 10.00},
        "gpt-6-luna": {"in": 0.10, "out": 0.50},
        "gpt-6-sol": {"in": 2.00, "out": 10.00},
        "claude-opus-5-5": {"in": 4.00, "cached_in": 0.20, "out": 20.00},
        # Antigravity alias of the Opus 5.5 API-equivalent price basis (#985).
        "claude-opus-5-5-medium": {"in": 4.00, "cached_in": 0.20, "out": 20.00},
        "claude-haiku-4-5-20251001": {"in": 0.80, "out": 4.00},
        "claude-sonnet-5": {"in": 3.00, "cached_in": 0.30, "out": 15.00},
        "claude-sonnet-5-5": {"in": 2.00, "cached_in": 0.20, "out": 10.00},
        # Same-price successors (mahler#2303), platform docs read 2026-12-21.
        # The 5.5 rows stay so earlier runs keep their price.
        "claude-opus-5-6": {"in": 4.00, "cached_in": 0.20, "out": 20.00},
        "claude-sonnet-5-6": {"in": 2.00, "cached_in": 0.10, "out": 10.00},
        # Antigravity aliases (mahler#1706): agy IDs carry their effort, so
        # each priced effort repeats the model's API-equivalent basis.
        "claude-sonnet-5-5-medium": {"in": 2.00, "cached_in": 0.20, "out": 10.00},
        # https://blog.google/innovation-and-ai/models-and-research/gemini-models/introducing-gemini-4-neon/
        # ($3 in, $0.15 cached, $15 out per 1M tokens; read 2026-11-23).
        "gemini-4-neon-medium": {"in": 3.00, "cached_in": 0.15, "out": 15.00},
        "gemini-4-neon-high": {"in": 3.00, "cached_in": 0.15, "out": 15.00},
        # https://9to5google.com/2026/11/18/gemini-4-neon-announcement/
        # (Argon list price $4 in / $20 out after the promo ends 2026-11-30).
        # The 2026-11-29 in-app notice says Argon remains in the Gemini entitlement.
        "gemini-4-argon-medium": {"in": 4.00, "out": 20.00},
        "gemini-4-argon-high": {"in": 4.00, "out": 20.00},
        # https://ai.google.dev/gemini-api/docs/pricing; Google blog,
        # "Gemini 4 Carbon is now available" (2026-11-10). Intro $2 input /
        # $0.10 cached / $10 output through 2026-11-30; standard list price
        # $4 input / $0.20 cached / $20 output per 1M tokens from 2026-12-01.
        "gemini-4-carbon-medium": {"in": 4.00, "cached_in": 0.20, "out": 20.00},
        "gemini-4-carbon-high": {"in": 4.00, "cached_in": 0.20, "out": 20.00},
        # Gemini 4 Hydrogen, gemini-pro-orchestrator-neon, and
        # gemini-pro-orchestrator have no published list price yet: unknown,
        # not invented (DESIGN D33, mahler#559).
    },
    "defaults": {
        "enabled": False,
        "base": "main",
        "allowed_workflows": [],
        "max_parallel": 1,
        "dependency_prs": True,
        "dependency_prs_daily_cap": 3,
        "settle_minutes": 10,          # sorted -> eligible to build (DESIGN D7)
        "max_attempts": 3,             # failed runs before needs-you
        "max_worker_retries": 3,       # discussion worker start failures before the supervisor gives up
        "review_context": ("Personal project: a single user owns and controls all devices "
                           "and upgrades them together."),
        "review_green_rounds": 2,      # inclusive convergence threshold per PR
        "review_stall_hours": 2,       # sustained project stall before soft-quota fallback/ping
        "capacity_wait_max_hours": 24,  # unknown recovery backstop for review/fix capacity
        "wait_escalate_hours": 72,     # conductor-side wait -> needs-you backstop (D52)
        "verify_timeout_minutes": 60,  # CI pending longer than this -> needs-you (mahler#18)
        "verify_timeout": 300,         # seconds; verify-command timeout in its checkout (mahler#1282)
        "run_timeout_minutes": 60,
        "progress_timeout_minutes": 20,
        "startup_timeout_minutes": 10,  # agent started but printed nothing (mahler#12)
        "auto_lease_minutes": 10,
        "interactive_lease_minutes": 30,
        "hot_hold": True,
        "hot_hold_minutes": 20,
        "yield_grace_seconds": 120,
        "verify": "",
        "screenshot": "",
        "screenshot_path": [],
        "screenshot_environment": "",
        "screenshot_preview_non_personal": False,
        "screenshot_timeout_seconds": 45,
        "screenshot_bypass_secret_file": "",
        "post_merge": DEFAULT_POST_MERGE,
        "smoke": "",                  # optional post-release command, run when post_merge is enabled (D11)
        "gui_idle_minutes": 15,        # D40: GUI-driving work needs this much keyboard/mouse idle
        "gui_window": "00:00-06:00, Mon-Fri 11:30-13:30",   # D40: preferred window for --scheduled GUI jobs; "" disables
        # which open issues Mahler manages: "all", or "label" = only those
        # carrying scope_label (for repos with a big pre-Mahler backlog)
        "scope": "all",
        "scope_label": "mahler",
        "worktree_root": "",           # default: ~/.mahler/worktrees
        "link": [],                    # untracked files to symlink from the primary checkout
        "setup": "",                   # shell run in a new worktree before the agent starts, and
                                       # before the fallback verify in its own clean checkout
        "rules": "",                   # extra project rules appended to build/sort prompts
        "size_target": None,           # "" (no preference) or "s" (decompose to small PRs); default depends on accounts
        "maintenance": DEFAULT_MAINTENANCE,
        "require_scoped_identity": False,
        "background": False,           # run only on spare slots and quota (#1955)
    },
    # `total` is the hard overall ceiling (blast radius). `by_tier` (optional,
    # mahler#200) layers a finer cap under it, keyed by the same `tier` field
    # platforms carry for D8 rule-4 escalation (router.tier_of): each entry
    # caps concurrent runs at that tier *or above* (a tier-4 run also counts
    # against a tier-"3 and up" budget, so it can't dodge the cap by being
    # even scarcer). Absent/empty by_tier reproduces today's behavior exactly
    # — every tier is bounded only by `total`. Example, biasing slots toward
    # the cheap/free platforms without touching `total`:
    #   [concurrency]
    #   total = 4
    #   by_tier = { 1 = 3, 2 = 2 }   # tiers 3 and 4 stay unrestricted (still <= total)
    "concurrency": {"total": 2},
    "scheduling": {"priority_projects": ["mahler"],
                   "background_reserve_slots": 2,
                   "background_quota_margin": 20},
    "ntfy": {"server": "https://ntfy.sh", "topic": "", "topic_high": ""},
    # the operator console (`mahler serve`, DESIGN D10, D27)
    "serve": {"host": "127.0.0.1", "port": 8787, "public_url": "",
              "slow_request_ms": 3000, "log_max_bytes": 5 * 1024 * 1024,
              "log_keep": 5},
    # daily digest ping (mahler#6): one ntfy roll-up a day, sent on the first
    # tick at/after `hour` local time; once-only via the ledger kv table
    "digest": {"hour": 8},
    # project inventory (mahler#1532): direct children of scan_roots, plus
    # Claude Code session history and managed projects; cached by the tick
    "atlas": {"scan_roots": ["~/scripts"],
              "ignore": [], "phase": {}, "intake_project": ""},
    # daily janitor (mahler#7, DESIGN D12): prune worktrees of ended runs and
    # old mahler/snapshot|abandoned branches; once-only via the ledger kv table
    "janitor": {"retention_days": 14, "worktree_grace_hours": 24},
    # nightly backup of Mahler's own ledger (mahler#533, DESIGN D12): first
    # tick after `hour` local time, backup.run_ledger's own once-a-day kv
    # gate. `copy_to` is an optional off-mini mirror folder (e.g. an iCloud
    # or Google Drive path); left empty, no off-disk copy is attempted.
    # `dir` holds the copies (empty: ~/.mahler/backups/mahler); each is the
    # whole ledger, so keep few (mahler#1386).
    "backup": {"hour": 3, "copy_to": "", "dir": "",
               "keep_daily": 5, "keep_weekly": 4, "keep_monthly": 0},
    # Where per-run folders (agent.log, prompt, hooks) live; empty means
    # ~/.mahler/runs. The janitor prunes them after `janitor.retention_days`
    # once the run ended and its item is done (mahler#1386).
    "storage": {"runs_dir": ""},
    "capacity": {"gap_seconds": 900},
    # Periodic calibration of run and issue duration estimates (mahler#59)
    "estimates": {
        "calibration_interval": 10,
        "calibration_window": 20,
    },
    "platform_audit": DEFAULT_PLATFORM_AUDIT,
    "practices_audit": DEFAULT_PRACTICES_AUDIT,
    # Order is preference. DESIGN D8: Claude plans; the free Antigravity pools
    # build first; Claude builds only under its reserve thresholds.
    "routing": {
        # sorting is light: when Claude is over its reserve, spend Gemini, and
        # keep Antigravity's scarcer Claude/Opus pool for building
        "sort": ["claude", "agy-gemini", "agy-claude"],
        # planning is a separate route (DESIGN D21): goals, audits, and size:l
        # items are planned by Opus only; when Opus is over its line, they wait
        "plan": ["claude-opus"],
        # plan-check is a read-only second look at a plan (no Opus, no GitHub
        # writes), so it takes the cheap free pools first and falls back to Claude
        "plan-check": ["agy-gemini", "claude"],
        # copilot-high sits right after copilot: min_size: "l" gates it to
        # size:l items only (mahler#192), so it never changes routing for
        # normal-size items.
        "build": ["agy-claude", "agy-gemini", "copilot",
                  "copilot-high", "kilo", "claude-opus", "claude"],
    },
    "platforms": {
        # Low/medium/high are explicit capability slots on this (personal)
        # Claude login. They share its one quota group and run slot.
        "claude-low": {
            "enabled": True, "kind": "claude",
            "sort_model": "claude-haiku-4-5-20251001", "build_model": "claude-haiku-4-5-20251001",
            "max_size": "s", "tier": 1,
            "soft": {"5h": 60, "weekly": 70},
            "hard": {"5h": 70, "weekly": 80},
            "stale_minutes": 15,
            "quota_group": "claude",
        },
        "claude": {
            "enabled": True, "kind": "claude",
            "sort_model": "claude-sonnet-5-6", "build_model": "claude-sonnet-5-6",
            "max_size": "m", "tier": 3,
            "soft": {"5h": 60, "weekly": 70},
            "hard": {"5h": 70, "weekly": 80},
            "stale_minutes": 15,
            "quota_group": "claude",
            "variants": ["claude-sonnet-5-6", "claude-sonnet-5-6@low",
                         "claude-sonnet-5-6@high", "claude-opus-5-6@low",
                         "claude-opus-5-6@medium"],
        },
        # Same CLI, same account/quota as "claude" (kind: claude) — forces Opus
        # for hard tasks (size:l by default via min_size: "l", or via explicit
        # `platform:claude-opus` pin) without spending Antigravity's separate,
        # scarcer Claude/Opus pool. Issue #421 (D33): pinned to `claude-opus-5-6`
        # with the 5.6 effort levels as variant candidates.
        "claude-opus": {
            "enabled": True, "kind": "claude",
            "sort_model": "claude-opus-5-6", "build_model": "claude-opus-5-6",
            "min_size": "l", "tier": 4,
            "soft": {"5h": 45, "weekly": 70},
            "hard": {"5h": 70, "weekly": 80},
            "stale_minutes": 15,
            "quota_group": "claude",
            "variants": ["claude-opus-5-6", "claude-opus-5-6@medium",
                         "claude-opus-5-6@high"],
        },
        # Antigravity's model IDs carry their effort (`gemini-4-neon-high`),
        # so agy variants name exact `agy models` IDs and never use `@effort`
        # (mahler#1706; catalog read 2026-11-23, agy 1.5.15).
        "agy-claude": {
            "enabled": True, "kind": "agy", "pool": "Claude and GPT models",
            "model": "claude-opus-5-5-medium",
            "max_size": "m", "tier": 2,
            "soft": {"5h": 85, "weekly": 85},
            "hard": {"5h": 90, "weekly": 90},
            "stale_minutes": 5,
            # The pool is charged in proportion to token cost, so Sonnet
            # stretches it further than Opus.
            "variants": ["claude-opus-5-5-medium", "claude-sonnet-5-5-medium"],
        },
        "agy-gemini": {
            "enabled": True, "kind": "agy", "pool": "Gemini Models",
            "model": "gemini-4-hydrogen-medium",
            "max_size": "m", "tier": 3,
            "soft": {"5h": 85, "weekly": 85},
            "hard": {"5h": 90, "weekly": 90},
            "stale_minutes": 5,
            # Incumbent first. Hydrogen is Google's Flash successor; Neon,
            # Carbon, and their Orchestrators are stronger, costlier
            # escalation candidates (D33).
            "variants": ["gemini-4-hydrogen-medium",
                         "gemini-4-hydrogen-high", "gemini-4-neon-medium",
                         "gemini-4-neon-high", "gemini-pro-orchestrator-neon",
                         "gemini-4-carbon-medium", "gemini-4-carbon-high",
                         "gemini-pro-orchestrator"],
            "variant_tiers": {"gemini-4-neon-medium": 3, "gemini-4-neon-high": 3,
                              "gemini-pro-orchestrator-neon": 3,
                              "gemini-4-carbon-medium": 3, "gemini-4-carbon-high": 3,
                              "gemini-pro-orchestrator": 3},
        },
        # Retired IDs: disabled compatibility slot for existing route references.
        # Do not guess the canonical ID or price of Orchestrator (Argon).
        "agy-argon": {
            "enabled": False,
            "disabled_reason": "retired Argon models; configure an advertised model explicitly", "kind": "agy", "pool": "Gemini Models",
            "quota_group": "agy-gemini",
            "max_size": "m", "tier": 2,
            "windows": ["5h", "weekly"],
            "soft": {"5h": 85, "weekly": 85},
            "hard": {"5h": 90, "weekly": 90},
            "stale_minutes": 5,
        },
    },
    "projects": {},
    # Logins other than this machine's own (DESIGN D25): each names the env
    # that points the CLIs at its separate login, and its own per-role routing.
    "accounts": {},
    # Burst before a Claude window resets (D23): in the last lead-time before a
    # window rolls over, Claude's soft/hard lines rise to these burst lines so
    # the expiring reserve turns into work instead of going unused. "soft" and
    # "hard" are percentages (0..100). Burst lines stay below 100% so no burst
    # ever spends paid overage. `enabled = false` turns the burst off entirely.
    "burst": {
        "enabled": True,
        "groups": [],                 # empty targets all Claude quota groups
        "weekly_lead_hours": 5,       # before the weekly reset
        "session_lead_minutes": 60,   # before the 5-hour reset
        "soft": 90,
        "hard": 97,
        "human_quiet_minutes": 20,    # suppress burst after human use (D23)
    },
    # Claude's peak window (D22): on weekdays 5-11am Pacific, Mahler starts no
    # new Claude runs. Running work continues, and the hard lines still apply.
    # Override with `mahler peak --off [--for DURATION]`, or by pinning an item
    # to a Claude platform. `enabled = false` turns the window off entirely.
    "claude_peak": {
        "enabled": True,
        "tz": "America/Los_Angeles",
        "weekdays": [0, 1, 2, 3, 4],   # Python weekday(): Mon=0 .. Sun=6
        "start": "05:00",
        "end": "11:00",
    },
}

# Codex uses the locally authenticated ChatGPT account through `codex exec`.
# Account quota comes from the zero-token app-server probe (mahler#276).
# Codex is deliberately absent from the default routes;
# installations opt in according to which account they want Mahler to spend.
DEFAULTS["platforms"]["codex-low"] = {
    "enabled": True, "kind": "codex", "model": "gpt-5.6-luna", "plan": "free tier",
    "metered": True, "backoff_minutes": 60, "max_size": "s", "tier": 1,
    "soft": {"5h": 70, "weekly": 70}, "hard": {"5h": 90, "weekly": 90},
    "stale_minutes": 15,
    "quota_group": "codex",
    "variants": ["gpt-5.6-luna", "gpt-6-luna@low", "gpt-6-luna@medium",
                 "gpt-6-luna@high"],
}

# Terra is the medium capability slot. `codex` remains the compact built-in
# personal alias for backwards-compatible project routing.
DEFAULTS["platforms"]["codex"] = {
    "enabled": True, "kind": "codex", "model": "", "plan": "free tier",
    "metered": True, "backoff_minutes": 60, "max_size": "m", "tier": 2,
    "soft": {"5h": 70, "weekly": 70}, "hard": {"5h": 90, "weekly": 90},
    "stale_minutes": 15,
    "quota_group": "codex",
    "variants": ["gpt-5.6-terra", "gpt-6-luna@high", "gpt-6-sol@low"],
}

# Same CLI, same ChatGPT account/quota as "codex" (kind: codex, shared
# quota_group) — an escalation-only stronger sibling mirroring
# claude/claude-opus (mahler#192): min_size "l" keeps it for hard tasks, and
# tier 3 is one rung above codex's tier 2 so D8 rule-4 escalation lands here.
# Model verified 2026-09-14 from the installed codex-cli 0.154.0's embedded
# catalog: gpt-5.6-sol is the top tier ("Latest frontier agentic coding
# model"); the base codex entry's effective model stays gpt-5.6-terra (set in
# ~/.codex/config.toml). Like codex, deliberately absent from the default
# routes — a project opting into codex adds codex-high alongside it in its own
# routing.build override if it wants the escalation tier.
DEFAULTS["platforms"]["codex-high"] = {
    "enabled": True, "kind": "codex", "model": "gpt-5.6-sol", "plan": "free tier",
    "min_size": "l", "tier": 3,
    "metered": True, "backoff_minutes": 60,
    "soft": {"5h": 70, "weekly": 70}, "hard": {"5h": 90, "weekly": 90},
    "stale_minutes": 15,
    "quota_group": "codex",
}

# Retired compatibility definition: Cline's hosted provider is ending by
# 2027-01-15 (https://cline.bot/announcement, 2026-12-16).
DEFAULTS["platforms"]["cline-free"] = {
    "enabled": False, "kind": "cline", "model": "cline-free/solar-mini4", "plan": "free tier",
    "free_models_url": "https://api.cline.bot/api/v1/ai/cline/recommended-models",
    "metered": False, "backoff_minutes": 60, "max_size": "s", "tier": 1,
    "soft": {"5h": 100, "weekly": 100}, "hard": {"5h": 100, "weekly": 100},
    "stale_minutes": 60,
}

# Jetstream2 (Indiana University's public inference service) through Cline's
# OpenAI-compatible provider. Opt-in: disabled until live config sets
# `[platforms.jetstream] enabled = true` and adds it to a build group. It is a
# work resource: live config defines `work-jetstream` (`from = "jetstream"`,
# `account = "work"`, DESIGN D25) so no personal-only project can route to it
# (mahler#625). The API key lives only in
# Cline's own credential store (`cline auth`), never here.
# muse-glimmer, not gpt-oss-120b: gpt-oss ends real runs with empty output
# through Jetstream's tool-call parsing (0/7, mahler#581); muse-glimmer completes.
DEFAULTS["platforms"]["jetstream"] = {
    "enabled": False, "kind": "cline", "provider": "openai-compatible",
    "model": "muse-glimmer", "plan": "Jetstream2 inference service",
    "metered": False, "backoff_minutes": 60, "max_size": "s", "tier": 1,
    "soft": {"5h": 100, "weekly": 100}, "hard": {"5h": 100, "weekly": 100},
    "stale_minutes": 60,
}

# Team-plan Claude API credits (DESIGN D41, mahler#903) through the Agent SDK
# runner (sdk_runner/, `kind = "agent-sdk"`) — the credits cover the API, not
# Claude Code, so this is never the `claude` CLI. A base definition only: disabled, in no route, and
# validation refuses to enable it on any account but `[api_credits] account`
# (work). Live config defines `work-claude-api` (`from = "claude-api"`,
# `account = "work"`). The key comes from the login keychain per run
# (api_credits.api_key_for_run), never from config. Pool, allowance and cycle
# settings live in `[api_credits]` (api_credits.DEFAULT_API_CREDITS).
DEFAULTS["platforms"]["claude-api"] = {
    "enabled": False, "kind": "agent-sdk",
    "model": "claude-sonnet-5-6", "plan_model": "claude-opus-5-6",
    "plan": "Team plan API credits",
    "reads_github": True,
    "api_credits": True, "metered": True, "windows": ["cycle"],
    "soft": {"cycle": 100}, "hard": {"cycle": 100},
    "max_size": "l", "tier": 3, "cost_class": "paid",
    "quota_group": "claude-api", "stale_minutes": 15, "backoff_minutes": 60,
}

# Kilo (kilo.ai account, needs `kilo auth login` once) reports no account-wide
# quota (mahler#25): "unmetered", backed off for an hour after a
# rate-limit/quota error. Its default model needs an explicit `:free` route
# (mahler#29) — without one, every run 402s on "add credits" — and
# kilo-auto/free draws from a grab-bag of smaller/niche models of unverified
# quality, so it's kept last among the free builders and capped to size s
# like the others.
DEFAULTS["platforms"]["kilo"] = {
    "enabled": True, "kind": "kilo", "model": "kilo/kilo-auto/free",
    "metered": False, "backoff_minutes": 60, "max_size": "s", "tier": 1,
    "soft": {"5h": 100, "weekly": 100}, "hard": {"5h": 100, "weekly": 100},
    "stale_minutes": 60,
}

# Copilot (GitHub Education license) is unlike Cline/Kilo: it has a real,
# checkable cap, and it runs real frontier models (verified: claude-sonnet-5)
# — which is why it goes ahead of Kilo despite the smaller monthly allowance.
# GitHub bills Copilot in "AI Credits" (mahler#38); Pro/Education include
# 1500/month. There's no cheap CLI-level probe, but the billing API (`gh api
# /users/<login>/settings/billing/ai_credit/usage`, needs the `user` OAuth
# scope) reports this month's consumption, so Copilot gets a single "monthly"
# window instead of the usual 5h/weekly pair (see router.py's per-platform
# `windows` override).
# `model: "auto"` (verified 2026-09-14, mahler#192) lets Copilot pick per-turn
# instead of pinning claude-sonnet-5, and gets a 10% multiplier discount on
# every request for it (GitHub's "Copilot auto model selection"). `auto_tier:
# "balance"` is the CLI's own middle profile between "efficiency" and
# "intelligence" — auto is turn-complexity-adaptive either way (confirmed live:
# even "intelligence" picked claude-haiku-4.5 for a trivial one-line reply), so
# this is about nudging routine size:s work toward cheaper models on the easy
# turns, not a capability guarantee — copilot-high below stays pinned instead.
DEFAULTS["platforms"]["copilot"] = {
    "enabled": True, "kind": "copilot", "model": "auto", "auto_tier": "balance",
    # Verified personal/work 2026-10-10; GPT-6.1 Sol needs the work override (#908).
    "variants": ["auto", "claude-sonnet-5.5"],
    "metered": True, "windows": ["monthly"], "monthly_cap_credits": 1500,
    "backoff_minutes": 60, "max_size": "s", "tier": 2,
    "soft": {"monthly": 80}, "hard": {"monthly": 95},
    "stale_minutes": 360,
    "quota_group": "copilot",
}

# Same CLI, same GitHub account and monthly AI-credits cap as "copilot"
# (kind: copilot, shared quota_group) — an escalation-only stronger sibling
# mirroring claude/claude-opus (mahler#192): min_size "l" keeps it for hard
# tasks (D8 rule-4 escalation lands here at tier 3, one rung above copilot's
# tier 2), and unlike copilot it has no max_size cap. Copilot's model catalog
# is fetched live and account-gated (no static bundle), so the model was
# verified live on 2026-09-14 with the fast-fail check — `copilot --model
# <slug> -p "hi"` errors "not available." client-side in ~2s for rejected
# slugs (claude-opus-4.8, claude-sonnet-4 were rejected) before any session
# cost; gpt-5.3-codex passed. Copilot's naming does not mirror Codex's 1:1:
# gpt-5.6-sol does not exist on Copilot.
DEFAULTS["platforms"]["copilot-high"] = {
    "enabled": True, "kind": "copilot", "model": "gpt-5.3-codex",
    "min_size": "l", "tier": 3,
    "metered": True, "windows": ["monthly"], "monthly_cap_credits": 1500,
    "backoff_minutes": 60,
    "soft": {"monthly": 80}, "hard": {"monthly": 95},
    "stale_minutes": 360,
    "quota_group": "copilot",
}


# Kiro CLI (kiro.ai, model `auto` for adaptive selection; verified 2026-10-01,
# mahler#622). Disabled by default: a user must explicitly enable it in their
# config to spend Kiro credits. Metered through a zero-cost /usage probe that
# sends "/usage" to `kiro-cli chat --output-format stream-json` and parses
# Kiro's credit-line text (KIRO FREE = 50 credits/month, resets monthly).
# The CLI has no deny-list flag; runs use --trust-tools=read,write,glob,grep
# (no shell tool) as the guardrail (mahler#77). Kiro runs in its cwd (the
# worktree, set by runner.spawn) — no --cwd flag exists. Opt-in only — absent
# from default routes so Mahler never spends Kiro credits implicitly.
DEFAULTS["platforms"]["kiro"] = {
    "enabled": False, "kind": "kiro", "model": "auto",
    "metered": True, "windows": ["monthly"],
    "monthly_cap_credits": 50,
    "backoff_minutes": 60, "max_size": "s", "tier": 2,
    "soft": {"monthly": 80}, "hard": {"monthly": 95},
    "stale_minutes": 360,
    "quota_group": "kiro",
}


# Mistral Vibe CLI (`vibe`, La Plateforme Free mode; verified 2026-10-01,
# mahler#623). Disabled by default and in no default route: opt in per machine
# with MISTRAL_API_KEY in ~/.vibe/.env. Never enable pay-as-you-go on that
# workspace (D8). Only `codestral-latest` and open models work on the free plan
# (mistral-medium-3.5, the CLI's default alias, 429s with a 0 req/min limit), so
# the model is pinned in a per-run VIBE_HOME config. Chat responses carry only
# per-minute rate-limit headers, so it is unmetered with backoff on 429.
DEFAULTS["platforms"]["vibe"] = {
    "enabled": False, "kind": "vibe", "model": "codestral-latest",
    "plan": "free tier", "metered": False, "backoff_minutes": 60,
    "max_size": "s", "tier": 1, "cost_class": "free", "quota_group": "vibe",
    "soft": {"5h": 100, "weekly": 100}, "hard": {"5h": 100, "weekly": 100},
    "stale_minutes": 60,
}


def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def is_enabled(conf):
    """A platform runs only when it says so: a missing `enabled` means off."""
    return bool(conf.get("enabled"))


def resolve_platforms(cfg):
    """`from = "<base>"` makes a platform inherit a base platform's settings
    (DESIGN D25). A platform on another account gets its own quota group, so
    its run slot and its quota never merge with the base account's."""
    plats = cfg["platforms"]

    def resolve(name, seen):
        own = plats[name]
        base = own.get("from")
        if not base:
            return own
        if base in seen or base not in plats:
            return {**own, "enabled": False, "error": f"bad from = {base!r}"}
        parent = resolve(base, seen | {base})
        merged = _merge(parent, own)
        if account_of(merged) != account_of(parent):
            if "quota_group" not in own and "quota_group" in merged:
                merged["quota_group"] = f"{merged['quota_group']}@{account_of(merged)}"
            # a plan belongs to a login, not to the CLI it inherits from
            if "plan" not in own:
                merged.pop("plan", None)
        return merged

    cfg["platforms"] = {n: resolve(n, {n}) for n in plats}
    return expand_variants(cfg)


def _variant_spec(spec):
    """'model' or 'model@effort' -> (model, effort|None)."""
    model, sep, effort = spec.partition("@")
    return model, (effort or None) if sep else None


def variant_name(slot, model, effort):
    return f"{slot}/{model}/{effort or 'default'}"


def expand_variants(cfg):
    """Expand each platform's declared `variants` into synthetic platform
    entries that share its quota_group and its one run slot (D33, issue #420).

    `variants = ["gpt-6-luna@low", "gpt-6-luna@medium", "gpt-5.6-luna"]`: each
    entry is `model` or `model@effort`. A synthetic entry, named
    `<slot>/<model>/<effort or "default">`, is a copy of the slot with
    `model` (or, for `kind = "claude"`, `sort_model`/`build_model`) and
    `effort` overridden, `slot = <slot name>` set, and the slot's own
    `quota_group` (default: the slot's name) so the group's `max_runs` still
    counts every variant together (D21's one run slot per login). An entry in
    the optional `variant_tiers` table, keyed by the same spec string,
    overrides `tier` for that variant; otherwise it keeps the slot's own
    tier. The slot's own name is untouched, so it stays the default variant
    and every existing route, pin, label and history stays valid.
    """
    plats = cfg["platforms"]
    additions = {}
    for slot, pconf in plats.items():
        specs = pconf.get("variants")
        if not isinstance(specs, list) or not specs:
            continue
        tiers = pconf.get("variant_tiers") or {}
        quota_group = pconf.get("quota_group", slot)
        offered = None
        if pconf.get("kind") == "codex":
            from . import platforms
            offered = platforms.codex_offered_models(account=account_of(pconf), cfg=cfg)
        for spec in specs:
            if not isinstance(spec, str) or not spec:
                continue
            model, effort = _variant_spec(spec)
            if not model:
                continue
            variant = copy.deepcopy(pconf)
            variant.pop("variants", None)
            variant.pop("variant_tiers", None)
            variant["slot"] = slot
            variant["quota_group"] = quota_group
            if effort is not None:
                variant["effort"] = effort
                # Explicit variants must use this effort for every role.
                for key in list(variant):
                    if key.endswith("_effort"):
                        variant.pop(key)
            if pconf.get("kind") == "claude":
                variant["sort_model"] = model
                variant["build_model"] = model
            else:
                variant["model"] = model
            if spec in tiers:
                variant["tier"] = tiers[spec]
            vname = variant_name(slot, model, effort)
            if offered is not None and model not in offered:
                reason = f"model {model!r} not in login's models_cache.json"
                variant["enabled"] = False
                variant["disabled_reason"] = reason
                variant["skip_reason"] = reason
                cfg.setdefault("skipped_variants", {})[vname] = {
                    "slot": slot, "spec": spec, "model": model, "effort": effort,
                    "account": account_of(pconf), "reason": reason,
                }
                pconf.setdefault("skipped_variants", {})[spec] = reason
            additions[vname] = variant
    plats.update(additions)
    return cfg


def expand_route(cfg, route, warnings=None):
    """Resolve @groups without mutating the operator's route tokens.

    Walk iteratively so even deeply nested or cyclic groups cannot exhaust
    Python's stack. Only the offending reference is dropped; siblings survive.
    """
    groups = cfg.get("groups") or {}
    result, seen = [], set()
    stack = [(entry, ()) for entry in reversed(route)]
    while stack:
        entry, ancestors = stack.pop()
        if isinstance(entry, str) and entry.startswith("@"):
            name = entry[1:]
            problem = None
            if name in ancestors:
                problem = f"routing group cycle at @{name}"
            elif name not in groups:
                problem = f"unknown routing group @{name}"
            elif not isinstance(groups[name], list):
                problem = f"routing group @{name} must be a list"
            if problem:
                warning = f"Warning: {problem}; reference ignored"
                if warnings is not None and warning not in warnings:
                    warnings.append(warning)
                continue
            stack.extend((child, ancestors + (name,))
                         for child in reversed(groups[name]))
        elif not isinstance(entry, str):
            warning = "Warning: routing entry must be a platform name or @group; entry ignored"
            if warnings is not None and warning not in warnings:
                warnings.append(warning)
        elif entry not in seen:
            seen.add(entry)
            result.append(entry)
    return result


def routing_warnings(cfg):
    """One status warning per broken group reference, across all route scopes."""
    warnings = []
    tables = [cfg.get("routing") or {}]
    tables += [a.get("routing") or {} for a in cfg.get("accounts", {}).values()]
    tables += [p.get("routing") or {} for p in cfg.get("projects", {}).values()]
    for table in tables:
        for route in table.values():
            expand_route(cfg, route, warnings)
    return warnings


_GUI_WINDOW_RE = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")
_DAY_ABBR = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_DAYS = {name.lower(): i for i, name in enumerate(_DAY_ABBR)}


def _format_days(days):
    if days is None:
        return ""
    if len(days) == 1:
        return _DAY_ABBR[next(iter(days))]
    s = sorted(days)
    if s == list(range(s[0], s[-1] + 1)):
        return f"{_DAY_ABBR[s[0]]}-{_DAY_ABBR[s[-1]]}"
    return "/".join(_DAY_ABBR[d] for d in s)


def format_gui_window(windows):
    """Format parsed windows tuple back to canonical string representation."""
    if not windows:
        return ""
    if isinstance(windows, tuple) and len(windows) in (2, 3) and isinstance(windows[-1], time):
        windows = (windows,)
    parts = []
    for win in windows:
        days, start, end = (None, win[0], win[1]) if len(win) == 2 else win
        d_str = _format_days(days)
        prefix = f"{d_str} " if d_str else ""
        parts.append(f"{prefix}{start:%H:%M}-{end:%H:%M}")
    return ", ".join(parts)


def _parse_days_filter(filter_str, value):
    day_set = set()
    for tok in filter_str.split("/"):
        tok = tok.strip()
        if not tok:
            raise ValueError(f"gui_window {value!r} has unknown day {tok!r}")
        if "-" in tok:
            sub = tok.split("-")
            if len(sub) != 2:
                raise ValueError(f"gui_window {value!r} has unknown day {tok!r}")
            s_name, e_name = sub[0].strip().lower(), sub[1].strip().lower()
            if s_name not in _DAYS:
                raise ValueError(f"gui_window {value!r} has unknown day {sub[0]!r}")
            if e_name not in _DAYS:
                raise ValueError(f"gui_window {value!r} has unknown day {sub[1]!r}")
            d1, d2 = _DAYS[s_name], _DAYS[e_name]
            if d1 > d2:
                raise ValueError(f"gui_window {value!r} has reversed day range {tok!r}")
            if d1 == d2:
                raise ValueError(f"gui_window {value!r} has equal endpoints")
            day_set.update(range(d1, d2 + 1))
        else:
            d_name = tok.lower()
            if d_name not in _DAYS:
                raise ValueError(f"gui_window {value!r} has unknown day {tok!r}")
            day_set.add(_DAYS[d_name])
    return frozenset(day_set)


def parse_gui_window(value):
    """Accepts a comma-separated list of ranges; each range HH:MM-HH:MM,
    optionally prefixed by a weekday filter (Mon-Fri, Sat-Sun, single day, or
    comma-free list like Mon/Wed/Fri). Return tuple of (days: frozenset[int] | None, start, end)
    or None for "". Raises ValueError."""
    if not isinstance(value, str):
        raise ValueError("gui_window must be a string like \"00:00-06:00\" or \"\"")
    if value == "":
        return None
    ranges = []
    for raw in value.split(","):
        part = raw.strip()
        if not part:
            raise ValueError(f"gui_window {value!r} has an empty item")
        tokens = part.split()
        if len(tokens) == 1:
            days = None
            time_part = tokens[0]
        elif len(tokens) == 2:
            time_part = tokens[1]
            days = _parse_days_filter(tokens[0], value)
        else:
            raise ValueError(f"gui_window {value!r} must look like HH:MM-HH:MM")

        m = _GUI_WINDOW_RE.match(time_part)
        if not m:
            raise ValueError(f"gui_window {value!r} must look like HH:MM-HH:MM")
        h1, m1, h2, m2 = map(int, m.groups())
        if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
            raise ValueError(f"gui_window {value!r} has an invalid time")
        start, end = time(h1, m1), time(h2, m2)
        if start == end:
            raise ValueError(f"gui_window {value!r} has equal endpoints")
        ranges.append((days, start, end))
    return tuple(ranges)


def validate_gui_gate(cfg):
    for label, section in [("defaults", cfg["defaults"])] + [
            (f"projects.{n}", p) for n, p in cfg["projects"].items()]:
        minutes = section.get("gui_idle_minutes")
        if "gui_idle_minutes" in section and (
                isinstance(minutes, bool) or not isinstance(minutes, (int, float))
                or not math.isfinite(minutes) or minutes <= 0):
            raise ValueError(f"{label}.gui_idle_minutes must be a positive finite number")
        if "gui_window" in section:
            try:
                parse_gui_window(section["gui_window"])
            except ValueError as e:
                raise ValueError(f"{label}: {e}") from None


def apply_storage(cfg):
    """Point RUNS_DIR at `[storage] runs_dir` for this process. Called by the
    CLI entry point, never by load(), so loading a config stays side-effect
    free (mahler#93). An explicit MAHLER_RUNS_DIR still wins."""
    global RUNS_DIR
    configured = ((cfg or {}).get("storage") or {}).get("runs_dir")
    if configured and not os.environ.get("MAHLER_RUNS_DIR"):
        RUNS_DIR = os.path.expanduser(configured)
    return RUNS_DIR


def _valid_burst_groups(value):
    return isinstance(value, list) and all(isinstance(v, str) and bool(v.strip()) for v in value)


def _validate_burst_groups(cfg):
    if not _valid_burst_groups((cfg.get("burst") or {}).get("groups", [])):
        raise ValueError("burst.groups must be a list of non-empty strings")


def apply_burst_override(cfg, user, now=None):
    """Apply the permitted temporary settings, retaining diagnostics for load."""
    warnings = []
    changes = {}
    raw = user.get("burst_override")
    until = raw.get("until") if isinstance(raw, dict) else None
    state = "none" if "burst_override" not in user else "invalid"
    expiry = None
    if isinstance(until, str):
        try:
            expiry = datetime.fromisoformat(until)
            if expiry.tzinfo is None:
                expiry = expiry.astimezone()
        except (ValueError, OverflowError):
            pass
    current = now if now is not None else datetime.now().astimezone()
    if current.tzinfo is None:
        current = current.astimezone()
    if expiry is not None:
        state = "active" if current < expiry else "expired"
    if state == "invalid":
        warnings.append("burst_override.until must be a valid ISO datetime; ignoring override")

    # Relaxations must be explicitly present in the temporary table, not in base.
    for section, key, unsafe in (("burst", "human_quiet_minutes", 0),
                                  ("claude_peak", "enabled", False)):
        table = cfg.get(section)
        value = table.get(key) if isinstance(table, dict) else None
        is_unsafe = (value is False if key == "enabled"
                     else type(value) in (int, float) and value == unsafe)
        if is_unsafe:
            table[key] = DEFAULTS[section][key]
            warnings.append(f"{section}.{key} requires [burst_override] with an until; "
                            f"using {table[key]!r}")

    def warn(path):
        warnings.append(f"burst_override.{path} is unknown or invalid; ignored")

    def valid(section, key, value):
        if section == "burst":
            if key == "groups":
                return _valid_burst_groups(value)
            default = DEFAULTS["burst"][key]
            if isinstance(default, bool):
                return isinstance(value, bool)
            return (type(value) in (int, float) and math.isfinite(value) and value >= 0
                    and (key not in ("soft", "hard") or value <= 100))
        if section == "claude_peak":
            if key == "enabled":
                return isinstance(value, bool)
            if key == "weekdays":
                return isinstance(value, list) and all(type(v) is int and 0 <= v <= 6 for v in value)
            if not isinstance(value, str):
                return False
            try:
                if key == "tz":
                    ZoneInfo(value)
                else:
                    time.fromisoformat(value)
                return True
            except (ValueError, ZoneInfoNotFoundError):
                return False
        return type(value) is int and value > 0

    def assign(section, key, value, path, parent=None):
        target = cfg[section] if parent is None else cfg[section].setdefault(parent, {})
        if not isinstance(target, dict):
            warn(path)
            return
        old = target.get(key)
        target[key] = value
        changes[path] = {"before": old, "section": section, "name": parent, "key": key}

    if isinstance(raw, dict):
        for section, data in raw.items():
            if section == "until":
                continue
            if section not in ("burst", "claude_peak", "concurrency", "platforms", "projects") or not isinstance(data, dict):
                warn(section)
                continue
            if section in ("platforms", "projects"):
                allowed = "max_runs" if section == "platforms" else "max_parallel"
                for name, entries in data.items():
                    if not isinstance(entries, dict):
                        warn(f"{section}.{name}")
                        continue
                    for key, value in entries.items():
                        path = f"{section}.{name}.{key}"
                        if (key != allowed or not valid(section, key, value)
                                or not isinstance(cfg.get(section), dict)
                                or (section == "platforms" and name not in cfg[section])):
                            warn(path)
                        elif state == "active":
                            assign(section, key, value, path, name)
            else:
                keys = set(DEFAULTS[section])
                if section == "concurrency":
                    keys.add("by_tier")
                for key, value in data.items():
                    path = f"{section}.{key}"
                    if key == "by_tier" and section == "concurrency":
                        ok = (isinstance(value, dict) and all(
                            str(k) in ("1", "2", "3", "4") and type(v) is int and v > 0
                            for k, v in value.items()))
                    else:
                        ok = key in keys and valid(section, key, value)
                    if not ok or not isinstance(cfg.get(section), dict):
                        warn(path)
                    elif state == "active":
                        if key == "by_tier":
                            value = _merge(cfg[section].get(key, {}), value)
                        assign(section, key, value, path)
    cfg["_burst_override"] = {"state": state, "until": until, "changes": changes}
    return warnings


def apply_host_envelope(cfg, now=None):
    """Clamp scheduling limits in memory and retain the configured diagnostics."""
    configured = {key: copy.deepcopy(cfg.get(key, {}))
                  for key in ("host", "concurrency", "platforms", "projects")}
    warnings = []

    def warn(key, value, used, reason):
        warnings.append(f"{key} = {value!r} {reason}; using {used!r}")

    def positive(value):
        return type(value) is int and value > 0

    def table(key):
        value = cfg.get(key, {})
        if not isinstance(value, dict):
            warn(key, value, {}, "must be a table")
            value = {}
        cfg[key] = value
        return value

    host = table("host")
    raw_cap = host.get("max_concurrent_runs", DEFAULTS["host"]["max_concurrent_runs"])
    cap = (min(raw_cap, HOST_MAX_CONCURRENT_CEILING) if positive(raw_cap)
           else DEFAULTS["host"]["max_concurrent_runs"])
    if not positive(raw_cap) or cap != raw_cap:
        warn("host.max_concurrent_runs", raw_cap, cap,
             f"must be a positive integer no greater than {HOST_MAX_CONCURRENT_CEILING}")
    host["max_concurrent_runs"] = cap

    def limit(section, key, label, default, maximum):
        value = section.get(key, default)
        used = min(value, maximum) if positive(value) else min(default, maximum)
        if not positive(value):
            warn(label, value, used, "must be a positive integer")
        elif used != value:
            warn(label, value, used,
                 f"is above host.max_concurrent_runs = {cap} "
                 f"- lower it, or raise host.max_concurrent_runs (max {HOST_MAX_CONCURRENT_CEILING})")
        if key in section or used != default:
            section[key] = used
        return used

    concurrency = table("concurrency")
    total = limit(concurrency, "total", "concurrency.total",
                  DEFAULTS["concurrency"]["total"], cap)
    concurrency["total"] = total
    groups = {}
    for name, pc in table("platforms").items():
        runs = limit(pc, "max_runs", f"platforms.{name}.max_runs", 1, cap)
        if pc.get("enabled", True):
            group = pc.get("quota_group", name)
            groups[group] = max(groups.get(group, 0), runs)

    current = now if now is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    project_total = 0
    for name, project in table("projects").items():
        default = cfg.get("defaults", {}).get("max_parallel", 1)
        if not positive(default):
            default = 1
        value = project.get("max_parallel", default)
        if not positive(value):
            warn(f"projects.{name}.max_parallel", value, 1, "must be a positive integer")
            project["max_parallel"] = value = 1
        if name == "mahler" and value > 1:
            expiry = project.get("allow_self_parallel_until")
            if isinstance(expiry, str):
                try:
                    expiry = datetime.fromisoformat(expiry)
                except ValueError:
                    expiry = None
            if isinstance(expiry, datetime) and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            override = cfg.get("_burst_override", {})
            override_permitted = override.get("state") == "active"
            permitted = (override_permitted or (project.get("allow_self_parallel") is True
                         and isinstance(expiry, datetime) and expiry > current))
            used = min(value, cap) if permitted else 1
            if used != value:
                warn("projects.mahler.max_parallel", value, used,
                     f"requires allow_self_parallel = true and a future "
                     f"allow_self_parallel_until (configured "
                     f"{project.get('allow_self_parallel')!r}, "
                     f"{project.get('allow_self_parallel_until')!r}), "
                     f"and cannot exceed host.max_concurrent_runs = {cap}")
                project["max_parallel"] = used
            value = used
        if project.get("enabled", cfg.get("defaults", {}).get("enabled", False)):
            project_total += value
    cfg["_envelope"] = {
        "cap": cap, "effective_max": min(total, project_total, sum(groups.values())),
        "configured": configured, "warnings": warnings,
        "project_total": project_total, "quota_groups": groups,
    }
    return cfg


def envelope_violations(cfg):
    """Return refusals for the configured limits, without mutating the caller."""
    candidate = copy.deepcopy(cfg)
    candidate.update(candidate.pop("_envelope", {}).get("configured", {}))
    apply_host_envelope(candidate)
    return candidate["_envelope"]["warnings"]


def load(path=None, now=None):
    path = path or CONFIG_PATH
    user = {}
    if os.path.exists(path):
        with open(path, "rb") as fh:
            user = tomllib.load(fh)
    cfg = _merge(DEFAULTS, user)
    _validate_burst_groups(cfg)
    warnings = apply_burst_override(cfg, user, now=now)
    cfg = resolve_platforms(cfg)
    validate_host_pressure(cfg)
    trello_policy(cfg)
    validate_plan_check(cfg)
    validate_review_stall_hours(cfg)
    validate_background(cfg)
    validate_accounts(cfg, check_max_runs=False)
    apply_host_envelope(cfg, now=now)
    cfg["_envelope"]["warnings"].extend(warnings)
    validate_post_merge(cfg)
    validate_github_app(cfg)
    validate_gui_gate(cfg)
    validate_allowed_workflows(cfg)
    atlas_policy(cfg)
    api_credits.validate(cfg)
    api_credits.attach(cfg)
    configure_warmup(cfg, user)
    for name, project in cfg["projects"].items():
        project["maintenance"] = maintenance_policy(cfg, name)
    return cfg


def validate_host_pressure(cfg):
    for section, key, optional in (("host", "max_load", True),
                                   ("host", "volume_slow_seconds", False),
                                   ("tick", "max_minutes", False)):
        table = cfg.get(section)
        if not isinstance(table, dict):
            if section == "host":
                continue  # apply_host_envelope repairs malformed host tables
            raise ValueError(f"{section} must be a table")
        value = table.get(key)
        if optional and value is None:
            continue
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0):
            raise ValueError(f"{section}.{key} must be a positive finite number")


def validate_plan_check(cfg):
    policy = cfg["plan_check"]
    if not isinstance(policy, dict):
        raise ValueError("plan_check must be a table")
    if policy.get("min_size") not in ("s", "m", "l"):
        raise ValueError("plan_check.min_size must be s, m, or l")


def validate_workflow_names(value):
    if (not isinstance(value, list)
            or any(not isinstance(name, str)
                   or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.ya?ml", name)
                   for name in value)):
        raise ValueError("allowed_workflows must be a list of workflow filenames")
    return value


def validate_allowed_workflows(cfg):
    for section in [cfg["defaults"], *cfg["projects"].values()]:
        if "allowed_workflows" in section:
            validate_workflow_names(section["allowed_workflows"])


def validate_review_stall_hours(cfg):
    """Validate the per-project review/fix capacity-stall threshold."""
    for scope, value in [("defaults", cfg.get("defaults", {}).get("review_stall_hours"))] + [
            (f"project {name!r}", project_policy(cfg, name).get("review_stall_hours"))
            for name in cfg.get("projects", {})]:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0):
            raise ValueError(f"{scope}: review_stall_hours must be finite and strictly positive")


def validate_background(cfg):
    """Validate per-project `background` and the [scheduling] background knobs."""
    for scope, value in [("defaults", cfg.get("defaults", {}).get("background", False))] + [
            (f"project {name!r}", project_policy(cfg, name).get("background", False))
            for name in cfg.get("projects", {})]:
        if type(value) is not bool:
            raise ValueError(f"{scope}: background must be a boolean")
    sched = cfg.get("scheduling", {})
    reserve = sched.get("background_reserve_slots", 2)
    if type(reserve) is not int or reserve < 0:
        raise ValueError("scheduling.background_reserve_slots must be a non-negative integer")
    margin = sched.get("background_quota_margin", 20)
    if (isinstance(margin, bool) or not isinstance(margin, (int, float))
            or not math.isfinite(margin) or not 0 <= margin <= 100):
        raise ValueError("scheduling.background_quota_margin must be a number from 0 to 100")


ATLAS_PHASES = ("idea", "prototype", "onboarded", "building", "steady")


def atlas_policy(cfg):
    """Validated [atlas] settings (defaults filled in); raises ValueError."""
    raw = cfg.get("atlas", {})
    if not isinstance(raw, dict):
        raise ValueError("atlas must be a table")
    out = _merge(DEFAULTS["atlas"], raw)
    for key in ("scan_roots", "ignore"):
        v = out[key]
        if (not isinstance(v, list)
                or any(not isinstance(x, str) or not x.strip() for x in v)):
            raise ValueError(f"atlas.{key} must be a list of non-empty strings")
    intake = out["intake_project"]
    if not isinstance(intake, str):
        raise ValueError("atlas.intake_project must be a string")
    if intake.strip() and intake not in {p["name"] for p in enabled_projects(cfg)}:
        raise ValueError(f"atlas.intake_project {intake!r} must name an enabled project")
    if not isinstance(out["phase"], dict):
        raise ValueError("atlas.phase must be a table")
    for k, v in out["phase"].items():
        if not isinstance(k, str) or not k.strip():
            raise ValueError("atlas.phase keys must be non-empty strings")
        if v not in ATLAS_PHASES:
            raise ValueError(f"atlas.phase {k!r} must be one of {', '.join(ATLAS_PHASES)}")
    return out


def validate_post_merge(cfg):
    """Validate effective operator contracts, including nested project overlays."""
    policies = [("defaults", cfg["defaults"])] + [
        (f"project {name!r}", project_policy(cfg, name)) for name in cfg["projects"]]
    for scope, policy in policies:
        pm = policy.get("post_merge")
        prefix = f"{scope}: post_merge"
        if not isinstance(pm, dict):
            raise ValueError(f"{prefix} must be a table")
        unknown = set(pm) - set(DEFAULT_POST_MERGE)
        if unknown:
            raise ValueError(f"{prefix}: unknown fields {', '.join(sorted(unknown))}")
        for key in ("enabled", "auto_revert"):
            if type(pm[key]) is not bool:
                raise ValueError(f"{prefix}.{key} must be a boolean")
        for key, choices in (("deploy_strategy", ("command", "watch")),
                             ("live_strategy", ("command", "mahler", "github"))):
            if pm[key] not in choices:
                raise ValueError(f"{prefix}.{key} must be {' or '.join(choices)}")
        for key in ("deploy_command", "live_command", "environment"):
            if not isinstance(pm[key], str):
                raise ValueError(f"{prefix}.{key} must be a string")
        timeout = pm["timeout_seconds"]
        if type(timeout) is not int or not 1 <= timeout <= 86400:
            raise ValueError(f"{prefix}.timeout_seconds must be an integer from 1 to 86400")
        if pm["live_strategy"] != "command" and pm["live_command"].strip():
            raise ValueError(f"{prefix}.live_command must be empty for built-in strategies")
        if pm["enabled"]:
            for key in (("environment", "live_command") if pm["live_strategy"] == "command"
                        else ("environment",)):
                if not pm[key].strip():
                    raise ValueError(f"{prefix}.{key} is required when enabled")
            if pm["deploy_strategy"] == "command" and not pm["deploy_command"].strip():
                raise ValueError(f"{prefix}.deploy_command is required for command strategy")
            if pm["deploy_strategy"] == "watch" and pm["deploy_command"].strip():
                raise ValueError(f"{prefix}.deploy_command must be empty for watch strategy")
            if not isinstance(policy.get("smoke", ""), str):
                raise ValueError(f"{prefix}: smoke must be a command string")


def resolve_github_app_provider(cfg, pol):
    """Resolve (provider_name, provider_dict) for a project policy, or (None, None)."""
    if isinstance(pol, str):
        pol = project_policy(cfg, pol)

    explicit_provider = pol.get("github_provider") or (
        pol.get("github_app") if isinstance(pol.get("github_app"), str) else None
    )

    if "github_apps" in cfg and not isinstance(cfg["github_apps"], dict):
        raise ValueError("github_apps must be a table")

    if "github_app" in cfg and not isinstance(cfg["github_app"], dict):
        raise ValueError("github_app must be a table")

    named_apps = cfg.get("github_apps") or {}
    default_app = cfg.get("github_app") or {}

    if explicit_provider:
        if isinstance(named_apps, dict) and explicit_provider in named_apps:
            p_dict = named_apps[explicit_provider]
            if not isinstance(p_dict, dict):
                raise ValueError(f"github_apps.{explicit_provider} must be a table")
            return explicit_provider, p_dict
        if isinstance(default_app, dict) and explicit_provider in default_app and isinstance(default_app[explicit_provider], dict):
            return explicit_provider, default_app[explicit_provider]
        if explicit_provider in ("default", "personal") and default_app:
            return "default", default_app
        return explicit_provider, None

    # No explicit provider requested
    if "github_app_installation_id" in pol or gh_account_of(pol) == DEFAULT_ACCOUNT:
        if isinstance(default_app, dict) and any(k in default_app for k in ("app_id", "installation_id", "private_key_path")):
            return "default", default_app
        if isinstance(named_apps, dict) and "personal" in named_apps:
            return "personal", named_apps["personal"]
        if isinstance(named_apps, dict) and "default" in named_apps:
            return "default", named_apps["default"]

    return None, None


def github_app_settings(cfg, pol):
    """Resolve only conductor configuration; never export it through run_env."""
    if isinstance(pol, str):
        pol = project_policy(cfg, pol)
    provider_name, app = resolve_github_app_provider(cfg, pol)
    if provider_name is not None and app is None:
        proj_name = pol.get("name", "project")
        raise ValueError(f"project {proj_name!r}: unknown github_provider {provider_name!r}")

    installation = pol.get("github_app_installation_id", app.get("installation_id") if app else None)
    if not app and installation is None:
        return None

    if app and "repositories" in app:
        repos = app["repositories"]
        if not isinstance(repos, (list, tuple)):
            label = f"github_apps.{provider_name}" if provider_name and provider_name != "default" else "github_app"
            raise ValueError(f"{label}: repositories must be a list of repository names")
        proj_repo = pol.get("repo", "")
        repo_base = proj_repo.rsplit("/", 1)[-1]
        if proj_repo not in repos and repo_base not in repos:
            if pol.get("github_provider") or isinstance(pol.get("github_app"), str):
                proj_name = pol.get("name", "project")
                raise ValueError(f"project {proj_name!r}: repository is not authorized by selected github_provider {provider_name!r}")
            return None

    label = f"github_apps.{provider_name}" if provider_name and provider_name != "default" else "github_app"
    for key, value in (("app_id", app.get("app_id") if app else None), ("installation_id", installation)):
        text = str(value or "")
        if isinstance(value, bool) or not text.isascii() or not text.isdigit() or int(value) <= 0:
            raise ValueError(f"{label} requires a positive {key}; "
                             "set it globally or override the project's installation id")
    key_path = app.get("private_key_path") if app else None
    if app and "private_key_path" not in app and "private_key" in app:
        raise ValueError(f"{label}: private_key is unsupported; use private_key_path "
                         "with the path to the private key file")
    if not isinstance(key_path, str) or not key_path.strip() or "\x00" in key_path:
        raise ValueError(f"{label} requires private_key_path")

    if "github_app_installation_id" not in pol and gh_account_of(pol) != DEFAULT_ACCOUNT and not (
        pol.get("github_provider") or (pol.get("github_app") if isinstance(pol.get("github_app"), str) else None)
    ):
        return None
    return str(app["app_id"]), str(installation), key_path


def project_github_app_cache_dir(cfg, pol):
    """Return the private token cache directory for the project's provider."""
    if isinstance(pol, str):
        pol = project_policy(cfg, pol)
    provider_name, _ = resolve_github_app_provider(cfg, pol)
    if provider_name in (None, "default", "personal"):
        return os.path.join(STATE, "github-app-tokens")
    return os.path.join(STATE, "github-app-tokens", provider_name)


def project_github_app(cfg, pol, cache_dir=None):
    """Resolve the GitHub App installation for conductor or agent use.

    Returns a mahler.github_app.Installation instance or None if no App
    is configured for the project. Never places the App id, installation id,
    or private-key path in run environment variables (D47).
    """
    from . import github_app

    if isinstance(pol, str):
        pol = project_policy(cfg, pol)
    settings = github_app_settings(cfg, pol)
    if settings is None:
        return None
    cache = cache_dir or project_github_app_cache_dir(cfg, pol)
    return github_app.Installation(*settings, cache_dir=cache)


def validate_github_app(cfg):
    named_apps = cfg.get("github_apps", {})
    if named_apps:
        if not isinstance(named_apps, dict):
            raise ValueError("github_apps must be a table")
        for name, p_dict in named_apps.items():
            if not isinstance(p_dict, dict):
                raise ValueError(f"github_apps.{name} must be a table")
            if "app_id" in p_dict:
                val = p_dict["app_id"]
                text = str(val or "")
                if isinstance(val, bool) or not text.isascii() or not text.isdigit() or int(val) <= 0:
                    raise ValueError(f"github_apps.{name} requires a positive app_id; "
                                     "set it globally or override the project's installation id")
            if p_dict.get("installation_id") is not None:
                val = p_dict["installation_id"]
                text = str(val or "")
                if isinstance(val, bool) or not text.isascii() or not text.isdigit() or int(val) <= 0:
                    raise ValueError(f"github_apps.{name} requires a positive installation_id; "
                                     "set it globally or override the project's installation id")
            if "private_key_path" not in p_dict and "private_key" in p_dict:
                raise ValueError(f"github_apps.{name}: private_key is unsupported; use private_key_path "
                                 "with the path to the private key file")
            if "private_key_path" in p_dict:
                kp = p_dict["private_key_path"]
                if not isinstance(kp, str) or not kp.strip() or "\x00" in kp:
                    raise ValueError(f"github_apps.{name} requires private_key_path")
            if "repositories" in p_dict:
                if not isinstance(p_dict["repositories"], (list, tuple)) or not all(
                    isinstance(r, str) and r.strip() for r in p_dict["repositories"]
                ):
                    raise ValueError(f"github_apps.{name}: repositories must be a list of repository names")

    from . import github_pat
    pat_projects = github_pat.validate(cfg)
    projects = list(cfg.get("projects", {}).items())
    app = cfg.get("github_app", {})
    if not projects or not isinstance(app, dict) or app.get("installation_id") is not None:
        github_app_settings(cfg, {})
    for proj_name, project in projects:
        proj_policy = {**project, "name": proj_name}
        if proj_name in pat_projects:
            continue
        settings = github_app_settings(cfg, proj_policy)
        require_scoped = (
            project.get("require_scoped_identity")
            or project.get("require_scoped_run_identity")
            or (cfg.get("defaults") or {}).get("require_scoped_identity")
            or (cfg.get("defaults") or {}).get("require_scoped_run_identity")
        )
        if require_scoped:
            if settings is None:
                provider_name, p_dict = resolve_github_app_provider(cfg, proj_policy)
                if provider_name and p_dict and "repositories" in p_dict:
                    repo = project.get("repo", "")
                    repo_base = repo.rsplit("/", 1)[-1]
                    if repo not in p_dict["repositories"] and repo_base not in p_dict["repositories"]:
                        raise ValueError(f"project {proj_name!r}: GitHub provider {provider_name!r} does not cover repository {repo!r}")
                raise ValueError(f"project {proj_name!r}: requires scoped run identity but no approved GitHub provider is configured")


def settings(cfg):
    """Credential-free editable projection used by the operator console.

    Routes can live at the global, account, or project level.  Returning each
    scope separately avoids silently showing an inherited global route as an
    account override, and keeps account login environment variables out of the
    HTTP response entirely.
    """
    model_options = sorted({str(pc.get(key)) for pc in cfg.get("platforms", {}).values()
                            for key in ("model", "sort_model", "build_model")
                            if pc.get(key)})
    platforms = []
    for name, pc in cfg.get("platforms", {}).items():
        if "slot" in pc:
            continue
        platforms.append({
            "name": name,
            "enabled": bool(pc.get("enabled", True)),
            "provider": str(pc.get("kind", "")),
            "model": str(pc.get("model", "")),
            "effort": str(pc.get("effort", "")),
            "sort_model": str(pc.get("sort_model", "")),
            "build_model": str(pc.get("build_model", "")),
        })

    routes = [{"key": "default", "label": "Default", **{
        role: list((cfg.get("routing") or {}).get(role) or []) for role in SETTING_ROLES
    }}]
    for name, account in cfg.get("accounts", {}).items():
        if "routing" in account:
            routes.append({"key": f"account:{name}", "label": f"Account · {name}", **{
                role: list((account.get("routing") or {}).get(role) or [])
                for role in SETTING_ROLES
            }})
    for name, project in cfg.get("projects", {}).items():
        if "routing" in project:
            routes.append({"key": f"project:{name}", "label": f"Project · {name}", **{
                role: list((project.get("routing") or {}).get(role) or [])
                for role in SETTING_ROLES
            }})

    by_tier = cfg.get("concurrency", {}).get("by_tier") or {}
    return {
        "platforms": platforms,
        "provider_options": list(PLATFORM_KINDS),
        "model_options": model_options,
        "group_options": ["@" + name for name in cfg.get("groups", {})],
        "platform_options": list(cfg.get("platforms", {})),
        "routing": routes,
        "concurrency": {
            "total": cfg.get("concurrency", {}).get("total", 2),
            "by_tier": {str(k): v for k, v in by_tier.items()},
        },
        "projects": [{"name": name, "max_parallel": project_policy(cfg, name).get("max_parallel", 1)}
                     for name in cfg.get("projects", {})],
        "scheduler": {key: cfg.get("defaults", {}).get(key) for key in SETTING_TIMERS},
    }


def _settings_int(value, label, minimum=1, maximum=10080):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be a whole number from {minimum} to {maximum}")
    return value


def validate_settings(body, cfg):
    """Validate and normalize a complete settings form before any disk write."""
    if not isinstance(body, dict):
        raise ValueError("settings must be a JSON object")
    required = {"platforms", "routing", "concurrency", "projects", "scheduler"}
    if not required.issubset(body):
        raise ValueError("settings are incomplete; reload the page and try again")

    base_platforms = {name for name, pc in cfg.get("platforms", {}).items() if "slot" not in pc}
    all_platforms = set(cfg.get("platforms", {}))
    platforms = body["platforms"]
    if not isinstance(platforms, list) or {p.get("name") for p in platforms
                                           if isinstance(p, dict)} != base_platforms:
        raise ValueError("platforms must contain each configured platform exactly once")
    if len(platforms) != len(base_platforms):
        raise ValueError("platform names must be unique")
    clean_platforms = []
    for item in platforms:
        name = item.get("name")
        provider = item.get("provider")
        enabled = item.get("enabled")
        if provider not in PLATFORM_KINDS:
            raise ValueError(f"platform {name}: unknown provider {provider!r}")
        if not isinstance(enabled, bool):
            raise ValueError(f"platform {name}: enabled must be true or false")
        clean = {"name": name, "provider": provider, "enabled": enabled}
        for key in ("model", "effort", "sort_model", "build_model"):
            value = item.get(key, "")
            if not isinstance(value, str) or len(value) > 200 or "\n" in value or "\r" in value:
                raise ValueError(f"platform {name}: {key} must be a single line under 200 characters")
            clean[key] = value.strip()
        clean_platforms.append(clean)

    expected_routes = {r["key"] for r in settings(cfg)["routing"]}
    routes = body["routing"]
    if (not isinstance(routes, list) or len(routes) != len(expected_routes)
            or {r.get("key") for r in routes if isinstance(r, dict)} != expected_routes):
        raise ValueError("routing scopes changed; reload the page and try again")
    route_options = all_platforms | {"@" + name for name in cfg.get("groups", {})}
    clean_routes = []
    for route in routes:
        clean = {"key": route["key"]}
        for role in SETTING_ROLES:
            names = route.get(role)
            if (not isinstance(names, list) or any(not isinstance(n, str) or n not in route_options
                                                 for n in names)
                    or len(names) != len(set(names))):
                raise ValueError(f"{route['key']} {role} route must contain unique configured platforms or @groups")
            clean[role] = names
        clean_routes.append(clean)

    concurrency = body["concurrency"]
    if not isinstance(concurrency, dict) or not isinstance(concurrency.get("by_tier"), dict):
        raise ValueError("concurrency must include total and by_tier")
    clean_concurrency = {"total": _settings_int(concurrency.get("total"), "concurrency total", 1, 64),
                         "by_tier": {}}
    for tier, value in concurrency["by_tier"].items():
        if str(tier) not in ("1", "2", "3", "4"):
            raise ValueError("concurrency tiers must be 1 through 4")
        if value in (None, ""):
            continue
        clean_concurrency["by_tier"][str(tier)] = _settings_int(
            value, f"tier {tier} concurrency", 1, 64)

    expected_projects = set(cfg.get("projects", {}))
    projects = body["projects"]
    if (not isinstance(projects, list) or len(projects) != len(expected_projects)
            or {p.get("name") for p in projects if isinstance(p, dict)} != expected_projects):
        raise ValueError("projects changed; reload the page and try again")
    clean_projects = [{"name": p["name"], "max_parallel": _settings_int(
        p.get("max_parallel"), f"project {p.get('name')} max_parallel", 1, 64)} for p in projects]

    scheduler = body["scheduler"]
    if not isinstance(scheduler, dict) or not all(key in scheduler for key in SETTING_TIMERS):
        raise ValueError("scheduler settings are incomplete")
    clean_scheduler = {key: _settings_int(scheduler[key], key) for key in SETTING_TIMERS}
    clean = {"platforms": clean_platforms, "routing": clean_routes,
             "concurrency": clean_concurrency, "projects": clean_projects,
             "scheduler": clean_scheduler}
    candidate = copy.deepcopy(cfg)
    original = candidate.pop("_envelope", {}).get("configured", {})
    for key in ("host", "platforms"):
        if key in original:
            candidate[key] = original[key]
    violations = envelope_violations(_apply_settings(candidate, clean))
    if violations:
        raise ValueError(violations[0])
    return clean


def _apply_settings(user, clean):
    user = copy.deepcopy(user)
    for item in clean["platforms"]:
        dst = user.setdefault("platforms", {}).setdefault(item["name"], {})
        dst.update(enabled=item["enabled"], kind=item["provider"])
        for key in ("model", "effort", "sort_model", "build_model"):
            if item[key] or key in dst:
                dst[key] = item[key]
    for route in clean["routing"]:
        key = route["key"]
        if key == "default":
            dst = user.setdefault("routing", {})
        else:
            scope, name = key.split(":", 1)
            dst = user.setdefault("accounts" if scope == "account" else "projects", {}).setdefault(
                name, {}).setdefault("routing", {})
        dst.update({role: list(route[role]) for role in SETTING_ROLES})
    user["concurrency"] = {"total": clean["concurrency"]["total"]}
    if clean["concurrency"]["by_tier"]:
        user["concurrency"]["by_tier"] = {int(k): v for k, v in clean["concurrency"]["by_tier"].items()}
    for project in clean["projects"]:
        user.setdefault("projects", {}).setdefault(project["name"], {})["max_parallel"] = project["max_parallel"]
    user.setdefault("defaults", {}).update(clean["scheduler"])
    return user


_BARE_TOML_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_key(value):
    value = str(value)
    return value if _BARE_TOML_KEY.match(value) else _toml_string(value)


def _toml_string(value):
    escaped = (value.replace("\\", "\\\\").replace('"', '\\"')
               .replace("\b", "\\b").replace("\t", "\\t")
               .replace("\n", "\\n").replace("\f", "\\f").replace("\r", "\\r"))
    return f'"{escaped}"'


def _toml_value(value):
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and math.isfinite(value):
        return repr(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (list, tuple)) and not any(isinstance(x, dict) for x in value):
        return "[" + ", ".join(_toml_value(x) for x in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items()) + " }"
    raise ValueError(f"cannot serialize {type(value).__name__} to TOML")


def dumps_toml(data):
    """Small deterministic TOML writer for config's standard-library types."""
    lines = []

    def table(path, values, array=False):
        scalar = [(k, v) for k, v in values.items()
                  if not isinstance(v, dict) and not (isinstance(v, list) and v and isinstance(v[0], dict))]
        children = [(k, v) for k, v in values.items() if isinstance(v, dict)]
        arrays = [(k, v) for k, v in values.items()
                  if isinstance(v, list) and v and isinstance(v[0], dict)]
        if path:
            if lines and lines[-1] != "":
                lines.append("")
            heading = ".".join(_toml_key(p) for p in path)
            lines.append(f"[[{heading}]]" if array else f"[{heading}]")
        lines.extend(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in scalar)
        for key, child in children:
            table(path + [key], child)
        for key, entries in arrays:
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("TOML arrays may not mix tables and scalar values")
                table(path + [key], entry, array=True)

    root_scalars = {k: v for k, v in data.items() if not isinstance(v, dict)}
    for key, value in root_scalars.items():
        if isinstance(value, list) and value and isinstance(value[0], dict):
            for entry in value:
                table([key], entry, array=True)
        else:
            lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    for key, value in data.items():
        if isinstance(value, dict):
            table([key], value)
    return "\n".join(lines).rstrip() + "\n"


def _write_private(path, encoded):
    parent = os.path.dirname(os.path.abspath(path))
    ensure_private_dir(parent)
    fd, tmp = tempfile.mkstemp(prefix=".config.", suffix=".toml", dir=parent)
    try:
        try:
            os.fchmod(fd, 0o600)
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        try:
            dfd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save_settings(body, path=None):
    """Validate settings and atomically persist them to config.toml."""
    path = path or CONFIG_PATH
    user = {}
    if os.path.exists(path):
        with open(path, "rb") as fh:
            user = tomllib.load(fh)
    current = resolve_platforms(_merge(DEFAULTS, user))
    clean = validate_settings(body, current)
    updated = _apply_settings(user, clean)
    candidate = _merge(DEFAULTS, updated)
    resolved_candidate = resolve_platforms(candidate)
    validate_accounts(resolved_candidate)
    encoded = dumps_toml(updated)
    # Prove our serialization before replacing the operator's config.
    parsed = tomllib.loads(encoded)
    resolve_platforms(_merge(DEFAULTS, parsed))

    _write_private(path, encoded)
    return settings(load(path))


DEFAULT_ACCOUNT = "personal"

# Variables that can carry a login. A run on another account never inherits
# them from the daemon's own environment, only from its account's `env`.
CREDENTIAL_VARS = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CONFIG_DIR", "COPILOT_HOME", "COPILOT_GITHUB_TOKEN", "GH_TOKEN",
    "GITHUB_TOKEN", "GH_CONFIG_DIR", "GH_HOST", "OPENAI_API_KEY", "CODEX_API_KEY",
    "CODEX_HOME",
)

GH_IDENTITY_VARS = ("GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN", "GH_HOST")


def gh_identity_env(cfg, pol):
    """The GitHub-identity variables for the project's gh_account, as a dict
    and a list of names to drop, or None meaning 'drop them all'."""
    gh_acct = gh_account_of(pol)
    acct = cfg.get("accounts", {}).get(gh_acct, {})
    acct_env = acct.get("env") or {}
    
    if gh_acct == DEFAULT_ACCOUNT and not acct_env:
        return None
        
    result = {}
    drop = []
    for var in GH_IDENTITY_VARS:
        if var in acct_env:
            result[var] = os.path.expanduser(str(acct_env[var]))
        else:
            drop.append(var)
    return result, drop


def account_of(conf):
    """The account a platform or project policy belongs to."""
    return conf.get("account") or DEFAULT_ACCOUNT


def accounts_of(conf):
    """The accounts a policy may spend, in declared order (D26). Platforms
    stay single-account (D25); a project may name `accounts = [...]` instead
    of the singular `account`, which still reads as one account either way."""
    accts = conf.get("accounts")
    if accts is None:
        return [account_of(conf)]
    return list(accts)


def size_target_of(pol):
    """The project's compute strategy (size:s decomposition vs standard sizing)."""
    val = pol.get("size_target")
    if val is None:
        if all(a != DEFAULT_ACCOUNT for a in accounts_of(pol)):
            val = "s"
        else:
            val = ""
    if val not in ("", "s"):
        return ""
    return val


def gh_account_of(conf):
    """The GitHub identity a project's sync, PRs, merges and comments use
    (D26): its own gh_account when set, else its first declared account."""
    return conf.get("gh_account") or accounts_of(conf)[0]


ACCOUNT_MODES = ("order", "equal", "priority")


def account_mode_of(conf):
    """How a multi-account project's declared accounts are routed (D26).

    "order" (default) tries them in declared order, spending the first with
    headroom — a fallback chain. "equal" merges every account's candidate
    list round-robin instead, so a genuinely dual-use project doesn't exhaust
    one account's whole list before an idle other account is ever tried.
    "priority" follows the project's own routing table as one exact order
    across all declared accounts; account membership is still enforced.
    """
    mode = conf.get("account_mode", "order")
    if mode not in ACCOUNT_MODES:
        raise ValueError(f"account_mode must be one of {ACCOUNT_MODES}, "
                         f"got {mode!r} (DESIGN D26)")
    return mode


def validate_accounts(cfg, *, check_max_runs=True):
    """Validate routing/account policy before the scheduler can spend quota."""
    def finite_number(value):
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value))

    defined = {DEFAULT_ACCOUNT, *cfg.get("accounts", {})}
    for scope, conf in [("global", cfg), ("defaults", cfg.get("defaults", {})),
                        *cfg.get("projects", {}).items()]:
        if conf.get("routing_mode", "list") not in ("list", "measured"):
            raise ValueError(f"{scope}: routing_mode must be list or measured")
    for scope, conf in [("defaults", cfg.get("defaults", {})),
                        *cfg.get("projects", {}).items()]:
        for key in ("screenshot", "screenshot_environment", "screenshot_bypass_secret_file"):
            if not isinstance(conf.get(key, ""), str):
                raise ValueError(f"{scope}: {key} must be a string")
        paths = conf.get("screenshot_path", [])
        if (not isinstance(paths, list)
                or any(not isinstance(path, str) or not os.path.isabs(path)
                       or os.pathsep in path or "\x00" in path for path in paths)):
            raise ValueError(f"{scope}: screenshot_path must be a list of absolute "
                             "directories without empty or PATH-separated entries")
        if type(conf.get("screenshot_preview_non_personal", False)) is not bool:
            raise ValueError(f"{scope}: screenshot_preview_non_personal must be a boolean")
        timeout = conf.get("screenshot_timeout_seconds", 45)
        if type(timeout) is not int or not 1 <= timeout <= 60:
            raise ValueError(f"{scope}: screenshot_timeout_seconds must be an integer from 1 to 60")
        if not isinstance(conf.get("review_context", ""), str):
            raise ValueError(f"{scope}: review_context must be a string")
        if type(conf.get("dependency_prs", True)) is not bool:
            raise ValueError(f"{scope}: dependency_prs must be a boolean")
        cap = conf.get("dependency_prs_daily_cap", 3)
        if type(cap) is not int or cap < 1:
            raise ValueError(f"{scope}: dependency_prs_daily_cap must be a positive integer")
        value = conf.get("review_green_rounds", 2)
        if type(value) is not int or value < 1:
            raise ValueError(f"{scope}: review_green_rounds must be a positive integer")
    group_accounts = {}
    for name, pconf in cfg.get("platforms", {}).items():
        if pconf.get("cost_class", "free") not in ("free", "paid"):
            raise ValueError(f"platform {name!r}: cost_class must be free or paid")
        tier = pconf.get("tier", 1)
        if not isinstance(tier, int) or isinstance(tier, bool) or tier < 1:
            raise ValueError(f"platform {name!r}: tier must be a positive integer")
        max_runs = pconf.get("max_runs", 1)
        if check_max_runs and (not isinstance(max_runs, int) or isinstance(max_runs, bool)
                               or max_runs < 1):
            raise ValueError(f"platform {name!r}: max_runs must be a positive integer")
        minimum, maximum = pconf.get("min_size"), pconf.get("max_size")
        for label, value in (("min_size", minimum), ("max_size", maximum)):
            if value not in (None, "", "s", "m", "l"):
                raise ValueError(f"platform {name!r}: {label} must be s, m, or l")
        if minimum and maximum and "sml".index(minimum) > "sml".index(maximum):
            raise ValueError(f"platform {name!r}: min_size must not exceed max_size")
        soft, hard = pconf.get("soft", {}), pconf.get("hard", {})
        if not isinstance(soft, dict) or not isinstance(hard, dict):
            raise ValueError(f"platform {name!r}: soft and hard must be quota tables")
        for window in set(soft) | set(hard):
            values = [("soft", soft.get(window)), ("hard", hard.get(window))]
            for label, value in values:
                if value is not None and (not finite_number(value) or not 0 <= value <= 100):
                    raise ValueError(f"platform {name!r}: {label}.{window} must be 0..100")
            if soft.get(window) is not None and hard.get(window) is not None \
                    and soft[window] > hard[window]:
                raise ValueError(f"platform {name!r}: soft.{window} must not exceed "
                                 f"hard.{window}")
        account = account_of(pconf)
        if account not in defined:
            raise ValueError(f"platform {name!r}: account {account!r} is not defined")
        if (pconf.get("kind") == "claude" and not pconf.get("api_credits")
                and account != DEFAULT_ACCOUNT):
            account_env = (cfg.get("accounts", {}).get(account) or {}).get("env") or {}
            if not str(account_env.get("CLAUDE_CONFIG_DIR") or "").strip():
                raise ValueError(
                    f"platform {name!r}: non-personal Claude accounts require "
                    f"CLAUDE_CONFIG_DIR (DESIGN D25)"
                )
        group = pconf.get("quota_group", name)
        owner = group_accounts.setdefault(group, account)
        if owner != account:
            raise ValueError(f"quota_group {group!r} is shared by accounts {owner!r} "
                             f"and {account!r} (DESIGN D25)")
    for name, proj in cfg.get("projects", {}).items():
        if "account" in proj and "accounts" in proj:
            raise ValueError(f"project {name!r} sets both 'account' and "
                             "'accounts' — one or the other (DESIGN D26)")
        if "accounts" in proj:
            accts = proj["accounts"]
            if not (isinstance(accts, list) and accts
                    and all(isinstance(a, str) and a for a in accts)):
                raise ValueError(f"project {name!r}: 'accounts' must be a "
                                 "non-empty list of account names (DESIGN D26)")
            if len(set(accts)) != len(accts):
                raise ValueError(f"project {name!r}: 'accounts' must not contain duplicates")
        unknown = [account for account in accounts_of(proj) if account not in defined]
        if unknown:
            raise ValueError(f"project {name!r}: account {unknown[0]!r} is not defined")
        gh_account = gh_account_of(proj)
        if gh_account not in defined:
            raise ValueError(f"project {name!r}: gh_account {gh_account!r} is not defined")
        if gh_account != DEFAULT_ACCOUNT and proj.get("repo"):
            gh_env = (cfg.get("accounts", {}).get(gh_account) or {}).get("env") or {}
            has_cli_identity = any(
                str(gh_env.get(var) or "").strip()
                for var in ("GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN")
            )
            provider, app = resolve_github_app_provider(cfg, proj)
            has_scoped_app = provider is not None and app is not None
            if not has_cli_identity and not has_scoped_app:
                raise ValueError(
                    f"project {name!r}: gh_account {gh_account!r} requires "
                    "GH_CONFIG_DIR, GH_TOKEN, GITHUB_TOKEN, or a scoped GitHub App "
                    "(DESIGN D25)"
                )
        if proj.get("size_target") not in (None, "", "s"):
            raise ValueError(f"project {name!r}: size_target must be empty or s")
        if "account_mode" in proj and proj["account_mode"] not in ACCOUNT_MODES:
            raise ValueError(f"project {name!r}: account_mode must be one of "
                             f"{ACCOUNT_MODES} (DESIGN D26)")
        if proj.get("account_mode") == "priority":
            routing = proj.get("routing")
            if not isinstance(routing, dict) or not routing:
                raise ValueError(f"project {name!r}: account_mode = 'priority' "
                                 "requires a project routing table (DESIGN D26)")
            declared = set(accounts_of(proj))
            for role, route in routing.items():
                if role not in SETTING_ROLES or not isinstance(route, list) or not route:
                    raise ValueError(f"project {name!r}: priority routing {role!r} "
                                     "must be a non-empty platform list")
                if any(not isinstance(entry, str) for entry in route):
                    raise ValueError(f"project {name!r}: priority routing names "
                                     "unknown platform (expected a string)")
                warnings = []
                expanded = expand_route(cfg, route, warnings)
                if warnings:
                    raise ValueError(f"project {name!r}: priority routing: {warnings[0]}")
                for platform in expanded:
                    pconf = cfg.get("platforms", {}).get(platform)
                    if not isinstance(platform, str) or pconf is None:
                        raise ValueError(f"project {name!r}: priority routing names "
                                         f"unknown platform {platform!r}")
                    if account_of(pconf) not in declared:
                        raise ValueError(f"project {name!r}: priority routing platform "
                                         f"{platform!r} spends undeclared account "
                                         f"{account_of(pconf)!r}")

    burst = cfg.get("burst") or {}
    _validate_burst_groups(cfg)
    burst_soft, burst_hard = burst.get("soft", 90), burst.get("hard", 97)
    if (not finite_number(burst_soft) or not finite_number(burst_hard)
            or not 0 <= burst_soft <= burst_hard < 100):
        raise ValueError("burst soft/hard must satisfy 0 <= soft <= hard < 100 "
                         "(DESIGN D23 never spends paid overage)")

    measure = _merge(DEFAULT_MEASURE, cfg.get("measure") or {})
    if (not isinstance(measure["min_attempts"], int)
            or isinstance(measure["min_attempts"], bool) or measure["min_attempts"] < 1):
        raise ValueError("measure.min_attempts must be a positive integer")
    if (not isinstance(measure["window_days"], int)
            or isinstance(measure["window_days"], bool) or measure["window_days"] < 1):
        raise ValueError("measure.window_days must be a positive integer")
    for table in ("bars", "explore_share"):
        values = measure.get(table)
        if not isinstance(values, dict) or any(
                not finite_number(value) or not 0 <= value <= 1
                for value in values.values()):
            raise ValueError(f"measure.{table} values must be between 0 and 1")
    for group, qconf in (cfg.get("quota_groups") or {}).items():
        weight = (qconf or {}).get("cost_weight", 1.0) if isinstance(qconf, dict) else None
        if not finite_number(weight) or weight < 0:
            raise ValueError(f"quota_group {group!r}: cost_weight must be non-negative")


def run_env(cfg, account, base=None):
    """The environment for anything spending `account`'s logins, or None for
    this machine's own account with no overrides (inherit as-is). Fails closed:
    an account the config doesn't define raises rather than falling back."""
    acct = cfg.get("accounts", {}).get(account)
    if acct is None:
        if account == DEFAULT_ACCOUNT:
            return None
        raise ValueError(f"account {account!r} is not defined under [accounts]")
    env = dict(os.environ if base is None else base)
    if account != DEFAULT_ACCOUNT:
        for var in CREDENTIAL_VARS:
            env.pop(var, None)
    for k, v in (acct.get("env") or {}).items():
        env[k] = os.path.expanduser(str(v))
    return env


_project_policy_cache = contextvars.ContextVar("project_policy_cache", default=None)


@contextmanager
def cache_project_policies(cfg):
    token = _project_policy_cache.set((cfg, {}))
    try:
        yield
    finally:
        _project_policy_cache.reset(token)


def project_policy(cfg, name):
    """Defaults overlaid with one project's own entry."""
    cache = _project_policy_cache.get()
    if cache is not None and cache[0] is cfg and name in cache[1]:
        return cache[1][name]
    defaults = cfg.get("defaults") or {}
    pol = {**_merge(defaults, cfg.get("projects", {}).get(name, {})), "name": name}
    pol.setdefault("explore", DEFAULT_ACCOUNT in accounts_of(pol))
    if cache is not None and cache[0] is cfg:
        cache[1][name] = pol
    return pol


def maintenance_policy(cfg, name):
    """Effective D20 policy, including validated project-defined passes."""
    pol = _merge(DEFAULT_MAINTENANCE,
                 project_policy(cfg, name).get("maintenance", {}))
    custom = pol.get("custom", {})
    valid = {}
    logger = logging.getLogger(__name__)
    limit = pol.get("max_in_flight")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        logger.warning("project %r: invalid maintenance.max_in_flight %r; using 1",
                       name, limit)
        pol["max_in_flight"] = 1
    if not isinstance(custom, dict):
        logger.warning("project %r: skipping maintenance.custom: expected a table", name)
        custom = {}
    for key, definition in custom.items():
        if key in MAINTENANCE_PASSES:
            logger.warning("project %r: skipping custom maintenance pass %r: "
                           "shadows a built-in pass", name, key)
        elif (not isinstance(key, str) or not key.strip()
              or not isinstance(definition, dict)
              or any(not isinstance(definition.get(field), str)
                     or not definition[field].strip() for field in ("title", "text"))):
            logger.warning("project %r: skipping custom maintenance pass %r: "
                           "expected non-empty string title and text", name, key)
        else:
            valid[key] = dict(definition)
    pol["custom"] = valid
    # Invalid custom names must also be removed from an explicit passes list.
    pol["passes"] = list(dict.fromkeys(
        key for key in [*pol["passes"], *valid]
        if key in MAINTENANCE_PASSES or key in valid))
    return pol


def platform_audit_policy(cfg):
    """Global, not per-project (mahler#206): merged with the default shape so
    a minimal test/partial cfg dict (no [platform_audit] section) still has
    every key `Ledger.maintenance_due` and `platform_audit.queue` expect."""
    return _merge(DEFAULT_PLATFORM_AUDIT, cfg.get("platform_audit") or {})


def practices_audit_policy(cfg):
    """Complete global D39 cadence policy, including for minimal configurations.

    The finite checklist lives in PRACTICES_AUDIT_CHECKS, not operator config.
    Return an independent value so callers cannot mutate the input or defaults.
    """
    return _merge(DEFAULT_PRACTICES_AUDIT,
                  copy.deepcopy(cfg.get("practices_audit") or {}))



def ci_duration_policy(cfg, name):
    """Per-project CI duration policy, overlaid from defaults and project config.

    Returns a dict with keys: enabled, workflow, threshold_pct, min_runs,
    window_short_days, window_long_days.  Invalid values fall back to defaults.
    """
    defaults = DEFAULT_CI_DURATION
    pol = project_policy(cfg, name)
    project = pol.get("ci_duration", {})
    if not isinstance(project, dict):
        project = {}
    # Validate and coerce types
    try:
        threshold_pct = int(project.get("threshold_pct", defaults["threshold_pct"]))
        if threshold_pct < 0 or threshold_pct > 100:
            threshold_pct = defaults["threshold_pct"]
    except (ValueError, TypeError):
        threshold_pct = defaults["threshold_pct"]
    try:
        min_runs = int(project.get("min_runs", defaults["min_runs"]))
        if min_runs < 1:
            min_runs = defaults["min_runs"]
    except (ValueError, TypeError):
        min_runs = defaults["min_runs"]
    try:
        window_short_days = int(project.get("window_short_days", defaults["window_short_days"]))
        if window_short_days < 1:
            window_short_days = defaults["window_short_days"]
    except (ValueError, TypeError):
        window_short_days = defaults["window_short_days"]
    try:
        window_long_days = int(project.get("window_long_days", defaults["window_long_days"]))
        if window_long_days < window_short_days:
            window_long_days = defaults["window_long_days"]
    except (ValueError, TypeError):
        window_long_days = defaults["window_long_days"]
    try:
        workflow = project.get("workflow", defaults["workflow"])
        if not isinstance(workflow, str) or not workflow.strip():
            workflow = defaults["workflow"]
    except (ValueError, TypeError):
        workflow = defaults["workflow"]
    try:
        enabled = bool(project.get("enabled", defaults["enabled"]))
    except (ValueError, TypeError):
        enabled = defaults["enabled"]
    result = {
        "enabled": enabled,
        "workflow": workflow,
        "threshold_pct": threshold_pct,
        "min_runs": min_runs,
        "window_short_days": window_short_days,
        "window_long_days": window_long_days,
    }
    # Merge into defaults so per-project overrides take effect
    merged = _merge(defaults, result)
    return merged

def enabled_projects(cfg):
    return [project_policy(cfg, n) for n in cfg["projects"]
            if project_policy(cfg, n).get("enabled")]


# Only install defaults whose login/platform exists on this machine. Explicit
# targets, including an empty list, are authoritative and validated fail-closed.
WARMUP_TARGETS = (
    ("antigravity", "agy", "personal", "agy-gemini"),
    ("chatgpt-work", "codex", "work", "work-codex-gpt1-low"),
    ("chatgpt-makastel", "codex", "work-makastel", "work-codex-makastel-low"),
)


def configure_warmup(cfg, user):
    if "targets" not in user.get("warmup", {}):
        cfg["warmup"]["targets"] = [
            dict(name=n, kind=k, account=a, platform=p,
                 start="05:00", end="24:00", days="weekdays")
            for n, k, a, p in WARMUP_TARGETS
            if p in cfg["platforms"] and
            (a == DEFAULT_ACCOUNT or a in cfg["accounts"])]
    seen, groups = set(), set()
    for target in cfg["warmup"]["targets"]:
        name, account = target["name"], target["account"]
        if not name or name in seen:
            raise ValueError("warmup target names must be unique and nonempty")
        seen.add(name)
        if account != DEFAULT_ACCOUNT and account not in cfg["accounts"]:
            raise ValueError(f"warmup {name}: unknown account {account!r}")
        pc = cfg["platforms"].get(target["platform"])
        if (not pc or pc.get("kind") != target["kind"] or
                account_of(pc) != account or target["kind"] not in ("claude", "agy", "codex")):
            raise ValueError(f"warmup {name}: platform kind/account mismatch")
        if target["kind"] == "agy" and account != DEFAULT_ACCOUNT:
            raise ValueError("warmup agy requires the personal login")
        group = (account, pc.get("quota_group", target["platform"]))
        if group in groups:
            raise ValueError("warmup targets must have distinct quota groups")
        groups.add(group)
        target.setdefault("start", "05:00")
        target.setdefault("end", "24:00")
        target.setdefault("days", "weekdays")
        start, end = target["start"], target["end"]
        valid = lambda v: isinstance(v, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", v)
        if not valid(start) or not (valid(end) or end == "24:00") or start >= end:
            raise ValueError(f"warmup {name}: require 00:00 <= start < end <= 24:00")
        if target["days"] not in ("weekdays", "daily", "off"):
            raise ValueError(f"warmup {name}: days must be weekdays, daily, or off")


def discussion_env(base=None):
    """Personal CLI login only; do not inherit agent/provider customizations."""
    source = os.environ if base is None else base
    env = {k: source[k] for k in ('PATH', 'LANG', 'LC_ALL', 'TMPDIR', 'TERM') if k in source}
    env['HOME'] = HOME
    # Leave CLAUDE_CONFIG_DIR unset so the CLI uses its default personal
    # directory and default keychain service, rather than a named profile.
    return env


def project_pause_key(project):
    return f"project_paused:{project}"


def set_project_max_parallel(project, value, path=None):
    """Change only `[projects.<project>].max_parallel` in config.toml: reload the
    current file, validate, and atomically replace. Returns the effective value."""
    path = path or CONFIG_PATH
    user = {}
    if os.path.exists(path):
        with open(path, "rb") as fh:
            user = tomllib.load(fh)
    current = resolve_platforms(_merge(DEFAULTS, user))
    if project not in {p["name"] for p in enabled_projects(current)}:
        raise ValueError("project must be enabled")
    value = _settings_int(value, f"project {project} max_parallel", 1, 64)
    updated = copy.deepcopy(user)
    updated.setdefault("projects", {}).setdefault(project, {})["max_parallel"] = value
    resolved = resolve_platforms(_merge(DEFAULTS, updated))
    violations = envelope_violations(resolved)
    if violations:
        raise ValueError(violations[0])
    validate_accounts(resolved)
    encoded = dumps_toml(updated)
    resolve_platforms(_merge(DEFAULTS, tomllib.loads(encoded)))
    _write_private(path, encoded)
    return value


TRELLO_LISTS = ("In flight", "Stuck", "Your move", "Done")


def trello_policy(cfg):
    """Absent means disabled; a present table must be complete. Never echo values."""
    from . import redact
    if "trello" not in cfg:
        return None
    raw = cfg["trello"]
    if not isinstance(raw, dict):
        raise ValueError("trello must be a table")
    # Register even incomplete configurations before any diagnostic can escape.
    for field in ("key", "token"):
        if isinstance(raw.get(field), str):
            redact.register(raw[field], min_length=1)
    if set(raw) - {"board", "board_id", "key", "token", "lists"}:
        raise ValueError("trello: unexpected fields")
    if "board" in raw and "board_id" in raw:
        raise ValueError("trello: specify board or board_id, not both")

    def ident(value):
        return (isinstance(value, str) and value and value.isascii()
                and all(c.isalnum() or c in "_-" for c in value))
    for field in ("key", "token"):
        if not ident(raw.get(field)):
            raise ValueError(f"trello.{field} must be a non-empty identifier")
    if "board" in raw:
        trello_board_ref(raw["board"])
    elif not ident(raw.get("board_id")):
        raise ValueError("trello.board_id must be a non-empty identifier")
    if "lists" not in raw and "board" in raw:
        return dict(raw)
    lists = raw.get("lists")
    if not isinstance(lists, dict) or set(lists) != set(TRELLO_LISTS):
        raise ValueError("trello.lists requires In flight, Stuck, Your move, Done")
    for name in TRELLO_LISTS:
        if not ident(lists[name]):
            raise ValueError(f"trello.lists.{name} must be a non-empty identifier")
    if len(set(lists.values())) != 4:
        raise ValueError("trello.lists must contain four distinct IDs")
    return {**raw, "lists": dict(lists)}


def trello_board_ref(url):
    """Board ID or shortLink from https://trello.com/b/<ref>[/<slug>]; never echoes input."""
    import re
    m = (re.fullmatch(r"https://trello\.com/b/([A-Za-z0-9_-]+)(?:/[A-Za-z0-9_.~%-]*)?/?", url)
         if isinstance(url, str) else None)
    if not m:
        raise ValueError("trello.board must be a https://trello.com/b/<id>[/<slug>] URL")
    return m.group(1)
