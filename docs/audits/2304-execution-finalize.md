# Fresh-eyes audit: execution and finalization

## Summary

Two distinct handoff failures are confirmed: staged-only content can be discarded,
and fallback verification can approve a different tree from the snapshot being
shipped. Two unused compatibility aliases are candidates for removal. The
already-filed #2323 concerns a failed push and is not repeated here. No product
code, tests, or other documentation was changed.

## Coverage

Read the three files end to end and the named decisions; routing/quota and
shipping/review-gate internals were outside this audit. Prior-coverage checks
included `docs/audits/1670-*`, `1698-*`, `1809-*`, `2289-*`, execution security
audits and `docs/rca/`, D15, audited-file history and symptom-specific git logs.
The reproductions below use a temporary Git repository, local bare remote and
in-memory fake ledger, not real Mahler state.

| Area | Result |
|---|---|
| `mahler/runner.py` | read; execution-finalize-1, execution-finalize-2 |
| `mahler/platforms.py` | read; execution-finalize-3 |
| `mahler/finalize.py` | read; execution-finalize-1, execution-finalize-2, execution-finalize-4 |
| D9 | read; execution-finalize-1 |
| D11 | read; execution-finalize-2 |
| D18 | read; execution-finalize-1, execution-finalize-2 |
| D28 | read; no significant problem in audited scope; merge confirmation itself is in `ship.py`, outside scope |
| D47 | read; no significant problem in audited scope |

## Correctness

### execution-finalize-1: staged-only work is not saved

**Reproduced.** `mahler/runner.py:1768-1794` builds a temporary index from
`HEAD` and `git add -A`, not the original index. If a run stages a file and
then restores its working copy to HEAD, the staged content exists only in the
original index, but `snapshot` returns `None`. For a BLOCKED, quota-stopped or
yielded run, `mahler/finalize.py:1529-1560` does not run the DONE-only
no-work probe; `mahler/finalize.py:1599-1604` can remove the worktree and its
index, losing that content. If there are other changes, a snapshot can be
pushed yet still omit the staged version. The two versions can differ, so
simply copying the real index before `git add -A` is not sufficient.

Prior coverage: `docs/audits/2289-execution-shipping.md` called snapshots
conformant; `docs/audits/1809-escaped-bugs-3.md` #1790 and commit `b3c23d3`
address suppressed-lesson flags, not differing staged and working versions.
D15 does not decline preservation. Unlike #2323, this occurs without a push
error.

### execution-finalize-2: fallback verifies a different tree from the saved ref

**Reproduced.** `mahler/finalize.py:1855-1863` saves before launching fallback
verification; `mahler/finalize.py:2157-2167,2180-2192` runs verification in the
original worktree and treats success as confirmation of the already-saved ref.
A verify command that generates or fixes a tracked input before checking it
can pass against the changed worktree while the saved ref still contains the
bad input. `_apply_verify_fallback` then advances that ref to shipping
(`mahler/finalize.py:2212-2224`); normal CI and review remain additional gates,
but the claimed fallback evidence is false.

Prior coverage: `docs/audits/2289-execution-shipping.md` and
`docs/audits/1670-execution-shipping.md` assessed the general flow; commit
`e565b0f` addressed verification of snapshotted uncommitted work, not a
verifier modifying its input. The execution security audits discuss trusted
verify commands, not this artifact/evidence mismatch. D15 does not decline
binding verification to the saved tree.

### Reproduction command and output

Run from the repository root; the script creates and removes only its own
temporary directory. It exercises the real snapshot and fallback functions.

```sh
python3 - <<'PY'
import json, os, subprocess, tempfile
from pathlib import Path
from datetime import datetime, timezone
from mahler import config, finalize, runner
class Ledger:
    def __init__(self): self.kv = {}
    def get_kv(self, k): return self.kv.get(k)
    def set_kv(self, k, v): self.kv[k] = v
    def now(self): return datetime.now(timezone.utc)
class Ctx:
    def __init__(self): self.led = Ledger(); self.cfg = {}
    def say(self, text): pass
with tempfile.TemporaryDirectory() as d:
    root = Path(d); wt = root / 'repo'; wt.mkdir(); runs = root / 'runs'; (runs / '1').mkdir(parents=True)
    env = dict(os.environ, HOME=d, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
    def git(*args): return subprocess.check_output(['git', *args], cwd=wt, env=env, stderr=subprocess.DEVNULL, text=True).strip()
    git('init', '--bare', str(root / 'remote.git')); git('init', '-b', 'main'); git('config', 'user.email', 'test@example.invalid'); git('config', 'user.name', 'Test'); git('remote', 'add', 'origin', str(root / 'remote.git'))
    f = wt / 'value'; f.write_text('base\n'); git('add', 'value'); git('commit', '-m', 'base'); git('push', '-u', 'origin', 'main')
    old = config.RUNS_DIR; config.RUNS_DIR = str(runs)
    try:
        f.write_text('staged\n'); git('add', 'value'); f.write_text('base\n')
        print('staged:', git('show', ':value'), 'snapshot:', runner.snapshot(str(wt), str(wt), 1, 1, 'main', env=env))
        git('read-tree', 'HEAD'); f.write_text('broken\n')
        saved = runner.snapshot(str(wt), str(wt), 1, 1, 'main', env=env); ctx = Ctx()
        run = dict(id=1, project='p', number=1, worktree=str(wt), log_path=str(runs / '1' / 'agent.log'), status='running', yield_at=None, stop_reason=None)
        pol = {'base': 'main', 'verify': "printf 'fixed\\n' > value && grep -qx fixed value", 'verify_timeout': 10}; item = {'branch': saved['ref']}
        finalize._try_verify_fallback(ctx, run, pol, saved, item)
        record = json.loads(ctx.led.get_kv('fallback_verify:1')); runner._verify_children[record['pid']].wait(timeout=10)
        print('fallback green:', finalize._try_verify_fallback(ctx, run, pol, saved, item))
        print('verified:', f.read_text().strip(), 'saved:', git('show', saved['head_sha'] + ':value'))
    finally: config.RUNS_DIR = old
PY
```

