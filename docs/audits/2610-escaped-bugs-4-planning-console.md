# Escaped bugs: issue sync, planning, parents, scheduling, console and Builds cards

Audited commit: `f2f8b567dff9f9b147d786b466e2ff38a75ef8d8`; audit date: 2027-01-02.
The 51 closed-issue bodies came from the unauthenticated public search API; comments
were not used. Closing times are UTC. Fix PRs come from local commit subjects or the
body's own reference; `unknown` means no reliable association. Checks are assessed
against the audited tree. `Yes` means the scenario check was found, not that it gates
the whole class. `Partial` identifies the missing part.

Two class keys are new: `input-shape-unmodelled` means a legitimate input from the
owner had no fixture, because code and tests followed the written schema;
`analysis-unknown` means the admitted issue body does not establish a cause or check.

Two named checks are not where the body put them:

- #1996: `test_ready_dependency_cycle_surfaces_newest_item_and_pings` is gone. The fix
  for #2380 deliberately changed the behaviour. The replacement is
  `tests/test_schedule.py::test_cycle_members_are_held_without_mutation_and_excluded_from_candidates`,
  with pings checked in `tests/test_sync.py::DependencyCycleTests`.
- #2446: the body names `tests/test_tick.py`, but no case was added there. Its
  behaviours are covered in the other files in that row.

## Bugs

