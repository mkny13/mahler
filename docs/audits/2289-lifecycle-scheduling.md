# Audit: Lifecycle, Scheduling and Tick Flow against Architecture (Issue #2289 / #2290)

- **Audited source SHA:** see the commit that adds this file (parent of that commit); baseline is `docs/audits/1670-lifecycle-state.md` (2026-11-27).
- **Scope:** DESIGN D51, D52, D56, D59, Decision 2132; ARCHITECTURE.md "Persistent state" and "Tick flow"; `mahler/{scheduler,tick,plan_check,tick_health,work_order,host_pressure,waits,holds,sync}.py`.
- **Method:** `git log --since=2026-11-27` over the nine modules (56 commits touching them), source reading of `scheduler._tick`/`run_pass`, `ledger.STATES`/`ledger.SCHEMA` comparison against ARCHITECTURE text, repository-wide `grep` for production callers and for names/KV keys with no production reader, and the focused test modules. No real `~/.mahler` state was touched.
- **Outcome:** no confirmed implementation drift and no dead code in the nine modules, so there is no source or test change. Documentation drift is recorded below for #2289's reconciliation child (this issue may not edit ARCHITECTURE.md/DESIGN.md).

## Evidence matrix

| Claim | Result | Implementing symbol / schema entry | Behavior test |
|---|---|---|---|
| DESIGN D51 (timed project priority) | `conformant` | `tick.reconcile_priority_boost` (run as the `reconcile_priority_boost` pass in `scheduler._tick`), `work_order.order_candidates` (boosted project sorts first), `Ledger.priority_boost` | `tests.test_schedule.SchedulerPriorityBoostExpiryTests`, `tests.test_schedule.QueueOrderTests.test_explicit_rank_changes_the_next_build_without_bypassing_boost` |
| DESIGN D52 (waiting is not needs-you) | `conformant` | `waits.hold`, `waits.recheck`, `waits.WAKES`, `waits.MIN_DELAY`, `waits.migrate_legacy`; `recheck_blocked` pass; `ledger.STATES` contains `waiting` | `tests.test_waits.WaitTests`, `tests.test_waits.SiteTests`, `tests.test_waits.MigrationTests` |
| DESIGN D56 (3-day window for verified advisory fixes) | `conformant` | `dependency_vetting.ADVISORY_FIX_MIN_AGE` (3 days) and its use at `dependency_vetting.py` line ~1868, surfaced through `waits` cause `dependency_vetting` | `tests.test_dependency_vetting` `test_advisory_fix_window_and_boundary`, `test_groundwork_pnpm_override_bump_uses_three_day_window`; `tests.test_waits` dependency-vetting wake tests |
| DESIGN D59 (one bounded plan check) | `conformant` | `plan_check.should_check` (label arithmetic, size threshold or goal child), `plan_check.next_action` (one revision round, second REVISE builds anyway), `plan_check.parse_status` (missing status builds), `plan_check.sorted_state`, `plan_check.flush_project` (retried comments, run as `plan_check.comments:<project>` pass), `ledger.STATES` contains `plan-check` | `tests.test_plan_check_flow.PlanCheckFlowTests` (`test_small_non_child_skips_check`, `test_medium_pass_and_restart`, `test_goal_child_is_checked_even_when_small_and_born_ready`, `test_revision_once_then_ready_and_second_revise_posts`, `test_missing_status_builds`), `tests.test_plan_check` |
| Decision 2132 (depth cap for self-filed advisory work) | `conformant` | `review.py` follow-up filing loop: a source issue titled `Review follow-up:` gets a PR comment ("No issue filed: review follow-up depth cap") instead of a new issue; blocking findings unchanged. (Implementation lives in `review.py`, outside the nine listed modules; `sync.py` only classifies `Review follow-up:` titles as self-filed.) | `tests.test_review.…test_followup_depth_cap_and_first_generation`, `test_capped_comment_failure_retries_without_linking` |
| ARCHITECTURE Persistent state | `documentation drift` | `ledger.STATES` (12 states) **matches** the documented list exactly, including `plan-check` and `waiting`. `ledger.SCHEMA` defines 27 tables; four are not named in the doc: `trello_cards`, `board_events`, `trello_writes`, `tick_health`. | `tests.test_ledger.StateTests`, `tests.test_ledger.SchemaDriftTests`, `tests.test_ledger.TickHealthLedgerTests` |
| ARCHITECTURE Tick flow | `documentation drift` | `scheduler.main_tick` (exclusive lock, exit code 3 via `launch_health.tick_exit_code`), `scheduler._tick`, `scheduler.run_pass` (SIGALRM pass budget, per-pass exception isolation, `propagate` for per-project sync, watchdog reap), `scheduler._skip_over_budget` / `ESSENTIAL_PASSES`. Ordered passes: host_pressure, reconcile_priority_boost, trello_poll, board_events.route_pending, outbox.drain, compute_burst, watchdog, sync:<p>…, watchdog, failures.backfill, needs_you.backfill, plan_check.comments:<p>, expire, recheck_blocked, close_finished_parents, dependency_cycles, [unless paused: refresh_usage, resets.spend_banked, relearn, warmup_pass, queue_maintenance, platform_audit.queue, practices_audit.queue, ci_duration.check, schedule], record_holds, review_stall.refresh:<p>, [unless paused: ship, post_merge.advance], handoff.reconcile, capacity flush, github_wait_status:<p>, mirror_labels:<p>, backups/ledger backup, digest, atlas, janitor, watchdog. The eight documented steps are in the right relative order; passes are only missing from the prose (below). | `tests.test_tick_health.OverBudgetTests.test_crossing_skips_optional_passes_but_keeps_essential_tail`, `tests.test_host_pressure.HostPressureTests.test_tick_evaluates_preflight_before_scheduling`, `tests.test_tick.PassBudgetTests`, `tests.test_tick.DependencyCycleTickTests` |

