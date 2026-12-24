"""The ledger: Mahler's execution state (DESIGN D5, D6).

GitHub owns item *content*; this SQLite file owns who holds what right now,
runs, quota samples and the audit log. It is the only lock authority, which is
the one property GitHub labels, lock files and flock can't provide: an atomic
compare-and-set claim whose record outlives the process that took it.

Lease rules (D6), all enforced inside one IMMEDIATE transaction:
  * a live lease held by someone else blocks a claim, except that an
    interactive claim pre-empts an autonomous one (you win) — the displaced
    run is flagged to yield;
  * interactive vs interactive requires an explicit steal;
  * auto vs auto never succeeds (so double assignment is impossible);
  * every grant bumps the item's epoch, a fencing token: a run holding an old
    epoch fails lease_check and must not push or merge.
"""

import hashlib
import itertools
import json
import os
import re
import socket
import secrets
import sqlite3
import statistics
import subprocess
import zlib
from decimal import Decimal
from datetime import datetime, timedelta, timezone

from .config import MAINTENANCE_PASSES, ensure_private_dir
from .redact import redact


# Sustained slow-tick rule (mahler#2332): the median of the latest ticks against the
# median of completed ticks old enough to be the recent normal.
TICK_BASELINE_MIN_AGE = timedelta(hours=6)
TICK_BASELINE_MIN_SAMPLES = 100
TICK_CURRENT_SAMPLES = 6
TICK_SLOW_RATIO = 1.3
TICK_SLOW_MARGIN_SECONDS = 90

# Covers the 60 s launcher cadence plus waiting for green CI before self-update.
MAHLER_POST_MERGE_TIMEOUT_FLOOR = 3600
# Confirmed self-update blockers are never reopened as late-proof recovery.
SELF_UPDATE_BLOCKER_CODES = ("self_update_bad_sha", "self_update_launch_breaker",
                             "self_update_ci_failed", "self_update_gate_rejected")


def transient_gate_rejection(row):
    """A plain tests_failed gate rejection may self-heal when the launcher retries."""
    return (row["failure_code"] == "self_update_gate_rejected"
            and "(tests_failed))" in (row["summary"] or ""))


def is_self_update_blocker(row):
    return (row["failure_code"] in SELF_UPDATE_BLOCKER_CODES
            and not transient_gate_rejection(row))


# Keep duration evidence aligned with outcome_not_started(): launch failures and
# attempts that lost their claim never ran an agent, so their near-zero elapsed
# time says nothing about future run duration.  This exact predicate is shared by
# every duration query and the partial index that serves them.
ESTIMATE_SAMPLE_SQL = (
    "status = 'ended' AND ended_at IS NOT NULL "
    "AND NOT coalesce(outcome = 'not claimed' "
    "OR substr(outcome, 1, 14) = 'launch failed:', 0)"
)

