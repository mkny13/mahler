"""Daily janitor (mahler#7, DESIGN D12): rotate logs and prune stale work.

Every run normally cleans up after itself — finalize.py removes its
worktree — but a crash, a hung daemon or a deliberately kept worktree leaves
things behind. Once a day the tick sweeps, per project:

  * worktrees named `<item>-run<id>` under *this project's* worktree root
    whose run has ended at least `worktree_grace_hours` ago — the grace
    protects kept worktrees (needs-you handoffs) a human may still be in, and
    one holding the only copy of a run's work stays longer (`_holds_unsaved_work`);
  * `git worktree prune`, so stale admin entries go too;
  * remote `mahler/snapshot/*` and `mahler/abandoned/*` branches older than
    `retention_days` (D12) whose item is `done` in the ledger;
  * up to 100 remote fix branches ending in `-r<run_id>` whose run ended
    and whose commits are contained in main, the item's current PR head,
    or the item's current branch head when it has no PR.

The daily pass also copy-and-truncates the host-wide console stderr log
when it exceeds its configured cap.  The live file is never renamed because
launchd and the running server retain its open file descriptor.  It also
prunes per-run folders (agent.log, prompt, hooks) in bounded batches each tick, older than `retention_days`
whose run has ended and whose item is done or shipped; folders with no run in
the ledger go once untouched that long (mahler#1386). Their evidence already
lives in the run_history index.

Only these Mahler worktrees and branch patterns are touched. Fix branches
with unique work survive and are reported. Like the digest (mahler#6) the sweep
is gated by a kv key (`last_janitor_date`) so it runs once a day; `mahler tick --dry-run`
reports what it would do without deleting anything.
"""

import bisect
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta

from . import config, history, hooks, runner
from .ledger import iso, parse

KV_KEY = "last_janitor_date"
WT_RE = re.compile(r"(\d+)-run(\d+)(-verify)?$")   # -verify: runner.verify_checkout_path
SNAP = "mahler/snapshot/"
ABAN = "mahler/abandoned/"
FIX_RE = re.compile(r"mahler/(\d+)-[^/]+-r(\d+)$")
MAX_FIX_BRANCH_DELETIONS = 100
MAX_RUN_DIR_DELETIONS = 200
MAX_KV_DELETIONS = 500
MAX_RUN_DIR_CHECKS = 400
_RUN_DIR_CURSOR = "janitor:run_dirs_cursor"
_CLI_STATE_CURSOR = "janitor:cli_state_cursor"
# Console mahler/revert-* refs are deliberately outside the deletion prefixes.
# They retain the prepared revert for at least 14 days, including after shipping.
RETENTION_DAYS = 14
WORKTREE_GRACE_HOURS = 24
SERVE_LOG_MAX_BYTES = 5 * 1024 * 1024
SERVE_LOG_KEEP = 5


def _local_now():
    """The tick's clock is UTC; the daily gate fires on the *local* day."""
    return datetime.now().astimezone()


def maybe_run(ctx):
    """Tick hook. Never raises — `mahler tick` must not break over a sweep."""
    try:
        _maybe_run(ctx)
    except Exception as e:                       # noqa: BLE001 — any janitor failure
        ctx.say(f"janitor failed (continuing) — {e}")


def _maybe_run(ctx):
    led = ctx.led
    recover_cli_state(ctx)
    today = _local_now().date().isoformat()
    daily = ctx.dry_run or led.get_kv(KV_KEY) != today
    if daily and not ctx.dry_run:
        try:
            rotated = rotate_serve_log(ctx.cfg)
            if rotated:
                _say(ctx, f"rotated serve log to {rotated}")
        except Exception as e:                   # noqa: BLE001 — rotation is best-effort
            _say(ctx, f"serve log rotation failed (continuing) — {e}")
    if daily:
        try:
            reap_orphan_processes(ctx)
        except Exception as e:
            _say(ctx, f"orphan process cleanup failed (continuing) — {e}")
    try:
        count, size = prune_run_dirs(ctx)
        if count:
            _say(ctx, f"{'would remove' if ctx.dry_run else 'removed'} {count} run folders"
                      f" ({size / 1e9:.1f} GB)")
    except Exception as e:                       # noqa: BLE001 — pruning is best-effort
        _say(ctx, f"run folder pruning failed (continuing) — {e}")
    try:
        count = prune_stale_kv(ctx)
        if count:
            _say(ctx, f"{'would remove' if ctx.dry_run else 'removed'} {count} stale state entries")
    except Exception as e:                       # noqa: BLE001 — pruning is best-effort
        _say(ctx, f"stale state pruning failed (continuing) — {e}")
    if not daily:
        return
    for pol in config.enabled_projects(ctx.cfg):
        if pol["name"] in getattr(ctx, "unreadable_projects", ()):
            continue                             # mahler#2085: already failed the tick's access check
        if not os.path.isdir(pol["path"]):       # same reachability rule as the tick
            continue
        try:
            sweep(ctx, pol)
        except Exception as e:                   # noqa: BLE001 — keep other projects going
            ctx.say(f"janitor: {pol['name']} sweep failed (continuing) — {e}")
    if not ctx.dry_run:
        led.set_kv(KV_KEY, today)


