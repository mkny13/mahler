The most serious problems are that Mahler can lose part of a stopped run's work, can approve a different version of the work from the one it ships, can treat an issue you closed as "not planned" as if it had been built, and trusts some things strangers can post on a public project.
Nothing found mixes your work and personal accounts or runs up a bill, but a free usage-reset credit can expire without Mahler telling you.
The design record has become too complicated, mostly because old text is rarely removed, and much of the clean-up needs no change in how Mahler behaves.
A few choices are yours to make; they are listed at the end with a recommendation for each.

## Ranked findings

This combines `2304-lifecycle-sync.md` (lifecycle), `2304-routing-quota.md` (routing), `2304-execution-finalize.md` (execution) and `2304-console.md` (console), all dated 2026-12-22. Findings are ranked by consequence, and reproduced findings come before reasoned ones in each group. File and line numbers are as each area audit recorded them; some have since shifted.

Checked again for this summary, because code landed after some area audits:

- execution-finalize-1 and -2 still reproduce, after #2323 and #2353 landed.
- routing-quota-4 is mostly fixed. #2339 moved the default planning model to a priced one; only the missing load-time check remains.

| Rank | ID (merged IDs) | Evidence | Consequence | Source | Draft |
|---|---|---|---|---|---|
| | **Money or wrong account** | | | | |
| 1 | routing-quota-2 | reproduced | A banked reset credit that Mahler cannot spend expires with no notice to you. | routing | S08 |
| 2 | routing-quota-3 | reproduced | The API-credits pool can be planned into its $10 safety margin when Anthropic's cost figure lags (worst case a failed request, not a charge). | routing | S10 |
| 3 | console-5 | reasoned; validator confirmed | A live console sentence that names an issue number is paid for, then thrown away. | console | S14 |
| | **Lost or corrupted work or state** | | | | |
| 4 | execution-finalize-1 | reproduced | Work that was staged but not in the working copy is deleted with a stopped run's worktree. | execution | S01 |
| 5 | execution-finalize-2 | reproduced | The fallback check can pass on a changed copy, and the unchecked saved version goes on to shipping. | execution | S02 |
| 6 | lifecycle-sync-10 | lookup reproduced; adoption reasoned | A stranger's pull request with the same branch name can be taken as Mahler's own. | lifecycle | filed #2354 |
| 7 | lifecycle-sync-2 (lifecycle-sync-2b) | reproduced | An issue closed as "not planned" counts as built: waiting issues start, and an open PR is left with no owner. | lifecycle | S03 |
| 8 | lifecycle-sync-11 | reproduced | Any commenter can mark a shipment as verified. | lifecycle | filed #2355 |
| 9 | lifecycle-sync-12 | reproduced | A stranger's hidden marker can suppress or overwrite Mahler's notes, or stand in for its tracking issue. | lifecycle | filed #2356 |
| 10 | console-6 (console-D1, the drain design) | reproduced | A slow GitHub call locks out every other writer, and a crash can post an issue or comment twice. | console | S07 |
| 11 | lifecycle-sync-5 | reproduced | A late heartbeat revives an expired claim, so more work can hold slots than the limit allows. | lifecycle | S06 |
| 12 | console-2 | reproduced | Unchecked attachment text can inject a link into an issue that agents read (only reachable from your own network). | console | S14 |
| 13 | lifecycle-sync-4 | reasoned | A "blocked by" link to another repo is read as a local issue number, so work waits wrongly or starts early. | lifecycle | S05 |
| 14 | lifecycle-sync-3 | reasoned | Closing an issue can go unnoticed, so Mahler may still sort or build it. | lifecycle | S05 |
| | **Stuck pipeline** | | | | |
| 15 | lifecycle-sync-1 (lifecycle-sync-7) | reproduced | A sort occupies a project's build slot, and a build blocks the next sort. | lifecycle | S04 |
| 16 | routing-quota-6 (routing-quota-9) | gate gap reproduced; stall reasoned | A review can wait for a platform that is never allowed to do it. | routing | S13 |
| 17 | routing-quota-4 | reproduced (remainder only) | Settings accept a credits model with no price, then refuse the work only when it comes up. | routing | S11 |
| | **Wrong information shown to you** | | | | |
| 18 | console-1 | reproduced | One unusual log line breaks the whole Running view. | console | S15 |
| 19 | console-10 | reproduced | The "check for a permission dialog" warning is hidden for platforms that share a pool. | console | S16 |
| 20 | console-3 | reproduced | A bad value can keep the "N new" marker cleared for all future events. | console | S14 |
| 21 | console-4 | reproduced | Bad input to "cut release" gives a server error, or queues notes that are not text. | console | S14 |
| 22 | routing-quota-8 | reproduced | The console and docs describe an end-of-cycle credits "burst" that raises nothing. | routing | S21 |
| 23 | routing-quota-7 | reasoned | A signed-out login can be shown as over quota. | routing | S17 |
| | **Waste and maintainability** | | | | |
| 24 | routing-quota-1 | reproduced | A failing reset spend is retried every minute after the first half hour (no double spend). | routing | S09 |
| 25 | routing-quota-5 | reproduced | One Claude login has its usage read once per platform name. | routing | S12 |
| 26 | console-7 | reasoned | A product command imports the test suite. | console | S19 |
| 27 | console-8 | reasoned | The run-log page reads the log twice and reloads settings each time. | console | S15 |
| 28 | lifecycle-sync-8 (lifecycle-sync-9, routing-quota-12, execution-finalize-3, execution-finalize-4, console-D1, the dead CSS) | searched | Unused functions, aliases and styles. These are grouped as one kind of clean-up, not one root cause. | all four | S18 |
| 29 | routing-quota-10 | searched | Tests exercise a gateway launch path that production never uses. | routing | S18 |
| 30 | lifecycle-sync-6 | reasoned | Three dependency-loop detectors act differently; one marks an item "needs you". | lifecycle | S20 |
| 31 | routing-quota-11 | reasoned; no failing input today | Helpers disagree on defaults and freshness limits. | routing | S17 |