# A console action without an outcome: queued, or claimed by a drain (D27).
OPEN_ACTION_STATUSES = ("pending", "sending")

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_sessions (
    id TEXT PRIMARY KEY, project TEXT NOT NULL, repo TEXT NOT NULL,
    account TEXT NOT NULL, engine TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_turns (
    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES chat_sessions(id),
    ordinal INTEGER NOT NULL, request_id TEXT NOT NULL, user_text TEXT NOT NULL,
    retry_of INTEGER REFERENCES chat_turns(id),
    status TEXT NOT NULL CHECK(status IN ('queued','running','success','error')),
    accepted_at TEXT NOT NULL, deadline_at TEXT NOT NULL,
    worker_token TEXT, heartbeat_at TEXT, completed_at TEXT, result TEXT,
    UNIQUE(session_id, request_id), UNIQUE(session_id, ordinal)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_active ON chat_turns(session_id)
    WHERE status IN ('queued','running');
CREATE TABLE IF NOT EXISTS chat_mutations (
    session_id TEXT NOT NULL REFERENCES chat_sessions(id), operation_id TEXT NOT NULL,
    turn_id INTEGER NOT NULL REFERENCES chat_turns(id), kind TEXT NOT NULL,
    payload TEXT NOT NULL, marker TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK(status IN ('uncertain','confirmed')),
    issue_url TEXT, PRIMARY KEY(session_id, operation_id)
);
CREATE TABLE IF NOT EXISTS chat_turn_mutations (
    turn_id INTEGER NOT NULL REFERENCES chat_turns(id),
    session_id TEXT NOT NULL, operation_id TEXT NOT NULL,
    PRIMARY KEY(turn_id, operation_id)
);
CREATE TABLE IF NOT EXISTS items (
    project          TEXT NOT NULL,
    number           INTEGER NOT NULL,
    title            TEXT,
    issue_body       TEXT,                -- cached GitHub body for console detail (mahler#378)
    state            TEXT NOT NULL DEFAULT 'inbox',
    labels           TEXT NOT NULL DEFAULT '[]',
    priority         INTEGER NOT NULL DEFAULT 2,
    queue_rank       INTEGER,
    depends          TEXT NOT NULL DEFAULT '[]',
    files            TEXT NOT NULL DEFAULT '[]',   -- `## Plan` Files: list (mahler#210)
    pin              TEXT,
    branch           TEXT,
    pr               INTEGER,             -- the PR the conductor opened (D18)
    manual_steps     TEXT,                -- normalized owner handoff; NULL means unknown
    summary          TEXT,                -- the agent's one-line DONE summary
    question         TEXT,                -- the NEEDS-YOU question, sans OPTIONS (mahler#248)
    options          TEXT NOT NULL DEFAULT '[]',  -- its answer choices, JSON list (mahler#248)
    attempts         INTEGER NOT NULL DEFAULT 0,
    setup_fails      INTEGER NOT NULL DEFAULT 0,
    esc_tier         INTEGER NOT NULL DEFAULT 0,
    esc_fails        INTEGER NOT NULL DEFAULT 0,
    epoch            INTEGER NOT NULL DEFAULT 0,
    parent           INTEGER,             -- parent issue number if part of a sub-issue
    created_at       TEXT,
    sorted_at        TEXT,
    state_changed_at TEXT,
    claim_prev_state TEXT,                -- state before an interactive claim (mahler#2322)
    claim_prev_changed_at TEXT,           -- and its state_changed_at
    last_comment_at  TEXT,
    mirror           TEXT,
    PRIMARY KEY (project, number)
);
CREATE TABLE IF NOT EXISTS leases (
    project      TEXT NOT NULL,
    number       INTEGER NOT NULL,
    holder       TEXT NOT NULL,
    kind         TEXT NOT NULL,          -- auto | interactive | primary
    platform     TEXT,
    epoch        INTEGER NOT NULL,
    run_id       INTEGER,
    acquired_at  TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    capacity     INTEGER NOT NULL DEFAULT 1,
    external     INTEGER NOT NULL DEFAULT 0, -- owned by a D24 remote client
    PRIMARY KEY (project, number)
);
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    project     TEXT NOT NULL,
    number      INTEGER NOT NULL,
    role        TEXT NOT NULL,           -- sort | build
    platform    TEXT NOT NULL,
    size        TEXT,                    -- s | m | l at launch, from effective_size (mahler#207)
    epoch       INTEGER NOT NULL,
    pid         INTEGER,
    worktree    TEXT,
    branch      TEXT,
    base_ref    TEXT,
    log_path    TEXT,
    status_path TEXT,
    status      TEXT NOT NULL,           -- running | stopping | ended
    stop_reason TEXT,                    -- quota | preempted | hung | timeout | closed | parked
    outcome     TEXT,
    exit_code   INTEGER,
    yield_at    TEXT,
    nudged      INTEGER NOT NULL DEFAULT 0,
    model       TEXT,                    -- the modelID a stateless route actually used (mahler#141)
    effort      TEXT,
    recipe_sha  TEXT,
    explore     INTEGER NOT NULL DEFAULT 0,
    configured_model TEXT,              -- routing identity; empty means CLI default
    session_id  TEXT,
    routing_role TEXT,                   -- plan uses the sort execution recipe
    tokens_in   INTEGER,
    tokens_cached INTEGER,
    tokens_out  INTEGER,
    tokens_reasoning INTEGER,
    cost_usd    REAL,
    cost_source TEXT,
    credits     REAL,
    quota_used  TEXT,
    requests    INTEGER,                 -- kilo/cline model requests; NULL = unknown (mahler#735)
    request_buckets TEXT,                -- JSON {utc_day: {observed_model: n}}
    request_coverage TEXT,               -- complete | partial; NULL = unknown
    rate_limited INTEGER,                -- 1 when an error-path 429 was observed
    limit_hit   INTEGER,                 -- 1 on a 429, quota or credit limit
    est_mins    REAL,                    -- predicted duration at launch (mahler#59)
    actual_mins REAL,                    -- actual duration on completion (mahler#59)
    started_at  TEXT NOT NULL,
    ended_at    TEXT
);
CREATE TABLE IF NOT EXISTS run_notes (
    project    TEXT NOT NULL,
    run_id     INTEGER NOT NULL,
    number     INTEGER NOT NULL,
    note       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project, run_id)
);
CREATE INDEX IF NOT EXISTS idx_run_notes_item
    ON run_notes(project, number, run_id DESC);
CREATE TABLE IF NOT EXISTS usage (
    platform   TEXT NOT NULL,
    window     TEXT NOT NULL,            -- 5h | weekly
    used_pct   REAL NOT NULL,
    resets_at  TEXT,
    sampled_at TEXT NOT NULL,
    PRIMARY KEY (platform, window)
);
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY,
    at      TEXT NOT NULL,
    project TEXT,
    number  INTEGER,
    kind    TEXT NOT NULL,
    detail  TEXT
);
CREATE TABLE IF NOT EXISTS counters (
    project TEXT NOT NULL,
    name    TEXT NOT NULL,
    value   INTEGER NOT NULL,
    PRIMARY KEY (project, name)
);
CREATE TABLE IF NOT EXISTS console_actions (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, project TEXT, number INTEGER,
    payload TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
    due_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    done_at TEXT, result TEXT
);
CREATE INDEX IF NOT EXISTS idx_console_actions_due ON console_actions(status, due_at);
CREATE TABLE IF NOT EXISTS uat (
    project     TEXT NOT NULL,
    number      INTEGER NOT NULL,
    pr          INTEGER,                -- the PR the change shipped in (D18)
    sha         TEXT,                   -- the merge commit
    title       TEXT,
    needs       TEXT,                   -- the 'Needs a human to check' list, verbatim
    shipped_at  TEXT,
    verdict     TEXT,                   -- pass | fail, once you've checked
    verdict_at  TEXT,
    bug         INTEGER,                -- the p1 bug a fail filed
    note        TEXT,                   -- the fail's note
    PRIMARY KEY (project, number)
);
CREATE TABLE IF NOT EXISTS post_merge_checks (
    project TEXT NOT NULL,
    number INTEGER NOT NULL,
    merge_sha TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('deploy', 'live', 'smoke')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'PASS', 'FAIL')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    phase_started_at TEXT NOT NULL,
    deadline_at TEXT NOT NULL,
    finished_at TEXT,
    target TEXT NOT NULL,
    tag TEXT NOT NULL DEFAULT '',
    artifact_ref TEXT NOT NULL DEFAULT '',
    live_sha TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    evidence_ref TEXT NOT NULL DEFAULT '',
    failure_code TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (project, number, merge_sha)
);
CREATE TABLE IF NOT EXISTS completion_evidence (
    project TEXT NOT NULL,
    number INTEGER NOT NULL,
    source TEXT NOT NULL,
    author TEXT NOT NULL,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (project, number)
);
CREATE TABLE IF NOT EXISTS trello_cards (
    project TEXT NOT NULL,
    root_issue INTEGER NOT NULL CHECK(root_issue > 0),
    card_id TEXT NOT NULL CHECK(length(card_id) > 0),
    PRIMARY KEY (project, root_issue)
);
CREATE TABLE IF NOT EXISTS board_events (
    action_id TEXT PRIMARY KEY NOT NULL,
    board_id TEXT,
    action_date TEXT NOT NULL,
    action_type TEXT NOT NULL,
    member_id TEXT,
    card_id TEXT,
    list_id TEXT,
    text TEXT,
    raw_json TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'poll' CHECK(source = 'poll'),
    self_caused INTEGER NOT NULL DEFAULT 0 CHECK(self_caused IN (0,1)),
    received_at TEXT NOT NULL,
    routed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_board_events_cursor ON board_events(board_id, action_date);
CREATE INDEX IF NOT EXISTS idx_board_events_unrouted ON board_events(action_date, action_id)
    WHERE routed_at IS NULL;
CREATE TABLE IF NOT EXISTS trello_writes (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    card_id TEXT,
    target_list TEXT,
    payload_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    matched_at TEXT,
    action_id TEXT UNIQUE REFERENCES board_events(action_id)
);
CREATE INDEX IF NOT EXISTS idx_trello_writes_unmatched ON trello_writes(kind, created_at)
    WHERE matched_at IS NULL;
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS tick_health (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    elapsed_seconds REAL NOT NULL,
    status TEXT NOT NULL,
    stalls TEXT NOT NULL,
    skipped_passes TEXT NOT NULL,
    loadavg REAL,
    passes TEXT                          -- JSON {pass name: wall-clock seconds} (mahler#2331)
);
CREATE TABLE IF NOT EXISTS lesson_usage (   -- D44: scoped to one project and account (D25)
    project      TEXT NOT NULL,
    account      TEXT NOT NULL,
    lesson       TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    run_id       INTEGER NOT NULL,
    kind         TEXT NOT NULL,          -- exposed (launch inventory) | cited (run report)
    recorded_at  TEXT NOT NULL,
    PRIMARY KEY (project, account, lesson, content_hash, run_id, kind)
);
CREATE TABLE IF NOT EXISTS credit_reservations (
    id          INTEGER PRIMARY KEY,
    group_name  TEXT NOT NULL,        -- the spend pool's quota group (D41)
    grant_id    TEXT NOT NULL,        -- the confirmed grant this attempt draws against
    attempt_key TEXT NOT NULL,        -- idempotency key: one per HTTP attempt, retries get their own
    run_id      INTEGER,
    amount_usd  REAL NOT NULL,        -- the pre-request worst-case reservation
    settled_usd REAL,                 -- the actual cost, once known
    status      TEXT NOT NULL,        -- reserved | settled | released
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    note        TEXT,
    UNIQUE (group_name, grant_id, attempt_key)
);
CREATE INDEX IF NOT EXISTS idx_credit_reservations_group
    ON credit_reservations(group_name, grant_id, status);
CREATE TABLE IF NOT EXISTS releases (
    id             INTEGER PRIMARY KEY,
    project        TEXT NOT NULL,
    version        TEXT NOT NULL,
    checkpoint_sha TEXT,
    state          TEXT NOT NULL DEFAULT 'published',
    created_at     TEXT NOT NULL,
    published_at   TEXT,
    updated_at     TEXT,
    notes          TEXT NOT NULL DEFAULT '',
    remote_url     TEXT,
    UNIQUE (project, version)
);
CREATE TABLE IF NOT EXISTS release_items (
    project     TEXT NOT NULL,
    number      INTEGER NOT NULL,
    pr          INTEGER,
    title       TEXT,
    summary     TEXT,
    merge_sha   TEXT,
    labels      TEXT NOT NULL DEFAULT '[]',
    shipped_at  TEXT NOT NULL,
    release_id  INTEGER,
    PRIMARY KEY (project, number),
    FOREIGN KEY (release_id) REFERENCES releases(id)
);

-- Query indexes (issue #89): every column below is part of the original
-- schema, so these are safe on existing databases — executescript runs at
-- every Ledger init and IF NOT EXISTS makes it idempotent. Tables with a
-- composite PK (leases, usage, counters, kv) don't need more: their PK
-- index already serves every lookup they get.
CREATE INDEX IF NOT EXISTS idx_items_project_state
    ON items(project, state, priority, number);   -- items(project, states) ORDER BY priority
CREATE INDEX IF NOT EXISTS idx_items_state
    ON items(state, priority, number);            -- state-only filters (digest, done stats)
CREATE INDEX IF NOT EXISTS idx_runs_status_project
    ON runs(status, project);                     -- active_runs
CREATE INDEX IF NOT EXISTS idx_runs_item_status
    ON runs(project, number, status);             -- orphan checks' EXISTS subqueries
CREATE INDEX IF NOT EXISTS idx_runs_ended
    ON runs(status, ended_at);                    -- ended-run averages (run stats)
CREATE INDEX IF NOT EXISTS idx_events_kind_at
    ON events(kind, at);                          -- digest: kind + at >= cutoff
CREATE INDEX IF NOT EXISTS idx_events_item
    ON events(project, number);                   -- item-scoped event lookups
CREATE INDEX IF NOT EXISTS idx_releases_project
    ON releases(project, id);
CREATE INDEX IF NOT EXISTS idx_release_items_unreleased
    ON release_items(project, release_id);
CREATE INDEX IF NOT EXISTS idx_release_items_release
    ON release_items(release_id);
"""

SCHEMA += """
CREATE TABLE IF NOT EXISTS capacity_intervals (
    id                INTEGER PRIMARY KEY,
    project           TEXT NOT NULL,
    number            INTEGER NOT NULL,
    role              TEXT NOT NULL,
    routing_role      TEXT,
    size              TEXT,
    effective_size    TEXT,
    required_tier     INTEGER NOT NULL DEFAULT 0,
    first_seen        TEXT NOT NULL,
    last_seen         TEXT NOT NULL,
    open              INTEGER NOT NULL DEFAULT 1,
    end_reason        TEXT,
    signature         TEXT NOT NULL,
    blockers          TEXT NOT NULL DEFAULT '[]',
    platforms         TEXT NOT NULL DEFAULT '{}',
    launch_run_id     INTEGER,
    launched_platform TEXT,
    platforms_id      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_capacity_open ON capacity_intervals(open, project, number, role);
CREATE INDEX IF NOT EXISTS idx_capacity_last_seen ON capacity_intervals(last_seen);
-- Each distinct platforms snapshot once, zlib-compressed JSON (mahler#1386):
-- a few thousand ~16 KB values shared by ~100k intervals. Rows point here;
-- their own `platforms` stays '{}'. Read back through mahler_inflate().
CREATE TABLE IF NOT EXISTS capacity_platform_sets (
    id        INTEGER PRIMARY KEY,
    hash      TEXT NOT NULL UNIQUE,
    zjson     BLOB NOT NULL
);
-- Net backlog (mahler#1104): sync's in-scope open-issue count, at most hourly
-- per project, kept ~35 days. The change in open count is opened − closed.
CREATE TABLE IF NOT EXISTS backlog_snapshots (
    project    TEXT NOT NULL,
    at         TEXT NOT NULL,
    open_count INTEGER NOT NULL,
    PRIMARY KEY (project, at)
);
"""

SCHEMA += f"""
CREATE INDEX IF NOT EXISTS idx_runs_estimate_samples
    ON runs(ended_at DESC, id DESC)
    WHERE {ESTIMATE_SAMPLE_SQL};
"""

STATES = ("inbox", "ready", "plan-check", "working", "verifying", "needs_you", "waiting", "parked", "failed",
          "parent", "shipped", "done")

CONDUCTOR = "conductor"          # the lease holder that ships (DESIGN D18)

FINISHED_STATES = ("shipped", "done")   # merged work; never claimed or resumed
UNBUILT_CLOSES = ("not_planned", "duplicate")   # GitHub close reasons that shipped nothing (D4)


def is_finished(item):
    """True for an item whose work has merged, which a claim must refuse."""
    return item is not None and item["state"] in FINISHED_STATES


def resume_state(item):
    """Where a `working` item goes when its claim ends without shipping."""
    saved = item["claim_prev_state"]
    if saved and saved != "working" and saved not in FINISHED_STATES:
        return saved
    # Nothing saved: a displaced autonomous run, or a claim older than the column.
    if item["pr"]:
        return "verifying"
    return "ready" if item["sorted_at"] else "inbox"


def row_get(row, key, default=None):
    """A column off an item/run row, whatever the row type, never None."""
    if row is None:
        return default
    if hasattr(row, "get"):
        val = row.get(key, default)
        return default if val is None else val
    try:
        val = row[key]
        return default if val is None else val
    except (IndexError, KeyError):
        return default


def outcome_not_started(outcome):
    """Whether the outcome records a launch failure or an unclaimed run."""
    return outcome == "not claimed" or (outcome or "").startswith("launch failed:")


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat() if dt else None


QUIET_DAYS = 14   # a clean shipment completes this long after its merge (D10/D33)
DEFAULT_GAP_SECONDS = 900


def parse(s):
    if not s:
        return None
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _trello_payload_hash(payload):
    normalized = {k: v.replace("\r\n", "\n").replace("\r", "\n") if isinstance(v, str) else v
                  for k, v in payload.items()}
    return hashlib.sha256(json.dumps(normalized, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def _trello_action_write(action):
    """Project only action fields that identify an outbound operation, never its author."""
    data, kind = action["data"], action["type"]
    card = data.get("card") or {}
    checklist = data.get("checklist") or {}
    item = data.get("checkItem") or {}
    target = None
    if kind == "updateCard":
        old = data.get("old") or {}
        if "idList" in old:
            target = (data.get("listAfter") or {}).get("id") or card.get("idList")
            if not target:
                return None
        fields = old.keys() & {"name", "desc", "closed"}
        if not fields and target is None:
            return None
        if not fields <= card.keys():
            return None
        payload = {key: card[key] for key in fields}
    elif kind == "createCard":
        target = (data.get("list") or {}).get("id")
        payload = {"name": card.get("name")}
        if not target:
            return None
    elif kind == "commentCard":
        payload = {"text": data.get("text")}
    elif kind == "addChecklistToCard":
        payload = {"name": checklist.get("name")}
    elif kind == "removeChecklistFromCard":
        payload = {"checklist_id": checklist.get("id")}
    elif kind == "createCheckItem":
        payload = {"checklist_id": checklist.get("id"), "name": item.get("name"),
                   "state": item.get("state")}
    elif kind == "updateCheckItemStateOnCard":
        payload = {"item_id": item.get("id"), "state": item.get("state")}
    elif kind == "addLabelToCard":
        payload = {"label_id": (data.get("label") or {}).get("id")}
    else:
        return None
    if not card.get("id") or any(value is None for value in payload.values()):
        return None
    return kind, card["id"], target, _trello_payload_hash(payload)


def _inflate(blob):
    return None if blob is None else zlib.decompress(blob).decode()


class Ledger:
    def __init__(self, path, clock=utcnow, thread_safe=False):
        if path != ":memory:":
            ensure_private_dir(os.path.dirname(path) or ".")
        # thread_safe=True lets a server thread use a connection made on the
        # main thread (the console server does this); callers must then serialise
        # access around one connection, which mahler.serve does with a lock.
        self.path = path
        self.con = sqlite3.connect(path, isolation_level=None, timeout=10,
                                   check_same_thread=not thread_safe)
        try:
            self.con.row_factory = sqlite3.Row
            self.con.create_function("mahler_inflate", 1, _inflate, deterministic=True)
            self.con.execute("PRAGMA journal_mode=WAL")
            self.con.execute("PRAGMA busy_timeout=10000")
            self.con.executescript(SCHEMA)
            # columns added after the daemon's DB already existed
            cols = {r["name"] for r in self.con.execute("PRAGMA table_info(items)")}
            for col, ddl in (("pr", "INTEGER"), ("summary", "TEXT"), ("manual_steps", "TEXT"),
                             ("issue_body", "TEXT"),
                             ("queue_rank", "INTEGER"),
                             ("setup_fails", "INTEGER NOT NULL DEFAULT 0"),
                             ("parent", "INTEGER"),
                             ("esc_tier", "INTEGER NOT NULL DEFAULT 0"),
                             ("esc_fails", "INTEGER NOT NULL DEFAULT 0"),
                             ("files", "TEXT NOT NULL DEFAULT '[]'"),
                             ("question", "TEXT"),
                             ("options", "TEXT NOT NULL DEFAULT '[]'"),
                             ("claim_prev_state", "TEXT"),
                             ("claim_prev_changed_at", "TEXT")):
                if col not in cols:
                    self.con.execute(f"ALTER TABLE items ADD COLUMN {col} {ddl}")
            run_cols = {r["name"] for r in self.con.execute("PRAGMA table_info(runs)")}
            for col, ddl in (("session_id", "TEXT"), ("configured_model", "TEXT"), ("routing_role", "TEXT"), ("explore", "INTEGER NOT NULL DEFAULT 0"),
                             ("tokens_in", "INTEGER"), ("tokens_cached", "INTEGER"),
                             ("tokens_out", "INTEGER"), ("tokens_reasoning", "INTEGER"),
                             ("cost_usd", "REAL"), ("cost_source", "TEXT"),
                             ("credits", "REAL"), ("quota_used", "TEXT"),
                             ("burst_lines", "TEXT"), ("requests", "INTEGER"),
                             ("request_buckets", "TEXT"), ("request_coverage", "TEXT"),
                             ("rate_limited", "INTEGER"), ("limit_hit", "INTEGER")):
                if col not in run_cols:
                    self.con.execute(f"ALTER TABLE runs ADD COLUMN {col} {ddl}")
            if "nudged" not in run_cols:
                self.con.execute("ALTER TABLE runs ADD COLUMN nudged INTEGER NOT NULL DEFAULT 0")
            if "model" not in run_cols:
                self.con.execute("ALTER TABLE runs ADD COLUMN model TEXT")
            if "effort" not in run_cols:
                self.con.execute("ALTER TABLE runs ADD COLUMN effort TEXT")
            if "recipe_sha" not in run_cols:
                self.con.execute("ALTER TABLE runs ADD COLUMN recipe_sha TEXT")
            if "est_mins" not in run_cols:
                self.con.execute("ALTER TABLE runs ADD COLUMN est_mins REAL")
            if "actual_mins" not in run_cols:
                self.con.execute("ALTER TABLE runs ADD COLUMN actual_mins REAL")
            if "size" not in run_cols:
                self.con.execute("ALTER TABLE runs ADD COLUMN size TEXT")
            cap_cols = {r["name"] for r in self.con.execute("PRAGMA table_info(capacity_intervals)")}
            if "platforms_id" not in cap_cols:
                self.con.execute("ALTER TABLE capacity_intervals ADD COLUMN platforms_id INTEGER")
            lease_cols = {r["name"] for r in self.con.execute("PRAGMA table_info(leases)")}
            if "capacity" not in lease_cols:
                self.con.execute("ALTER TABLE leases ADD COLUMN capacity INTEGER NOT NULL DEFAULT 1")
            if "external" not in lease_cols:
                self.con.execute("ALTER TABLE leases ADD COLUMN external INTEGER NOT NULL DEFAULT 0")
                # D24 has always namespaced remote holders as client/holder.
                # Preserve leases created before the explicit ownership marker.
                self.con.execute("UPDATE leases SET external=1 WHERE instr(holder, '/') > 0")
            rel_cols = {r["name"] for r in self.con.execute("PRAGMA table_info(releases)")}
            for col, ddl in (("checkpoint_sha", "TEXT"), ("state", "TEXT NOT NULL DEFAULT 'published'"),
                             ("created_at", "TEXT"), ("published_at", "TEXT"),
                             ("updated_at", "TEXT"), ("notes", "TEXT NOT NULL DEFAULT ''"),
                             ("remote_url", "TEXT")):
                if col not in rel_cols:
                    self.con.execute(f"ALTER TABLE releases ADD COLUMN {col} {ddl}")
            item_rel_cols = {r["name"] for r in self.con.execute("PRAGMA table_info(release_items)")}
            for col, ddl in (("pr", "INTEGER"), ("title", "TEXT"), ("summary", "TEXT"),
                             ("merge_sha", "TEXT"), ("labels", "TEXT NOT NULL DEFAULT '[]'"),
                             ("shipped_at", "TEXT"), ("release_id", "INTEGER")):
                if col not in item_rel_cols:
                    self.con.execute(f"ALTER TABLE release_items ADD COLUMN {col} {ddl}")
            uat_cols = {r["name"] for r in self.con.execute("PRAGMA table_info(uat)")}
            for col, ddl in (("pr", "INTEGER"), ("sha", "TEXT"), ("title", "TEXT"),
                             ("needs", "TEXT"), ("shipped_at", "TEXT"),
                             ("verdict", "TEXT"), ("verdict_at", "TEXT"),
                             ("bug", "INTEGER"), ("note", "TEXT")):
                if col not in uat_cols:
                    self.con.execute(f"ALTER TABLE uat ADD COLUMN {col} {ddl}")
            tick_cols = {r["name"] for r in self.con.execute("PRAGMA table_info(tick_health)")}
            if "passes" not in tick_cols:
                self.con.execute("ALTER TABLE tick_health ADD COLUMN passes TEXT")
            # Preserve shipped and historical done rows; only tracking is retired.
            self.con.execute("UPDATE items SET state = 'parent' WHERE state = 'tracking'")
            if not self.get_kv("capacity_intervals:compacted"):
                with self._tx():
                    self.compact_capacity_intervals()
                    self.set_kv("capacity_intervals:compacted", "1")
            if path != ":memory:":
                # 0600 on the database and its WAL/SHM sidecars (issue #75): the
                # file is created umask-masked, so chmod explicitly — same pattern
                # as backup.py's dumps. Fixes a file created loose by an older
                # version too.
                for side in (path, path + "-wal", path + "-shm"):
                    try:
                        os.chmod(side, 0o600)
                    except OSError:
                        pass
            self.clock = clock
        except BaseException:
            # A failed constructor has no caller to close its connection.
            con, self.con = self.con, None
            try:
                con.close()
            except Exception:
                pass  # Preserve the original setup error.
            raise

    def now(self):
        return self.clock()

    def close(self):
        """Close the DB handle. Idempotent (sqlite3 tolerates re-close).
        Call from a shutdown path only — never mid-tick: Ledger is the
        lease authority (DESIGN D6)."""
        con = getattr(self, "con", None)
        if con is not None:
            con.close()

    def __del__(self):
        # Safety net: the daemon/CLI close explicitly, but tests (and any
        # caller that drops a Ledger) must never leak the connection —
        # issue #68's ResourceWarning must stay quiet.
        try:
            self.close()
        except Exception:
            pass

    # ---------- operator discussions (D43); never build runs or leases ----------

    def chat_session(self, session_id, *, project=None, repo=None, account=None, engine=None):
        row = self.q1("SELECT * FROM chat_sessions WHERE id=?", (session_id,))
        if row is None:
            raise ValueError("unknown discussion session")
        for key, value in (("project", project), ("repo", repo),
                           ("account", account), ("engine", engine)):
            if value is not None and row[key] != value:
                raise ValueError("binding_mismatch")
        return row

    def create_chat_session(self, project, repo, account, engine):
        if not all(isinstance(v, str) and v.strip() for v in (project, repo, account, engine)):
            raise ValueError("discussion binding must be nonempty")
        session_id = secrets.token_hex(16)
        self.con.execute("INSERT INTO chat_sessions VALUES (?,?,?,?,?,?)",
                         (session_id, project, repo, account, engine, iso(self.now())))
        return self.chat_session(session_id)

    def chat_turn(self, turn_id):
        return self.q1("SELECT * FROM chat_turns WHERE id=?", (turn_id,))

    def chat_turns(self, session_id):
        self.chat_session(session_id)
        return self.q("SELECT * FROM chat_turns WHERE session_id=? ORDER BY ordinal", (session_id,))

    def submit_chat_turn(self, session_id, request_id, user_text, *, project, repo,
                         account, engine, retry_of=None):
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
            raise ValueError("invalid client request ID")
        if not isinstance(user_text, str) or not user_text.strip() or len(user_text) > 8000:
            raise ValueError("message must contain 1–8000 characters")
        with self._tx():
            self.chat_session(session_id, project=project, repo=repo, account=account, engine=engine)
            previous = self.q1("SELECT * FROM chat_turns WHERE session_id=? AND request_id=?",
                               (session_id, request_id))
            if previous:
                if previous["user_text"] != user_text or previous["retry_of"] != retry_of:
                    raise ValueError("client request ID reused with different content")
                return previous
            if self.q1("SELECT 1 FROM chat_turns WHERE session_id=? AND status IN ('queued','running')",
                       (session_id,)):
                raise ValueError("discussion turn already active")
            count = self.q1("SELECT count(*) AS n FROM chat_turns WHERE session_id=?", (session_id,))["n"]
            if count >= 100:
                raise ValueError("session_limit")
            if retry_of is not None:
                old = self.chat_turn(retry_of)
                if not old or old["session_id"] != session_id or old["status"] != "error":
                    raise ValueError("retry must refer to a failed turn in this session")
            now = self.now()
            cur = self.con.execute("""INSERT INTO chat_turns
                (session_id,ordinal,request_id,user_text,retry_of,status,accepted_at,deadline_at)
                VALUES (?,?,?,?,?,'queued',?,?)""",
                (session_id, count + 1, request_id, user_text, retry_of,
                 iso(now), iso(now + timedelta(seconds=120))))
            return self.chat_turn(cur.lastrowid)

    def claim_chat_turn(self, turn_id):
        token = secrets.token_hex(24)
        with self._tx():
            cur = self.con.execute("""UPDATE chat_turns SET status='running',worker_token=?,heartbeat_at=?
                WHERE id=? AND status='queued' AND deadline_at>?""",
                (token, iso(self.now()), turn_id, iso(self.now())))
            return token if cur.rowcount else None

    def check_chat_worker(self, turn_id, token):
        row = self.chat_turn(turn_id)
        if (not row or row["status"] != "running" or not token or row["worker_token"] != token
                or parse(row["deadline_at"]) <= self.now()):
            raise ValueError("discussion worker fenced")
        return row

    def heartbeat_chat_turn(self, turn_id, token):
        with self._tx():
            self.check_chat_worker(turn_id, token)
            self.con.execute("UPDATE chat_turns SET heartbeat_at=? WHERE id=?", (iso(self.now()), turn_id))

    def chat_receipts(self, turn_id):
        return [r["issue_url"] for r in self.q("""SELECT DISTINCT m.issue_url
            FROM chat_mutations m JOIN chat_turn_mutations t
              ON t.session_id=m.session_id AND t.operation_id=m.operation_id
            WHERE t.turn_id=? AND m.status='confirmed' ORDER BY m.issue_url""", (turn_id,))]

    def complete_chat_turn(self, turn_id, token, *, assistant_text, engine_session_id=None, error=None):
        if not isinstance(assistant_text, str):
            raise ValueError("invalid assistant text")
        if engine_session_id is not None and (not isinstance(engine_session_id, str) or not engine_session_id):
            raise ValueError("invalid engine session ID")
        if error is not None and (not isinstance(error, dict) or set(error) != {"code", "message", "retryable"}
                or not isinstance(error["code"], str) or not isinstance(error["message"], str)
                or type(error["retryable"]) is not bool):
            raise ValueError("invalid error result")
        with self._tx():
            self.check_chat_worker(turn_id, token)
            self._finish_chat_turn(turn_id, assistant_text, engine_session_id, error)

    def _finish_chat_turn(self, turn_id, text, engine_session_id, error):
        result = {"version": 1, "assistant_text": text, "engine_session_id": engine_session_id,
                  "confirmed_issue_urls": self.chat_receipts(turn_id),
                  "status": "error" if error else "success", "error": error}
        self.con.execute("""UPDATE chat_turns SET status=?,result=?,completed_at=?,worker_token=NULL
            WHERE id=? AND status IN ('queued','running')""",
            (result["status"], json.dumps(result), iso(self.now()), turn_id))

    def recover_chat_turns(self, *, stale_seconds=30):
        """Supervisor calls after stopping dead/timed-out workers; never auto-retry.

        Fences future tool calls/results. Already-sent remote writes remain uncertain
        and are reconciled by their durable operation IDs, never blindly replayed.
        """
        recovered = []
        with self._tx():
            for row in self.q("SELECT * FROM chat_turns WHERE status IN ('queued','running')"):
                timeout = parse(row["deadline_at"]) <= self.now()
                stale = (row["status"] == "running" and
                         parse(row["heartbeat_at"]) <= self.now() - timedelta(seconds=stale_seconds))
                if timeout or stale:
                    code = "timeout" if timeout else "worker_lost"
                    self._finish_chat_turn(row["id"], "This turn failed. Your message is saved.", None,
                        {"code": code, "message": "Turn exceeded 120 seconds." if timeout else "Worker heartbeat lost.",
                         "retryable": True})
                    recovered.append(row["id"])
        return recovered

    def begin_chat_mutation(self, turn_id, token, operation_id, kind, payload):
        if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", operation_id):
            raise ValueError("invalid operation ID")
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self._tx():
            turn = self.check_chat_worker(turn_id, token)
            sid = turn["session_id"]
            row = self.q1("SELECT * FROM chat_mutations WHERE session_id=? AND operation_id=?", (sid, operation_id))
            fresh = row is None
            if row and (row["kind"] != kind or row["payload"] != encoded):
                raise ValueError("operation ID reused with different content")
            if fresh:
                marker = "<!-- mahler:discussion:" + secrets.token_hex(24) + " -->"
                self.con.execute("INSERT INTO chat_mutations VALUES (?,?,?,?,?,?,'uncertain',NULL)",
                                 (sid, operation_id, turn_id, kind, encoded, marker))
            self.con.execute("INSERT OR IGNORE INTO chat_turn_mutations VALUES (?,?,?)", (turn_id, sid, operation_id))
            return self.q1("SELECT * FROM chat_mutations WHERE session_id=? AND operation_id=?", (sid, operation_id)), fresh

    def confirm_chat_mutation(self, session_id, operation_id, url):
        # Receipts may arrive after a deadline: retain evidence, without accepting
        # late worker text or changing an immutable terminal result.
        session = self.chat_session(session_id)
        if not isinstance(url, str) or not re.fullmatch(
                r"https://github\.com/" + re.escape(session["repo"]) + r"/issues/[1-9][0-9]*", url):
            raise ValueError("unconfirmed or cross-repository issue URL")
        self.con.execute("""UPDATE chat_mutations SET status='confirmed',issue_url=?
            WHERE session_id=? AND operation_id=?""", (url, session_id, operation_id))

    # ---------- console outbox (D27) ----------

    def queue_action(self, kind, project=None, number=None, payload=None, delay_seconds=0):
        now = self.now()
        return self.con.execute(
            "INSERT INTO console_actions(kind,project,number,payload,created_at,due_at) "
            "VALUES(?,?,?,?,?,?)", (kind, project, number, json.dumps(payload or {}),
                                    iso(now), iso(now + timedelta(seconds=delay_seconds)))).lastrowid

    def cancel_action(self, id):
        return bool(self.con.execute(
            "UPDATE console_actions SET status='cancelled',done_at=? "
            "WHERE id=? AND status='pending'", (iso(self.now()), id)).rowcount)

    def claim_action(self, id):
        """Take a pending row for sending. From here Undo is refused, and only
        finish_action moves the row on."""
        return bool(self.con.execute(
            "UPDATE console_actions SET status='sending' "
            "WHERE id=? AND status='pending'", (id,)).rowcount)

    def due_actions(self, limit=20):
        return self.q("SELECT * FROM console_actions WHERE status='pending' AND due_at<=? "
                      "ORDER BY due_at,id LIMIT ?", (iso(self.now()), limit))

    def _actions(self, statuses, kind):
        marks = ",".join("?" * len(statuses))
        return self.q(f"SELECT * FROM console_actions WHERE status IN ({marks})" +
                      (" AND kind=?" if kind is not None else "") + " ORDER BY created_at,id",
                      (*statuses, kind) if kind is not None else statuses)

    def pending_actions(self, kind=None):
        """Rows Undo can still cancel."""
        return self._actions(("pending",), kind)

    def sending_actions(self, kind=None):
        """Rows a drain has claimed and not recorded yet."""
        return self._actions(("sending",), kind)

    def open_actions(self, kind=None):
        """Every request without an outcome: what a duplicate check or the console
        must still count, whether or not a drain is sending it right now."""
        return self._actions(OPEN_ACTION_STATUSES, kind)

    def finish_action(self, id, status, result=None):
        if status not in ("done", "failed", "cancelled", "skipped"):
            raise ValueError("invalid action status")
        self.con.execute("UPDATE console_actions SET status=?,done_at=?,result=? "
                         "WHERE id=? AND status IN ('pending','sending')",
                         (status, iso(self.now()), result, id))

    # ---------- the UAT queue (D10, D27) ----------

    def post_merge_check(self, project, number, merge_sha):
        return self.q1("SELECT * FROM post_merge_checks WHERE project=? AND number=? "
                       "AND merge_sha=?", (project, number, merge_sha))

    def create_post_merge_check(self, project, number, merge_sha, policy, *,
                                tag="", artifact_ref=""):
        """Create once from an effective policy; disabled contracts leave no row.

        Commands and account environments are deliberately never persisted here.
        Target, tag and deadline are frozen on the first observation of this merge.
        """
        pm = policy.get("post_merge", {})
        if not policy.get("enabled", False) or not pm.get("enabled", False):
            return None
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", merge_sha):
            raise ValueError("post_merge requires a full lowercase merge SHA")
        timeout = pm["timeout_seconds"]
        if type(timeout) is not int or not 1 <= timeout <= 86400:
            raise ValueError("post_merge timeout_seconds must be an integer from 1 to 86400")
        if pm.get("live_strategy") == "mahler":
            timeout = max(timeout, MAHLER_POST_MERGE_TIMEOUT_FLOOR)
        now = self.now()
        self.con.execute(
            "INSERT INTO post_merge_checks(project,number,merge_sha,phase,status,"
            "created_at,updated_at,phase_started_at,deadline_at,target,tag,artifact_ref) "
            "VALUES (?,?,?,'deploy','pending',?,?,?,?,?,?,?) "
            "ON CONFLICT(project,number,merge_sha) DO NOTHING",
            (project, number, merge_sha, iso(now), iso(now), iso(now),
             iso(now + timedelta(seconds=timeout)), redact(pm["environment"]),
             redact(tag), redact(artifact_ref)))
        return self.post_merge_check(project, number, merge_sha)

    def reopen_post_merge_live(self, project, number, merge_sha, *, allow_smoke_timeout=False):
        """Reopen a failed live observation once, after the caller verifies live proof.

        Self-host callers may also opt in to recovering a smoke timeout or
        awaiting_self_update failure.

        Preserve the original timeout budget and audit the terminal record. The
        marker and row transition commit together, including across restarts.
        """
        key = f"post-merge-live-reopened:{project}:{number}:{merge_sha}"
        with self._tx():
            row = self.post_merge_check(project, number, merge_sha)
            if (not row or row["status"] != "FAIL"
                    or is_self_update_blocker(row)
                    or not (row["phase"] == "live" or (allow_smoke_timeout
                        and row["phase"] == "smoke"
                        and row["failure_code"] in ("timeout", "awaiting_self_update")))
                    or self.get_kv(key)):
                return False
            now = self.now()
            budget = parse(row["deadline_at"]) - parse(row["created_at"])
            self.con.execute(
                "UPDATE post_merge_checks SET phase='live',status='pending',updated_at=?,"
                "phase_started_at=?,deadline_at=?,finished_at=NULL,live_sha='',"
                "artifact_ref='',summary='',evidence_ref='',failure_code='' "
                "WHERE project=? AND number=? AND merge_sha=?",
                (iso(now), iso(now), iso(now + budget), project, number, merge_sha))
            self.set_kv(key, iso(now))
            self.event("post_merge_live_reopened", project, number,
                       {"merge_sha": merge_sha, "previous": dict(row),
                        "deadline_at": iso(now + budget)})
            return True

    def update_post_merge_check(self, project, number, merge_sha, *, expected_phase,
                                phase, status="pending", live_sha=None,
                                artifact_ref=None, summary="", evidence_ref="",
                                failure_code=""):
        """Compare-and-set one poll; stale phases and terminal rows are immutable.

        PASS requires exact live identity plus terminal report metadata. This does
        not accept D10 evidence or change the issue's shipped/done state.
        """
        phases = ("deploy", "live", "smoke")
        if phase not in phases or expected_phase not in phases:
            raise ValueError("invalid post_merge phase")
        if status not in ("pending", "PASS", "FAIL"):
            raise ValueError("invalid post_merge status")
        with self._tx():
            row = self.post_merge_check(project, number, merge_sha)
            if not row or row["status"] != "pending" or row["phase"] != expected_phase:
                return False
            if phases.index(phase) - phases.index(expected_phase) not in (0, 1):
                raise ValueError("illegal post_merge phase transition")
            identity = row["live_sha"] if live_sha is None else live_sha
            if identity and identity != merge_sha:
                raise ValueError("live SHA does not match merge SHA")
            if phase == "smoke" and identity != merge_sha:
                raise ValueError("smoke requires exact live SHA")
            if status == "PASS" and (phase != "smoke" or not evidence_ref.strip()):
                raise ValueError("PASS requires smoke phase and evidence reference")
            if status == "FAIL" and (phase != expected_phase or not failure_code.strip()):
                raise ValueError("FAIL requires current phase and failure code")
            if status != "PASS" and evidence_ref:
                raise ValueError("evidence reference requires PASS")
            if status != "FAIL" and failure_code:
                raise ValueError("failure code requires FAIL")
            now = iso(self.now())
            self.con.execute(
                "UPDATE post_merge_checks SET phase=?,status=?,updated_at=?,"
                "phase_started_at=?,finished_at=?,live_sha=?,artifact_ref=?,summary=?,"
                "evidence_ref=?,failure_code=? WHERE project=? AND number=? AND merge_sha=?",
                (phase, status, now, now if phase != expected_phase else row["phase_started_at"],
                 now if status != "pending" else None, identity,
                 row["artifact_ref"] if artifact_ref is None else redact(artifact_ref),
                 redact(summary)[:2000], redact(evidence_ref), redact(failure_code),
                 project, number, merge_sha))
            return True

    def add_uat(self, project, number, pr, sha, title, needs, shipped_at=None):
        with self._tx():
            previous = self.uat(project, number)
            if previous is not None:
                if previous["sha"] == sha and previous["pr"] == pr:
                    return  # Retry of the same confirmed merge.
                evidence = self.q1("SELECT * FROM completion_evidence WHERE project=? AND number=?",
                                   (project, number))
                self.event("shipment_superseded", project, number,
                           {"shipment": dict(previous),
                            "evidence": dict(evidence) if evidence else None})
                self.con.execute("DELETE FROM completion_evidence WHERE project=? AND number=?",
                                 (project, number))
                for prefix in ("source_reopened", "shipped_closed", "reopen_mirror"):
                    self.con.execute("DELETE FROM kv WHERE key=?",
                                     (f"{prefix}:{project}:{number}",))
            self.con.execute(
                "INSERT OR REPLACE INTO uat(project,number,pr,sha,title,needs,shipped_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (project, number, pr, sha, title, needs, shipped_at or iso(self.now())))

    def uat(self, project, number):
        return self.q1("SELECT * FROM uat WHERE project=? AND number=?", (project, number))

    def shipment_history(self, project, limit=20):
        """Newest retained shipments; display retention never deletes evidence."""
        return self.q("SELECT u.*, e.kind AS completion_kind FROM uat u "
                      "LEFT JOIN completion_evidence e ON e.project=u.project AND e.number=u.number "
                      "WHERE u.project=? ORDER BY u.shipped_at DESC, u.number DESC LIMIT ?",
                      (project, limit))

    def report_shipment_failure(self, project, number, bug, note):
        """Keep historical completion evidence while recording one linked defect."""
        return bool(self.con.execute(
            "UPDATE uat SET bug=?,note=?,verdict=CASE WHEN verdict='pass' THEN verdict ELSE 'fail' END,"
            "verdict_at=CASE WHEN verdict='pass' THEN verdict_at ELSE ? END "
            "WHERE project=? AND number=? AND bug IS NULL",
            (bug, note, iso(self.now()), project, number)).rowcount)

    def accept_evidence(self, project, number, evidence):
        """Atomically complete a shipment once, retaining any failed UAT history."""
        with self._tx():
            item = self.item(project, number)
            if item is None or item["state"] != "shipped":
                return False
            self.con.execute(
                "INSERT OR IGNORE INTO completion_evidence VALUES(?,?,?,?,?,?,?)",
                (project, number, evidence["source"], evidence["author"],
                 evidence["created_at"], evidence["kind"], evidence["body"]))
            self.con.execute("UPDATE uat SET verdict='pass',verdict_at=? "
                             "WHERE project=? AND number=?",
                             (evidence["created_at"], project, number))
            # Completion must clear the shipped label even when the earlier
            # shipped-label write took effect remotely but failed locally
            # before its mirror cursor could be recorded.  Keep the retry
            # cursor atomic with the evidence-backed state transition.
            self.con.execute("UPDATE items SET mirror='mahler:shipped' "
                             "WHERE project=? AND number=?", (project, number))
            self.set_state(project, number, "done", "verification evidence accepted")
            self.event("uat_verdict", project, number,
                       {"verdict": "pass", "via": evidence["kind"],
                        "source": evidence["source"]})
            return True

    def complete_quiet(self, project, number, shipped_at):
        """Complete a clean shipment 14 days after its merge: one transaction
        for the evidence, uat row, event, state and label-mirror cursor.
        The synthetic evidence is stamped at the merge's window end."""
        end = parse(shipped_at) + timedelta(days=QUIET_DAYS)
        return self.accept_evidence(project, number, dict(
            source=f"quiet-period:{project}#{number}", author="mahler",
            created_at=iso(end), kind="quiet",
            body="quiet period, no defect reported"))

    def reopen_shipment(self, project, number, reason):
        """Reopen an early automated completion to ready/p1, once. The
        completion evidence and uat row stay as audit history."""
        with self._tx():
            item = self.item(project, number)
            if (item is None or item["state"] != "done"
                    or self.q1("SELECT 1 FROM events WHERE kind='shipment_reopened' "
                               "AND project=? AND number=? AND id > coalesce((SELECT max(id) FROM events "
                               "WHERE kind='shipment_superseded' AND project=? AND number=?), 0)",
                               (project, number, project, number))):
                return False
            self.con.execute("UPDATE items SET priority=1, mirror=NULL "
                             "WHERE project=? AND number=?", (project, number))
            self.set_state(project, number, "ready", f"adverse evidence: {reason}")
            self.event("shipment_reopened", project, number, {"reason": reason})
            self.set_kv(f"reopen_mirror:{project}:{number}", "pending")
            return True

    def set_uat_verdict(self, project, number, verdict, bug=None, note=None):
        """Record pass or fail exactly once: a row that already has a verdict
        stays as it is, so a double-tap can't overwrite a recorded one."""
        return bool(self.con.execute(
            "UPDATE uat SET verdict=?,verdict_at=?,bug=?,note=? "
            "WHERE project=? AND number=? AND verdict IS NULL",
            (verdict, iso(self.now()), bug, note, project, number)).rowcount)

    # ---------- releases and rolling draft (DESIGN D31) ----------

    def snapshot_release_item(self, project, number, pr=None, title=None,
                              summary=None, merge_sha=None, labels=None, shipped_at=None):
        """Snapshot a shipped issue into the unreleased draft.
        Idempotent: retries do not duplicate or error, and an item assigned
        to a completed release is never overwritten back to unreleased."""
        labels_json = labels if isinstance(labels, str) else json.dumps(labels or [])
        ts = shipped_at or iso(self.now())
        self.con.execute(
            "INSERT INTO release_items (project, number, pr, title, summary, merge_sha, labels, shipped_at, release_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL) "
            "ON CONFLICT(project, number) DO UPDATE SET "
            "pr=coalesce(excluded.pr, release_items.pr), "
            "title=coalesce(excluded.title, release_items.title), "
            "summary=coalesce(excluded.summary, release_items.summary), "
            "merge_sha=coalesce(excluded.merge_sha, release_items.merge_sha), "
            "labels=case when excluded.labels != '[]' then excluded.labels else release_items.labels end "
            "WHERE release_items.release_id IS NULL",
            (project, number, pr, title, summary, merge_sha, labels_json, ts))

    def unreleased_items(self, project):
        """Shipped items not yet included in any release, oldest shipment first."""
        return self.q("SELECT * FROM release_items WHERE project=? AND release_id IS NULL "
                      "ORDER BY shipped_at ASC, number ASC", (project,))

    def release_item(self, project, number):
        """Get a single release item by project and number."""
        return self.q1("SELECT * FROM release_items WHERE project=? AND number=?", (project, number))

    def create_release(self, project, version, checkpoint_sha=None, notes="",
                       state="published", published_at=None, remote_url=None,
                       item_numbers=None):
        """Create a release and assign unreleased items to it.
        If item_numbers is None, assigns all currently unreleased items for the project.
        Returns the new release row."""
        created_at = iso(self.now())
        pub_at = published_at if published_at is not None else (created_at if state == "published" else None)
        with self._tx():
            cur = self.con.execute(
                "INSERT INTO releases (project, version, checkpoint_sha, state, created_at, published_at, notes, remote_url) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (project, version, checkpoint_sha, state, created_at, pub_at, notes or "", remote_url))
            rel_id = cur.lastrowid
            if item_numbers is not None:
                if item_numbers:
                    placeholders = ",".join("?" for _ in item_numbers)
                    self.con.execute(
                        f"UPDATE release_items SET release_id=? WHERE project=? AND release_id IS NULL AND number IN ({placeholders})",
                        (rel_id, project, *item_numbers))
            else:
                self.con.execute(
                    "UPDATE release_items SET release_id=? WHERE project=? AND release_id IS NULL",
                    (rel_id, project))
        return self.get_release(project, release_id=rel_id)

    def get_release(self, project, version=None, release_id=None):
        if release_id is not None:
            return self.q1("SELECT * FROM releases WHERE id=?", (release_id,))
        if version is not None:
            return self.q1("SELECT * FROM releases WHERE project=? AND version=?", (project, version))
        return None

    def latest_release(self, project):
        return self.q1("SELECT * FROM releases WHERE project=? ORDER BY id DESC LIMIT 1", (project,))

    def list_releases(self, project):
        return self.q("SELECT * FROM releases WHERE project=? ORDER BY id DESC", (project,))

    def release_items_for_release(self, release_id):
        return self.q("SELECT * FROM release_items WHERE release_id=? ORDER BY shipped_at ASC, number ASC", (release_id,))

    # ---------- capacity intervals (mahler#734; schema in capacity.py) ----------

    def capacity_record(self, observations, gap_seconds=DEFAULT_GAP_SECONDS):
        """Fold one tick's observations {(project, number, role): dict} into
        state intervals. An unchanged state only advances last_seen; a changed
        state, a gap over `gap_seconds`, or a launch closes the open interval
        (at its last_seen — unobserved time is never waiting time) and starts
        the next. Open intervals with no observation this tick close as gone."""
        now = self.now()
        stamp = iso(now)
        with self._tx():
            for row in self.q("SELECT id, project, number, role, last_seen, signature"
                              " FROM capacity_intervals WHERE open=1"):
                key = (row["project"], row["number"], row["role"])
                obs = observations.get(key)
                if obs is None:
                    self._capacity_close(row["id"], "gone")
                    continue
                stale = (now - parse(row["last_seen"])).total_seconds() > gap_seconds
                if obs.get("launch_run_id") is not None:
                    if stale:
                        self._capacity_close(row["id"], "gap")
                    else:
                        self._capacity_close(row["id"], "launched", last_seen=stamp,
                                             run_id=obs["launch_run_id"],
                                             platform=obs.get("launched_platform"))
                        obs["_handled"] = True
                    continue
                if row["signature"] == obs["signature"] and not stale:
                    self.con.execute("UPDATE capacity_intervals SET last_seen=? WHERE id=?",
                                     (stamp, row["id"]))
                    obs["_handled"] = True
                else:
                    reason = ("gap" if stale else
                              "paused" if "paused" in obs["blockers"] else "changed")
                    self._capacity_close(row["id"], reason)
            for (project, number, role), obs in observations.items():
                if obs.pop("_handled", False):
                    continue
                launched = obs.get("launch_run_id") is not None
                self.con.execute(
                    "INSERT INTO capacity_intervals (project, number, role, routing_role, size,"
                    " effective_size, required_tier, first_seen, last_seen, open, end_reason,"
                    " signature, blockers, platforms_id, launch_run_id, launched_platform)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (project, number, role, obs.get("routing_role"), obs.get("size"),
                     obs.get("effective_size"), obs.get("required_tier") or 0, stamp, stamp,
                     0 if launched else 1, "launched" if launched else None,
                     obs["signature"], json.dumps(obs.get("blockers") or []),
                     self._capacity_platform_set(
                         json.dumps(obs.get("platforms") or {}, sort_keys=True)),
                     obs.get("launch_run_id"), obs.get("launched_platform")))

    def _capacity_platform_set(self, text):
        """The id of this platforms snapshot, stored once."""
        digest = hashlib.sha1(text.encode()).hexdigest()
        self.con.execute("INSERT OR IGNORE INTO capacity_platform_sets (hash, zjson)"
                         " VALUES (?,?)", (digest, zlib.compress(text.encode())))
        return self.q1("SELECT id FROM capacity_platform_sets WHERE hash=?", (digest,))["id"]

    def capacity_intern_platforms(self):
        """Move inline platforms JSON (rows written before mahler#1386) into
        capacity_platform_sets, and drop sets no interval uses. -> rows moved."""
        moved = 0
        with self._tx():
            rows = self.q("SELECT id, platforms FROM capacity_intervals"
                          " WHERE platforms_id IS NULL")
            for row in rows:
                set_id = self._capacity_platform_set(row["platforms"] or "{}")
                self.con.execute("UPDATE capacity_intervals SET platforms_id=?, platforms='{}'"
                                 " WHERE id=?", (set_id, row["id"]))
                moved += 1
            self.con.execute("DELETE FROM capacity_platform_sets WHERE id NOT IN"
                             " (SELECT platforms_id FROM capacity_intervals"
                             "  WHERE platforms_id IS NOT NULL)")
        return moved

    def _capacity_close(self, row_id, reason, last_seen=None, run_id=None, platform=None):
        self.con.execute(
            "UPDATE capacity_intervals SET open=0, end_reason=?, last_seen=COALESCE(?, last_seen),"
            " launch_run_id=COALESCE(?, launch_run_id),"
            " launched_platform=COALESCE(?, launched_platform) WHERE id=?",
            (reason, last_seen, run_id, platform, row_id))

    def capacity_prune(self, days=90):
        """Drop intervals that ended before the rolling cutoff; clamp the one
        crossing it so retained time never reaches past the window."""
        cutoff = iso(self.now() - timedelta(days=days))
        with self._tx():
            self.con.execute("DELETE FROM capacity_intervals WHERE last_seen < ?", (cutoff,))
            self.con.execute("UPDATE capacity_intervals SET first_seen=? WHERE first_seen < ?",
                             (cutoff, cutoff))

    def compact_capacity_intervals(self, max_gap_seconds=DEFAULT_GAP_SECONDS):
        """Merge runs of intervals that a too-tight gap threshold split apart
        (mahler#1318, mahler#1386): consecutive rows of one item and role, same signature,
        the earlier closed as `gap` no more than `max_gap_seconds` before the next
        began. The earliest row absorbs the span and the last row's ending.
        -> rows removed."""
        removed, merges = [], []
        prev = head = None
        rows = self.con.execute(
            "SELECT id, project, number, role, signature, first_seen, last_seen, open,"
            " end_reason, launch_run_id, launched_platform FROM capacity_intervals"
            " ORDER BY project, number, role, first_seen, id").fetchall()
        for row in rows:
            joins = (prev is not None
                     and (prev["project"], prev["number"], prev["role"])
                     == (row["project"], row["number"], row["role"])
                     and prev["end_reason"] == "gap" and not prev["open"]
                     and prev["signature"] == row["signature"]
                     and (parse(row["first_seen"]) - parse(prev["last_seen"])).total_seconds()
                     <= max_gap_seconds)
            if joins:
                removed.append(row["id"])
                merges[-1] = (head, row)
            else:
                head = row["id"]
                merges.append((head, None))
            prev = row
        with self._tx():
            for head_id, last in merges:
                if last is None:
                    continue
                self.con.execute(
                    "UPDATE capacity_intervals SET last_seen=?, open=?, end_reason=?,"
                    " launch_run_id=?, launched_platform=? WHERE id=?",
                    (last["last_seen"], last["open"], last["end_reason"],
                     last["launch_run_id"], last["launched_platform"], head_id))
            for i in range(0, len(removed), 500):
                chunk = removed[i:i + 500]
                self.con.execute("DELETE FROM capacity_intervals WHERE id IN (%s)"
                                 % ",".join("?" * len(chunk)), chunk)
        return len(removed)

    def capacity_compact(self, gap_seconds=DEFAULT_GAP_SECONDS):
        return self.compact_capacity_intervals(max_gap_seconds=gap_seconds)

    CAPACITY_SELECT = (
        "SELECT c.id, c.project, c.number, c.role, c.routing_role, c.size, c.effective_size,"
        " c.required_tier, c.first_seen, c.last_seen, c.open, c.end_reason, c.signature,"
        " c.blockers, COALESCE(mahler_inflate(s.zjson), c.platforms) AS platforms,"
        " c.launch_run_id,"
        " c.launched_platform FROM capacity_intervals c"
        " LEFT JOIN capacity_platform_sets s ON s.id = c.platforms_id")

    def capacity_intervals(self, since=None, project=None, limit=5000):
        """Intervals whose observed span reaches `since` (ISO), oldest first, bounded."""
        sql, args = self.CAPACITY_SELECT + " WHERE 1=1", []
        if since:
            sql += " AND c.last_seen >= ?"
            args.append(since)
        if project:
            sql += " AND c.project=?"
            args.append(project)
        return self.q(sql + " ORDER BY c.first_seen, c.id LIMIT ?", (*args, limit))

    # ---------- net backlog (mahler#1104) ----------

    BACKLOG_WINDOWS = (("24h", timedelta(hours=24)), ("7d", timedelta(days=7)),
                       ("30d", timedelta(days=30)))

    def record_backlog(self, project, open_count, at=None,
                       min_interval=timedelta(hours=1), keep=timedelta(days=35)):
        """Snapshot the project's open-issue count, at most once per
        `min_interval`; prune rows older than `keep`. True when a row was written."""
        at = at or self.now()
        with self._tx():
            last = self.q1("SELECT at FROM backlog_snapshots WHERE project=?"
                           " ORDER BY at DESC LIMIT 1", (project,))
            wrote = last is None or at - parse(last["at"]) >= min_interval
            if wrote:
                self.con.execute("INSERT OR REPLACE INTO backlog_snapshots"
                                 " (project, at, open_count) VALUES (?,?,?)",
                                 (project, iso(at), int(open_count)))
            self.con.execute("DELETE FROM backlog_snapshots WHERE project=? AND at < ?",
                             (project, iso(at - keep)))
        return wrote

    def last_backlog(self, project):
        """The project's newest snapshot row (project, at, open_count) or None."""
        return self.q1("SELECT * FROM backlog_snapshots WHERE project=?"
                       " ORDER BY at DESC LIMIT 1", (project,))

    def backlog_series(self, project, since=None):
        """The project's backlog snapshots, oldest-first, optionally since `since`."""
        sql = "SELECT at, open_count FROM backlog_snapshots WHERE project=?"
        args = [project]
        if since is not None:
            sql += " AND at >= ?"
            args.append(since)
        rows = self.q(sql + " ORDER BY at", args)
        return [{"at": row["at"], "count": row["open_count"]} for row in rows]

    def backlog_net(self, project, now=None):
        """Net backlog (opened − closed) per window, from snapshot differences.

        {"24h"|"7d"|"30d": {net, covered, full}}: the newest snapshot minus the
        latest one at or before `now − window`; failing that, minus the oldest,
        with full=False and covered = the span actually measured. None with
        fewer than two snapshots."""
        now = now or self.now()
        rows = self.q("SELECT at, open_count FROM backlog_snapshots WHERE project=?"
                      " ORDER BY at", (project,))
        if len(rows) < 2:
            return None
        newest, oldest = rows[-1], rows[0]
        newest_at = parse(newest["at"])
        out = {}
        for key, window in self.BACKLOG_WINDOWS:
            start = iso(now - window)
            base = None
            for row in rows:
                if row["at"] <= start:
                    base = row
                else:
                    break
            full = base is not None
            if base is None:
                base = oldest
            out[key] = {"net": newest["open_count"] - base["open_count"],
                        "covered": newest_at - parse(base["at"]),
                        "full": full}
        return out

    def trello_card(self, project, root_issue):
        """Return the durable card identity for a root, or None."""
        row = self.q1("SELECT card_id FROM trello_cards WHERE project=? AND root_issue=?",
                      (project, root_issue))
        return row["card_id"] if row else None

    def remember_trello_card(self, project, root_issue, card_id):
        """First mapping wins across connections/restarts; return that identity.

        This records an existing remote card, not a remote create transaction.
        Callers must reconcile uncertain Trello creates before trying another POST.
        """
        if (not isinstance(project, str) or not project.strip()
                or type(root_issue) is not int or root_issue <= 0
                or not isinstance(card_id, str) or not card_id.strip()):
            raise ValueError("trello card identity requires project, root_issue, card_id")
        with self._tx():
            self.con.execute("INSERT INTO trello_cards(project,root_issue,card_id) VALUES (?,?,?) "
                             "ON CONFLICT(project,root_issue) DO NOTHING",
                             (project, root_issue, card_id))
            return self.trello_card(project, root_issue)

    def record_trello_write(self, kind, *, card_id=None, target_list=None, payload=None):
        """Persist an intent before HTTP, even if the request later fails ambiguously."""
        if (not isinstance(kind, str) or not kind
                or (card_id is None and kind != "createCard")
                or (card_id is not None and (not isinstance(card_id, str) or not card_id))
                or (target_list is not None and (not isinstance(target_list, str) or not target_list))
                or (payload is not None and not isinstance(payload, dict))):
            raise ValueError("trello write requires a kind, card identity and valid payload or target")
        payload = payload if payload is not None else {}
        return self.con.execute(
            "INSERT INTO trello_writes(kind,card_id,target_list,payload_hash,created_at) "
            "VALUES (?,?,?,?,?)",
            (kind, card_id, target_list, _trello_payload_hash(payload),
             self.now().astimezone(timezone.utc).isoformat(timespec="microseconds"))).lastrowid

    def insert_board_event(self, action):
        """First action ID wins; inserting and consuming at most one intent is atomic."""
        if (not isinstance(action, dict)
                or any(not isinstance(action.get(key), str) or not action[key]
                       for key in ("id", "date", "type"))
                or not isinstance(action.get("data"), dict)):
            raise ValueError("trello event requires an action ID, date, type and data")
        data = action["data"]
        for key in ("board", "card", "list", "listAfter", "listBefore", "old",
                    "checklist", "checkItem", "label"):
            if data.get(key) is not None and not isinstance(data[key], dict):
                raise ValueError("trello event has invalid action data")
        action_time = parse(action["date"]).astimezone(timezone.utc)
        action_date = action_time.isoformat(timespec="microseconds")
        received = self.now().astimezone(timezone.utc).isoformat(timespec="microseconds")
        signature = _trello_action_write(action)
        with self._tx():
            inserted = self.con.execute(
                "INSERT OR IGNORE INTO board_events"
                "(action_id,board_id,action_date,action_type,member_id,card_id,list_id,text,"
                "raw_json,received_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (action["id"], (data.get("board") or {}).get("id"), action_date, action["type"],
                 action.get("idMemberCreator"), (data.get("card") or {}).get("id"),
                 (data.get("listAfter") or data.get("list") or {}).get("id"), data.get("text"),
                 json.dumps(action), received)).rowcount
            if not inserted:
                return False
            if signature is not None:
                kind, card_id, target, payload_hash = signature
                earliest = (action_time - timedelta(seconds=300)).isoformat(timespec="microseconds")
                write = self.q1(
                    "SELECT id FROM trello_writes WHERE matched_at IS NULL AND kind=? "
                    "AND (card_id=? OR (kind='createCard' AND card_id IS NULL)) "
                    "AND target_list IS ? AND payload_hash=? AND created_at>=? AND created_at<=? "
                    "ORDER BY created_at,id LIMIT 1",
                    (kind, card_id, target, payload_hash, earliest, action_date))
                if write:
                    self.con.execute("UPDATE trello_writes SET matched_at=?,action_id=? "
                                     "WHERE id=? AND matched_at IS NULL",
                                     (received, action["id"], write["id"]))
                    self.con.execute("UPDATE board_events SET self_caused=1 WHERE action_id=?",
                                     (action["id"],))
            return True

    def board_action_cursor(self, board_id=None):
        """Newest durably stored action date, including already routed actions."""
        row = self.q1("SELECT max(action_date) AS cursor FROM board_events "
                      "WHERE (? IS NULL OR board_id=?)", (board_id, board_id))
        return row["cursor"]

    def unrouted_board_events(self, *, limit=100, board_id=None):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("trello event limit must be between 1 and 1000")
        return self.q("SELECT * FROM board_events WHERE routed_at IS NULL "
                      "AND (? IS NULL OR board_id=?) ORDER BY action_date,action_id LIMIT ?",
                      (board_id, board_id, limit))

    def complete_board_event(self, action_id):
        """Compare-and-set completion; retries never rewrite the first routing time."""
        return bool(self.con.execute(
            "UPDATE board_events SET routed_at=? WHERE action_id=? AND routed_at IS NULL",
            (iso(self.now()), action_id)).rowcount)

    # ---------- plumbing ----------

    def _tx(self):
        return _Tx(self.con)

    def q(self, sql, args=()):
        return self.con.execute(sql, args).fetchall()

    def q1(self, sql, args=()):
        return self.con.execute(sql, args).fetchone()

    def event(self, kind, project=None, number=None, detail=None, passes=None, at=None):
        selected_passes = passes
        self.con.execute(
            "INSERT INTO events (at, project, number, kind, detail) VALUES (?,?,?,?,?)",
            (at or iso(self.now()), project, number, kind,
             detail if isinstance(detail, str) or detail is None else json.dumps(detail)))
        if kind == "shipped" and project:
            self.record_shipped(project, MAINTENANCE_PASSES if selected_passes is None
                                else selected_passes)

    # ---------- maintenance checkpoints ----------

    @staticmethod
    def _maintenance_counter_name(pass_name):
        return f"maintenance:{pass_name}:merged_since"

    @staticmethod
    def _maintenance_timestamp_key(project, pass_name):
        return f"maintenance:{project}:{pass_name}:last_filed_at"

    def maintenance_checkpoint(self, project, pass_name):
        row = self.q1("SELECT value FROM counters WHERE project=? AND name=?",
                      (project, self._maintenance_counter_name(pass_name)))
        return {"last_filed_at": self.get_kv(
                    self._maintenance_timestamp_key(project, pass_name)),
                "merged_since": row["value"] if row else 0}

    def set_maintenance_checkpoint(self, project, pass_name, last_filed_at=None,
                                   merged_since=0):
        timestamp = (iso(self.now()) if last_filed_at is None
                     else last_filed_at if isinstance(last_filed_at, str)
                     else iso(last_filed_at))
        with self._tx():
            self.set_kv(self._maintenance_timestamp_key(project, pass_name), timestamp)
            self.con.execute(
                "INSERT OR REPLACE INTO counters (project, name, value) VALUES (?,?,?)",
                (project, self._maintenance_counter_name(pass_name), merged_since))
        return self.maintenance_checkpoint(project, pass_name)

    def reset_maintenance(self, project, pass_name):
        return self.set_maintenance_checkpoint(project, pass_name)

    def increment_maintenance_merged(self, project, pass_name, amount=1):
        with self._tx():
            self.con.execute(
                "INSERT OR IGNORE INTO counters (project, name, value) VALUES (?,?,0)",
                (project, self._maintenance_counter_name(pass_name)))
            self.con.execute(
                "UPDATE counters SET value=value+? WHERE project=? AND name=?",
                (amount, project, self._maintenance_counter_name(pass_name)))
        return self.maintenance_checkpoint(project, pass_name)["merged_since"]

    def record_shipped(self, project, passes=None):
        selected = MAINTENANCE_PASSES if passes is None else passes
        if isinstance(selected, str):
            selected = (selected,)
        for pass_name in dict.fromkeys(selected):
            self.increment_maintenance_merged(project, pass_name)

    def maintenance_due(self, project, pass_name, cadence_days=30,
                        merged_threshold=20, policy=None):
        if policy is not None:
            policy = policy.get("maintenance", policy)
            cadence_days = policy.get("cadence_days", cadence_days)
            merged_threshold = policy.get("merged_threshold", merged_threshold)
        checkpoint = self.maintenance_checkpoint(project, pass_name)
        last_filed_at = parse(checkpoint["last_filed_at"])
        return (last_filed_at is None
                or self.now() - last_filed_at >= timedelta(days=cadence_days)
                or checkpoint["merged_since"] >= merged_threshold)

    # ---------- kv ----------

    def get_kv(self, key, default=None):
        r = self.q1("SELECT value FROM kv WHERE key=?", (key,))
        return r["value"] if r else default

    def set_kv(self, key, value):
        self.con.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?,?)", (key, value))

    def tick_health_state(self):
        raw = self.get_kv("tick_health")
        state = json.loads(raw) if raw else {}
        return {
            "last_completed": state.get("last_completed"),
            "latest": state.get("latest"),
            "alerted": bool(state.get("alerted", False)),
            "unhealthy": list(state.get("unhealthy") or []),
            "in_progress": state.get("in_progress"),
            "baseline": state.get("baseline"),
        }

    def start_tick_health(self, started_at):
        """Record an active tick start so hard exits remain detectable."""
        with self._tx():
            state = self.tick_health_state()
            state["in_progress"] = started_at
            self.set_kv("tick_health", json.dumps(state))

    def tick_health_records(self):
        rows = self.con.execute("SELECT * FROM tick_health ORDER BY id").fetchall()
        result = []
        for row in rows:
            record = dict(row)
            for key in ("stalls", "skipped_passes"):
                record[key] = json.loads(record[key])
            record["passes"] = json.loads(record["passes"] or "{}")
            result.append(record)
        return result

    def tick_pass_history(self, limit):
        """Raw `passes` JSON of the newest `limit` completed ticks that have data."""
        rows = self.con.execute(
            "SELECT passes FROM tick_health WHERE status='completed' "
            "AND passes IS NOT NULL AND passes != '{}' ORDER BY id DESC LIMIT ?", (limit,))
        return [r["passes"] for r in rows.fetchall()]

    def _tick_baseline(self, now):
        """Median seconds of retained completed ticks old enough to be the normal, or None."""
        rows = self.q("SELECT elapsed_seconds FROM tick_health "
                      "WHERE status='completed' AND completed_at < ?",
                      (iso(now - TICK_BASELINE_MIN_AGE),))
        if len(rows) < TICK_BASELINE_MIN_SAMPLES:
            return None
        return statistics.median(r["elapsed_seconds"] for r in rows)

    def _tick_current(self):
        rows = self.q("SELECT elapsed_seconds FROM tick_health WHERE status='completed' "
                      "ORDER BY id DESC LIMIT ?", (TICK_CURRENT_SAMPLES,))
        return statistics.median(r["elapsed_seconds"] for r in rows)

    def record_tick_health(self, record, max_seconds):
        """Atomically save history and reserve any episode notification.

        An episode starts on the absolute rule (3 ticks over `max_seconds` or with
        3 stalls) or on a sustained rise against the baseline, and ends only when
        both are clear. The returned state carries `slowdown` when the latter fired.
        """
        with self._tx():
            state = self.tick_health_state()
            self.con.execute(
                "INSERT INTO tick_health (started_at, completed_at, elapsed_seconds, status, "
                "stalls, skipped_passes, loadavg, passes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (record["started_at"], record["completed_at"], record["elapsed_seconds"],
                 record["status"], json.dumps(record["stalls"]),
                 json.dumps(record["skipped_passes"]), record["loadavg"],
                 json.dumps(record.get("passes") or {})))
            cutoff = iso(parse(record["completed_at"]) - timedelta(days=7))
            self.con.execute("DELETE FROM tick_health WHERE completed_at < ?", (cutoff,))
            self.con.execute(
                "DELETE FROM tick_health WHERE id NOT IN "
                "(SELECT id FROM tick_health ORDER BY id DESC LIMIT 10080)")
            state["latest"] = record
            state["in_progress"] = None
            action = slowdown = None
            if record["status"] != "completed":
                state["unhealthy"] = []
            else:
                state["last_completed"] = record["completed_at"]
                # A latched episode keeps its baseline: slow ticks must not become normal.
                baseline = (state["baseline"] if state["alerted"]
                            else self._tick_baseline(parse(record["completed_at"])))
                current = self._tick_current()
                slow = baseline is not None and current > max(
                    TICK_SLOW_RATIO * baseline, baseline + TICK_SLOW_MARGIN_SECONDS)
                unhealthy = (record["elapsed_seconds"] > max_seconds
                             or len(record["stalls"]) >= 3)
                state["unhealthy"] = (state["unhealthy"] + [record])[-3:] if unhealthy else []
                if not state["alerted"]:
                    if len(state["unhealthy"]) == 3 or slow:
                        state["alerted"], state["baseline"] = True, baseline
                        action = "alert"
                        if len(state["unhealthy"]) < 3:
                            slowdown = {"current": current, "baseline": baseline}
                elif not unhealthy and not slow:
                    state["alerted"], state["baseline"] = False, None
                    action = "recovery"
            self.set_kv("tick_health", json.dumps(state))
        return action, {**state, "slowdown": slowdown}

    # ---------- timed project priority (mahler#1123) ----------

    PRIORITY_BOOST_KEY = "priority_boost"
    PRIORITY_BOOST_DURATIONS = {
        "1h": timedelta(hours=1),
        "1d": timedelta(days=1),
        "1w": timedelta(weeks=1),
    }

    def _priority_boost_record(self):
        raw = self.get_kv(self.PRIORITY_BOOST_KEY)
        if raw is None:
            return None
        try:
            record = json.loads(raw)
            if (not isinstance(record, dict) or set(record) != {
                    "project", "started_at", "expires_at"} or
                    not isinstance(record["project"], str) or not record["project"]):
                raise ValueError("invalid priority boost record")
            if not (isinstance(record["started_at"], str)
                    and isinstance(record["expires_at"], str)):
                raise ValueError("invalid priority boost timestamps")
            started = parse(record["started_at"])
            expires = parse(record["expires_at"])
            if started is None or expires is None or expires <= started:
                raise ValueError("invalid priority boost timestamps")
            return record
        except (TypeError, ValueError, KeyError, AttributeError, json.JSONDecodeError):
            self.set_kv(self.PRIORITY_BOOST_KEY, None)
            return None

    def priority_boost(self):
        """Return the active, well-formed boost, or None."""
        with self._tx():
            record = self._priority_boost_record()
            return record if record and parse(record["expires_at"]) > self.now() else None

    def start_priority_boost(self, project, duration, *, replace_project=None,
                             require_replace_match=False):
        """Atomically start/extend/replace the sole timed project boost."""
        if not isinstance(project, str) or not project.strip():
            raise ValueError("project must be a non-empty name")
        if (not isinstance(duration, str)
                or duration not in self.PRIORITY_BOOST_DURATIONS):
            raise ValueError("duration must be 1h, 1d, or 1w")
        with self._tx():
            now = self.now()
            previous = self._priority_boost_record()
            if previous and parse(previous["expires_at"]) <= now:
                self.set_kv(self.PRIORITY_BOOST_KEY, None)
                self.event("priority_boost_expired", previous["project"], detail=previous)
                previous = None
            if (previous and previous["project"] != project and require_replace_match
                    and replace_project != previous["project"]):
                raise ValueError(
                    f"replacement confirmation must name {previous['project']}")
            record = {
                "project": project,
                "started_at": iso(now),
                "expires_at": iso(now + self.PRIORITY_BOOST_DURATIONS[duration]),
            }
            self.set_kv(self.PRIORITY_BOOST_KEY, json.dumps(record, sort_keys=True))
            if previous is None:
                kind = "priority_boost_started"
                detail = record
            elif previous["project"] == project:
                kind = "priority_boost_extended"
                detail = {**record, "previous_expires_at": previous["expires_at"]}
            else:
                kind = "priority_boost_replaced"
                detail = {**record, "replaced_project": previous["project"],
                          "replaced_started_at": previous["started_at"],
                          "replaced_expires_at": previous["expires_at"]}
            self.event(kind, project, detail=detail)
        return record

    def stop_priority_boost(self, project):
        """Stop only when the named project owns the current boost."""
        with self._tx():
            record = self._priority_boost_record()
            if record is None:
                return False
            if parse(record["expires_at"]) <= self.now():
                self.set_kv(self.PRIORITY_BOOST_KEY, None)
                self.event("priority_boost_expired", record["project"], detail=record)
                return False
            if record["project"] != project:
                return False
            self.set_kv(self.PRIORITY_BOOST_KEY, None)
            self.event("priority_boost_stopped", project, detail=record)
            return True

    def expire_priority_boost(self):
        """Reconcile expiry exactly once; malformed state is safely discarded."""
        with self._tx():
            record = self._priority_boost_record()
            if record is None or parse(record["expires_at"]) > self.now():
                return False
            self.set_kv(self.PRIORITY_BOOST_KEY, None)
            self.event("priority_boost_expired", record["project"], detail=record)
            return True

    def record_lesson_exposure(self, project, account, run_id, safe):
        """The run's safe launch inventory: [{name, hash}]. Idempotent."""
        now = iso(self.now())
        for l in safe or ():
            self.con.execute(
                "INSERT OR IGNORE INTO lesson_usage VALUES (?,?,?,?,?,'exposed',?)",
                (project, account, l["name"], l["hash"], run_id, now))

    def record_lesson_citations(self, project, account, run_id, names):
        """Bind reported names to this run's exposed inventory; only those
        become `cited` rows. -> (recorded names, ignored count). Idempotent."""
        exposed = {r["lesson"]: r["content_hash"] for r in self.con.execute(
            "SELECT lesson, content_hash FROM lesson_usage WHERE project=? AND account=? "
            "AND run_id=? AND kind='exposed'", (project, account, run_id))}
        now, done, ignored = iso(self.now()), [], 0
        for name in dict.fromkeys(names or ()):
            if name not in exposed:
                ignored += 1
                continue
            self.con.execute(
                "INSERT OR IGNORE INTO lesson_usage VALUES (?,?,?,?,?,'cited',?)",
                (project, account, name, exposed[name], run_id, now))
            done.append(name)
        return done, ignored

    def lesson_usage_stats(self, project, account, kind="cited"):
        """{lesson: {"count": distinct runs, "last_used": max recorded_at}} for
        one project+account only, ordered by lesson name."""
        rows = self.con.execute(
            "SELECT lesson, COUNT(DISTINCT run_id) n, MAX(recorded_at) last FROM lesson_usage "
            "WHERE project=? AND account=? AND kind=? GROUP BY lesson ORDER BY lesson",
            (project, account, kind))
        return {r["lesson"]: {"count": r["n"], "last_used": r["last"]} for r in rows}

    def paused(self):
        return self.get_kv("paused") == "1"

    # ---------- credit reservations (D41, mahler#903) ----------
    #
    # A transactional ceiling on a shared money pool: before a run's HTTP
    # request is forwarded, it reserves its worst-case cost; afterward it
    # settles to the actual cost or releases an attempt that never spent.
    # Every call is keyed by (group, grant, attempt) so a retry reserves
    # separately and a duplicate settle/release is a no-op, and every
    # mutation runs inside one IMMEDIATE transaction so two concurrent
    # connections competing for the last of the budget serialize instead of
    # both succeeding (D6's lease pattern, applied to money).

    def reserve_credit(self, group, grant_id, attempt_key, amount_usd, ceiling_usd, run_id=None,
                       *, expires_at=None):
        """Reserve `amount_usd` of headroom under `ceiling_usd` for one
        attempt. A replay of the same (group, grant_id, attempt_key) returns
        the existing reservation instead of reserving twice. If expires_at is
        supplied, refuse expired grants after acquiring the transaction lock.

        -> (reservation_id, info). On refusal, reservation_id is None and
        info carries 'remaining_usd'. A replay carries info['existing']=True.
        """
        with self._tx():
            now = self.now()
            if expires_at is not None and now >= expires_at:
                return None, {"remaining_usd": 0.0, "expired": True}
            existing = self.q1(
                "SELECT * FROM credit_reservations WHERE group_name=? AND grant_id=? "
                "AND attempt_key=?", (group, grant_id, attempt_key))
            if existing is not None:
                return existing["id"], {"existing": True}
            used = self.credit_exposure(group, grant_id)
            if used + amount_usd > ceiling_usd + 1e-9:
                return None, {"remaining_usd": round(ceiling_usd - used, 4)}
            cur = self.con.execute(
                "INSERT INTO credit_reservations (group_name, grant_id, attempt_key, run_id, "
                "amount_usd, status, created_at, updated_at) VALUES (?,?,?,?,?,'reserved',?,?)",
                (group, grant_id, attempt_key, run_id, amount_usd, iso(now), iso(now)))
            rid = cur.lastrowid
            self.event("credit_reserved", detail={"group": group, "grant_id": grant_id,
                                                   "attempt_key": attempt_key,
                                                   "amount_usd": amount_usd, "run_id": run_id})
            return rid, {}

    def settle_credit(self, group, grant_id, attempt_key, settled_usd):
        """Resolve a reservation to its actual cost. Idempotent: settling an
        already-settled or already-released attempt leaves it unchanged — a
        duplicate settle (a re-run watchdog pass, a retried finalize) never
        double-counts or reopens a resolved reservation."""
        now = self.now()
        with self._tx():
            row = self.q1(
                "SELECT * FROM credit_reservations WHERE group_name=? AND grant_id=? "
                "AND attempt_key=?", (group, grant_id, attempt_key))
            if row is None or row["status"] != "reserved":
                return row
            self.con.execute(
                "UPDATE credit_reservations SET status='settled', settled_usd=?, updated_at=? "
                "WHERE id=?", (settled_usd, iso(now), row["id"]))
            self.event("credit_settled", detail={"group": group, "grant_id": grant_id,
                                                 "attempt_key": attempt_key,
                                                 "settled_usd": settled_usd})
            return self.q1("SELECT * FROM credit_reservations WHERE id=?", (row["id"],))

    def release_credit(self, group, grant_id, attempt_key, note=None):
        """Free a reservation that never spent anything (refused before
        dispatch, a pre-usage error). Idempotent and safe on an unknown or
        already-resolved attempt_key: a missing usage report or an ambiguous
        outcome must never be released by accident, so this only ever moves
        a 'reserved' row — it is the caller's job to decide that nothing was
        spent before calling it."""
        now = self.now()
        with self._tx():
            row = self.q1(
                "SELECT * FROM credit_reservations WHERE group_name=? AND grant_id=? "
                "AND attempt_key=?", (group, grant_id, attempt_key))
            if row is None or row["status"] != "reserved":
                return row
            self.con.execute(
                "UPDATE credit_reservations SET status='released', settled_usd=0, updated_at=?, "
                "note=? WHERE id=?", (iso(now), note, row["id"]))
            self.event("credit_released", detail={"group": group, "grant_id": grant_id,
                                                   "attempt_key": attempt_key, "note": note})
            return self.q1("SELECT * FROM credit_reservations WHERE id=?", (row["id"],))

    def credit_exposure(self, group, grant_id):
        """Worst-case Mahler spend against this grant right now: settled
        actuals plus every reservation still unresolved. A crash or an
        ambiguous dispatch leaves its reservation 'reserved', so it keeps
        counting against the ceiling until something settles or releases
        it — never silently forgotten (D41 step 4)."""
        rows = self.q(
            "SELECT status, amount_usd, settled_usd FROM credit_reservations "
            "WHERE group_name=? AND grant_id=? AND status<>'released'", (group, grant_id))
        # Decimal(str(float)) recovers each stored decimal amount, so many
        # small reservations don't accumulate binary-float drift (#929).
        total = Decimal(0)
        for r in rows:
            if r["status"] == "settled" and r["settled_usd"] is not None:
                total += Decimal(str(r["settled_usd"]))
            else:
                total += Decimal(str(r["amount_usd"]))
        return float(total)

    def unresolved_credit_reservations(self, group, exclude_grant_id=None):
        """'reserved' rows that were never settled or released — surfaced so
        a stuck attempt from a past grant isn't silently dropped on rollover
        (D41 step 4: a confirmed new grant does not erase unresolved old
        charges)."""
        sql = "SELECT * FROM credit_reservations WHERE group_name=? AND status='reserved'"
        args = [group]
        if exclude_grant_id is not None:
            sql += " AND grant_id<>?"
            args.append(exclude_grant_id)
        return self.q(sql + " ORDER BY created_at", args)

    # ---------- items ----------

    def item(self, project, number):
        return self.q1("SELECT * FROM items WHERE project=? AND number=?", (project, number))

    def items(self, project=None, states=None):
        sql, args = "SELECT * FROM items WHERE 1=1", []
        if project:
            sql += " AND project=?"
            args.append(project)
        if states:
            sql += f" AND state IN ({','.join('?' * len(states))})"
            args.extend(states)
        return self.q(sql + " ORDER BY priority, number", args)

    def move_queue(self, current_order, expected_order, target, direction):
        """Move an item in a freshly computed lane, rejecting stale snapshots."""
        if direction not in ("top", "up", "down"):
            raise ValueError("invalid queue move")
        with self._tx():
            order = list(current_order())
            if order != list(expected_order) or len(order) != len(set(order)):
                raise ValueError("backlog order changed; refresh and try again")
            if target not in order:
                raise ValueError("item is no longer in this backlog lane")
            index = order.index(target)
            dest = 0 if direction == "top" else index + (-1 if direction == "up" else 1)
            if dest < 0 or dest >= len(order) or dest == index:
                raise ValueError("item is already at the boundary")
            order.insert(dest, order.pop(index))
            for rank, (project, number) in enumerate(order):
                result = self.con.execute(
                    "UPDATE items SET queue_rank=? WHERE project=? AND number=?",
                    (rank, project, number))
                if result.rowcount != 1:
                    raise ValueError("item is no longer in the backlog")
            self.event("queue_move", target[0], target[1],
                       {"direction": direction, "from": index, "to": dest})
            return order

    def open_children(self, project, number):
        """Numbers of unfinished sub-issues (parent == number, not shipped/done)."""
        return [r["number"] for r in self.q(
            "SELECT number FROM items WHERE project=? AND parent=? "
            "AND state NOT IN ('shipped','done') ORDER BY number", (project, number))]

    def upsert_item(self, project, number, **fields):
        if "state" in fields and fields["state"] not in STATES:
            raise ValueError(f"invalid item state: {fields['state']}")
        cur = self.item(project, number)
        if cur is None:
            fields.setdefault("state", "inbox")
            fields.setdefault("state_changed_at", iso(self.now()))
            cols = ["project", "number", *fields]
            self.con.execute(
                f"INSERT INTO items ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                (project, number, *fields.values()))
        elif fields:
            sets = ",".join(f"{k}=?" for k in fields)
            self.con.execute(f"UPDATE items SET {sets} WHERE project=? AND number=?",
                             (*fields.values(), project, number))
        return self.item(project, number)

    def set_state(self, project, number, state, why=None, **extra):
        if state not in STATES:
            raise ValueError(f"invalid item state: {state}")
        cur = self.item(project, number)
        if (state == "done" and cur is not None and cur["state"] == "shipped"
                and not self.q1("SELECT 1 FROM completion_evidence WHERE project=? AND number=?",
                                (project, number))):
            raise ValueError("shipped work requires verification evidence before done")
        if cur is not None and cur["state"] == state and not extra:
            return cur
        if state != "working":
            extra.update(claim_prev_state=None, claim_prev_changed_at=None)
        with self._tx():
            self.upsert_item(project, number, state=state,
                             state_changed_at=iso(self.now()), **extra)
            if cur is not None and cur["state"] == "done" and state != "done":
                self._forget_close(project, number)
        self.event("state", project, number,
                   f"{cur['state'] if cur else None} -> {state}" + (f" ({why})" if why else ""))
        if state == "done" and (cur is None or cur["state"] != "done"):
            runs = self.q(
                "SELECT actual_mins, started_at, ended_at FROM runs "
                f"WHERE project=? AND number=? AND {ESTIMATE_SAMPLE_SQL}",
                (project, number))
            total_mins = 0.0
            for r in runs:
                if r["actual_mins"] is not None:
                    total_mins += r["actual_mins"]
                elif r["started_at"] and r["ended_at"]:
                    st = parse(r["started_at"])
                    en = parse(r["ended_at"])
                    if st and en:
                        total_mins += max(0.0, (en - st).total_seconds() / 60.0)
            ests = self.estimates()
            est = self.issue_estimate(ests, project)
            self.event("issue_done_stats", project, number, {
                "total_actual_mins": round(total_mins, 2),
                "predicted_issue_mins": round(est, 2),
                "runs_count": len(runs),
            })
        return self.item(project, number)

    # ---------- issues closed without being built (D4, mahler#2363) ----------

    def record_close_reason(self, project, number, reason):
        """Remember why GitHub closed an unmerged issue, and when that was read.
        Only a reason in UNBUILT_CLOSES is kept; any other close clears both."""
        unbuilt = reason in UNBUILT_CLOSES
        self.set_kv(f"closed_reason:{project}:{number}", reason if unbuilt else None)
        self.set_kv(f"closed_checked:{project}:{number}", iso(self.now()) if unbuilt else None)

    def closed_unbuilt(self):
        """{(project, number): reason} for `done` items whose issue was closed as
        not planned or as a duplicate. `done` alone doesn't mean the work exists:
        these satisfy no dependency."""
        return {(r["project"], r["number"]): r["value"] for r in self.q(
            "SELECT i.project, i.number, kv.value FROM items i JOIN kv "
            "ON kv.key = 'closed_reason:' || i.project || ':' || i.number "
            "WHERE i.state='done' AND kv.value != ''")}

    def _forget_close(self, project, number):
        """An item that leaves `done` is live again: drop why it was closed, and
        let a later close report itself afresh."""
        self.con.executemany("DELETE FROM kv WHERE key=?", [
            (f"{name}:{project}:{number}",)
            for name in ("closed_reason", "closed_checked", "closed_open_pr",
                         "dep_closed_ping", "ci_blocker_closed_ping")])

    # ---------- leases ----------

    def claim_working(self, project, number, why=None):
        """Mark a claimed item `working`, remembering the state it came from."""
        with self._tx():
            item = self.item(project, number)
            if item is not None and item["state"] == "working":
                return item      # re-claim, steal or displaced run: keep what's saved
            return self.set_state(
                project, number, "working", why,
                claim_prev_state=item["state"] if item else "inbox",
                claim_prev_changed_at=item["state_changed_at"] if item else None)

    def end_claim(self, project, number, to_state, why=None):
        """Move a still-`working` item on once its lease has ended. `"resume"`
        puts it back where it was claimed from (see `resume_state`)."""
        item = self.item(project, number)
        if not item or item["state"] != "working":
            return
        changed_at = None
        if to_state == "resume":
            to_state = resume_state(item)
            if to_state == item["claim_prev_state"]:
                changed_at = item["claim_prev_changed_at"]
        self.set_state(project, number, to_state, why=why)
        if changed_at:
            # Wait and CI-failure records are bound to this timestamp. A claim
            # that changed nothing must not make them look stale.
            self.upsert_item(project, number, state_changed_at=changed_at)

    def lease(self, project, number, live_only=True):
        r = self.q1("SELECT * FROM leases WHERE project=? AND number=?", (project, number))
        if r and live_only and parse(r["expires_at"]) <= self.now():
            return None
        return r

    def claim(self, project, number, holder, kind, ttl_minutes, platform=None,
              run_id=None, steal=False, max_parallel=None, capacity=True,
              handoff_from=None, external=False):
        """Atomically take (or renew) the lease on an item.

        Returns (lease_row, info) on success, (None, info) when refused.
        info carries 'held_by' on refusal and 'preempted' (the displaced
        lease row) when an interactive claim displaced an autonomous run.
        """
        now = self.now()
        with self._tx():
            cur = self.q1("SELECT * FROM leases WHERE project=? AND number=?",
                          (project, number))
            live = cur is not None and parse(cur["expires_at"]) > now
            info = {}
            if live and cur["holder"] == holder:
                # A renewal that starts occupying a slot needs a free one (mahler#2366).
                if capacity and not cur["capacity"]:
                    occupied = self._occupied_slots(project, number, max_parallel, now)
                    if occupied:
                        info["at_capacity"] = occupied
                        return None, info
                self.con.execute(
                    "UPDATE leases SET heartbeat_at=?, expires_at=?, capacity=? "
                    "WHERE project=? AND number=?",
                    (iso(now), iso(now + timedelta(minutes=ttl_minutes)), int(capacity),
                     project, number))
                info["renewed"] = True
                return self.lease(project, number, live_only=False), info
            if live:
                handed_off = (handoff_from is not None
                              and cur["holder"] == handoff_from[0]
                              and cur["epoch"] == int(handoff_from[1]))
                human = kind in ("interactive", "primary")
                if handed_off:
                    info["handed_off_from"] = dict(cur)
                elif cur["kind"] == "auto" and human:
                    info["preempted"] = dict(cur)
                    if cur["run_id"]:
                        self.con.execute("UPDATE runs SET yield_at=? WHERE id=? AND yield_at IS NULL",
                                         (iso(now), cur["run_id"]))
                elif cur["kind"] != "auto" and human and steal:
                    info["stolen_from"] = dict(cur)
                else:
                    info["held_by"] = dict(cur)
                    return None, info
            if capacity:
                occupied = self._occupied_slots(project, number, max_parallel, now)
                if occupied:
                    info["at_capacity"] = occupied
                    return None, info
            item = self.item(project, number)
            if item is None:
                self.upsert_item(project, number)
                item = self.item(project, number)
            epoch = item["epoch"] + 1
            self.con.execute("UPDATE items SET epoch=? WHERE project=? AND number=?",
                             (epoch, project, number))
            self.con.execute(
                "INSERT OR REPLACE INTO leases (project, number, holder, kind, platform, epoch,"
                " run_id, acquired_at, heartbeat_at, expires_at, capacity, external) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (project, number, holder, kind, platform, epoch, run_id, iso(now), iso(now),
                 iso(now + timedelta(minutes=ttl_minutes)), int(capacity), int(external)))
            self.event("lease", project, number,
                       {"holder": holder, "kind": kind, "platform": platform, "epoch": epoch,
                        **({"preempted": info["preempted"]["holder"]} if "preempted" in info else {})})
        return self.lease(project, number, live_only=False), info

    def _occupied_slots(self, project, number, max_parallel, now):
        """The live capacity leases on other items, if they fill the limit."""
        if max_parallel is None:
            return []
        occupied = self.q(
            "SELECT * FROM leases WHERE project=? AND number<>? "
            "AND capacity=1 AND expires_at>?",
            (project, number, iso(now)))
        return [dict(row) for row in occupied] if len(occupied) >= int(max_parallel) else []

    def heartbeat(self, project, number, holder, epoch, ttl_minutes):
        """Extend a live lease we hold. False means it expired, was taken over or reaped."""
        now = self.now()
        cur = self.con.execute(
            "UPDATE leases SET heartbeat_at=?, expires_at=? "
            "WHERE project=? AND number=? AND holder=? AND epoch=? AND expires_at>?",
            (iso(now), iso(now + timedelta(minutes=ttl_minutes)), project, number, holder, epoch,
             iso(now)))
        return cur.rowcount == 1

    def resume_lease(self, project, number, holder, epoch, ttl_minutes, max_parallel=None):
        """The conductor's heartbeat for a holder it knows is still working: an
        expired lease nobody has taken comes back with the same epoch, but only
        if its capacity slot is still free. False means it must stop.
        """
        now = self.now()
        with self._tx():
            cur = self.lease(project, number, live_only=False)
            if cur is None or cur["holder"] != holder or cur["epoch"] != int(epoch):
                return False
            if (parse(cur["expires_at"]) <= now and cur["capacity"]
                    and self._occupied_slots(project, number, max_parallel, now)):
                return False
            self.con.execute(
                "UPDATE leases SET heartbeat_at=?, expires_at=? WHERE project=? AND number=?",
                (iso(now), iso(now + timedelta(minutes=ttl_minutes)), project, number))
        return True

    def release(self, project, number, holder=None, epoch=None, to_state="ready", why=None,
                lease_only=False):
        with self._tx():
            sql, args = "DELETE FROM leases WHERE project=? AND number=?", [project, number]
            if holder is not None:
                sql += " AND holder=?"
                args.append(holder)
            if epoch is not None:
                sql += " AND epoch=?"
                args.append(epoch)
            n = self.con.execute(sql, args).rowcount
            if n and not lease_only:
                self.event("release", project, number, {"holder": holder, "epoch": epoch})
                if to_state is not None:
                    self.end_claim(project, number, to_state,
                                   why=why or (f"released by {holder}" if holder else "lease released"))
            return n == 1

    def lease_check(self, project, number, epoch):
        """Fencing check: is `epoch` still the live lease on this item?"""
        cur = self.lease(project, number)
        return cur is not None and cur["epoch"] == int(epoch)

    def expired_leases(self):
        now = self.now()
        return [r for r in self.q("SELECT * FROM leases") if parse(r["expires_at"]) <= now]

    def orphan_working_items(self, project=None):
        """Items in 'working' with no lease row and no active run."""
        sql = """
            SELECT i.* FROM items i
            WHERE i.state = 'working'
              AND NOT EXISTS (
                  SELECT 1 FROM leases l
                  WHERE l.project = i.project AND l.number = i.number
              )
              AND NOT EXISTS (
                  SELECT 1 FROM runs r
                  WHERE r.project = i.project AND r.number = i.number
                    AND r.status IN ('running', 'stopping')
              )
        """
        args = []
        if project:
            sql += " AND i.project = ?"
            args.append(project)
        sql += " ORDER BY i.priority, i.number"
        return self.q(sql, args)

    def orphan_lease_rows(self, project=None):
        """Lease rows on states that cannot own an idle lease.

        A live run may briefly retain a lease while finalization changes the item
        state, so active/stopping runs remain watchdog-owned.  D24 remote clients
        own their item and run state locally, so their canonical lease is never an
        orphan based on this host's state.  Otherwise only ``working`` (a session)
        and ``verifying`` (the conductor) may keep a lease.
        """
        sql = """
            SELECT l.*, i.state AS item_state FROM leases l
            JOIN items i ON l.project = i.project AND l.number = i.number
            WHERE i.state NOT IN ('working', 'verifying')
              AND l.external = 0
              AND NOT EXISTS (
                  SELECT 1 FROM runs r
                  WHERE r.project = l.project AND r.number = l.number
                    AND r.status IN ('running', 'stopping')
              )
        """
        args = []
        if project:
            sql += " AND l.project = ?"
            args.append(project)
        sql += " ORDER BY l.project, l.number"
        return self.q(sql, args)

    # ---------- runs ----------

    def create_run(self, **cols):
        cols.setdefault("status", "running")
        cols.setdefault("started_at", iso(self.now()))
        if "est_mins" not in cols and cols.get("platform") and cols.get("role"):
            ests = self.estimates()
            cols["est_mins"] = round(
                self.run_estimate(ests, cols["platform"], cols["role"], cols.get("size")), 2)
        keys = list(cols)
        cur = self.con.execute(
            f"INSERT INTO runs ({','.join(keys)}) VALUES ({','.join('?' * len(keys))})",
            tuple(cols.values()))
        return cur.lastrowid

    def update_run(self, run_id, **cols):
        if cols.get("ended_at") and "actual_mins" not in cols:
            r = self.run(run_id)
            if r and r["started_at"]:
                started = parse(r["started_at"])
                ended = parse(cols["ended_at"])
                if started and ended:
                    cols["actual_mins"] = round(max(0.0, (ended - started).total_seconds() / 60.0), 2)
        sets = ",".join(f"{k}=?" for k in cols)
        self.con.execute(f"UPDATE runs SET {sets} WHERE id=?", (*cols.values(), run_id))

    def run(self, run_id):
        return self.q1("SELECT * FROM runs WHERE id=?", (run_id,))

    def insert_run_note(self, project, run_id, number, note):
        """Keep one redacted facts note for a run; replay never replaces it."""
        clean = redact(str(note or ""))
        clean = clean.encode("utf-8")[:2000].decode("utf-8", "ignore")
        cur = self.con.execute(
            "INSERT OR IGNORE INTO run_notes (project, run_id, number, note, created_at) "
            "VALUES (?,?,?,?,?)",
            (project, run_id, number, clean, iso(self.now())))
        return cur.rowcount == 1

    def run_notes(self, project, number, limit=3):
        """Return a bounded newest-first note set for one project/item."""
        limit = max(0, min(int(limit), 10))
        if not limit:
            return []
        return [dict(row) for row in self.q(
            "SELECT run_id, note FROM run_notes WHERE project=? AND number=? "
            "ORDER BY run_id DESC LIMIT ?", (project, number, limit))]

    def run_for_lease(self, lease):
        """Return this ledger's run only when it owns the lease identity.

        Run ids are machine-local (D24), so an integer alone is not enough
        to associate a lease with a run. The duplicated lease fields are the
        local consistency check; RoutedLedger adds the machine boundary.
        """
        row = dict(lease)
        run = self.run(row.get("run_id")) if row.get("run_id") else None
        if not run:
            return None
        if (run["project"], run["number"], run["platform"]) != (
                row.get("project"), row.get("number"), row.get("platform")):
            return None
        return run

    def active_runs(self, project=None):
        sql = "SELECT * FROM runs WHERE status IN ('running','stopping')"
        args = ()
        if project:
            sql += " AND project=?"
            args = (project,)
        return self.q(sql, args)

    def last_run(self, project, number, roles=None, exclude_run_id=None):
        sql = "SELECT * FROM runs WHERE project=? AND number=?"
        args = [project, number]
        if exclude_run_id is not None:
            sql += " AND id<>?"
            args.append(exclude_run_id)
        if roles is not None:
            sql += " AND role IN (" + ",".join("?" for _ in roles) + ")"
            args.extend(roles)
        return self.q1(sql + " ORDER BY id DESC LIMIT 1", args)

    def platform_outcomes(self, since=None):
        """Per-platform build/fix run outcomes (mahler#206): {platform:
        {"runs": n, "done": n, "needs_you": n, "not_started": n,
         "by_size": {size: {"runs": n, "done": n}}}}
        — the observed half of the periodic platform-tier/capability audit, alongside
        `platform_escalations` below. `runs` counts ended runs that actually
        started; launch-failed and unclaimed runs count only in `not_started`.
        `since` (a datetime) restricts to runs
        started at/after it; None is all-time."""
        sql = ("SELECT platform, size, outcome, COUNT(*) c FROM runs "
               "WHERE role IN ('build','fix') AND status='ended'")
        args = []
        if since is not None:
            sql += " AND started_at >= ?"
            args.append(iso(since))
        sql += " GROUP BY platform, size, outcome"
        stats = {}
        for row in self.q(sql, args):
            s = stats.setdefault(row["platform"], {"runs": 0, "done": 0, "needs_you": 0,
                                                   "not_started": 0, "by_size": {}})
            if outcome_not_started(row["outcome"]):
                s["not_started"] += row["c"]
                continue
            sz = row["size"]
            sz_dict = s["by_size"].setdefault(sz, {"runs": 0, "done": 0})
            
            s["runs"] += row["c"]
            sz_dict["runs"] += row["c"]
            if row["outcome"] == "DONE":
                s["done"] += row["c"]
                sz_dict["done"] += row["c"]
            elif row["outcome"] == "NEEDS-YOU":
                s["needs_you"] += row["c"]
        return stats

    def platform_escalations(self, since=None):
        """Count of `escalated` events attributable to a platform (mahler#206)
        — ship.py/finalize.py record the platform whose run preceded the
        escalation in the event's JSON detail. Events logged before that
        detail carried a platform (a plain string, pre-mahler#206) have no
        `platform` key and are silently skipped."""
        sql = "SELECT detail FROM events WHERE kind='escalated'"
        args = []
        if since is not None:
            sql += " AND at >= ?"
            args.append(iso(since))
        counts = {}
        for row in self.q(sql, args):
            try:
                detail = json.loads(row["detail"]) if row["detail"] else None
            except json.JSONDecodeError:
                continue
            platform = detail.get("platform") if isinstance(detail, dict) else None
            if platform:
                counts[platform] = counts.get(platform, 0) + 1
        return counts

    def platform_models(self, since=None):
        """Distinct models seen in `runs.model`, grouped by platform (mahler#421).

        The audit's "Model candidates" section reads this to find models no
        slot or variant pins. `since` (a datetime) restricts to runs started
        at/after it; None is all-time. Empty/NULL models are ignored — a run
        that never reported one simply contributes nothing."""
        sql = "SELECT platform, model FROM runs WHERE model IS NOT NULL AND model != ''"
        args = []
        if since is not None:
            sql += " AND started_at >= ?"
            args.append(iso(since))
        sql += " GROUP BY platform, model ORDER BY platform, model"
        out = {}
        for row in self.q(sql, args):
            out.setdefault(row["platform"], set()).add(row["model"])
        return {k: sorted(v) for k, v in out.items()}

    def models_with_cli_cost(self, since=None):
        """Models whose runs reported a CLI cost (mahler#421).

        A pinned model with no `[prices]` row is only "unpriced" when its runs
        carry no CLI-reported cost; if the CLI already prices it, the audit
        has nothing to add. `since` matches `platform_models`."""
        sql = "SELECT DISTINCT model FROM runs WHERE model IS NOT NULL AND model != '' AND cost_source='cli'"
        args = []
        if since is not None:
            sql += " AND started_at >= ?"
            args.append(iso(since))
        return {row["model"] for row in self.q(sql, args)}

    # ---------- usage ----------

    def record_usage(self, platform, window, used_pct, resets_at=None, sampled_at=None):
        self.con.execute(
            "INSERT OR REPLACE INTO usage (platform, window, used_pct, resets_at, sampled_at)"
            " VALUES (?,?,?,?,?)",
            (platform, window, float(used_pct), resets_at, sampled_at or iso(self.now())))

    def usage(self, platform):
        return {r["window"]: dict(r) for r in
                self.q("SELECT * FROM usage WHERE platform=?", (platform,))}

    def clear_usage(self, platform, windows):
        """Drop `platform`'s readings for `windows` — how a backoff or hold is
        cleared by hand (the console's Clear backoff, D27). An unmetered
        platform with no row is available again; a metered one reads as
        unknown until the next probe, which D8 still treats as over the line."""
        windows = list(windows)
        if not windows:
            return 0
        cur = self.con.execute(
            f"DELETE FROM usage WHERE platform=? AND window IN ({','.join('?' * len(windows))})",
            (platform, *windows))
        return cur.rowcount

    def estimates(self):
        rows = self.q(f"""
            SELECT platform, role, count(*) as c, 
                   avg((julianday(ended_at) - julianday(started_at))*24*60) as avg_mins
            FROM runs INDEXED BY idx_runs_estimate_samples
            WHERE {ESTIMATE_SAMPLE_SQL} GROUP BY platform, role
        """)
        size_rows = self.q(f"""
            SELECT platform, role, size, count(*) as c,
                   avg((julianday(ended_at) - julianday(started_at))*24*60) as avg_mins
            FROM runs INDEXED BY idx_runs_estimate_samples
            WHERE {ESTIMATE_SAMPLE_SQL} AND size IS NOT NULL
            GROUP BY platform, role, size
        """)
        plat_rows = self.q(f"""
            SELECT platform, count(*) as c, avg((julianday(ended_at) - julianday(started_at))*24*60) as avg_mins
            FROM runs INDEXED BY idx_runs_estimate_samples
            WHERE {ESTIMATE_SAMPLE_SQL} GROUP BY platform
        """)
        global_row = self.q1(f"""
            SELECT avg((julianday(ended_at) - julianday(started_at))*24*60) as avg_mins
            FROM runs INDEXED BY idx_runs_estimate_samples
            WHERE {ESTIMATE_SAMPLE_SQL}
        """)
        global_avg = global_row["avg_mins"] if (global_row and global_row["avg_mins"]) else 15.0

        by_pr = {(r["platform"], r["role"]): r["avg_mins"] for r in rows if r["c"] >= 3}
        by_prs = {(r["platform"], r["role"], r["size"]): r["avg_mins"]
                  for r in size_rows if r["c"] >= 3}
        by_p = {r["platform"]: r["avg_mins"] for r in plat_rows if r["c"] >= 3}

        issue_avg = self.q(f"""
            SELECT items.project, avg(t.issue_mins) as avg_mins
            FROM items
            JOIN (
                SELECT project, number, sum((julianday(ended_at) - julianday(started_at))*24*60) as issue_mins
                FROM runs INDEXED BY idx_runs_estimate_samples
                WHERE {ESTIMATE_SAMPLE_SQL} GROUP BY project, number
            ) t ON items.project = t.project AND items.number = t.number
            WHERE items.state = 'done' GROUP BY items.project
        """)
        proj_issue_avg = {r["project"]: r["avg_mins"] for r in issue_avg}
        
        global_issue_row = self.q1(f"""
            SELECT avg(t.issue_mins) as avg_mins
            FROM items
            JOIN (
                SELECT project, number, sum((julianday(ended_at) - julianday(started_at))*24*60) as issue_mins
                FROM runs INDEXED BY idx_runs_estimate_samples
                WHERE {ESTIMATE_SAMPLE_SQL} GROUP BY project, number
            ) t ON items.project = t.project AND items.number = t.number
            WHERE items.state = 'done'
        """)
        global_issue = global_issue_row["avg_mins"] if (global_issue_row and global_issue_row["avg_mins"]) else 30.0

        factor = self.calibration_factor()

        return {
            "run_avg": by_pr,
            "run_avg_size": by_prs,
            "plat_avg": by_p,
            "global_run_avg": global_avg,
            "proj_issue_avg": proj_issue_avg,
            "global_issue_avg": global_issue,
            "calibration_factor": factor,
        }

    def calibration_factor(self):
        cal = self.get_kv("estimate_calibration")
        if cal:
            try:
                data = json.loads(cal)
                return float(data.get("factor", 1.0))
            except Exception:
                pass
        return 1.0

    def calibration_stats(self):
        cal = self.get_kv("estimate_calibration")
        if cal:
            try:
                return json.loads(cal)
            except Exception:
                pass
        return None

    def calibrate_estimates(self, window=20):
        """Compare recent predicted vs actual durations and calculate a calibration factor.
        Clamps the factor between 0.5 and 2.0 to guard against wild outliers (mahler#59).
        """
        rows = self.q(f"""
            SELECT est_mins, actual_mins, platform, role
            FROM runs INDEXED BY idx_runs_estimate_samples
            WHERE {ESTIMATE_SAMPLE_SQL}
              AND est_mins IS NOT NULL AND actual_mins IS NOT NULL AND est_mins > 0
            ORDER BY ended_at DESC, id DESC
            LIMIT ?
        """, (window,))
        if not rows:
            return None

        total_est = sum(r["est_mins"] for r in rows)
        total_act = sum(r["actual_mins"] for r in rows)
        count = len(rows)

        if total_est <= 0 or count == 0:
            return None

        raw_factor = total_act / total_est
        factor = max(0.5, min(2.0, raw_factor))
        mae = sum(abs(r["actual_mins"] - r["est_mins"]) for r in rows) / count

        stats = {
            "factor": round(factor, 3),
            "raw_factor": round(raw_factor, 3),
            "mae": round(mae, 2),
            "samples": count,
            "calibrated_at": iso(self.now()),
        }
        self.set_kv("estimate_calibration", json.dumps(stats))
        self.event("estimate_calibration", detail=stats)
        return stats

    def run_estimate(self, ests, platform, role, size=None):
        raw = (
            (ests.get("run_avg_size", {}).get((platform, role, size)) if size else None)
            or ests["run_avg"].get((platform, role))
            or ests["plat_avg"].get(platform)
            or ests["global_run_avg"]
        )
        return raw * ests.get("calibration_factor", 1.0)

    def issue_estimate(self, ests, project):
        raw = ests["proj_issue_avg"].get(project) or ests["global_issue_avg"]
        return raw * ests.get("calibration_factor", 1.0)


    # ---------- setup failures (issue #8) ----------

    def bump_setup_fails(self, project, number):
        """Count one more consecutive setup failure (exit 97); return the new count."""
        with self._tx():
            self.con.execute(
                "UPDATE items SET setup_fails=setup_fails+1 WHERE project=? AND number=?",
                (project, number))
        r = self.item(project, number)
        return r["setup_fails"] if r else 0

    def reset_setup_fails(self, project, number):
        """Setup succeeded (or you said go) — the consecutive count starts over."""
        self.con.execute(
            "UPDATE items SET setup_fails=0 WHERE project=? AND number=? AND setup_fails<>0",
            (project, number))

    # ---------- counters ----------

    def next_id(self, project, name, floor=0):
        """Atomically hand out the next number in a per-project sequence —
        e.g. phish-in-app's Dnnn decision IDs, which parallel branches used to
        collide on (DESIGN D6). `floor` seeds it past numbers already in use."""
        with self._tx():
            r = self.q1("SELECT value FROM counters WHERE project=? AND name=?", (project, name))
            value = max((r["value"] if r else 0), floor) + 1
            self.con.execute("INSERT OR REPLACE INTO counters (project, name, value) VALUES (?,?,?)",
                             (project, name, value))
        return value


_SP_COUNTER = itertools.count(1)


class _Tx:
    def __init__(self, con):
        self.con = con
        self._sp = None

    def __enter__(self):
        if getattr(self.con, "in_transaction", False):
            self._sp = f"tx_{next(_SP_COUNTER)}"
            self.con.execute(f"SAVEPOINT {self._sp}")
        else:
            self.con.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, exc_type, *_):
        if self._sp:
            if exc_type:
                self.con.execute(f"ROLLBACK TO {self._sp}")
            self.con.execute(f"RELEASE {self._sp}")
            return False
        self.con.execute("ROLLBACK" if exc_type else "COMMIT")
        return False


class RemoteLedgerError(RuntimeError):
    """The canonical lease host could not return a trustworthy answer."""


class RoutedLedger:
    """Keep all state local except project-scoped lease operations (DESIGN D24).

    A configured remote is fail-closed: an unreachable or malformed response
    never grants, renews, or validates a lease. Non-lease methods always go to
    the local SQLite ledger.
    """

    def __init__(self, local, cfg, run=subprocess.run):
        self.local = local
        self.cfg = cfg
        self._run = run
        self._errors = {}

    def close(self):
        self.local.close()

    def __getattr__(self, name):
        return getattr(self.local, name)

    def _remote(self, project):
        value = self.cfg.get("projects", {}).get(project, {}).get("remote_ledger")
        if not value:
            return None
        if isinstance(value, str):
            return {"host": value}
        return value if isinstance(value, dict) else {"invalid": True}

    def _call(self, project, operation, **args):
        remote = self._remote(project)
        if remote is None:
            raise AssertionError("remote call requested for a local project")
        host = remote.get("host", "")
        command = remote.get("command", "~/.mahler/app/bin/mahler")
        try:
            timeout = int(remote.get("connect_timeout_seconds", 5))
        except (TypeError, ValueError) as exc:
            raise RemoteLedgerError("invalid remote_ledger timeout") from exc
        command_argv = [command] if isinstance(command, str) else command
        if (not isinstance(host, str) or not host or host.startswith("-")
                or not re.fullmatch(r"[A-Za-z0-9_.:@-]+", host)
                or not isinstance(command_argv, list) or not 1 <= len(command_argv) <= 8
                or any(not isinstance(arg, str) or not arg or arg.startswith("-")
                       or not re.fullmatch(r"[A-Za-z0-9_./~+:-]+", arg)
                       for arg in command_argv)
                or not 1 <= timeout <= 60):
            raise RemoteLedgerError("invalid remote_ledger host or command")
        request = {"version": 1, "operation": operation, "project": project, **args}
        argv = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}",
                "-o", "ConnectionAttempts=1", host, *command_argv, "ledger-remote-op"]
        try:
            proc = self._run(argv, input=json.dumps(request), capture_output=True,
                             text=True, timeout=timeout + 5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RemoteLedgerError(f"remote ledger unavailable: {exc}") from exc
        if proc.returncode:
            detail = (proc.stderr or proc.stdout or "ssh failed").strip()[:300]
            raise RemoteLedgerError(f"remote ledger unavailable: {detail}")
        try:
            response = json.loads(proc.stdout)
        except (TypeError, json.JSONDecodeError) as exc:
            raise RemoteLedgerError("remote ledger returned malformed JSON") from exc
        if not isinstance(response, dict) or response.get("version") != 1:
            raise RemoteLedgerError("remote ledger returned an invalid response")
        if not response.get("ok"):
            raise RemoteLedgerError(str(response.get("error") or "remote operation failed"))
        self._errors.pop(project, None)
        return response.get("result")

    def remote_error(self, project):
        return self._errors.get(project)

    def _remember(self, project, exc):
        self._errors[project] = str(exc)

    def _holder(self, project, holder):
        """Make laptop holder ids globally distinct from canonical-host ids."""
        if holder is None or not self._remote(project):
            return holder
        remote = self._remote(project)
        client = remote.get("client_id") or socket.gethostname().split(".", 1)[0]
        if not isinstance(client, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", client):
            raise RemoteLedgerError("invalid remote_ledger client_id")
        qualified = f"{client}/{holder}"
        return holder if holder.startswith(f"{client}/") else qualified

    def lease(self, project, number, live_only=True):
        if not self._remote(project):
            return self.local.lease(project, number, live_only=live_only)
        try:
            return self._call(project, "lease", number=number, live_only=live_only)
        except RemoteLedgerError as exc:
            self._remember(project, exc)
            return None

    def lease_rows(self, project=None):
        """Live leases for status/hooks, including configured remote projects."""
        remote_projects = {name for name in self.cfg.get("projects", {})
                           if self._remote(name)}
        sql, args = "SELECT * FROM leases", ()
        if project:
            sql, args = sql + " WHERE project=?", (project,)
        rows = [dict(row) for row in self.local.q(sql, args)
                if row["project"] not in remote_projects]
        names = [project] if project else sorted(remote_projects)
        for name in names:
            if name not in remote_projects:
                continue
            # Claims make the local item working; conductor leases make it
            # verifying. Limit SSH round trips to those plausible live leases.
            for item in self.local.items(name, ["working", "verifying"]):
                lease = self.lease(name, item["number"])
                if lease:
                    rows.append(lease)
        return rows

    def run_for_lease(self, lease):
        """Resolve run details only for leases authoritative on this machine."""
        row = dict(lease)
        if self._remote(row.get("project")):
            return None
        return self.local.run_for_lease(row)

    def expired_leases(self):
        """The canonical host, not this laptop, expires remote-project rows."""
        remote_projects = {name for name in self.cfg.get("projects", {})
                           if self._remote(name)}
        return [row for row in self.local.expired_leases()
                if row["project"] not in remote_projects]

    def orphan_working_items(self, project=None):
        """Return local working rows only when the canonical lease is absent.

        Remote-project leases deliberately have no row in the caller's SQLite
        database (D24). Treating that absence as an orphan resets actively held
        interactive work to ``ready``. A failed canonical lookup is also not
        proof of absence, so recovery fails closed until the host is reachable.
        """
        candidates = self.local.orphan_working_items(project)
        out = []
        for item in candidates:
            name = item["project"]
            if not self._remote(name):
                out.append(item)
                continue
            lease = self.lease(name, item["number"])
            if lease is None and self.remote_error(name) is None:
                out.append(item)
        return out

    def claim(self, project, number, holder, kind, ttl_minutes, platform=None,
              run_id=None, steal=False, max_parallel=None, capacity=True,
              handoff_from=None):
        limit = (config_project(self.cfg, project).get("max_parallel")
                 if capacity else None)
        if not self._remote(project):
            return self.local.claim(
                project, number, holder, kind, ttl_minutes, platform=platform,
                run_id=run_id, steal=steal, max_parallel=limit, capacity=capacity,
                handoff_from=handoff_from)
        try:
            result = self._call(
                project, "claim", number=number, holder=self._holder(project, holder), kind=kind,
                ttl_minutes=ttl_minutes, platform=platform, steal=steal,
                capacity=capacity,
                handoff_from=([self._holder(project, handoff_from[0]), handoff_from[1]]
                              if handoff_from else None))
            lease = result["lease"]
            if lease is not None:
                # Keep the canonical fence after ship releases the remote lease.
                # Responses can arrive out of order across local claimers, so
                # never let an older response lower the remembered epoch.
                with self.local._tx():
                    self.local.upsert_item(project, number)
                    self.local.con.execute(
                        "UPDATE items SET epoch=MAX(epoch, ?) WHERE project=? AND number=?",
                        (int(lease["epoch"]), project, number))
            return lease, result["info"]
        except RemoteLedgerError as exc:
            self._remember(project, exc)
            return None, {"unavailable": str(exc)}

    def heartbeat(self, project, number, holder, epoch, ttl_minutes):
        if not self._remote(project):
            return self.local.heartbeat(project, number, holder, epoch, ttl_minutes)
        try:
            return bool(self._call(project, "heartbeat", number=number,
                                   holder=self._holder(project, holder),
                                   epoch=epoch, ttl_minutes=ttl_minutes))
        except RemoteLedgerError as exc:
            self._remember(project, exc)
            return False

    def resume_lease(self, project, number, holder, epoch, ttl_minutes, max_parallel=None):
        if not self._remote(project):
            return self.local.resume_lease(
                project, number, holder, epoch, ttl_minutes,
                max_parallel=config_project(self.cfg, project).get("max_parallel"))
        # The relay has no resume operation: a lapsed remote lease stays lapsed.
        return self.heartbeat(project, number, holder, epoch, ttl_minutes)

    def release(self, project, number, holder=None, epoch=None, to_state="ready", why=None):
        if not self._remote(project):
            return self.local.release(project, number, holder=holder, epoch=epoch,
                                      to_state=to_state, why=why)
        try:
            kwargs = {"number": number, "holder": self._holder(project, holder), "epoch": epoch,
                      "caller_owns_state": True}
            released = bool(self._call(project, "release", **kwargs))
            if released:
                # D24 relays lease ownership only. Item state and audit events
                # belong to the caller's local ledger.
                self.local.event("release", project, number,
                                 {"holder": holder, "epoch": epoch})
                if to_state is not None:
                    self.local.end_claim(
                        project, number, to_state,
                        why=why or (f"released by {holder}" if holder else "lease released"))
            return released
        except RemoteLedgerError as exc:
            self._remember(project, exc)
            return False

    def lease_check(self, project, number, epoch):
        if not self._remote(project):
            return self.local.lease_check(project, number, epoch)
        try:
            return bool(self._call(project, "lease_check", number=number, epoch=epoch))
        except RemoteLedgerError as exc:
            self._remember(project, exc)
            return False


def config_project(cfg, project):
    """Small local helper avoids importing config (and a module cycle)."""
    defaults = cfg.get("defaults", {})
    return {**defaults, **cfg.get("projects", {}).get(project, {})}


def remote_lease_operation(request, cfg, led):
    """Validate and execute one stdin/stdout JSON operation on canonical SQLite."""
    if not isinstance(request, dict) or request.get("version") != 1:
        raise ValueError("unsupported remote ledger protocol version")
    operation = request.get("operation")
    if operation not in {"lease", "claim", "heartbeat", "release", "lease_check"}:
        raise ValueError("unsupported remote ledger operation")
    project = request.get("project")
    project_cfg = cfg.get("projects", {}).get(project, {})
    if not isinstance(project, str) or not project_cfg.get("enabled"):
        raise ValueError("project is not enabled on the canonical ledger host")
    number = request.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise ValueError("number must be a positive integer")
    if operation == "lease":
        live_only = request.get("live_only", True)
        if not isinstance(live_only, bool):
            raise ValueError("live_only must be boolean")
        lease = led.lease(project, number, live_only=live_only)
        return dict(lease) if lease else None
    if operation == "claim":
        holder, kind, ttl = (request.get("holder"), request.get("kind"),
                             request.get("ttl_minutes"))
        if (not isinstance(holder, str) or not holder or len(holder) > 200
                or kind not in {"auto", "interactive", "primary"}
                or not isinstance(ttl, int) or isinstance(ttl, bool) or not 1 <= ttl <= 1440):
            raise ValueError("invalid claim arguments")
        capacity, steal = request.get("capacity", True), request.get("steal", False)
        platform = request.get("platform")
        if (not isinstance(capacity, bool) or not isinstance(steal, bool)
                or (platform is not None and not isinstance(platform, str))):
            raise ValueError("invalid claim arguments")
        handoff = request.get("handoff_from")
        if handoff is not None:
            if (not isinstance(handoff, list) or len(handoff) != 2
                    or not isinstance(handoff[0], str) or not isinstance(handoff[1], int)):
                raise ValueError("invalid handoff_from")
            handoff = tuple(handoff)
        lease, info = led.claim(
            project, number, holder, kind, ttl, platform=platform, steal=steal,
            max_parallel=config_project(cfg, project).get("max_parallel") if capacity else None,
            capacity=capacity, handoff_from=handoff, external=True)
        return {"lease": dict(lease) if lease else None, "info": info}
    if operation == "heartbeat":
        holder, epoch, ttl = (request.get("holder"), request.get("epoch"),
                              request.get("ttl_minutes"))
        if (not isinstance(holder, str) or not holder or len(holder) > 200
                or not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0
                or not isinstance(ttl, int) or isinstance(ttl, bool) or not 1 <= ttl <= 1440):
            raise ValueError("invalid heartbeat arguments")
        return led.heartbeat(project, number, holder, epoch, ttl)
    if operation == "release":
        holder, epoch = request.get("holder"), request.get("epoch")
        if ((holder is not None and (not isinstance(holder, str) or len(holder) > 200))
                or (epoch is not None and (not isinstance(epoch, int)
                                            or isinstance(epoch, bool) or epoch < 0))):
            raise ValueError("invalid release arguments")
        to_state = request.get("to_state", "ready")
        if to_state is not None and to_state not in STATES:
            raise ValueError("invalid to_state")
        why = request.get("why")
        caller_owns_state = request.get("caller_owns_state", False)
        if (why is not None and (not isinstance(why, str) or len(why) > 500)
                or not isinstance(caller_owns_state, bool)):
            raise ValueError("invalid release arguments")
        # The endpoint owns only canonical lease coordination (D24). The
        # caller applies item state and records its local release event after a
        # successful response. The opt-in flag keeps protocol-v1 compatibility:
        # an older caller still gets the former canonical state transition.
        return led.release(
            project, number, holder=holder, epoch=epoch,
            to_state=None if caller_owns_state else to_state, why=why,
            lease_only=caller_owns_state)
    epoch = request.get("epoch")
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        raise ValueError("invalid lease_check arguments")
    return led.lease_check(project, number, epoch)