# ---------- per-run folders (mahler#1386) ----------

DONE_STATES = ("done", "shipped")



def recover_cli_state(ctx):
    """Retry ended-run disposal every pass, independently of log retention."""
    led = ctx.led
    try:
        cursor = max(0, int(led.get_kv(_CLI_STATE_CURSOR) or 0))
    except ValueError:
        cursor = 0
    # A glob for manifests probes every historical folder even when none match.
    # Page by indexed run id instead, so both lookups and filesystem probes are bounded.
    runs = led.q("SELECT id, project, status FROM runs WHERE id > ? ORDER BY id LIMIT ?",
                 (cursor, MAX_RUN_DIR_DELETIONS))
    for run in runs:
        manifest = os.path.join(config.RUNS_DIR, str(run["id"]), runner.CLI_STATE_MANIFEST)
        if (run["status"] == "ended"
                and run["project"] not in getattr(ctx, "unreadable_projects", ())
                and os.path.lexists(manifest)):
            runner.cleanup_cli_state(ctx, run["project"], run["id"])
    if not ctx.dry_run:
        led.set_kv(_CLI_STATE_CURSOR, str(runs[-1]["id"] if len(runs) == MAX_RUN_DIR_DELETIONS else 0))


def _tree_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _newest_mtime(path):
    newest = os.lstat(path).st_mtime
    for entry in os.scandir(path):
        try:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
        except OSError:
            pass
    return newest


def prune_run_dirs(ctx, dirs=None, limit=MAX_RUN_DIR_DELETIONS):
    """Delete run folders past `janitor.retention_days`. A folder whose run is
    in the ledger goes only once that run ended before the cutoff and its item
    is done or shipped (or gone); one with no run row goes once nothing in it
    changed for that long. Honours ctx.dry_run. -> (folders, bytes)."""
    led = ctx.led
    # The real folders only ever answer to the real ledger: a test or scratch
    # ledger's run ids would otherwise match live folders.
    if dirs is None and getattr(led, "path", None) != config.DB_PATH:
        return 0, 0
    days = _cfg(ctx.cfg, "retention_days", RETENTION_DAYS)
    cutoff = led.now() - timedelta(days=days)
    if dirs is None:
        dirs = list(dict.fromkeys((config.RUNS_DIR, config.DEFAULT_RUNS_DIR)))
    try:
        cursor = json.loads(led.get_kv(_RUN_DIR_CURSOR) or "null")
        if (not isinstance(cursor, list) or len(cursor) != 2
                or not all(isinstance(part, str) for part in cursor) or cursor[0] not in dirs):
            cursor = None
    except (ValueError, TypeError):
        cursor = None
    count = size = 0
    checked = 0
    if limit <= 0:
        return count, size
    start = dirs.index(cursor[0]) if cursor else 0
    for root in dirs[start:]:
        if not os.path.isdir(root):
            continue
        names = sorted(os.listdir(root))
        offset = bisect.bisect_right(names, cursor[1]) if cursor and root == cursor[0] else 0
        for name in names[offset:]:
            if not name.isdigit():
                continue
            checked += 1
            path = os.path.join(root, name)
            size_removed = _prune_run_dir(ctx, path, int(name), cutoff)
            if size_removed is not None:
                count += 1
                size += size_removed
            if count >= limit or checked >= MAX_RUN_DIR_CHECKS:
                if not ctx.dry_run:
                    led.set_kv(_RUN_DIR_CURSOR, json.dumps([root, name]))
                return count, size
    if not ctx.dry_run and cursor:
        led.con.execute("DELETE FROM kv WHERE key=?", (_RUN_DIR_CURSOR,))
    return count, size