No action: console-9 was assessed in the console audit and is not a defect. The console audit uses the ID console-D1 twice (drain design and dead CSS); both are listed above. The execution audit's design notes reuse its finding IDs 1 and 2.

## Design simplification

**Verdict: yes, `DESIGN.md` is too complicated.** It has 3,608 lines and 53 decision headings, and D11 alone runs to about 485 lines. At 289 KB it is over the 256 KB that one Claude Code file read allows, although every agent is told to read it before changing behaviour. The preamble says to delete replaced text or move it to a History subsection, but replaced and repeated text often stays beside the current rule. Dated investigations and implementation detail also sit among the rules.

Rows marked **text only** change no behaviour. Rows marked **owner** need your decision first. Docs-versus-code drift is left to #2289.

| # | Candidate | Decisions | Simpler single rule | What would be lost |
|---|---|---|---|---|
| 1 | Merge a paragraph repeated word for word four times (878 characters each). Text only. | D23, D26, D33, D41 (D8 carries the status line) | D41 states "eligible API credits go before Claude subscriptions"; the others link to it. | Nothing. |
| 2 | Drop "schema only, not run yet" post-merge text now that a runner exists (#745, #747). Text only. | D11 (#617, #744, #745, #747) | One post-merge rule that describes the runner and its failure handling. | The build sequence, which git history keeps. |
| 3 | Merge the review-ending rules, and fix D18's "(Rule 6)", which points to no labelled rule. Text only. | D11 (#499, #678, #679, #713, #715, #895), D18, Decision 2132 | Only realistic blocking findings block; after N rounds, scope blockers proven narrow become follow-ups; a review that still will not converge gets one rebuild, then asks you. | Text only: nothing. Simplifying the demotion evidence itself would be a behaviour change and is not proposed here. |
| 4 | Merge model-routing rules. Drop D8's written build order and both tier lists, which disagree (`agy-gemini` is tier 2 in D8 and 3 in D21). Text only. | D8, D21, D33 | The cheapest variant that reliably does the job at that size (D33); order and tiers live in settings. D21 keeps only its planning-quality rules. | The written fallback order and tier list; settings become the record. |
| 5 | State capacity once. | D6, D8 (tier budgets), D19, D24, D25, D61 | A run starts only when the host, project, login and tier limits all have room; project slots are counted from live claims, and sorts take none. | Nothing intended. Rank 15 shows the cost of counting in more than one way. |
| 6 | Move platform investigations out of D8; Hermes is written up twice. Text only. | D8 | D8 keeps the routing rule and a one-line verdict per rejected platform, with a link to the evidence file. | Evidence is one click further away. |
| 7 | Move the three "keep every default unchanged" records (#469, #517, #559). Text only. | D20 | D20 states when passes run; dated results go to `docs/audits/`. | Nothing. |
| 8 | Merge "when does Mahler stop and ask you". D13 still lists "three failed attempts", which D18 and D52 have qualified. Text only. | D13, D18, D52 | One list in D52 names every route to "needs you" (owner categories, a wait past its limit, a review that fails a rebuild); everything else waits and retries. D13 links to it. | The shorter original list. |
| 9 | State the end of manual UAT once. Text only. | D10, D14, D27 | D10 states it; D14 and D27 keep a status line and delete the replaced text. | The older reasoning, unless kept under History. |
| 10 | Reduce D9, much of which D18 replaced. Text only. | D9, D18 | D9 keeps the handoff-note format; D18 says who ships. | Nothing current. |
| 11 | Merge the two merge-completion rules. Text only. | D19, D28 | A change stays in flight until GitHub confirms the merge. | Nothing. |
| 12 | Merge the two desktop-gate rules. Text only. | D40, D50 | One gate: idle, session open, desktop lock held. The D50 options study moves to `docs/`. | The options comparison is one click further away. |
| 13 | Gather GitHub identity and accounts. D14 carries five status lines. Text only. | D14, D25, D26, D47 | D47 is the one rule for agent GitHub access; D25 and D26 form one rule for compute accounts. | The history of how identity changed. |
| 14 | Group the "use quota before it expires" rules. Text only. | D23, D34, D35 | One decision with three cases: window burst, window warm-up and banked resets. | Separate headings, which other docs cite; keep the old numbers as stubs. |
| 15 | Move parent-completion rules out of the locking decision. Text only. | D6, D10, D21 | One "when a goal closes" rule beside D21; D6 covers only claims. | Nothing. |
| 16 | Move data formats, checklists and screen detail to reference docs. Text only. | D27, D29, D31, D39 | A decision states the rule and why; formats and screens live in `docs/`. | Design and detail no longer read in one place. |
| 17 | Move early history. Text only. | D1, D2, D3, D5, "What existed at design time" | One History appendix; D5 becomes a link to `ARCHITECTURE.md`. | Nothing. |
| 18 | Stop listing unbuilt safety work as rules (restore drills, staging seeding, backup receipts). D12's own note says they are not shipped. **Owner.** | D12, D16 | D12 and D16 state what protects data today; the targets move to `ROADMAP.md`. | The rules would no longer read as promises. |
| 19 | Drop or keep the Claude peak window. D22 says its original reason may be gone. **Owner.** | D22 | Drop it; the normal headroom lines still apply. | Daytime headroom kept for your own Claude use. |
| 20 | Decide the learned warm-up time, which only reports. D36 asked for a decision after a month of data. **Owner.** | D34, D36 | Either use the learned time or remove the report. | Removing it loses the data view; using it lets schedules move by themselves. |
| 21 | Drop the API-credits burst (rank 22). **Owner.** | D23, D41 | The pool is the allowance, capped by what the organisation has left. | The stated intention to spend beyond an allowance near the end of a cycle. |

## Issues to file

All 22 drafts were filed on 2026-12-23 and are linked below. Each draft stands alone. Line numbers are as audited, and each area report holds the full reproduction.

Do not file again: lifecycle-sync-10 (#2354), lifecycle-sync-11 (#2355), lifecycle-sync-12 (#2356), #2322 (ending a claim always makes the item `ready`) and #2323 (fixed by #2341).

Priority follows the ranked table. S03, S20 and S21 depend on an owner answer (see Owner recommendations). S22 is the only draft about the design record.

### S01: Preserve both staged and working versions on handoff

**Filed:** #2361

- **Type and size:** `type:bug`, `size:m`
- **Findings:** execution-finalize-1
- **Evidence:** `runner.snapshot` (`runner.py:1768-1794`) builds a temporary index from `HEAD` plus `git add -A`, ignoring the real index. Stage a change, restore the working file to HEAD, and `snapshot` returns `None`; the worktree of a BLOCKED, quota-stopped or yielded run can then be removed with its index (`finalize.py:1529-1604`). Reproduced, and still reproduces after #2323 and #2353. This is not #2323: no push fails.
- **Fix:** Keep the index version and the working version in recoverable handoff data when they differ, without changing the source index or losing suppressed lessons. Keep the worktree whenever preservation cannot be proved.
- **Acceptance check:** Isolated Git tests stage one version, leave another in the worktree, finalize a non-DONE run and recover both after cleanup. Cover staged-only, suppressed-lesson and preservation-failure cases.

### S02: Bind fallback verification to the snapshot being shipped

**Filed:** #2362

- **Type and size:** `type:bug`, `size:m`
- **Findings:** execution-finalize-2
- **Evidence:** `finalize.py:1855-1863` saves the snapshot, then `finalize.py:2157-2192` runs verify in the original worktree and treats success as confirming the saved ref. A verify command that rewrites a tracked file before checking it passes while the saved ref still holds the bad file, and `finalize.py:2212-2224` advances that ref to shipping. Reproduced (`verified: fixed saved: broken`), and still reproduces after #2323 and #2353.
- **Fix:** Verify an isolated checkout of the exact saved SHA, and do not report green if tracked files change during verification. Keep the timeout, cleanup and epoch fencing.
- **Acceptance check:** A verifier that edits a tracked file before passing does not promote the snapshot. A non-mutating green verifier promotes the exact saved SHA. A failed verifier or lost lease promotes nothing.

### S03: An issue closed as "not planned" must not release its dependents

**Filed:** #2363

- **Type and size:** `type:bug`, `size:m`
- **Findings:** lifecycle-sync-2, lifecycle-sync-2b
- **Evidence:** `sync.py:719-749` marks any closed issue without a merged PR `done`; `gh.issue_state` (`gh.py:426`) reads no `stateReason`; `tick._candidates` treats `done` as satisfying a dependency. D4 says a build waits until its target is merged. Reproduced: closing #1 makes #2, which depends on it, buildable. `sync.py:2006` already handles `not_planned` for parents only.
- **Fix:** Read `stateReason` with the closed check. For not-planned or duplicate, record it on the item, do not count it as satisfying a dependency, hold the dependents visibly and send one ping naming them. Report any open PR still linked to the closed issue. Do not add a new ledger state. If the owner has answered Owner recommendation 1 differently, follow that answer.
- **Acceptance check:** A sync test with a not-planned close leaves the dependent held with a visible reason; a completed close still releases it.

### S04: Sorts must not use a project's build slot

**Filed:** #2364

- **Type and size:** `type:bug`, `size:m`
- **Findings:** lifecycle-sync-1, lifecycle-sync-7
- **Evidence:** `tick._init_schedule_state` counts every active run, sorts included, in `in_project`, and `_check_eligible` refuses candidates at `max_parallel`. D19 and `Ledger.claim` say sorts take no slot. Reproduced with `max_parallel=1`: a live sort blocks a ready build, and a running build blocks the next sort.
- **Fix:** Count project slots from live `capacity=1` leases (what `claim` enforces, D24), or at least exclude sorts, in both the first count and `_account_start`. Keep the `verifying` gate.
- **Acceptance check:** New `tests/test_schedule.py` cases for a live sort with a planned build, and the reverse, fail before and pass after. Existing capacity tests pass.

### S05: Notice closed issues on a 304 probe, and keep cross-repo blockers qualified

**Filed:** #2365

- **Type and size:** `type:bug`, `size:s`
- **Findings:** lifecycle-sync-3, lifecycle-sync-4 (both reasoned from reading; confirm first)
- **Evidence:** `gh.issues_changed` (`gh.py:410`) probes `issues?state=open&sort=updated&per_page=1`, so closing any issue but the newest leaves the ETag unchanged and `sync.py:719` is skipped. `gh.py:1677-1684` keeps only the number of each `blockedBy` node, so `other/repo#12` becomes local `#12`.
- **Fix:** Probe with `state=all` and update the docstring and `tests/test_etag.py`. Keep the repository of each blocker and emit qualified dependencies for other repositories; check the field names against a real `gh issue list --json blockedBy` first.
- **Acceptance check:** A probe test shows the ETag changing after a close that was not at the top. A cross-repo blocker fixture stays blocking until that target merges.

### S06: Heartbeat and renewal must respect expiry and capacity

**Filed:** #2366

- **Type and size:** `type:bug`, `size:s`
- **Findings:** lifecycle-sync-5
- **Evidence:** `Ledger.heartbeat` (`ledger.py:2045-2051`) matches holder and epoch only. Reproduced: A expires, B claims, A's heartbeat revives its lease, leaving two live claims at `max_parallel=1`. Renewal also skips the capacity check when `capacity` goes from 0 to 1.
- **Fix:** Require `expires_at > now` in `heartbeat`. Have `tick.expire` re-claim interactive leases that have fresh presence (`tick.py:359`). Re-check capacity when renewal raises `capacity`. Apply the same rule to the remote relay.
- **Acceptance check:** `tests/test_ledger.py` gains the expired-heartbeat and renewal-capacity cases; existing lease and handoff tests pass.

### S07: Do not hold the ledger write lock while the outbox talks to GitHub

**Filed:** #2367

- **Type and size:** `type:bug`, `size:m`
- **Findings:** console-6, console-D1 (drain design)
- **Evidence:** `outbox.drain` (`console/outbox.py:303-312`) runs each handler inside `led._tx()`. Reproduced: a second writer gets `database is locked` during a slow `gh` call. A crash after the GitHub call but before the row is finished re-runs `capture`, `answer` or `cut_release` and duplicates the result.
- **Fix:** Mark the row `sending` in a short transaction (Undo then refuses), call the handler outside any transaction, then record the result in a second short one. Resolve a row left `sending` by a crash as failed with "check GitHub", or retry it only for handlers protected by a marker.
- **Acceptance check:** A second connection can write while a handler waits; Undo during a send reports it is already sent; a simulated crash leaves a row the next drain resolves. Extend `tests/test_ledger.py` for the new status.

### S08: Ping when a banked reset rule fires but the credit cannot be spent

**Filed:** #2368

- **Type and size:** `type:bug`, `size:s`
- **Findings:** routing-quota-2
- **Evidence:** `resets.py:324-328` sends the expiring-credit ping only when neither spend rule fires. When a rule fires but the spend returns early (signed out, no dated credit, unusable grant, outcome other than `reset`), nothing is sent. Reproduced: week at 70%, login unusable, 0 pings.
- **Fix:** Have the spend helpers report whether they spent; if not, and the credit is inside the expiry window, call `_ping_expiring` (the existing flag keeps it to one). Amend D35's "rule not fired" wording in the same PR.
- **Acceptance check:** Codex and Claude tests with a credit expiring in 24 hours and an unusable login give exactly one ping over 3 ticks.

### S09: Honour the 30-minute back-off for a failing Codex reset spend

**Filed:** #2369

- **Type and size:** `type:bug`, `size:s`
- **Findings:** routing-quota-1
- **Evidence:** `resets.py:142-165` writes `reset:attempt:<account>` only when the credit id changes, so its time never moves. Reproduced: 151 consume calls in 180 one-minute ticks. D35 says the same credit is not retried for 30 minutes.
- **Fix:** After an unsuccessful consume, rewrite the stored attempt with the current time and outcome, keeping the idempotency key, as the Claude path does (`resets.py:252-256`).
- **Acceptance check:** A test in `CodexResetSpendTests` over 90 simulated minutes makes at most 3 consume calls, all with one key.

### S10: Keep the API-credits safety margin when the org cost reading lags

**Filed:** #2370

- **Type and size:** `type:bug`, `size:s`
- **Findings:** routing-quota-3
- **Evidence:** `api_credits.py:602-612` subtracts the margin only from the pool term, using the org reading when present. Reproduced: pool 300, margin 10, exposure 295, org 0 gives `remaining 5.0, ok`; with no reading it gives `-5.0, hard`.
- **Fix:** `remaining = min(allowance - mahler, pool_usd - margin - max(org or 0, mahler))`.
- **Acceptance check:** A snapshot test with those figures expects `hard`; existing gateway ceiling tests pass.

### S11: Reject an allowed but unpriced credits model when settings load

**Filed:** #2371

- **Type and size:** `type:bug`, `size:s`
- **Findings:** routing-quota-4 (the part left after #2339)
- **Evidence:** `claude-opus-5-5` is in `allowed_models` but not in `MODEL_PRICING`, and `api_credits.validate` accepts an enabled platform whose `plan_model` is that model. Reproduced. Plan and design runs are then refused one item at a time. The original report (the default planning model was unpriced) is fixed.
- **Fix:** `validate` raises when an enabled credits platform's `model` or `plan_model` has no complete price, counting configured overrides. Price `claude-opus-5-5` from Anthropic's published page or remove it from the default allowed list. Keep the daemon safe on a bad live config (D17).
- **Acceptance check:** Defaults with `claude-api` enabled validate; an unpriced model raises at load; a price override makes it pass.

### S12: Read Claude OAuth usage once per login

**Filed:** #2372

- **Type and size:** `type:bug`, `size:s`
- **Findings:** routing-quota-5
- **Evidence:** `usage.py:120-123` and `:483-484` record `probe:oauth:<name>` only for the triggering platform, so each name sharing a login reads again. Reproduced: 2 reads per refresh with default settings, where 1 is enough.
- **Fix:** Write the throttle key for every `quota_peers` entry, as the Codex and Kiro paths do.
- **Acceptance check:** `test_refresh_usage_mirrors_oauth_to_claude_and_opus` asserts one read per login per 5 minutes.

### S13: Apply the `needs:gh-read` gate to preferred-reviewer and recovery checks

**Filed:** #2373

- **Type and size:** `type:bug`, `size:m`
- **Findings:** routing-quota-6, routing-quota-9
- **Evidence:** `router.preferred_for_project` (`router.py:1201-1213`), `capacity_recovery` and `stale_candidates` take no item, so they skip the gate `pick` applies. Reproduced: `pick` returns nothing while the preference check returns `claude`. The cause is four hand-copied lists of gates.
- **Fix:** Pass the item through those three functions and their callers (`review_gate.py:600`, `waits.py:182`, `review_fix.py:194`) and apply `_needs_github_read`. A larger alternative, one shared `eligibility()` function used by all four, would replace this narrow fix if the planner prefers it (`type:goal`, `size:l`); reason strings and their order must not change.
- **Acceptance check:** For a `needs:gh-read` item, the preference check returns nothing for a platform that cannot read GitHub, and recovery lists only platforms that can.

### S14: Validate console inputs, and keep issue numbers out of live sentences

**Filed:** #2374

- **Type and size:** `type:bug`, `size:s`
- **Findings:** console-2, console-3, console-4, console-5
- **Evidence:** `console/actions.py` copies `attachment` unchecked into the issue body (`capture`, `uat_fail`; reproduced link injection), accepts any future `digest_seen` id, returns 500 for `item_numbers=["x",5]` and stores non-text `notes`. `console/live_text.py:119-120` rejects `#`, but its facts contain `mahler#N`, so faithful answers are thrown away after a paid call.
- **Fix:** Accept `attachment` only in the upload route's filename form; refuse an `upto` above the newest event id; require a list of integers and length-limited text for `cut_release`; keep refs out of the prompt facts and tell the model not to write issue numbers. Leave the validator as it is.
- **Acceptance check:** One test for each input above, plus a prompt test showing no `#` in the facts.

### S15: A non-object run-log line must not break the Running view

**Filed:** #2375

- **Type and size:** `type:bug`, `size:s`
- **Findings:** console-1, console-8
- **Evidence:** `console/logtail.py:100-155` assumes each JSON line is an object; `42`, `null` or `[1,2]` raises out of `tail` and `live_status`, which `state.py:939` calls unguarded. Reproduced. Separately, `serve.py:193-194` reads and parses the log twice and reloads settings each time.
- **Fix:** Treat a non-object as a plain line and make `live_status` fall back safely. Pass the loaded settings in and derive status from the lines already parsed.
- **Acceptance check:** A log ending in those three lines builds console state and serves the log endpoint, with at most one `config.load`.

### S16: Show the silent-run warning for shared capability pools

**Filed:** #2376

- **Type and size:** `type:bug`, `size:s`
- **Findings:** console-10
- **Evidence:** `console/state.py:765-772` replaces a pool's platform name with a display name, and `_silent_runs` (`state.py:2307-2315`) queries `runs.platform` with it. Reproduced: two aliases in one quota group and a silent run give no `RUN SAT SILENT` banner.
- **Fix:** Search the pool's `members` and report the actual platform, once per pool.
- **Acceptance check:** A test with two suffixed aliases and a silent run on the non-display one shows exactly one banner; the single-platform test still passes.

### S17: Fix small routing and usage inconsistencies

**Filed:** #2377

- **Type and size:** `type:chore`, `size:s`
- **Findings:** routing-quota-7, routing-quota-11
- **Evidence:** `router.py:483-486` turns `blocked` or `no_credit` into `soft` while a model block is active, so a signed-out login shows as over quota. A missing `enabled` means off in `router.py` and on in `usage.py` and `resets.py`. `router.burst_status` hard-codes 15 minutes instead of `stale_minutes`. All reasoned from reading.
- **Fix:** Keep the original state unless it is `ok` or `stale`; add one `config.is_enabled` helper; use `stale_minutes`.
- **Acceptance check:** A signed-out login with a model block reports `blocked`; existing routing tests pass unchanged.

### S18: Remove unused code and the test-only gateway path

**Filed:** #2378

- **Type and size:** `type:chore`, `size:m`
- **Findings:** lifecycle-sync-8, lifecycle-sync-9, routing-quota-10, routing-quota-12, execution-finalize-3, execution-finalize-4, console-D1 (dead CSS)
- **Evidence:** No production caller for `GH.blocking_of`, `GH.ensure_area_label`, `Ledger.tick_health_records`, `burst_build_order`, `bursting`, `promote`, `DEFAULT_PRICING`, `shutdown_gateways`, `codex_models`, `_try_nudge`. Needless indirection: `signed_out_peers`, `GRANT_SOURCE_TEXT`, `_bounds`. `api_credits.gateway_for_run` has an in-process route that only a `:memory:` ledger reaches. Unused CSS selectors: `.cap-group`, `.capline`, `.dg`, `.dhead-overview`, `.drun`, `.prun`, `.runhead`, `.spark`, `.sproj`, `.sq`, `.sq-row`, `.tabv-now`, `.project-overview`, `.project-overview-links`.
- **Fix:** Search again, then delete or inline them. Move gateway tests to `Gateway` directly. Tests that exist only to exercise a deleted symbol may go with it; keep coverage of live behaviour, including retention now checked through `tick_health_records`.
- **Acceptance check:** Repository search outside `docs/` finds none of the removed names; the full suite passes.

### S19: Stop the console walkthrough importing the test suite

**Filed:** #2379

- **Type and size:** `type:chore`, `size:s`
- **Findings:** console-7
- **Evidence:** `console_walkthrough.py:9` imports `make_cfg` and `make_led` from `tests.test_serve`.
- **Fix:** Move the fixture builder to `mahler/console/fixture.py` and import it from both.
- **Acceptance check:** No `from tests` import remains under `mahler/`; the walkthrough tests pass.

### S20: Use one dependency-cycle detector

**Filed:** #2380

- **Type and size:** `type:chore`, `size:m`
- **Findings:** lifecycle-sync-6
- **Evidence:** `tick._detect_cycle` (`tick.py:405`), `sync.inspect_dependency_cycles` (`sync.py:178`) and `sync._reaches_in_depends_graph` (`sync.py:143`) walk the graph differently. The first writes `needs_you` from inside candidate collection and misses cycles through `inbox` items.
- **Fix:** Share one detector and hold its members visibly. Unless the owner answers otherwise (Owner recommendation 2), ping only and do not move an item to `needs_you`.
- **Acceptance check:** Cycle tests pass against the shared helper, including a cycle through an `inbox` item.

### S21: Remove the API-credits burst

**Filed:** #2393

File only if the owner agrees to Owner recommendation 3.

- **Type and size:** `type:chore`, `size:m`
- **Findings:** routing-quota-8
- **Evidence:** `api_credits.py:606-628` computes `burst` but never raises the spending line; only the console gauge and description change. With a fixed `allowance_usd` this contradicts the module's own description (reproduced: 1.0 remaining where the text promises 220).
- **Fix:** Remove the burst fields and text, and amend D23 and D41. Keep accepting and ignoring `burst_lead_hours`, so an existing live setting does not fail validation. Leave the spending arithmetic alone.
- **Acceptance check:** No burst wording or gauge remains for API credits; a settings file with the old key still loads; spending tests are unchanged.

### S22: Consolidate the design record

**Filed:** #2381

- **Type and size:** `type:goal`, `size:l`
- **Findings:** Design simplification rows 1-17
- **Evidence:** See the table above: `DESIGN.md` is 289 KB with a paragraph repeated four times, disagreeing tier lists and investigations inside decisions.
- **Fix:** Apply the text-only rows, keeping every decision ID as a heading or stub and following the preamble's History convention. Change no behaviour; raise anything that would. Rows 18-21 are excluded unless the owner has answered them.
- **Acceptance check:** Every existing decision ID still resolves, no rule changes meaning (checked by an independent review), and `DESIGN.md` is shorter; the PR says whether it now fits under 256 KB.

## Owner recommendations

1. **When an issue is closed as "not planned", hold the issues that were waiting on it, and tell you once.** This is recommended. You gain that nothing gets built on work that never happened. You lose some speed: a waiting issue sits until you edit its "Depends on" line.
2. **For a dependency loop, send a ping and stop moving an item to "needs you".** This is recommended, so that "needs you" holds only decisions. You lose a visible to-do for the loop; the items stay held in the queue.
3. **Remove the end-of-cycle API-credits burst, and treat your allowance as a firm cap.** This is recommended. You gain less to configure and no misleading gauge. You lose the written intention to use leftover free credits beyond an allowance you set, which does not happen today anyway. This reverses part of D41.
4. **Expect one extra notice when Mahler cannot spend a reset credit (S08).** No decision is needed. It costs one ping per credit and lets you spend it by hand.
5. **Claude's weekday-morning pause (D22).** Its original reason may be gone, but it still keeps daytime room for you. Keep it unless you find Mahler too slow in the mornings; dropping it would leave you less room in those hours.
6. **Learned warm-up times (D36).** You were to decide after a month of data. Read the report once: if the learned times look right, asking Mahler to use them means windows that better match your day, but schedules that move by themselves. Otherwise remove the report and keep fixed times.
7. **Safety work that is described but not built (D12, D16): monthly restore tests, test data copied from real data, a backup proof before risky releases.** Moving these to the roadmap makes the design record honest about what protects your data today. It does not add protection, and you lose the appearance that these are required. If you want the protection itself, ask for it to be built; that takes agent time and quota.

No decision is needed on the price of the credits planning model: #2339 replaced the unpriced default with a priced one.




