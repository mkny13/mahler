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

## Design

### lifecycle-sync-6: three dependency-cycle detectors, with different actions

`tick._detect_cycle` (`tick.py:405`) looks only at `ready` items in one project and, from inside candidate collection, moves the newest member to `needs_you`. `sync.inspect_dependency_cycles` (`sync.py:178`) covers every open item across projects, including parent links, and only pings. `sync._reaches_in_depends_graph` (`sync.py:143`) is a third graph walk, with its own parent logic. The first one turns a scheduling pass into a state writer, and sends a "dependency cycle" to `needs_you`, which D52 reserves for owner-only decisions. It misses cycles through an `inbox` item, and the report-only detector already finds those.

Simpler alternative: keep `inspect_dependency_cycles` as the one detector, give it the park action (or drop the park and keep the ping), and have `_candidates` just hold items with unmet dependencies. Cost: small; `tests/test_schedule.py` cycle tests move to the sync module. Whether to keep the automatic park is an owner-visible choice (see Owner recommendations).

Prior coverage: `2289-lifecycle-scheduling.md` lists `dependency_cycles` as a pass and `_detect_cycle` as live. Neither compares the two.

### lifecycle-sync-7: project capacity is counted in three places

`tick._init_schedule_state` counts active runs (`:642`), `in_flight` counts `verifying` items (`:651`), and `Ledger.claim` counts capacity leases (`ledger.py:2010`). D24 calls the lease count canonical. Only the first two gate scheduling, and they disagree with the third on sorts (lifecycle-sync-1). Simpler alternative: let the scheduler read the same live `capacity=1` lease count `claim` enforces, plus the `verifying` gate, and drop the run-based counter. Cost: medium, since `st["in_project"]` feeds holds, the console's capacity text and `_account_start`; the dry-run planner (`work_order.snapshot`) would need leases only for items it pretends to start. Do it together with the lifecycle-sync-1 fix.

Prior coverage: D19 and D24 describe the lease count. No earlier audit compared it with the scheduler's counter.

### lifecycle-sync-2b: `done` means both "merged" and "closed"

The cause of lifecycle-sync-2. A separate terminal state (for example `closed`) would be clearer but touches `STATES`, the label mirror, the console and every `done` query. The cheap alternative, recording the close reason and excluding not-planned items from the dependency satisfaction set, costs a few lines. Use the cheap one (see the draft).

## What to delete