```text
staged: staged snapshot: None
fallback green: True
verified: fixed saved: broken
```

## Design

- **execution-finalize-1** (`mahler/runner.py:1768-1782`): a single
  worktree-derived tree is being asked to represent two independently editable
  states. A simpler contract is to preserve the index and worktree separately
  when they differ, and only clean up after both are recoverable. Migration
  costs a handoff format/recovery-path change and focused Git edge-case tests;
  ordinary single-tree handoffs can stay unchanged.
- **execution-finalize-2** (`mahler/finalize.py:1855-1863,2157-2167`):
  snapshot identity and verification evidence are disconnected. Verify an
  isolated checkout of the exact saved SHA, and refuse green if tracked inputs
  change during verification. Cost: one disposable checkout, cleanup and
  timeout/fencing tests; verification commands that intentionally rewrite
  tracked files must instead do so before snapshotting.

Both alternatives preserve D9/D18's intent rather than proposing a new owner
policy. Prior-coverage checks are recorded alongside each finding above.

## What to delete

- **execution-finalize-3** `mahler/platforms.py:1422`, alias `codex_models`.
  Search: `rg -n '\b(codex_models)\b' --glob '!tests/**' --glob '!docs/**' --glob '!*.pyc' .`
  found only the definition; a separate tests search found no caller. Remove
  after confirming no external API consumer. Prior check: the 2289 execution
  audit found no additional unreferenced implementation; this is a narrower
  alias-level search. D15 has no applicable exclusion.
- **execution-finalize-4** `mahler/finalize.py:2328`, alias `_try_nudge`.
  Search: `rg -n '\b(_try_nudge)\b' --glob '!tests/**' --glob '!docs/**' --glob '!*.pyc' .`
  found only the definition; a separate tests search found no caller. The live
  `_try_cline_nudge` remains. Prior check: commit `4ca78d8` fixed the nudge,
  not this unused alias; the 2289 audit did not identify this alias. D15 has
  no applicable exclusion.

`runner.verify_in_worktree` also lacks a production caller, but the 2289 audit
explicitly retained it for its tested direct-call contract; not raised again.
Searches cover this repository, not unknown external Python consumers.

## Issue drafts

### Preserve both staged and working versions on handoff

**Suggested labels:** `type:bug`, `size:m`

**Evidence:** execution-finalize-1 above reproduces staged-only content being
omitted by `runner.snapshot`; non-DONE cleanup can then remove its index.
This is not #2323: the snapshot did not fail to push. Prior coverage:
#1790/`b3c23d3` fixes skip-worktree flags, not staged-only content; the 2289
audit reported the general snapshot flow conformant.

**Fix:** Preserve both index-only and working-tree versions in recoverable
handoff data, without changing the source index or losing suppressed lessons;
retain the worktree whenever preservation cannot be proved.

**Acceptance check:** Hermetic Git tests stage one version, leave a different
version in the worktree, finalize a non-DONE run, and recover both versions
after cleanup; also cover staged-only and suppressed-lesson cases and a
preservation failure.

### Bind fallback verification to the snapshot being shipped

**Suggested labels:** `type:bug`, `size:m`

**Evidence:** execution-finalize-2 demonstrates `True` fallback verification
while the saved ref contains `broken` and the verified worktree contains
`fixed`. Prior coverage: `e565b0f` handles snapshots with uncommitted changes,
not mutations during verification; the 2289 and 1670 audits cover the general
flow.

**Fix:** Run fallback verification against the exact saved snapshot in an
isolated checkout; reject or otherwise avoid claiming green when verification
changes tracked inputs. Preserve timeout, cleanup and epoch fencing.

**Acceptance check:** An integration test uses a verifier that changes a
tracked file before passing and proves the original snapshot is not promoted
as verified; a non-mutating green verifier still promotes the exact saved SHA,
and a failed verifier or lost lease does not promote it.

### Remove unused execution compatibility aliases

**Suggested labels:** `type:maintenance`, `size:s`

**Evidence:** execution-finalize-3 and execution-finalize-4 have no repository
production or test callers under the searches above. Prior coverage: 2289
retained the separate synchronous verify API and did not identify these aliases;
`4ca78d8` concerns the live nudge, which must remain.

**Fix:** Confirm neither alias is a supported external API, then remove the
two unused aliases without removing their live targets.

**Acceptance check:** Repository-wide caller search is empty for both names and
the existing platform and finalization tests pass.

## Owner recommendations

None. No owner-visible policy reversal is recommended by this audit.