def _prune_run_dir(ctx, path, run_id, cutoff):
    if (not os.path.isdir(path) or os.path.islink(path)
            or os.path.lexists(os.path.join(path, runner.CLI_STATE_MANIFEST))):
        return None
    led = ctx.led
    run = led.q1(
        "SELECT r.*, i.state AS item_state FROM runs r"
        " LEFT JOIN items i ON i.project = r.project AND i.number = r.number"
        " WHERE r.id=?", (run_id,))
    if run is not None:
        if (run["status"] != "ended" or not run["ended_at"]
                or parse(run["ended_at"]) >= cutoff
                or (run["item_state"] is not None and run["item_state"] not in DONE_STATES)
                or run["project"] in getattr(ctx, "unreadable_projects", ())
                or (run["worktree"] and os.path.isdir(run["worktree"]))):
            return None
        if not ctx.dry_run:
            history.index_run(led, run)
            if not history._ensure(led) or not led.q1(
                    "SELECT run_id FROM run_history WHERE project=? AND run_id=?",
                    (run["project"], run["id"])):
                _say(ctx, f"run {run['id']} folder retained: history indexing failed")
                return None
    elif _newest_mtime(path) >= cutoff.timestamp():
        return None
    size = _tree_size(path)
    if not ctx.dry_run:
        shutil.rmtree(path)
    return size


def prune_stale_kv(ctx, limit=MAX_KV_DELETIONS):
    """Expire bounded, known-lifetime state without treating malformed data as stale."""
    if limit <= 0:
        return 0
    led = ctx.led
    cutoff = iso(led.now() - timedelta(days=_cfg(ctx.cfg, "retention_days", RETENTION_DAYS)))
    rows = led.q("""
        SELECT key FROM kv
        WHERE value IS NULL
           OR (key GLOB 'workflow-watch:*'
               AND CASE WHEN json_valid(value)
                        THEN julianday(json_extract(value, '$.since')) < julianday(?)
                        ELSE 0 END)
           OR (key GLOB 'fallback_verify:*' OR key GLOB 'verify_failed:*'
               OR key GLOB 'ci-fix:*')
              AND substr(key, instr(key, ':') + 1) != ''
              AND substr(key, instr(key, ':') + 1) NOT GLOB '*[^0-9]*'
              AND NOT EXISTS (
                  SELECT 1 FROM runs r
                  WHERE r.id = CAST(substr(kv.key, instr(kv.key, ':') + 1) AS INTEGER)
                    AND (r.status != 'ended' OR r.ended_at IS NULL
                         OR julianday(r.ended_at) IS NULL
                         OR julianday(r.ended_at) >= julianday(?)))
           OR (key GLOB 'launch_fails:*#*'
              AND substr(key, instr(key, '#') + 1) != ''
              AND substr(key, instr(key, '#') + 1) NOT GLOB '*[^0-9]*'
              AND NOT EXISTS (
                  SELECT 1 FROM items i
                  WHERE i.project = substr(kv.key, length('launch_fails:') + 1,
                                           instr(kv.key, '#') - length('launch_fails:') - 1)
                    AND i.number = CAST(substr(kv.key, instr(kv.key, '#') + 1) AS INTEGER)
                    AND i.state NOT IN ('done', 'shipped')))
        LIMIT ?
    """, (cutoff, cutoff, limit))
    if not ctx.dry_run:
        led.con.executemany("DELETE FROM kv WHERE key=?", ((row["key"],) for row in rows))
    return len(rows)


# ---------- host-wide console log rotation ----------

