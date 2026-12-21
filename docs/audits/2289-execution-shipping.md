# Audit: Run Execution and Conductor Shipping (mahler#2291)

- **Baseline:** `docs/audits/1670-execution-shipping.md`, reconciled against the
  2026-11-27 tree (`7e1b305`). Rechecked the scoped rows against current code and
  tests; the execution, finalize, CI and shipping modules have changed since that
  baseline.
- **Scope:** DESIGN D9, D11, D18, D19, D28 and D47; ARCHITECTURE Run flow and
  Shipping flow; the seven supporting modules named below.
- **Method:** Source, call-site, workflow and hermetic test inspection. No live
  GitHub writes, real `~/.mahler` state, or GUI actions.
- **Result:** No confirmed implementation drift or zombie removal. Three
  documentation gaps are recorded below; top-level documentation edits are out
  of scope.

## Decision-to-code matrix

| Decision / section | Result | Implementation evidence | Test evidence |
|---|---|---|---|
| D9 — Handoff protocol | conformant | `finalize.finalize`, `_save_work`, `_handoff_comment` snapshot and report build/fix work; `runner.snapshot` preserves uncommitted and committed work. Role-specific sort, review and plan-check finalization remains separate. | `tests.test_finalize.RunTests.test_locally_committed_done_run_snapshotted_for_conductor_push`, `test_locally_committed_yielded_run_snapshotted_for_conductor_push`, `test_snapshot_failure_keeps_the_worktree_and_still_ends_the_run`; `tests.test_runner.SnapshotTests` |
| D11 — Feedback loop / independent review | conformant | `review_gate._review_required`, `_review_gate`, `_start_review_run` and `review.effective_for_item` enforce review eligibility, independent routing and current-PR-head verdicts; `review_fix` handles findings and bounded convergence. | `tests.test_ship.ShipTests.test_capacity_recovery_respects_review_independence`, `test_stale_review_verdict_on_a_new_sha_re_reviews`; `tests.test_runner.PrepareAccountEnvTests.test_documented_independent_review_baseline`; `tests.test_finalize.ReviewInconclusiveTests` |
| D18 — Agents build; conductor ships | conformant | `runner.prepare`/`launch` prepare runs; `finalize.finalize` snapshots and dispatches their result; `ship._open_pr`, `ci_failures` and `ship._merge_queued`/`_shipped` own the mechanical tail. CI reruns and fixes remain conductor decisions. | `tests.test_finalize` snapshot, status and CI-retry cases; `tests.test_ship.ShipTests.test_cancelled_ci_reruns_without_fix_run_or_attempt`, `test_cancelled_plus_real_failure_still_starts_a_fix`, and open-PR/merge cases; `tests.test_ci_infra.InfraRerunTests` |
| D19 — In flight until merged | conformant | `runner.catch_up` replays saved build work onto current base; `ship._mergeability_observation` and `_merge_queued` recheck ancestry, head and lease before a SHA-pinned merge. The CI-blocker dependency exception is applied by the capacity/scheduling path. | `tests.test_runner.SnapshotTests`; `tests.test_ship` freshness, lease and merge-pinning cases; `tests.test_tick_capacity.DependencyWaitSlotTests.test_dependency_builds_despite_overlapping_files_and_full_slot` and `test_unrelated_item_still_waits_for_the_slot` |
| D28 — Confirm requested merges | conformant | `ship._merge_queued`, `pr_merged` and `_shipped` distinguish a merge request from GitHub-confirmed merged state and keep the request durable per head. | `tests.test_ship` `test_merge_queue_new_head_gets_a_fresh_request_and_timeout`, `test_merge_queue_confirmation_failure_does_not_repeat_request`, `test_merge_queue_waits_then_ships_once_it_lands` |
| D47 — Scoped GitHub identity | conformant | `runner.run_env` and launch-time token minting apply project/role scope, drop ambient credentials for scoped runs, and keep agent tokens out of conductor push operations. | `tests.test_runner.RunEnvTests.test_app_backed_run_env_drops_ambient_credentials_and_uses_scoped_token`, `test_scoped_run_token_least_privilege_permissions`, `test_require_scoped_identity_blocks_ambient_credentials_and_personal_app`, `test_launch_mints_role_scoped_permissions` |
| ARCHITECTURE — Run flow | conformant | `runner.prepare`, `run_env`, `launch`; `finalize.finalize` role dispatch and STATUS parsing; `plan_check` and prompt role contracts match the documented read-only and build/fix boundaries. | `tests.test_finalize.RunTests.test_sort_ready_checks_fresh_body_before_build`; `tests.test_runner.PrepareAccountEnvTests.test_plan_check_uses_detached_planning_baseline`; scoped `test_finalize` and `test_runner` modules |
| ARCHITECTURE — Shipping flow | documentation drift | The implemented review, CI, lease, base-freshness and confirmed-merge gates conform to D11/D18/D19/D28. Two section claims need qualification (see below). | `tests.test_ship` CI-infrastructure, review, lease/freshness and merge-confirmation cases; `tests.test_ci_infra.InfraRerunTests`; `tests.test_tick_capacity.DependencyWaitSlotTests` |

