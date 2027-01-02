# Escaped bugs: runs, routing and quota

Audited commit: `6d58a5732fb19d86d986daadd6699ae8069f09bb`; audit date: 2027-01-02.
The 50 closed-issue bodies came from the unauthenticated public search API; comments
were not used. Closing times are UTC. Fix PRs are identified from local commit
subjects or the body's own PR reference; `unknown` means no reliable association.
Checks are assessed against the audited tree, not the historical fix tree. `Yes`
means the named scenario check was found, not that it gates the whole class.
For multi-part checks, `Partial` identifies the missing part. The two bodies
without analysis headings are not reconstructed from titles or fixes.

## Bugs

| Bug | Closed (UTC) | Class | Escape cause | Check and path | Exists? | Fix PR |
|---|---|---|---|---|---|---|
| [#1831](https://github.com/mkny13/mahler/issues/1831) | 2026-11-30T09:07:06Z | state-transition-gap | Tests covered delivered, not unsolicited, yield. | Delivered and unsolicited yield in `tests/test_finalize.py` | Yes | #1849 |
| [#1832](https://github.com/mkny13/mahler/issues/1832) | 2026-11-30T06:17:42Z | free-text-recognition | Verification prose regex missed actual variants. | Agent-pattern cases in `tests/test_verify_fallback.py` | Yes | #1848 |
| [#1872](https://github.com/mkny13/mahler/issues/1872) | 2026-12-03T04:50:31Z | upstream-drift | Retired models blocked base routes; the audit's failure to surface them is unexplained. | Recovery in `tests/test_model_availability.py` and `tests/test_routing.py`; report in `tests/test_platform_audit.py` | Yes | #1885 |
| [#1873](https://github.com/mkny13/mahler/issues/1873) | 2026-12-02T14:29:41Z | state-transition-gap | Sort's own token failure and owner-question comment were untested. | Auth retry, owner credential and comment backfill in `tests/test_finalize.py` | Yes | #1875 |
| [#1891](https://github.com/mkny13/mahler/issues/1891) | 2026-12-04T09:57:39Z | no-progress-loop | Retry did not compare repeated BLOCKED/YIELDED reasons. | Replan and cap cases in `tests/test_finalize.py` | Yes | #1917 |
| [#1920](https://github.com/mkny13/mahler/issues/1920) | 2026-12-05T09:54:11Z | free-text-recognition | Tests encoded a narrow handoff format and rejected real variants. | Manual-step parsing and sentinel in `tests/test_finalize.py` | Yes | #1949 |
| [#1923](https://github.com/mkny13/mahler/issues/1923) | 2026-12-06T18:56:33Z | upstream-drift | An explicit retired pin bypassed the earlier fallback. | Restart, fallback, event and ping in `tests/test_model_availability.py` | Yes | #1959 |
| [#1935](https://github.com/mkny13/mahler/issues/1935) | 2026-12-05T07:14:00Z | mock-hides-interface | Digest tests used synthetic tags unlike finalizer output. | Transition and rendering tests in `tests/test_finalize.py`, `tests/test_digest.py`, `tests/test_console_state.py` | Yes | #1945 |
| [#1957](https://github.com/mkny13/mahler/issues/1957) | 2026-12-06T04:02:05Z | free-text-recognition | Sentence boundaries and verbs missed dotted commands and real prose. | Four log tails in `tests/test_verify_fallback.py` | Yes | #1966 |
| [#1961](https://github.com/mkny13/mahler/issues/1961) | 2026-12-06T07:26:42Z | sibling-path-missed | Routing added cross-account candidates but diagnose kept a separate path. | Dual-account diagnose in `tests/test_router.py` | Yes | #1968 |
| [#1971](https://github.com/mkny13/mahler/issues/1971) | 2026-12-07T20:09:37Z | state-transition-gap | Scoring counted runs without distinguishing items, orphans or sort bounces. | Attempts and table cases in `tests/test_scorecard.py`, `tests/test_console_state.py` | Yes | #2002 |
| [#1972](https://github.com/mkny13/mahler/issues/1972) | 2026-12-07T07:04:54Z | state-transition-gap | Tests omitted the unpinned Codex configuration default. | Default model and launch in `tests/test_platforms.py`, `tests/test_schedule.py` | Yes | #1990 |
| [#1976](https://github.com/mkny13/mahler/issues/1976) | 2026-12-08T04:19:21Z | no-progress-loop | Tests covered one verify wait, not repeated wake cycles or project timeout. | Repeated wait and timeout precedence in `tests/test_verify_fallback.py`, `tests/test_verify_timeout.py` | Yes | #2008 |
| [#1995](https://github.com/mkny13/mahler/issues/1995) | 2026-12-08T10:09:11Z | state-transition-gap | Evidence parsing tested only one final message. | Two-result evidence in `tests/test_finalize.py`, `tests/test_platforms.py` | Yes | #2013 |
| [#2016](https://github.com/mkny13/mahler/issues/2016) | 2026-12-08T22:00:14Z | free-text-recognition | Prose-only verification detection ignored structured interrupted tool events. | Claude and SDK tool tails in `tests/test_platforms.py`, `tests/test_verify_fallback.py` | Yes | #2020 |
| [#2045](https://github.com/mkny13/mahler/issues/2045) | 2026-12-09T22:25:20Z | state-transition-gap | Unpriced-run tests omitted settled gateway reservations. | Spend and divergence in `tests/test_api_credits.py`, `tests/test_cli_status.py` | Yes | #2064 |
| [#2054](https://github.com/mkny13/mahler/issues/2054) | 2026-12-10T13:51:06Z | failure-path-unexercised | Auth absence, expiry and network errors collapsed into stale usage. | Sign-out and error cases in `tests/test_claude_quota.py`, `tests/test_codex_quota.py` | Yes | #2068 |
| [#2056](https://github.com/mkny13/mahler/issues/2056) | 2026-12-10T14:25:32Z | sibling-path-missed | Interactive lease commands lacked the autonomous-run guard used elsewhere. | Lease command cases in `tests/test_hooks.py` | Yes | #2076 |
| [#2113](https://github.com/mkny13/mahler/issues/2113) | 2026-12-14T01:55:52Z | state-transition-gap | Status tests used only lines shorter than the log window. | Long kilo and plaintext status in `tests/test_finalize.py` | Yes | #2172 |
| [#2196](https://github.com/mkny13/mahler/issues/2196) | 2026-12-17T15:17:51Z | state-transition-gap | Prompt placeholders and zero-turn runs were not tested together. | Template and zero-turn cases in `tests/test_platforms.py`, `tests/test_finalize.py` | Yes | #2218 |
| [#2224](https://github.com/mkny13/mahler/issues/2224) | 2026-12-19T09:30:07Z | free-text-recognition | Write-access matching did not split OPTIONS suffixes. | Bracketed and mixed-question cases in `tests/test_finalize.py` | Yes | #2245 |
| [#2296](https://github.com/mkny13/mahler/issues/2296) | 2026-12-22T15:44:12Z | stuck-wait-or-cycle | Parent verification had no eligible console-walkthrough lane or wait. | Conductor-check wait in `tests/test_finalize.py`, `tests/test_waits.py` | Yes | #2335 |
| [#2323](https://github.com/mkny13/mahler/issues/2323) | 2026-12-22T22:19:57Z | failure-path-unexercised | Push failures on existing branches and fixes escaped the first-build fix. | Push retry and worktree retention in `tests/test_finalize.py`, `tests/test_janitor.py` | Yes | #2341 |
| [#2350](https://github.com/mkny13/mahler/issues/2350) | 2026-12-25T13:03:50Z | sibling-path-missed | Build and fix drafts had no conductor handoff unlike review follow-ups. | Draft replay in `tests/test_issue_drafts.py` | Yes | #2420 |
| [#2361](https://github.com/mkny13/mahler/issues/2361) | 2026-12-25T21:03:00Z | state-transition-gap | Snapshot tests omitted an index differing from the working tree. | Staged recovery in `tests/test_runner.py`, `tests/test_finalize.py` | Yes | #2422 |
| [#2362](https://github.com/mkny13/mahler/issues/2362) | 2026-12-24T22:26:01Z | mock-hides-interface | Mock snapshots and non-mutating verifiers never checked the shipped tree. | Mutating verifier in `tests/test_verify_fallback.py` | Yes | #2423 |
| [#2368](https://github.com/mkny13/mahler/issues/2368) | 2026-12-24T12:48:33Z | failure-path-unexercised | Spend helpers did not distinguish early return from success. | Unusable login ping in `tests/test_codex_quota.py`, `tests/test_claude_quota.py` | Yes | #2427 |
| [#2369](https://github.com/mkny13/mahler/issues/2369) | 2026-12-24T16:11:51Z | analysis-unknown | unknown | unknown | unknown | #2434 |
| [#2370](https://github.com/mkny13/mahler/issues/2370) | 2026-12-23T12:28:09Z | state-transition-gap | No test combined fresh low org spend with higher exposure. | Exposure snapshot in `tests/test_api_credits.py` | Yes | #2386 |
| [#2371](https://github.com/mkny13/mahler/issues/2371) | 2026-12-23T21:41:43Z | state-transition-gap | Validation did not cross-check enabled models against prices. | Load-level unpriced model cases in `tests/test_api_credits.py` | Yes | #2408 |
| [#2372](https://github.com/mkny13/mahler/issues/2372) | 2026-12-24T17:33:33Z | sibling-path-missed | OAuth throttle state was not mirrored to quota peers. | Peer throttle and second refresh in `tests/test_routing.py` | Yes | #2443 |
| [#2373](https://github.com/mkny13/mahler/issues/2373) | 2026-12-25T13:41:44Z | sibling-path-missed | Preferred-reviewer and recovery paths copied gates but omitted gh-read. | Three routing paths and preference wait in `tests/test_router.py`, `tests/test_ship.py` | Yes | #2428 |
| [#2376](https://github.com/mkny13/mahler/issues/2376) | 2026-12-23T11:54:33Z | analysis-unknown | unknown | unknown | unknown | #2385 |
| [#2377](https://github.com/mkny13/mahler/issues/2377) | 2026-12-24T02:12:38Z | state-transition-gap | Tests omitted intersecting holds, missing enabled flags and custom staleness. | Usage, enabled and burst cases in `tests/test_router.py`, `tests/test_routing.py` | Yes | #2413 |
| [#2438](https://github.com/mkny13/mahler/issues/2438) | 2026-12-27T16:19:53Z | state-transition-gap | Build and fix endings never tested another role's STATUS verb. | READY with evidence, work and no work in `tests/test_finalize.py` | Yes | #2505 |
| [#2441](https://github.com/mkny13/mahler/issues/2441) | 2026-12-25T13:03:50Z | sibling-path-missed | Draft handling omitted no-status, quota and no-change paths. | Endings in `tests/test_finalize.py`, hold in `tests/test_no_change.py`; replay instruction in `tests/test_recipes.py` | Partial: replay instruction test absent | #2420 |
| [#2444](https://github.com/mkny13/mahler/issues/2444) | 2026-12-25T21:03:01Z | failure-path-unexercised | Staged-handoff tests omitted moved-base launch failure and late janitor. | Seven staged recovery cases in `tests/test_finalize.py`, `tests/test_runner.py`, `tests/test_janitor.py` | Yes | #2422 |
| [#2449](https://github.com/mkny13/mahler/issues/2449) | 2026-12-26T10:58:34Z | state-transition-gap | Tests omitted rejected PR to fresh rebuild to ship. | Fresh rebuild in `tests/test_ship.py` | Yes | #2482 |
| [#2454](https://github.com/mkny13/mahler/issues/2454) | 2026-12-26T16:56:52Z | sibling-path-missed | Manual ship bypassed autonomous parent-evidence capture. | Manual evidence and application in `tests/test_cli_ship.py`, `tests/test_close_parents.py` | Yes | #2489 |
| [#2458](https://github.com/mkny13/mahler/issues/2458) | 2026-12-26T19:47:48Z | free-text-recognition | Agent-step tests did not check closing-keyword variants in PR bodies. | Keyword neutralization in `tests/test_finalize.py` | Yes | #2492 |
| [#2468](https://github.com/mkny13/mahler/issues/2468) | 2026-12-26T22:38:10Z | sibling-path-missed | Lease fencing covered finalization but missed prepare after catch-up. | Takeover during catch-up in `tests/test_runner.py` | Yes | #2493, #2494 |
| [#2485](https://github.com/mkny13/mahler/issues/2485) | 2026-12-27T20:40:23Z | stuck-wait-or-cycle | Default-account tests missed an account-filtered empty plan-check route. | Route and tick fallback in `tests/test_router.py`, `tests/test_plan_check.py`, `tests/test_plan_check_flow.py` | Yes | #2508 |
| [#2486](https://github.com/mkny13/mahler/issues/2486) | 2026-12-27T19:38:54Z | stuck-wait-or-cycle | BLOCKED condition tests omitted timestamps and their wake-up. | Stated-time finalization and recheck in `tests/test_finalize.py`, `tests/test_waits.py` | Yes | #2507 |
| [#2502](https://github.com/mkny13/mahler/issues/2502) | 2026-12-27T14:53:26Z | no-progress-loop | Workspace spend-limit wording and repeated zero-work quota were untested. | Limit, hold and retries in `tests/test_api_credits.py`, `tests/test_holds.py`, `tests/test_router.py`, `tests/test_finalize.py` | Yes | #2504 |
| [#2525](https://github.com/mkny13/mahler/issues/2525) | 2026-12-28T15:56:46Z | state-transition-gap | No-change refusal and claim recipe rejected truthful unmet criteria. | Corrected same-base claim and follow-up lifecycle in `tests/test_no_change.py`, `tests/test_review.py` | Yes | #2535 |
| [#2532](https://github.com/mkny13/mahler/issues/2532) | 2026-12-28T19:19:41Z | failure-path-unexercised | Dead-run tests never injected a worktree-reaping exception. | Both cleanup failure paths in `tests/test_watchdog.py` | Yes | #2538 |
| [#2560](https://github.com/mkny13/mahler/issues/2560) | 2026-12-29T16:18:50Z | upstream-drift | Warm-up hard-coded a retired model and hid CLI failure details. | Catalog fallback and failure in `tests/test_warmup.py` | Yes | #2563 |
| [#2561](https://github.com/mkny13/mahler/issues/2561) | 2026-12-29T14:15:56Z | free-text-recognition | External-outage matching required identical wording or issue text. | Outage variants and retry in `tests/test_finalize.py`, `tests/test_waits.py` | Yes | #2562 |
| [#2566](https://github.com/mkny13/mahler/issues/2566) | 2026-12-30T15:48:51Z | free-text-recognition | Blocker regex recognized only four phrases before issue references. | Open-issue and negative cases in `tests/test_ci_blockers.py`, `tests/test_finalize.py` | Yes | #2569 |
| [#2572](https://github.com/mkny13/mahler/issues/2572) | 2026-12-30T18:57:22Z | free-text-recognition | The preceding fix omitted “blocked due to”. | Reference variants in `tests/test_ci_blockers.py` | Yes | #2574 |

The #2441 replayed-prompt instruction assertion named in the body is absent:
the removed wording test is visible in local history. A separate
`tests/test_issue_drafts.py` test checks that filed links reach resumed roles,
but does not assert that particular replayed instruction. This is a missing named
check, not evidence that the underlying handoff is broken.

## Classes

These are deliberately conservative: a collection of finite examples is not a
class gate for future, previously unwritten code. No class below has a demonstrated
class-wide gate. A candidate is a proposal, not an existing check.

| Class | Bugs | Checks in place | Status |
|---|---|---|---|
| `state-transition-gap` | #1831, #1873, #1971, #1972, #1995, #2045, #2113, #2196, #2361, #2370, #2371, #2377, #2438, #2449, #2525 | Scenario transitions in `tests/test_finalize.py`, `tests/test_api_credits.py`, `tests/test_ship.py` and the row paths | scenario-only |
| `free-text-recognition` | #1832, #1920, #1957, #2016, #2224, #2458, #2561, #2566, #2572 | Finite prose and structured-event fixtures in `tests/test_verify_fallback.py`, `tests/test_finalize.py`, `tests/test_ci_blockers.py` | scenario-only |
| `upstream-drift` | #1872, #1923, #2560 | Simulated catalogs and rejection cases in `tests/test_model_availability.py`, `tests/test_platform_audit.py`, `tests/test_warmup.py` | scenario-only |
| `mock-hides-interface` | #1935, #2362 | Finalizer-to-digest and real temporary Git cases in `tests/test_digest.py`, `tests/test_verify_fallback.py` | scenario-only |
| `sibling-path-missed` | #1961, #2056, #2350, #2372, #2373, #2441, #2454, #2468 | Named route, draft, lease and handoff scenarios in the row paths; #2441 replay assertion absent | scenario-only |
| `no-progress-loop` | #1891, #1976, #2502 | Replan caps, verify wait and quota fixtures in `tests/test_finalize.py`, `tests/test_verify_fallback.py`, `tests/test_api_credits.py` | scenario-only |
| `stuck-wait-or-cycle` | #2296, #2485, #2486 | Wait and route fixtures in `tests/test_waits.py`, `tests/test_plan_check_flow.py` | scenario-only |
| `failure-path-unexercised` | #2054, #2323, #2368, #2444, #2532 | Auth, push, spend, handoff and cleanup fault cases in the row paths | scenario-only |
| `analysis-unknown` | #2369, #2376 | Both bodies omit the requested sections; tests elsewhere cannot establish the historical escape cause. | unknown |

## Candidate checks

Each proposal is one mechanical check, to be considered by the synthesis child;
it is not claimed to exist or to prove arbitrary future changes correct.

| Class | Candidate and placement | Bugs most directly addressed |
|---|---|---|
| `state-transition-gap` | Parameterized state-machine contract suite in `tests/`, with adapters and independent expected outcomes for endings, credit, scoring/console, routing and recovery; matrix below. | #1831, #1873, #1971, #1995, #2045, #2113, #2196, #2361, #2370, #2377, #2438, #2449, #2525 |
| `free-text-recognition` | Parameterized semantic corpus of incident reports, paraphrases and negative controls across finalization and blocker parsing in `tests/test_finalize.py`. | #1832, #1957, #2016, #2224, #2561, #2566, #2572 |
| `upstream-drift` | Catalog contract check comparing every enabled AGY selection, including warm-up, to a freshly supplied nonempty catalog in `tests/test_platform_audit.py`. | #1872, #1923, #2560 |
| `mock-hides-interface` | Integration contract journey using actual producer output and a real temporary Git snapshot instead of synthetic boundary values in `tests/test_finalize.py`. | #1935, #2362 |
| `sibling-path-missed` | Parameterized parity contract suite in `tests/`, covering route, lease, draft, quota and manual-ship entry points; matrix below. | #1961, #2056, #2350, #2372, #2373, #2441, #2454, #2468 |
| `no-progress-loop` | Multi-tick lifecycle test requiring a bounded retry, escalation or durable wait for repeated unchanged outcomes in `tests/test_finalize.py`. | #1891, #1976, #2502 |
| `stuck-wait-or-cycle` | Multi-tick reachability test for every registered wait cause and unavailable route, including wake or explicit durable hold, in `tests/test_waits.py`. | #2296, #2485, #2486 |
| `failure-path-unexercised` | Fault-injection lifecycle matrix at external operation boundaries, asserting retained work and eventual retry in `tests/test_finalize.py`. | #2323, #2368, #2444, #2532 |

The state-machine suite is one parameterized check, not an assumption that all
states share one oracle. Its adapters would drive these inputs and assert:

- #1831, #1873, #1995, #2113, #2196, #2438: delivered versus unsolicited
  yields, sort auth failure, multiple result messages, long status lines,
  zero-turn prompts and role-specific READY endings produce the correct outcome,
  evidence and follow-up.
- #1971: repeated runs, never-started runs and sort bounces produce distinct-item
  scores and the corresponding console rows.
- #2045, #2370: settled unpriced reservations count as spend, and headroom
  retains the safety margin when local exposure exceeds the org reading.
- #2361, #2449, #2525: staged and working versions survive handoff; a fresh
  rebuild drops the rejected PR's agent steps; a corrected no-change claim
  accepts truthful unmet criteria and files the follow-up once.
- #2377: intersecting holds, enabled defaults and staleness yield the expected
  routing eligibility and usage. The suite needs an explicit reference outcome
  for each case; generating permutations alone would not detect these errors.

The parity suite would compare the applicable shared rule, not require identical
outputs from unlike operations. Its rows would assert:

- #1961, #2373: diagnose, pick, preference and recovery apply the same applicable
  account and GitHub-read eligibility rules.
- #2056, #2468: each lease command leaves the run's own lease untouched and
  refuses other items; prepare after catch-up, like finalization, fences stale
  lease holders before recording work.
- #2350, #2441: build and fix hand off drafts like review follow-ups, including
  no-status and quota endings; a failed no-change review also waits without
  charging an attempt while filing is pending.
- #2372: a usage read throttles all platforms sharing the OAuth login.
- #2454: manual and autonomous ship capture equivalent parent evidence.

These are proposed suites with multiple domain-specific fixtures and oracles;
neither an automatic enumeration of entry points nor existing scenario tests
alone establishes that a future change will be caught.