def rotate_serve_log(cfg, *, log_path=None, now=None):
    """Copy and truncate an oversized ``serve.err.log`` in place.

    Returns the rotation path, or ``None`` when the live file is within the
    configured limit.  Errors deliberately propagate to ``_maybe_run``, which
    reports them without preventing any project sweep or escaping the tick.
    """
    serve = cfg.get("serve") or {}
    max_bytes = _positive_int(serve.get("log_max_bytes", SERVE_LOG_MAX_BYTES),
                              "serve.log_max_bytes")
    keep = _positive_int(serve.get("log_keep", SERVE_LOG_KEEP), "serve.log_keep")
    log_path = log_path or os.path.join(config.STATE, "logs", "serve.err.log")
    now = now or _local_now()

    rotation = None
    copied = False
    with open(log_path, "r+b") as live:
        if os.fstat(live.fileno()).st_size <= max_bytes:
            _prune_rotations(log_path, keep)
            return None
        rotation = _next_rotation(log_path, now)
        try:
            with open(rotation, "xb") as saved:
                shutil.copyfileobj(live, saved)
            copied = True
            live.truncate(0)
        except Exception:
            if rotation and not copied:
                try:
                    os.unlink(rotation)
                except OSError:
                    pass
            raise

    _prune_rotations(log_path, keep)
    return rotation


def _positive_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _next_rotation(log_path, now):
    stem = f"{log_path}.{now.date().isoformat()}"
    candidate = stem
    suffix = 0
    while os.path.exists(candidate):
        suffix += 1
        candidate = f"{stem}.{suffix}"
    return candidate


def _prune_rotations(log_path, keep):
    directory = os.path.dirname(log_path) or "."
    basename = os.path.basename(log_path)
    pattern = re.compile(
        rf"^{re.escape(basename)}\.(\d{{4}}-\d{{2}}-\d{{2}})(?:\.(\d+))?$"
    )
    rotations = []
    for entry in os.listdir(directory):
        match = pattern.fullmatch(entry)
        if match:
            rotations.append((match.group(1), int(match.group(2) or 0), entry))
    rotations.sort()
    for _, _, entry in rotations[:-keep]:
        os.unlink(os.path.join(directory, entry))


# ---------- the sweep (unit-tested; dry_run only *reports*) ----------

def sweep(ctx, pol):
    """One project's sweep. Returns True if it did (or would do) anything."""
    repo, acts = pol["path"], []
    # git hosting credentials are the project's own identity (D25/D26), not
    # this machine's default — a work project's private repo otherwise gets
    # fetched/pruned with the wrong account's git credential helper (mahler#296).
    env = config.run_env(ctx.cfg, config.gh_account_of(pol))
    primary_changed = False
    hooks_acts = []
    for wt, branch, run_id, number in _stale_worktrees(ctx, pol):
        acts.append(("worktree", wt, branch, run_id, number))
    try:
        runner.git(repo, "fetch", "--quiet", "--prune", "origin", env=env)
    except runner.GitError as e:
        _say(ctx, f"skipping branch sweep, fetch failed — {e}")
        fetched = False
    else:
        fetched = True
    try:
        hooks_acts = hooks.migrate_project_hooks(
            repo, base=pol.get("base", "main"), dry_run=ctx.dry_run)
        for act in hooks_acts:
            _say(ctx, f"hooks migration — {act}")
    except Exception as e:      # never let cleanup stop the sweep
        _say(ctx, f"hooks migration failed — {e}")
    if fetched:
        primary_changed = _fast_forward_primary(ctx, pol, repo, env)
        for name in _stale_branches(ctx, pol, repo, env):
            acts.append(("branch", name))
        for name, tip, target in _stale_fix_branches(ctx, pol, repo, env):
            acts.append(("fix_branch", name, tip, target))
    for act in acts:
        if act[0] == "worktree":
            _say(ctx, f"would remove worktree {act[1]}"
                      + (f" (branch {act[2]})" if act[2] else ""))
        else:
            _say(ctx, f"would delete remote branch {act[1]}")
    if acts and not ctx.dry_run:
        for act in acts:
            if act[0] == "worktree":
                reaped = runner.remove_worktree(
                    repo, act[1], act[2], runner.worktree_root(pol))
                runner.log_reaped_worktree_processes(
                    ctx, {"id": act[3], "project": pol["name"], "number": act[4]},
                    reaped)
            elif act[0] == "fix_branch":
                try:
                    _delete_remote_branch(repo, act[1], env, tip=act[2], target=act[3])
                except runner.GitError as e:
                    _say(ctx, f"kept remote branch {act[1]} — deletion failed: {e}")
            else:
                _delete_remote_branch(repo, act[1], env)
    runner.git(repo, "worktree", "prune", check=False)   # stale entries go either way
    return bool(acts) or primary_changed or bool(hooks_acts)


