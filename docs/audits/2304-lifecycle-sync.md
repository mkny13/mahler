# Fresh-eyes audit: scheduler, leases and GitHub sync

## Summary

Five defects are confirmed, three reproduced. The scheduler counts sort runs against a project's `max_parallel`, which contradicts D19 and the lease table that D24 makes canonical. An issue closed on GitHub as "not planned" becomes `done` and unblocks its dependents, so work that was never built can release builds that wait on it. The cheap 304 probe cannot see a close of any issue but the most recently updated one, and native cross-repo "blocked by" links collapse to local issue numbers. The lease compare-and-set itself held up under expiry, handoff and preemption checks, with one small hole: a heartbeat revives an expired lease. Three cycle detectors with different actions, two zero-caller methods and one test-only method are the main design and deletion items.

## Coverage

Prior-coverage sources read: `docs/audits/1670-lifecycle-state.md`, `2289-lifecycle-scheduling.md`, `1698-*`, `1809-*`, `dependency-lifecycle-976.md`, `2304-routing-quota.md`, `docs/security/`, `docs/rca/`, D15, and `git log` for the audited files. #2322 (ending a claim always makes the item `ready`) is not repeated. Reproductions ran from `/tmp/repro2307` with `Ledger(':memory:')`, a fake clock and mocked GitHub, never real `~/.mahler` state. They are not committed.

`gh.py` (2195 lines) was read where it touches sync and scheduling: issue fetch and relationships, `issues_changed`, `issue_state`, `depends_of`, `dependency_target`, `trusted_actor`. PR, CI, release, artifact and discussion helpers were only searched for callers.

| Area | Result |
|---|---|
| `mahler/ledger.py` | read (lease, state, boost, remote relay); lifecycle-sync-1, -5, -9 (delete) |
| `mahler/tick.py` | read (expire, orphan sweep, candidates, eligibility, start); lifecycle-sync-1, -6, -7 |
| `mahler/scheduler.py` | read (`run_pass`, `_tick`); no significant problem. Per-project sync and every pass are wrapped, so one project's failure does not stop the tick |
| `mahler/work_order.py` | read in full; no significant problem |
| `mahler/gh.py` | partly read (see above); lifecycle-sync-3, -4, -8 (delete) |
| `mahler/sync.py` | read (`sync`, dependency pruning, cycle inspection); lifecycle-sync-2, -3, -4, -6 |
| D4 | read; lifecycle-sync-2, -3, -4 |
| D6 | read; lifecycle-sync-5. Compare-and-set, epoch fencing and preemption behave as written; `RoutedLedger` fails closed |
| D7 | read; no significant problem (settle delay, TTLs and expiry match) |
| D19 | read; lifecycle-sync-1, -7 |
| D24 | read; lifecycle-sync-1, -5, -7. Remote claim and release keep fencing monotonic (`MAX(epoch, ?)`) |
| D46 | read; no significant problem. Trust is classified before scope inheritance and resolution failure stays untrusted |
| D51 | read (`ledger` boost methods, `work_order` key); no significant problem |
| D52 | read (scheduler side only; `waits.py` is out of scope); lifecycle-sync-6 |
| D59 | read (plan-check candidates in `tick._candidates` only); no significant problem |
| D61 | read (`schedule` cap use only; `host_pressure.py` is out of scope); no significant problem |

## Correctness

### lifecycle-sync-1: a running sort uses up a project's build slot, and a build uses up its sort slot