| Candidate | Search | Result |
|---|---|---|
| `GH.blocking_of` (`gh.py:387`) | `grep -rn "blocking_of" mahler bin tests scripts docs *.md`; plus an AST scan of every def in the six files against all of `mahler/` and `bin/` | only the definition and two tests. `_relationships_of` still feeds `blocked_by_of` |
| `GH.ensure_area_label` (`gh.py:712`) | same search | the definition only (added by #198; area labels are created at onboarding) |
| `Ledger.tick_health_records` (`ledger.py:1572`) | same search | only tests call it. `tick_health_state` and `record_tick_health` are used; the records are read by nothing in production |

The AST scan flagged no other function or class in the six files with zero references. No setting or KV key was found with a writer and no reader in these files (the two checked were `dropped_depends:*` and `plan-note:*`, both read).

## Issue drafts

### Draft 1: Sorts must not count against a project's build slots (lifecycle-sync-1, -7)

- **Suggested labels:** `type:bug`, `size:m`
- **Body:** `tick._init_schedule_state` (`tick.py:642`) counts sort runs in `in_project`, and `_check_eligible` (`:757`) refuses candidates once it reaches `max_parallel`. D19 and `Ledger.claim` say sorts take no slot. Repro (`Ledger(':memory:')`, one `max_parallel=1` project, a live sort run on #1, a ready #2): the plan is empty and the hold reads "at capacity". The reverse also holds: a running build stops the sort of a new issue. Fix: count only runs of roles that take capacity (build, fix, review, plan-check, design), or read live `capacity=1` leases, in both the initial count and `_account_start`. Keep the `verifying` gate as is.
- **Acceptance check:** a new `tests/test_schedule.py` case where a sort run is live and a build is planned (and the reverse) fails before and passes after; existing capacity tests still pass.
- **Prior-coverage check:** not in `1670`, `2289` or #2322; D19 text is the requirement.

### Draft 2: A not-planned close must not release dependents (lifecycle-sync-2)

- **Suggested labels:** `type:bug`, `size:m`
- **Body:** `sync.py:719-749` marks any closed, unmerged issue `done`, and `done` satisfies dependencies. Fix: read `stateReason` with the closed check (`gh.issue_state` or a new `issue_close_info`); for `NOT_PLANNED` or duplicate, record it on the item (event plus KV), do not count the item as satisfying a dependency, and send one ping naming the dependents (the existing `_parked_ping` path). Also stop and report any open PR still linked to the closed issue. Leave `mirror_done`'s label as is. See Owner recommendations for the dependent-handling choice.
- **Acceptance check:** a sync test with a mocked `issue_state` returning closed and not-planned leaves the dependent held with a visible hold, and a completed-reason close still releases it.
- **Prior-coverage check:** `705-completion.md` records a NOT_PLANNED close but not this effect; `sync.py:2006` handles it only for parents.

### Draft 3: Detect closes in the 304 probe and keep cross-repo blockers qualified (lifecycle-sync-3, -4)

- **Suggested labels:** `type:bug`, `size:s`
- **Body:** (a) Change the probe in `gh.issues_changed` (`gh.py:410`) to `state=all` so a close, which bumps `updated_at`, re-sorts to the top; update the docstring and `tests/test_etag.py`. (b) Keep `repository` or `url` from `blockedBy` nodes in `_relationship_numbers` and emit qualified `{"repo", "number"}` dependencies for other repositories. Verify the field names against `gh issue list --json blockedBy` on a real repo first.
- **Acceptance check:** (a) a probe test where the ETag changes after a non-top close; (b) a relationship fixture with a cross-repo node produces a qualified dependency and the item stays blocked until that target is merged.
- **Prior-coverage check:** `1670` and `976` do not cover either; D4 only describes the dependency list.

### Draft 4: Heartbeat and renewal must respect expiry and capacity (lifecycle-sync-5)

- **Suggested labels:** `type:bug`, `size:s`
- **Body:** `Ledger.heartbeat` (`ledger.py:2045`) should add `AND expires_at > now`, so an expired lease must be re-claimed (with the capacity check) instead of silently revived. `tick.expire` already calls `heartbeat` for interactive leases with fresh presence (`tick.py:359`); switch it to `claim` with the same holder. The renewal branch in `claim` should re-check capacity when `capacity` goes from 0 to 1. Add the same check to the remote relay.
- **Acceptance check:** extend `tests/test_ledger.py` with the `r2.py` scenario (A expires, B claims, A heartbeat returns False) and a renewal-capacity case; the existing lease and handoff tests pass.
- **Prior-coverage check:** not #2322; `1670` called heartbeat renewal conformant without testing expiry.

### Draft 5: Remove zero-caller code (lifecycle-sync-8, -9)

- **Suggested labels:** `type:chore`, `size:s`
- **Body:** Delete `GH.blocking_of`, `GH.ensure_area_label` and `Ledger.tick_health_records`, and the tests that only exercise them (`tests/test_gh.py:785,850`, the `tick_health_records` assertions in `tests/test_ledger.py` and `tests/test_tick_health.py`; rewrite those to read the table directly if they check retention). Removing those tests is in scope for this issue, not a weakening.
- **Acceptance check:** the repo-wide search in "What to delete" finds no reference; the full suite passes.
- **Prior-coverage check:** `2289` found "no dead code" in the lifecycle modules but did not scan `gh.py` or `ledger.py` methods.

### Draft 6: One dependency-cycle detector (lifecycle-sync-6)

- **Suggested labels:** `type:chore`, `size:m`, add `type:goal` only if the owner picks the park option
- **Body:** Replace `tick._detect_cycle` with the result of `inspect_dependency_cycles` (shared helper returning the SCCs), and make `_candidates` hold members with a visible `deps` hold. Keep or drop the automatic `needs_you` park per the owner's answer.
- **Acceptance check:** the cycle tests in `tests/test_schedule.py` pass against the shared helper, including a cycle through an `inbox` item.
- **Prior-coverage check:** `2289` treats them separately.

## Owner recommendations

1. **When Mahler's issue is closed as "not planned", what should happen to the issues waiting on it?** Today they start building as if it had shipped. Options: hold them and send you one notice naming them (recommended: nothing builds on work that never happened, and you decide in one tap); or let them go on as now. Cost of the first: a dependent can sit until you edit its "Depends on" line.
2. **Should a dependency cycle still move an item to "needs you"?** Today the newest item in the cycle is parked and you get a ping. The alternative is a ping only, with the items held in the queue. Parking is louder, and shows a cycle as a to-do. Only the ping would match the rule that "needs you" is for decisions only you can make.