def _untracked_blockers(text):
    """Paths git lists under 'untracked working tree files would be overwritten'."""
    files, on = [], False
    for line in text.splitlines():
        if "untracked working tree files would be overwritten" in line:
            on = True
        elif on and line[:1] in ("\t", " ") and line.strip():
            files.append(line.strip())
        elif on:
            on = False
    return files


def _fast_forward_primary(ctx, pol, repo, env=None):
    """Advance a safe, shared primary checkout to its fetched base tip.

    A primary checkout is human-owned, so every check fails closed. In
    particular, a failed ancestry check is treated as a diverged checkout and
    left alone: a local commit must never be rewritten by maintenance.
    """
    # D13: even a clean primary checkout must not move under an active
    # session. Expired leases and leases for other projects do not block it.
    if ctx.led.q1("SELECT 1 FROM leases WHERE project=? AND expires_at>? LIMIT 1",
                  (pol["name"], iso(ctx.led.now()))):
        return False
    base = pol.get("base", "main")
    try:
        if runner.git(repo, "symbolic-ref", "--short", "HEAD") != base:
            return False
        if runner.git(repo, "status", "--porcelain", "--untracked-files=no"):
            return False
        for marker in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD"):
            marker_path = runner.git(repo, "rev-parse", "--git-path", marker)
            if not os.path.isabs(marker_path):
                marker_path = os.path.join(repo, marker_path)
            if os.path.exists(marker_path):
                return False
        old = runner.git(repo, "rev-parse", "HEAD")
        target = runner.git(repo, "rev-parse", f"origin/{base}")
    except runner.GitError as e:
        _say(ctx, f"primary fast-forward check failed — {e}")
        return False

    if old == target:
        return False
    try:
        runner.git(repo, "merge-base", "--is-ancestor", "HEAD", f"origin/{base}")
    except runner.GitError:
        return False
    if ctx.dry_run:
        _say(ctx, f"would fast-forward primary {old} -> {target}")
        return True
    kv_key = f"primary_ff_untracked:{pol['name']}"
    try:
        runner.git(repo, "merge", "--ff-only", f"origin/{base}", env=env)
    except runner.GitError as e:
        _say(ctx, f"primary fast-forward failed — {e}")
        files = _untracked_blockers(str(e))
        if files:
            joined = "\n".join(files)
            if joined != ctx.led.get_kv(kv_key):
                ctx.ping(f"Primary fast-forward blocked — {pol['name']}",
                         "Untracked files would be overwritten by the merge:\n" + joined,
                         project=pol["name"])
                ctx.led.set_kv(kv_key, joined)
        return False
    if ctx.led.get_kv(kv_key):
        ctx.led.set_kv(kv_key, "")
    ctx.led.event("primary_ff", project=pol["name"],
                  detail={"from": old, "to": target})
    _say(ctx, f"fast-forwarded primary {old} -> {target}")
    return True


def _stale_worktrees(ctx, pol):
    """Worktrees of ended runs, past the grace period, under this project's
    worktree root only. -> [(path, branch or None, run id, item number)]."""
    led, now = ctx.led, ctx.led.now()
    grace = timedelta(hours=_cfg(pol, "worktree_grace_hours", WORKTREE_GRACE_HOURS))
    root = os.path.abspath(runner.worktree_root(pol))
    pdir = os.path.join(root, pol["name"])
    if not os.path.isdir(pdir):
        return []
    busy = {os.path.normpath(r["worktree"]) for r in led.active_runs(pol["name"])
            if r["worktree"]}
    out = []
    for entry in sorted(os.listdir(pdir)):
        m = WT_RE.search(entry)
        if not m:
            continue
        wt = os.path.normpath(os.path.join(pdir, entry))
        if os.path.commonpath((root, os.path.abspath(wt))) != root:
            continue                             # never cross the configured root
        run = led.run(int(m.group(2)))
        if (run is None or run["status"] != "ended" or run["project"] != pol["name"]
                or wt in busy):
            continue                             # not ours, not over, or still live
        ended = parse(run["ended_at"])
        if not ended or now - ended < grace:
            continue
        if m.group(3):                           # a verify checkout: never holds work
            out.append((wt, None, run["id"], run["number"]))
            continue
        launch_failed_without_path = (
            not run["worktree"] and (run["outcome"] or "").startswith("launch failed")
        )
        if not launch_failed_without_path and (
                not run["worktree"] or os.path.normpath(run["worktree"]) != wt):
            continue                             # not ours, or not a launch leak
        if launch_failed_without_path:
            branch = run["branch"]
            branch = branch if branch and branch.endswith(f"-r{run['id']}") else None
        else:
            branch = run["branch"]
        if _holds_unsaved_work(ctx, pol, run, wt):
            continue                             # the only copy of finished or staged work
        out.append((wt, branch, run["id"], run["number"]))
    return out