**Reproduced.** `mahler/tick.py:642` counts every active run in `in_project`, and `:757` refuses any candidate once `in_project >= max_parallel`. `Ledger.claim` (`ledger.py:2010-2018`) counts only `capacity=1` leases, and `start` (`tick.py:1301`) claims sorts with `capacity=False`. D19: "Build, fix and review runs take a project slot; sorting and the conductor's PR watch lease do not." With `max_parallel = 1` (Mahler's own setting) a sort of a new issue blocks a ready build, and a running build blocks the sort of the next issue.

```
$ python3 -I /tmp/repro2307/r1.py $PWD        # max_parallel=1, sort run live on #1, #2 ready
capacity leases: []
[]                                             # nothing planned
['a: at capacity (1 running or planned)']
--- reverse: running build blocks sort of another item
[]
['a: at capacity (a#1 — unknown platform auto run 1)']
```

Prior coverage: `1670-lifecycle-state.md` and `2289-lifecycle-scheduling.md` checked the lease counting, not the scheduler's own counter. `test_max_parallel_still_applies` only uses builds. D15 does not cover it.

### lifecycle-sync-2: an issue closed as "not planned" is marked `done` and releases its dependents

**Reproduced.** `mahler/sync.py:719-749`: any open-list miss whose `gh.issue_state` is `CLOSED`, with no merged PR, goes to `done` ("closed on GitHub"). `gh.issue_state` (`gh.py:426`) reads only `state`, not `stateReason`. `tick._candidates` builds `done` from items in `shipped` or `done` (`tick.py:455`), so every dependent of that issue starts building. D4 says builds wait until each target is "merged — shipped or done". `close_finished_parents` already handles `not_planned` (`sync.py:2006`), so only this path is blind. #718 in `docs/audits/705-completion.md` was closed NOT_PLANNED, so this happens in practice. A closed issue whose PR is still open also goes to `done` and leaves the PR unowned.

```
$ python3 -I /tmp/repro2307/r3.py $PWD         # #1 ready, closed on GitHub; #2 "Depends on: #1"
#1 state: done | event: ready -> done (closed on GitHub)
done set (what unblocks dependents): {('mahler', 1)}
```

Prior coverage: `dependency-lifecycle-976.md` and `1670` describe `done` as "satisfied". Neither asks whether closed-unmerged counts. D15 does not cover it.

### lifecycle-sync-3: the 304 probe misses a close of any issue except the newest one

**Reasoned from reading.** `gh.py:410-411` probes `issues?state=open&sort=updated&per_page=1`. Its own docstring says any update re-sorts that issue to the top. A close removes the issue from the open list, so unless it was the top one the single returned row is unchanged and the ETag matches. `sync.py:719` (the only place closed issues are noticed) is skipped on 304. In a quiet repo an owner who closes a ready issue is not noticed until another open issue or PR changes, and Mahler can sort or build the closed issue meanwhile. A PR opening does bump the list, so the loss is bounded to wasted runs.

Prior coverage: `docs/audits/1670-lifecycle-state.md` covers the 304 mechanism and D45 snapshots, not this blind spot.

### lifecycle-sync-4: native "blocked by" links to another repo become local issue numbers

**Reasoned from reading.** `gh.py:1677-1684` keeps only `number` from each `blockedBy` node, and `sync.py` appends those ints to `deps`. An int means "this project" in `dependency_target` (`gh.py:1714`). GitHub allows cross-repo blockers. A blocker `other/repo#12` becomes local `#12`: the item waits on an unrelated issue, or is released early if local #12 is done. Not run, because it needs a live GitHub issue; whether `gh` returns a repository or url on those nodes should be checked first (`gh issue list --json blockedBy` lists the field).

Prior coverage: `f052061f` (#362) added native blockers; `dependency-lifecycle-976.md` covers qualified body references only.

### lifecycle-sync-5: a heartbeat revives an expired lease, past `max_parallel`

**Reproduced.** `ledger.py:2045-2051` matches on holder and epoch only, not expiry. `claim` counts live capacity leases as `expires_at > now` (`:2010`). If run A misses heartbeats for over its TTL (host sleep), B can claim a slot; A's next heartbeat then revives its lease. Separately, the renewal path (`:1994-2001`) skips the capacity check, so renewing with `capacity=True` over a `capacity=False` lease succeeds past the limit. Production callers always renew with the same capacity, so the second is theoretical. The scheduler counts runs, not leases, so the effect is limited to claim-time checks, interactive claims and D24 remote claims. `lease_check` still returns True for A.

```
$ python3 -I /tmp/repro2307/r2.py $PWD
B granted while A expired: True
A heartbeat after expiry, B live: True
live capacity leases: 2                         # max_parallel=1
lease_check A: True
renewal flips capacity 0->1 past max_parallel=1: True [(1, 1), (2, 1)]
```

Prior coverage: `1670-lifecycle-state.md` states heartbeat renewal is conformant. It did not cover heartbeating after expiry. Not #2322.