| Bug | Closed (UTC) | Class | Escape cause | Check and path | Exists? | Fix PR |
|---|---|---|---|---|---|---|
| [#1856](https://github.com/mkny13/mahler/issues/1856) | 2026-12-01T14:32:12Z | stuck-wait-or-cycle | Parent gate required every cited PR merged, even a superseded one. | `tests/test_close_parents.py` | Yes | #1857 |
| [#1896](https://github.com/mkny13/mahler/issues/1896) | 2026-12-04T15:22:26Z | free-text-recognition | Regex matched one "merged" form; list wording untested. | `tests/test_close_parents.py` | Yes | #1930 |
| [#1897](https://github.com/mkny13/mahler/issues/1897) | 2026-12-03T19:10:53Z | state-transition-gap | Merge path never checked the target's open children. | `tests/test_ship.py` | Yes | #1901 |
| [#1956](https://github.com/mkny13/mahler/issues/1956) | 2026-12-06T12:03:28Z | free-text-recognition | Negation pattern missed mocked-credential wording; rejections uncapped. | `tests/test_sync.py`, `tests/test_finalize.py` | Yes | #1973 |
| [#1963](https://github.com/mkny13/mahler/issues/1963) | 2026-12-07T05:06:48Z | input-shape-unmodelled | Only board and list IDs accepted, not the owner's board URL. | `tests/test_config.py`, `tests/test_trello.py` | Yes | #1988 |
| [#1970](https://github.com/mkny13/mahler/issues/1970) | 2026-12-06T17:55:56Z | state-transition-gap | Sort and tick never checked open children. | `tests/test_tick.py`, `tests/test_finalize.py` | Yes | #1981 |
| [#1975](https://github.com/mkny13/mahler/issues/1975) | 2026-12-06T15:13:20Z | free-text-recognition | Comment-writing plan lines read as comment reading. | `tests/test_sync.py` | Yes | #1980 |
| [#1996](https://github.com/mkny13/mahler/issues/1996) | 2026-12-08T08:48:26Z | stuck-wait-or-cycle | No case with an existing reverse dependency or a ready cycle. | `tests/test_sync.py`, `tests/test_schedule.py` | Yes; one replaced (above) | #2012 |
| [#2015](https://github.com/mkny13/mahler/issues/2015) | 2026-12-08T13:43:42Z | test-proves-nothing | A test asserted the buggy archival behaviour. | `tests/test_handoff.py` | Yes | #2017 |
| [#2038](https://github.com/mkny13/mahler/issues/2038) | 2026-12-09T10:29:05Z | sibling-path-missed | New `pass:verify` label missed by the queue gate. | `tests/test_maintenance_queue.py` | Yes | #2042 |
| [#2039](https://github.com/mkny13/mahler/issues/2039) | 2026-12-09T14:36:33Z | unbounded-cost | Cache churned with runs; merges, sections and locks had no budget. | `tests/test_console.py`, `tests/test_console_state.py`, `tests/test_serve.py`, `scripts/bench_console.py` | Yes | #2053 |
| [#2055](https://github.com/mkny13/mahler/issues/2055) | 2026-12-10T03:39:11Z | stuck-wait-or-cycle | Own number counted as a dependency; bounce cap missed that note. | `tests/test_sync.py`, `tests/test_finalize.py` | Yes | #2075 |
| [#2086](https://github.com/mkny13/mahler/issues/2086) | 2026-12-11T22:35:15Z | stuck-wait-or-cycle | Merge scan missed evidence follow-ups; completion assumed a checklist. | `tests/test_close_parents.py` | Yes | #2123 |
| [#2090](https://github.com/mkny13/mahler/issues/2090) | 2026-12-12T07:38:22Z | sibling-path-missed | `signed_out` missed in the desktop capacity card. | `tests/test_console.py` | Yes | #2138 |
| [#2091](https://github.com/mkny13/mahler/issues/2091) | 2026-12-12T06:30:21Z | sibling-path-missed | `signed_out` missing from idle reasons. | `tests/test_console.py` | Yes | unknown (duplicate of #2093; see #2135) |
| [#2092](https://github.com/mkny13/mahler/issues/2092) | 2026-12-12T05:24:24Z | sibling-path-missed | Stale suppression added only to the mobile Browse view. | `tests/test_console.py` | Yes | #2136 |
| [#2093](https://github.com/mkny13/mahler/issues/2093) | 2026-12-12T03:57:46Z | sibling-path-missed | `signed_out` missed in `_quota_idle_reasons`. | `tests/test_console.py` | Yes | #2135 |
| [#2099](https://github.com/mkny13/mahler/issues/2099) | 2026-12-13T01:31:40Z | free-text-recognition | Only a prompt instruction guarded UAT-style steps. | `tests/test_handoff.py`, `tests/test_board.py` | Yes | #2149 |
| [#2114](https://github.com/mkny13/mahler/issues/2114) | 2026-12-12T17:11:24Z | stuck-wait-or-cycle | Cycle check ignored the marker-only parent link. | `tests/test_sync.py` | Yes | #2146 |
| [#2115](https://github.com/mkny13/mahler/issues/2115) | 2026-12-13T23:36:30Z | unbounded-cost | Cooperative fake; no invalid-output or churning-facts case. | `tests/test_console_live_text.py` | Yes | #2170 |
| [#2213](https://github.com/mkny13/mahler/issues/2213) | 2026-12-18T17:17:32Z | stuck-wait-or-cycle | Quoted parent criteria made the parent a prerequisite. | `tests/test_sync.py` | Yes | #2236 |
| [#2234](https://github.com/mkny13/mahler/issues/2234) | 2026-12-19T15:58:50Z | stuck-wait-or-cycle | A later reciprocal edge had no recurring cycle detection. | `tests/test_sync.py`, `tests/test_tick.py`, `tests/test_recipes.py` | Yes | #2254 |
| [#2253](https://github.com/mkny13/mahler/issues/2253) | 2026-12-20T09:42:40Z | stuck-wait-or-cycle | Verifying item held the slot its fix needed; gates tested apart. | `tests/test_tick_capacity.py`, `tests/test_ship.py` | Yes | #2266 |
| [#2267](https://github.com/mkny13/mahler/issues/2267) | 2026-12-20T17:22:27Z | test-proves-nothing | Walkthrough checked only a title; journey skipped held-row overlap. | `tests/test_console_walkthrough.py`, `tests/test_console.py`, `examples/console_journey/journey.mjs` | Yes | #2274 |
| [#2295](https://github.com/mkny13/mahler/issues/2295) | 2026-12-22T11:31:21Z | sibling-path-missed | Phone "Needs you" kept the list retired on desktop. | `tests/test_console.py`, `tests/test_console_uat.py`, `tests/test_console_walkthrough.py` | Yes | #2325 |
| [#2322](https://github.com/mkny13/mahler/issues/2322) | 2026-12-23T06:13:58Z | state-transition-gap | Claim endings hard-coded ready; other starting states untested. | `tests/test_claim_resume.py` | Yes | #2352 |
| [#2328](https://github.com/mkny13/mahler/issues/2328) | 2026-12-23T23:41:34Z | state-transition-gap | No sort competing with a waiting fix for the last slot. | `tests/test_schedule.py` | Yes | #2409 |
| [#2351](https://github.com/mkny13/mahler/issues/2351) | 2026-12-26T04:39:12Z | sibling-path-missed | Admission rejected comment and credential needs, not issue writes. | `tests/test_sync.py`, `tests/test_finalize.py`, `tests/test_recipes.py` | Yes | #2475 |
| [#2355](https://github.com/mkny13/mahler/issues/2355) | 2026-12-24T01:44:02Z | trust-boundary | Evidence forms accepted from any author. | `tests/test_sync_uat.py`, `tests/test_post_merge.py` | Yes | #2412 |
| [#2356](https://github.com/mkny13/mahler/issues/2356) | 2026-12-24T12:18:44Z | trust-boundary | Marker lookups ignored the author; fixtures had none. | `tests/test_gh.py` | Yes | #2415 |
| [#2363](https://github.com/mkny13/mahler/issues/2363) | 2026-12-24T21:21:09Z | state-transition-gap | Close reason never read; not-planned counted as done. | `tests/test_sync.py`, `tests/test_finalize.py`, `tests/test_schedule.py` | Yes | #2424 |
| [#2364](https://github.com/mkny13/mahler/issues/2364) | 2026-12-25T21:19:42Z | sibling-path-missed | Tick counted sorts unlike the ledger. | `tests/test_schedule.py` | Yes | #2470 |
| [#2365](https://github.com/mkny13/mahler/issues/2365) | 2026-12-24T15:29:41Z | upstream-drift | Open-only ETag missed closes; cross-repo nodes had no fixture. | `tests/test_etag.py`, `tests/test_gh.py`, `tests/test_schedule.py` | Yes | #2425 |
| [#2366](https://github.com/mkny13/mahler/issues/2366) | 2026-12-23T19:23:04Z | sibling-path-missed | Renewal skipped the expiry and capacity checks. | `tests/test_ledger.py`, `tests/test_schedule.py`, `tests/test_watchdog.py` | Yes | #2405 |
| [#2367](https://github.com/mkny13/mahler/issues/2367) | 2026-12-24T18:43:32Z | mock-hides-interface | One in-memory connection and synchronous mocks hid lock hold. | `tests/test_console.py`, `tests/test_ledger.py` | Yes | #2426 |
| [#2374](https://github.com/mkny13/mahler/issues/2374) | 2026-12-23T20:07:06Z | trust-boundary | Bad console inputs and ref-bearing prompt facts untested. | `tests/test_console.py`, `tests/test_console_live_text.py` | Yes | #2406 |
| [#2375](https://github.com/mkny13/mahler/issues/2375) | 2026-12-24T00:51:02Z | failure-path-unexercised | Non-object JSON log lines never tested. | `tests/test_logtail.py`, `tests/test_console_state.py`, `tests/test_serve.py` | Yes | #2410 |
| [#2380](https://github.com/mkny13/mahler/issues/2380) | 2026-12-29T07:37:21Z | sibling-path-missed | Scheduler and sync cycle detectors were never compared. | `tests/test_schedule.py`, `tests/test_sync.py` | Yes | #2554 |
| [#2397](https://github.com/mkny13/mahler/issues/2397) | 2026-12-24T23:36:12Z | free-text-recognition | Detector tested on invented steps, not stored wording. | `tests/test_handoff.py` | Yes | #2416 |
| [#2399](https://github.com/mkny13/mahler/issues/2399) | 2026-12-25T16:37:31Z | state-transition-gap | Steps naming an issue not re-checked after it closed. | `tests/test_handoff.py`, `tests/test_board.py`, `tests/test_gh.py` | Yes | #2432 |
| [#2446](https://github.com/mkny13/mahler/issues/2446) | 2026-12-27T13:42:30Z | state-transition-gap | Run-only waits, later state changes and dry runs untested. | `tests/test_sync.py`, `tests/test_ci_blockers.py`, `tests/test_console_state.py` | Partial: no `tests/test_tick.py` case | #2424, #2501 |
| [#2447](https://github.com/mkny13/mahler/issues/2447) | 2026-12-26T12:17:23Z | free-text-recognition | Source references and hyphenated names misread. | `tests/test_handoff.py` | Yes | #2483 |
| [#2450](https://github.com/mkny13/mahler/issues/2450) | 2026-12-26T08:50:10Z | state-transition-gap | No upgrade test from stored version 4 data. | `tests/test_etag.py` | Yes | #2480 |
| [#2452](https://github.com/mkny13/mahler/issues/2452) | 2026-12-24T23:36:13Z | analysis-unknown | unknown | unknown | unknown | #2416 |
| [#2503](https://github.com/mkny13/mahler/issues/2503) | 2026-12-27T17:42:03Z | mock-hides-interface | Mocked comment lists never truncated at 100 as `gh` does. | `tests/test_sync.py` | Yes | #2506 |
| [#2526](https://github.com/mkny13/mahler/issues/2526) | 2026-12-28T14:37:23Z | state-transition-gap | No item gaining a parent after its card existed. | `tests/test_handoff.py` | Yes | #2534 |
| [#2527](https://github.com/mkny13/mahler/issues/2527) | 2026-12-28T16:58:20Z | free-text-recognition | Check-step grammar missed real phrasings. | `tests/test_handoff.py`, `tests/test_gh.py`, `tests/test_issue_drafts.py` | Yes | #2536 |
| [#2528](https://github.com/mkny13/mahler/issues/2528) | 2026-12-28T13:30:48Z | upstream-drift | Fixtures never used `DUPLICATE` or an unknown close reason. | `tests/test_gh.py`, `tests/test_sync.py` | Yes | #2531 |
| [#2533](https://github.com/mkny13/mahler/issues/2533) | 2026-12-28T18:03:26Z | state-transition-gap | No two-poll case with equal comment timestamps. | `tests/test_sync.py` | Yes | #2537 |
| [#2587](https://github.com/mkny13/mahler/issues/2587) | 2027-01-01T15:48:00Z | mock-hides-interface | Tests preset a flag the real `Ctx` lacks. | `tests/test_ship.py`, `tests/test_cli_status.py` | Yes | #2592 |
| [#2588](https://github.com/mkny13/mahler/issues/2588) | 2027-01-01T16:52:47Z | mock-hides-interface | Hand-written evidence never matched what the producer creates. | `tests/test_close_parents.py` | Yes | #2593 |

## Classes

No class is `class-gated`. Three checks reach beyond single cases but do not gate a
class. `ConsoleQueryBudgetTests` in `tests/test_console.py` and
`scripts/bench_console.py` bound console work, not provider calls.
`sync.inspect_dependency_cycles`, called from `mahler/scheduler.py`, detects dependency
and parent cycles at run time, not in CI. The source scan
`tests/test_router.py::test_every_production_caller_passes_the_item` covers only its
router calls.

| Class | Bugs | Checks in place | Status |
|---|---|---|---|
| `stuck-wait-or-cycle` | #1856, #1996, #2055, #2086, #2114, #2213, #2234, #2253 | Fixed graphs and capacity cases in `tests/test_sync.py`, `tests/test_schedule.py`, `tests/test_close_parents.py`, `tests/test_tick_capacity.py`; run-time cycle detector | `scenario-only` |
| `free-text-recognition` | #1896, #1956, #1975, #2099, #2397, #2447, #2452, #2527 | Listed phrasings in `tests/test_handoff.py`, `tests/test_sync.py`, `tests/test_close_parents.py` | `scenario-only` |
| `state-transition-gap` | #1897, #1970, #2322, #2328, #2363, #2399, #2446, #2450, #2526, #2533 | Named transitions in the row paths | `scenario-only` |
| `sibling-path-missed` | #2038, #2090, #2091, #2092, #2093, #2295, #2351, #2364, #2366, #2380 | Per-path cases, mainly `tests/test_console.py` and `tests/test_schedule.py` | `scenario-only` |
| `mock-hides-interface` | #2367, #2503, #2587, #2588 | Real-object or real-shape cases in the row paths | `scenario-only` |
| `trust-boundary` | #2355, #2356, #2374 | Untrusted-author and bad-input cases in `tests/test_gh.py`, `tests/test_sync_uat.py`, `tests/test_console.py` | `scenario-only` |
| `test-proves-nothing` | #2015, #2267 | Corrected assertions; held-row overlap in `examples/console_journey/journey.mjs` | `scenario-only` |
| `unbounded-cost` | #2039, #2115 | Console budgets and retry caps in `tests/test_console.py`, `tests/test_console_live_text.py` | `scenario-only` |
| `upstream-drift` | #2365, #2528 | Close-reason and cross-repo fixtures in `tests/test_gh.py`, `tests/test_etag.py` | `scenario-only` |
| `failure-path-unexercised` | #2375 | Non-object log lines in `tests/test_logtail.py` | `scenario-only` |
| `input-shape-unmodelled` | #1963 | URL and ID config forms in `tests/test_config.py` | `scenario-only` |
| `analysis-unknown` | #2452 | The issue body has no escape-cause or check section; no check can be established from the admitted evidence. | `unknown` |

## Candidate checks

These are proposals, not existing checks. The bug lists are estimates from the
bodies; no candidate was built or replayed against the old code.

| Class | Candidate check and placement | Bugs it would catch |
|---|---|---|
| `stuck-wait-or-cycle` | Multi-tick liveness test over generated dependency, parent, verify and capacity graphs: each open item is launched, closed or pinged to the owner, in `tests/test_schedule.py` | #1996, #2114, #2234, #2253; also #1856, #2086 if PR and checklist shapes are generated |
| `free-text-recognition` | Replay real stored owner steps, each with its expected label, in `tests/test_handoff.py`; new phrasing can still slip | #2099, #2397, #2447, #2527 |
| `state-transition-gap` | Table of launch, sort, merge and claim-end actions against each held state, open children and not-planned closes, in `tests/test_claim_resume.py` | #1897, #1970, #2322, #2363 |
| `sibling-path-missed` | Matrix of every quota state against every view and idle reason, in `tests/test_console.py` | #2090, #2091, #2092, #2093 |
| `mock-hides-interface` | Journey test that ships and closes parents using a real `Ctx` and producer-written evidence, faking only `gh`, in `tests/test_close_parents.py` | #2587, #2588 |
| `trust-boundary` | Source scan requiring comment readers to apply `trusted_actor`, in `tests/test_gh.py` | #2355, #2356 |
| `test-proves-nothing` | None feasible: no mechanical rule knows that an expected value is wrong (#2015). A layout assertion would address #2267 only, not this class. | none |
| `unbounded-cost` | Repeat builds with growing history, churning facts and invalid output; call counts must stay capped, in `tests/test_tick_scaling.py` | #2039, #2115 |
| `upstream-drift` | Contract fixtures of recorded `gh` shapes with every close-reason value, in `tests/test_gh.py`; fixtures cannot show a query omits closes | #2528; the cross-repo part of #2365 |
| `failure-path-unexercised` | Run every log-line parser against one table of malformed and non-object values, in `tests/test_logtail.py` | #2375 |
| `input-shape-unmodelled` | Update smoke step: candidate code must load the live config before it is adopted, in `launcher/mahler-launcher` (hand-installed) | #1963, only if the live file then held the URL form (unknown) |