def _holds_unsaved_work(ctx, pol, run, wt):
    """True while the item's push-failure record (finalize.unpushed_key) points
    at this worktree and its work is not on the remote (mahler#2323), or while the
    run's index could not be saved (runner.unsaved_index_key, mahler#2444). A done
    item releases either. A HEAD already on a remote branch with a clean tree
    releases only the first: an index that wasn't saved is in no commit."""
    led = ctx.led
    key = f"unpushed_worktree:{pol['name']}#{run['number']}"
    try:
        rec = json.loads(led.get_kv(key) or "{}")
    except ValueError:
        rec = {}
    index_key = runner.unsaved_index_key(run["id"])
    held = [name for name, holds in ((key, bool(rec) and rec.get("run") == run["id"]),
                                     (index_key, led.get_kv(index_key))) if holds]
    if not held:
        return False
    item = led.item(pol["name"], run["number"])
    if item is not None and item["state"] == "done":
        if not ctx.dry_run:
            for name in held:
                led.set_kv(name, None)
        return False
    if index_key in held:
        return True
    env = config.run_env(ctx.cfg, config.gh_account_of(pol))
    try:
        if runner.git(wt, "status", "--porcelain", env=env).strip():
            return True
        head = runner.git(wt, "rev-parse", "HEAD", env=env).strip()
        if runner.git(pol["path"], "branch", "-r", "--contains", head, env=env).strip():
            return False
    except runner.GitError:
        pass
    return True


def _stale_branches(ctx, pol, repo, env=None):
    """Remote snapshot/abandoned branches past the D12 retention whose item is
    closed, after a successful fetch. -> [branch names]."""
    led = ctx.led
    cutoff = led.now() - timedelta(days=_cfg(pol, "retention_days", RETENTION_DAYS))
    raw = runner.git(repo, "for-each-ref", f"refs/remotes/origin/{SNAP}",
                     f"refs/remotes/origin/{ABAN}",
                     "--format=%(refname) %(committerdate:iso-strict)", check=False)
    out = []
    for line in raw.splitlines():
        ref, _, when = line.strip().partition(" ")
        branch = ref[len("refs/remotes/origin/"):]
        if not (branch.startswith(SNAP) or branch.startswith(ABAN)):
            continue
        try:
            tip = parse(when)
        except ValueError:
            continue
        if tip is None or tip > cutoff:
            continue
        seg = branch[len(SNAP if branch.startswith(SNAP) else ABAN):].split("/")[0]
        m = re.match(r"(\d+)", seg)
        if not m:
            continue
        item = led.item(pol["name"], int(m.group(1)))
        if item is None or item["state"] != "done":
            continue                             # closed only on the ledger's word
        out.append(branch)
    return out


def _stale_fix_branches(ctx, pol, repo, env=None):
    """After a successful fetch, find ended-run tips preserved by another ref.

    Unknown runs and mismatched projects/items fail closed. Cache each item's
    PR lookup so an outage's hundreds of leftover branches need only one fetch.
    """
    raw = runner.git(repo, "for-each-ref", "refs/remotes/origin/mahler/",
                     "--format=%(refname) %(objectname)")
    targets, out = {}, []
    for line in raw.splitlines():
        ref, tip = line.split()
        branch = ref.removeprefix("refs/remotes/origin/")
        match = FIX_RE.fullmatch(branch)
        if not match:
            continue
        number, run_id = map(int, match.groups())
        run = ctx.led.run(run_id)
        if (run is None or run["status"] != "ended"
                or run["project"] != pol["name"] or run["number"] != number):
            continue
        item = ctx.led.item(pol["name"], number)
        if item and item["branch"] == branch:
            continue                    # never delete the item's current branch
        if number not in targets:
            heads = ["refs/remotes/origin/main"]
            if item and item["pr"]:
                try:
                    runner.git(repo, "fetch", "--quiet", "origin",
                               f"refs/pull/{int(item['pr'])}/head", env=env)
                    heads.append(runner.git(repo, "rev-parse", "FETCH_HEAD^{commit}"))
                except runner.GitError as e:
                    _say(ctx, f"could not fetch PR head for #{number} — {e}")
            elif item and item["branch"]:
                heads.append(f"refs/remotes/origin/{item['branch']}")
            targets[number] = heads
        target = next((head for head in targets[number]
                       if _contained(repo, tip, head)), None)
        if target is None:
            _say(ctx, f"kept remote branch {branch} — unique commits or ancestry unproven")
            continue
        out.append((branch, tip, target))
        if len(out) >= MAX_FIX_BRANCH_DELETIONS:
            _say(ctx, f"fix branch deletion cap reached ({MAX_FIX_BRANCH_DELETIONS}); "
                      "remaining branches deferred to a later sweep")
            break
    return out