Exception-safety boundaries checked: every pass goes through `run_pass` (catches `Exception` and `PassBudgetExceeded`; `sync` re-raises only so `_tick` can record per-project access results). The calls outside `run_pass` — `notice_burst_override_expiry`, `host_problem_tick` bookkeeping, `_project_ok`, `record_holds`, `capacity.of(ctx).observe_paused/flush`, `relearn_due`, backup loops, the `tick` duration write — each have their own `try/except` (or are exception-isolated inside `capacity.py`). Only `ctx.led.paused()` and `led` access itself are unguarded, which is correct (a dead ledger must fail the tick). No drift.

## Documentation drift (for #2289's reconciliation child)

### DD-1 — Persistent state: table list is incomplete
- **Current text (ARCHITECTURE.md, Persistent state):** "`capacity_intervals`, `capacity_platform_sets`, the `chat_sessions`/`chat_turns`/ `chat_mutations`/`chat_turn_mutations` discussion tables, and a `kv` table for small flags and caches (pause, holds, breakers, review evidence)."
- **Exact replacement:** "`capacity_intervals`, `capacity_platform_sets`, the `trello_cards`/`board_events`/`trello_writes` handoff-board tables (D57, D58), `tick_health` (recent tick durations, stalls and the stale-tick monitor), the `chat_sessions`/`chat_turns`/`chat_mutations`/`chat_turn_mutations` discussion tables, and a `kv` table for small flags and caches (pause, holds, breakers, review evidence, host-pressure state, plan-check and wait records)."

### DD-2 — Tick flow: whole-tick budget and degraded mode are undocumented
- **Current text:** "Passes have time budgets (normally 300 seconds); watchdog checks also run between long passes and after failures."
- **Exact replacement:** "Passes have time budgets (normally 300 seconds); watchdog checks also run between long passes and after failures. The whole tick has a budget (`[tick] max_minutes`, default 10). Once it is exceeded the tick is degraded: optional passes are skipped and named in the tick-health record, while the watchdog, `ship`, `handoff.reconcile` and `dependency_cycles` still run. Slow or stalled ticks raise one notification and a recovery notice (`tick_health.py`)."

### DD-3 — Tick flow: passes missing from the step list
- **Current text (step 1):** "1. Reconcile timed project priority expiry (D51), run the due Trello fallback, route pending board events, then drain the console outbox (D58)."
- **Exact replacement:** "1. Evaluate host pressure and set the effective launch cap (D61), reconcile timed project priority expiry (D51), run the due Trello fallback, route pending board events, then drain the console outbox (D58)."
- **Current text (step 4):** "4. Run the watchdog again, backfill failure links, expire leases, recheck blocked work and external waits (D52), then close finished parents."
- **Exact replacement:** "4. Run the watchdog again, backfill failure links and needs-you comments, flush pending plan-check comments (D59), expire leases, recheck blocked work and external waits (D52), close finished parents, then check dependency cycles."
- **Current text (step 5):** "…queue maintenance, platform and practices audits, then schedule."
- **Exact replacement:** "…queue maintenance, platform and practices audits, the CI-duration check, then schedule."
- **Current text (step 6):** "6. Record scheduling holds. Unless paused, ship and advance post-merge validation."
- **Exact replacement:** "6. Record scheduling holds and refresh review-stall timers. Unless paused, ship and advance post-merge validation, then reconcile handoffs."
- **Current text (step 7):** "7. Flush capacity observations and mirror state labels."
- **Exact replacement:** "7. Flush capacity observations, reconcile GitHub-wait status, and mirror state labels."