## Supporting modules omitted from the architecture map

| Module | Role and live callers | Covering decision |
|---|---|---|
| `mahler/handoff.py` | Trello Handoff-board reconciliation, checklists and bounded Done archival. Called by `scheduler` (`handoff.reconcile`), `board.py`, `board_events.py`, and `finalize` for normalized owner steps. This is the board sync, not D9's issue-comment handoff. | D57 |
| `mahler/ci_duration.py` | Detects a sustained CI-duration increase and deduplicates notification/issue creation. Called by `scheduler` as `ci_duration.check`. | none in the scoped decision set; documentation drift |
| `mahler/ci_infra.py` | Classifies transient dependency-registry failures; `ci_failures` uses its classifier and retry bounds. | D18's conductor-owned CI handling; registry-specific retry behavior is an implementation detail not stated in the architecture flow |
| `mahler/github_wait_status.py` | Publishes/reconciles the single marked GitHub comment for eligible persisted waits. Called by `scheduler` once per project. | D52 |
| `mahler/review_stall.py` | Detects and persists review/fix capacity waits that are holding build admission. Called by `scheduler`, `ship._ship_project`, `review_gate`, and `tick`. | D11 / D19 |
| `mahler/consolidation_gate.py` | CLI gate comparing committed lesson, archive and snapshot trees, delegating policy checks to `lessons.check_consolidation`. Called by `.github/workflows/ci.yml`. | D44 |
| `mahler/dependency_vetting.py` | Registry/advisory vetting library for changed dependencies; called by `vet_gate` and `waits`, and imported by `ship` for its shipping path. No refactor performed, per scope. | D11 review gate; D56 age exception |

## Documentation drift (top-level doc changes out of scope)

| Status | Stale text | Correct statement |
|---|---|---|
| documentation drift | ARCHITECTURE Shipping flow: “Unmerged `verifying` items still count against project build admission (D19).” | This is normally true, but D19's 2026-12-20 amendment exempts an item held on its recorded, unmerged CI-blocker dependency from the in-flight gate and overlapping area/file claims, so that dependency can build. The audited scheduler/capacity behavior and `DependencyWaitSlotTests` cover the exception. |
| documentation drift | ARCHITECTURE Shipping flow: “Red CI starts a `fix` run from the failing log tail.” | Actionable code failures start a fix; cancelled checks and recognized transient registry failures are rerun by the conductor first, without a fix attempt charge. `ci_failures` and `ci_infra` implement this distinction; `tests.test_ci_infra.InfraRerunTests` and `tests.test_ship` exercise it. |
| documentation drift | ARCHITECTURE calls itself “A map of the system as shipped”; its Passes row lists pass modules and says “One module per pass.” | The map omits scheduler passes `handoff.py`, `ci_duration.py`, `review_stall.py` and `github_wait_status.py`, and the supporting/CI modules `ci_infra.py`, `consolidation_gate.py` and `dependency_vetting.py`. The table above records their present roles and callers; these omissions are source-map documentation drift, not dead code. |

## Zombie candidates

| Candidate | Disposition | Evidence |
|---|---|---|
| `runner.verify_in_worktree` | retained, justified | No production caller remains; production fallback verification uses `start_verify_in_worktree`/`poll_verify_in_worktree` for supervision across ticks. The synchronous convenience API is still explicitly exercised by `tests/test_security_execution_audit_2244.py` and `tests/test_verify_timeout.py`, which preserves its direct-call timeout contract. |
| `runner._track_run_processes` | live | The detached process launched in `runner.spawn` imports and calls it through the child bootstrap string; it is intentionally absent from an ordinary Python call graph. |
| `ship.record_uat_if_needed` and related UAT-named evidence | retained, not a manual pass gate | Called from confirmed-merge handling only; `pr_merged` rejects closed-but-unmerged PRs. It records legacy shipment evidence and carries optional “Needs a human to check” steps; it does not wait for an owner pass. This matches D10's retired manual-verdict queue. |
| Other definitions in the bounded source files | no removal indicated | Reviewed intra-module and cross-module callers, including the compatibility imports used by `ship`; no additional unreferenced or superseded implementation was confirmed. |

## Verification note

The focused modules passed: `test_finalize`, `test_ship`, `test_runner`,
`test_handoff`, `test_ci_duration`, `test_ci_infra`, `test_github_wait_status`
and `test_consolidation_gate`. The first combined focused invocation reported one
failure in a runner timeout-cleanup subtest; that test passed in isolation and the
complete `test_runner` module passed on rerun. The repository verification suite
is run for this issue separately.