def _contained(repo, tip, target):
    try:
        runner.git(repo, "merge-base", "--is-ancestor", tip, target)
        return True
    except runner.GitError:
        return False


def _delete_remote_branch(repo, branch, env=None, *, tip=None, target=None):
    """Only known patterns; fix refs require ancestry proof and a tip lease."""
    if FIX_RE.fullmatch(branch):
        if not tip or not target or not _contained(repo, tip, target):
            raise RuntimeError(f"janitor refused unproven fix branch {branch!r}")
        # Reject deletion if anyone pushed new work since enumeration.
        runner.git(repo, "push", "--quiet", f"--force-with-lease=refs/heads/{branch}:{tip}",
                   "origin", "--delete", f"refs/heads/{branch}", env=env)
        return
    if not (branch.startswith(SNAP) or branch.startswith(ABAN)):
        raise RuntimeError(f"janitor refused to delete {branch!r}")
    runner.git(repo, "push", "--quiet", "origin", "--delete", f"refs/heads/{branch}", env=env)


def _cfg(pol, key, default):
    return (pol.get("janitor") or {}).get(key, default)


def _say(ctx, what):
    if ctx.dry_run:
        ctx.say(f"janitor (dry run): {what}")
    elif what.startswith("would "):
        ctx.say(f"janitor: {what[len('would '):]}")
    else:
        ctx.say(f"janitor: {what}")


def reap_orphan_processes(ctx):
    """Backstop for detached helpers left by finished runs or a daemon crash."""
    markers = sorted({p["run_id"] for p in runner.find_run_processes(ppid=1)})
    for marker in markers:
        run = ctx.led.run(int(marker))
        if run is not None and run["status"] != "ended":
            continue
        _say(ctx, f"{'would reap' if ctx.dry_run else 'reaping'} orphan processes for run {marker}")
        if not ctx.dry_run:
            runner.reap_run(marker, ppid=1)
    _reap_stray_worktree_processes(ctx)


def _reap_stray_worktree_processes(ctx):
    """Processes still running from a removed worktree or an ended run's one."""
    try:
        pols = list(config.enabled_projects(ctx.cfg))
    except (AttributeError, KeyError, TypeError):
        return
    for pol in pols:
        pdir = os.path.join(os.path.abspath(runner.worktree_root(pol)), pol["name"])
        try:
            strays = runner.find_worktree_processes(pdir)
        except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
            continue
        groups = {}
        real = os.path.realpath(pdir)
        for p in strays:
            rel = next((os.path.relpath(p["exe"], b) for b in (pdir, real)
                        if p["exe"].startswith(b + os.sep)), None)
            leaf = rel.split(os.sep)[0] if rel else ""
            m = re.fullmatch(r"[^/]+-run(\d+)(?:-verify)?", leaf)
            if m:
                groups.setdefault((m.group(1), os.path.join(pdir, leaf)), []).append(p)
        for (rid, wt), procs in groups.items():
            run = ctx.led.run(int(rid))
            if os.path.isdir(wt) and run is not None and run["status"] != "ended":
                continue
            _say(ctx, f"{'would reap' if ctx.dry_run else 'reaping'} stray processes for run {rid} in {wt}")
            if ctx.dry_run:
                continue
            for r in runner.reap_worktree_processes(wt):
                _say(ctx, f"run {rid}: {r['signal']} pid {r['pid']} ({r['exe']})")
                ctx.led.event("reaped_worktree_process", pol["name"], None,
                              detail=dict(run_id=int(rid), **r))