### DD-4 — Four tick-path modules are not in ARCHITECTURE.md
`plan_check.py`, `tick_health.py`, `work_order.py` and `host_pressure.py` are not named anywhere in ARCHITECTURE.md (searched the whole file; the Components table has no row for them). Replacement: add this row to the component table:
"| Tick support | `mahler/plan_check.py`, `mahler/work_order.py`, `mahler/host_pressure.py`, `mahler/tick_health.py` | Plan-check gating and result handling between sort and build (D59); deterministic candidate ordering shared by the scheduler and console backlog; host-pressure launch cap (D61); whole-tick budget, degraded mode and stale-tick monitoring. |"
Also add a Persistent-state bullet: "Host-pressure state (`kv: host_pressure`), plan-check records (`kv: plan-check:<project>#<n>`) and tick-health rows are execution state, not GitHub-authoritative."

## New-module claims

| Module | Role | Production callers (repository search, tests excluded) | Covering DESIGN decision |
|---|---|---|---|
| `plan_check.py` | Decides whether an item needs a plan check (size threshold / goal child), parses the checker's STATUS, applies the one-revision-round rule, persists per-item round and result in kv, retries comment delivery. | `sync.py` (`awaiting_revision`, `sorted_state`), `finalize.py` (`sorted_state`, `finish`), `runner.py` (`load` baseline), `prompt.py` (`load`), `scheduler.py` (`flush_project` pass), `config.py` validates `plan_check.min_size` | D59 |
| `tick_health.py` | Records tick start/finish, stalls and skipped passes; whole-tick budget latch; stale-tick monitor; duration text. | `scheduler.py` (`TickHealth`, `log_failure`), `serve.py` (`StaleMonitor`), `cli.py` (`last_completed`, `duration_text`), `console/state.py` | none (D17 and D49-era stall guards touch the same area, but no decision describes the tick-health record or degraded mode) → DD-2/DD-4 |
| `work_order.py` | Single deterministic candidate ordering (boost, background, queue rank, priority, project order, age) and project-fair sequencing; console preview and lane. | `tick.py` (`order_candidates`, `defer`), `console/state.py` (`snapshot`), `console/actions.py` (`lane`) | D51 for the boost key; the durable queue rank paragraph near DESIGN.md line 2206 for ranks; otherwise none |
| `host_pressure.py` | Computes and persists the effective launch cap from load, previous tick duration and volume probe; notifies on engage/clear. | `scheduler.py` (`evaluate`), `tick.py` (`effective_cap`, `state`), `waits.py` (`effective_cap`), `no_change.py`, `ci_failures.py`, `review_gate.py`, `review_fix.py` (`effective_cap`), `cli.py`, `console/state.py` | D61 |

## Zombie-disposition table

Method: every top-level function, class and constant in the nine modules was counted across `mahler/` (non-test); every `get_kv`/`set_kv` key in them was checked for a reader and a writer. No name has zero production references beyond its definition. Candidates examined:

| Candidate | Evidence | Disposition |
|---|---|---|
| `sync` KV `parent_tick:<project>:<n>#<child>` | Written at `sync.py` close-finished-parents; no production reader (only `tests/test_close_parents.py` asserts it). | **Retained**: it is the durable audit record that Mahler ticked that checklist box; asserting tests live in `tests/test_close_parents.py`, outside this issue's editable list. Disposition for the next audit if the tests are in scope: remove writer + assertions together. |
| `sync` KV `reopen_mirror:<project>:<n>` | Written by `ledger.py` (pending) and `sync.py` (done); read by prefix query at `sync.py` line ~972 (`LIKE reopen_mirror:<project>:%`) and cleaned in `ledger.py` line ~979. | Retained: live reader. |
| `waits.LEGACY_PATTERNS` / `waits.legacy_cause` / `migrate_legacy` | Called once per project from `ship.py` (line ~393) to migrate items stranded in `needs_you`/`failed` before D52. | Retained: migration for stranded pre-D52 rows; covered by `tests.test_waits.MigrationTests`. Cheap, once per project. |
| `waits.MIN_DELAY` | Used in `waits.hold` (6h floor for `review_inconclusive`). | Retained: live. |
| `sync.repair_verify_selfdep`, `verify_selfdep_repaired:*` | Called at `sync.py` line 628; key read at 306/495. | Retained: live. |
| `tick.configured_default_models`, `tick.sweep_orphans`, `tick._lessons_inventory`, `tick._schedule_background`, `tick._background_margin_ok` | Each has one production caller in `tick.py`. | Retained: live. |
| `plan_check.should_check/parse_status/next_action`, `tick_health.check_stale` | Called inside their own modules (`sorted_state`, `finish`, `StaleMonitor`). | Retained: live. |
| `holds.inspect/clear` | Production callers: `cli.py`, `usage.py` (probe auto-clear), `console/actions.py`. | Retained: live. |
| `scheduler.trello_poll_fallback`, `ESSENTIAL_PASSES`, `STALL_EXIT_CODE`, `start_stall_guard` | Used by `_tick`/`run_pass`/`main_tick`. | Retained: live. |

Nothing was removed, so no removed-name search was needed.

## Verification

Focused command and the seven repository gates are recorded in the final run summary (all required to pass before commit).
