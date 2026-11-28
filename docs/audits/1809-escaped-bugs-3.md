# Escaped-bug evidence inventory, batch 3

Supports [#1809](https://github.com/mkny13/mahler/issues/1809) (work item [#1811](https://github.com/mkny13/mahler/issues/1811)). Review bounds: `2026-11-21T17:01:28Z < closedAt <= 2026-11-28T20:11:03.506194Z`. No gate-improvement issues were filed from this batch; cross-batch grouping belongs to the synthesis.

**Evidence limits.** Source issue bodies were read (including their `Escape cause` / `Check that now catches it` sections, quoted verbatim, truncated at 350 characters). Issue comments were **not** fetched (this run may not fetch raw comments), so analysis present only in comments is **unknown**, not absent. Fixing PRs were located by GitHub search for the source number in PR title/body. Cited tests marked "exists" were confirmed by grep on `origin/main`; those marked "cited in body" are the check the issue names and were not individually verified here. A stated check is not treated as coverage unless it exists; prose guidance is not coverage.

## Reproducible query

```sh
gh issue list -R mkny13/mahler --state closed --label type:bug --limit 1000 \
  --json number,url,closedAt > bugs.json
python3 - <<'PY'
import json
d = json.load(open('bugs.json'))
s = sorted((i['number'], i['closedAt']) for i in d
           if '2026-11-21T17:01:28Z' < i['closedAt'] <= '2026-11-28T20:11:03Z')
print(len(s)); [print(*x) for x in s]
PY
```

`gh issue list` excludes pull requests. The fractional bound `.506194` falls after the last whole-second timestamp in range, so whole-second comparison is equivalent. Result: 28 unique issues.

| # | URL | closedAt |
|---|---|---|
| 696 | https://github.com/mkny13/mahler/issues/696 | 2026-11-21T18:17:47Z |
| 1636 | https://github.com/mkny13/mahler/issues/1636 | 2026-11-21T18:17:47Z |
| 1644 | https://github.com/mkny13/mahler/issues/1644 | 2026-11-21T20:30:56Z |
| 1647 | https://github.com/mkny13/mahler/issues/1647 | 2026-11-21T23:11:20Z |
| 1656 | https://github.com/mkny13/mahler/issues/1656 | 2026-11-22T07:48:28Z |
| 1665 | https://github.com/mkny13/mahler/issues/1665 | 2026-11-22T15:40:39Z |
| 1666 | https://github.com/mkny13/mahler/issues/1666 | 2026-11-22T16:54:45Z |
| 1667 | https://github.com/mkny13/mahler/issues/1667 | 2026-11-22T13:46:36Z |
| 1668 | https://github.com/mkny13/mahler/issues/1668 | 2026-11-22T22:43:42Z |
| 1704 | https://github.com/mkny13/mahler/issues/1704 | 2026-11-23T18:04:04Z |
| 1711 | https://github.com/mkny13/mahler/issues/1711 | 2026-11-23T22:15:50Z |
| 1720 | https://github.com/mkny13/mahler/issues/1720 | 2026-11-24T00:36:31Z |
| 1724 | https://github.com/mkny13/mahler/issues/1724 | 2026-11-24T15:42:14Z |
| 1726 | https://github.com/mkny13/mahler/issues/1726 | 2026-11-25T14:20:26Z |
| 1731 | https://github.com/mkny13/mahler/issues/1731 | 2026-11-25T17:08:47Z |
| 1736 | https://github.com/mkny13/mahler/issues/1736 | 2026-11-25T19:47:28Z |
| 1752 | https://github.com/mkny13/mahler/issues/1752 | 2026-11-26T12:09:30Z |
| 1754 | https://github.com/mkny13/mahler/issues/1754 | 2026-11-26T17:01:54Z |
| 1755 | https://github.com/mkny13/mahler/issues/1755 | 2026-11-26T15:00:41Z |
| 1756 | https://github.com/mkny13/mahler/issues/1756 | 2026-11-26T18:05:31Z |
| 1772 | https://github.com/mkny13/mahler/issues/1772 | 2026-11-27T12:37:05Z |
| 1774 | https://github.com/mkny13/mahler/issues/1774 | 2026-11-27T15:57:17Z |
| 1775 | https://github.com/mkny13/mahler/issues/1775 | 2026-11-27T14:18:14Z |
| 1788 | https://github.com/mkny13/mahler/issues/1788 | 2026-11-28T05:21:26Z |
| 1789 | https://github.com/mkny13/mahler/issues/1789 | 2026-11-28T09:48:35Z |
| 1790 | https://github.com/mkny13/mahler/issues/1790 | 2026-11-28T06:47:46Z |
| 1804 | https://github.com/mkny13/mahler/issues/1804 | 2026-11-28T19:26:16Z |
| 1805 | https://github.com/mkny13/mahler/issues/1805 | 2026-11-28T16:46:48Z |

## Entries

### [#696](https://github.com/mkny13/mahler/issues/696) Test vibe stream parsing against real vibe output
- closedAt: 2026-11-21T18:17:47Z
- Fix: [#702](https://github.com/mkny13/mahler/pull/702) (ebb1a96)
- Escape cause (stated): unknown
- Check that now catches it (stated): unknown
- Provisional failure class: test gap: parser vs real tool output
- Mechanical-check evidence: unknown; body is an unfilled template, no stated analysis

### [#1636](https://github.com/mkny13/mahler/issues/1636) Linked-bug check reopened 33 long-done items for full rebuilds (bugs were already fixed and closed)
- closedAt: 2026-11-21T18:17:47Z
- Fix: [#1643](https://github.com/mkny13/mahler/pull/1643) (d516162)
- Escape cause (stated): `test_defect_inside_window_after_smoke_reopens_once` in `tests/test_sync_uat.py` originally asserted that any linked bug inside the 14-day window reopened the smoke-completed item to `ready`/p1. The test suite only tested a synthetic open bug created on day 3, and never tested: 1. Bugs that were already closed/fixed. 2. The fact that reopening the …
- Check that now catches it (stated): Unit tests in `tests/test_sync_uat.py`: 1. `test_closed_linked_bug_does_not_reopen_shipment`: assert a closed/done linked bug within the 14-day window does not reopen a completed shipment. 2. `test_open_linked_bug_does_not_rebuild_source_item`: assert an open linked bug does not transition a completed item back to `ready`. 3. `test_backlog_of_old_s…
- Provisional failure class: state-machine edge case (linked-bug reopen)
- Mechanical-check evidence: tests/test_sync_uat.py::test_closed_linked_bug_does_not_reopen_shipment (exists on main)

### [#1644](https://github.com/mkny13/mahler/issues/1644) Post-merge live fail: mahler#1638
- closedAt: 2026-11-21T20:30:56Z
- Fix: [#1648](https://github.com/mkny13/mahler/pull/1648) (0cc9390)
- Escape cause (stated): The existing gates missed this because: - The post-merge live check logic assumes the deployment is external and immediately verifiable. - For the mahler project, the "deployment" is the daemon itself, which updates on a different schedule (after green CI, at the end of a tick). - The test suite (`test_post_merge.py`) mocks `exact_live` to return s…
- Check that now catches it (stated): Add a test in `tests/test_post_merge.py` that: 1. Sets up a post-merge check for the mahler project with `live_strategy = "mahler"` 2. Sets `launch_ok` to an older SHA 3. Registers a merge SHA that is a descendant of `launch_ok` (not ancestor) 4. Runs `post_merge.advance` and verifies the check defers (stays in `live` phase with summary "awaiting d…
- Provisional failure class: post-merge live check vs daemon self-update timing
- Mechanical-check evidence: tests/test_post_merge.py (proposed in body; not individually verified)

### [#1647](https://github.com/mkny13/mahler/issues/1647) Review follow-up: mahler/backup.py:122 — The report's safe mocked reproduction confirms that when pg_dump or a
- closedAt: 2026-11-21T23:11:20Z
- Fix: [#1653](https://github.com/mkny13/mahler/pull/1653) (94e150d)
- Escape cause (stated): The existing gate (`test_failure_is_scrubbed`) only exercises a password embedded inside the connection URL on stderr; the URL-level regex redacts it. No test or code path covered a decoded password or username printed standalone by pg_dump or a wrapper, and stock pg_dump doesn't print credentials, so the gap was not surfaced in review run 15108.
- Check that now catches it (stated): A new unit test in `tests/test_backup.py` runs `backup_postgres` with a fake pg_dump that writes the decoded password (and username) to stderr standalone and asserts the `BackupError` message contains neither; this test fails against the current `_scrub` and passes after the fix. It runs in the standard `python3 -m unittest discover -s tests` CI st…
- Provisional failure class: secret scrubbing gap
- Mechanical-check evidence: tests/test_backup.py (test_failure_is_scrubbed exists; new standalone-credential test cited in body)

### [#1656](https://github.com/mkny13/mahler/issues/1656) Close runner marker descriptors when spawn setup fails
- closedAt: 2026-11-22T07:48:28Z
- Fix: [#1663](https://github.com/mkny13/mahler/pull/1663) (4135760)
- Escape cause (stated): Static inspection identifies an exception path before the cleanup try/finally. Existing strict checks detect leaks only on exercised paths; exact historical escape is unknown until the builder runs the new fault-injection cases.
- Check that now catches it (stated): Extend tests/test_runner.py with fchmod/fdopen/Popen failure cases using real temporary descriptors or close-tracking wrappers; assert closure deterministically rather than relying solely on garbage collection. Run the runner suite and strict runner.
- Provisional failure class: resource leak on error path
- Mechanical-check evidence: tests/test_runner.py fault-injection cases + tests/run_strict.py

### [#1665](https://github.com/mkny13/mahler/issues/1665) Sort escalation is recorded but ignored: escalated sort retries still route to free tier-0 sorters (groundwork
- closedAt: 2026-11-22T15:40:39Z
- Fix: [#1676](https://github.com/mkny13/mahler/pull/1676) (360c0b7)
- Escape cause (stated): Existing gates missed this bug because: - The escalation logic in `finalize.py` correctly records `esc_tier` after failed sort attempts (the event `escalated {tier_from: 0, tier_to: 3, ...}` was emitted). - The routing tier enforcement in `router.py` only covered `build`, `fix`, `review` roles — `sort` and `plan` were omitted. - The scheduler's `_r…
- Check that now catches it (stated): Add a new test `test_sort_escalation_respects_esc_tier` in `tests/test_escalation.py`: - Create an inbox item, fail it twice on a tier-1 platform (kilo), verify `esc_tier` escalates to 2. - On the third schedule pass, verify the sort routes to a tier-2+ platform (e.g., agy-claude), not back to kilo. - Run via `python3 -m unittest tests.test_escalat…
- Provisional failure class: routing policy not applied to a role
- Mechanical-check evidence: tests/test_escalation.py::test_sort_escalation_respects_esc_tier (exists)

### [#1666](https://github.com/mkny13/mahler/issues/1666) Dependency-age vetting wait backstops to needs-you days before the package is old enough (phish-in#842)
- closedAt: 2026-11-22T16:54:45Z
- Fix: [#1677](https://github.com/mkny13/mahler/pull/1677) (c01dee6)
- Escape cause (stated): The bug escaped because no gate covers this state transition. `tests/test_waits.py` only exercises the generic `github`/`ci_repo_wide` backstop path and the vetting wait's *failing-gate* path (`test_vetting_wait_persistent_failure_escalates_once_keeping_since`), which assumes the blocker is permanent. Nothing pins the interaction between a *time-li…
- Check that now catches it (stated): Add the 6-day-old-package test above to `tests/test_dependency_vetting.py` (age math and eligible-time computation) and to `tests/test_waits.py` / `tests/test_ship.py` (the wait wakes at the eligible time, does not escalate before then, and resumes when the gate passes). CI runs `python3 -m unittest discover -s tests`, `python3 tests/run_random.py`…
- Provisional failure class: wait/backstop state transition
- Mechanical-check evidence: tests/test_waits.py, tests/test_ship.py, tests/test_dependency_vetting.py (cited; existing test_vetting_wait_persistent_failure_escalates_once_keeping_since in test_ship.py)

### [#1667](https://github.com/mkny13/mahler/issues/1667) Parent mahler#740 blocked forever by owner-closed child #1038 despite two verify runs with merge evidence (reg
- closedAt: 2026-11-22T13:46:36Z
- Fix: [#1669](https://github.com/mkny13/mahler/pull/1669) (70279d3)
- Escape cause (stated): When mahler#1081 (commit 31c96109) expanded parent verification to investigate unmerged children ("Investigate closed unmerged children for supersession and record the successor and its merge evidence"), it changed `if free_text_only:` to `if verifiable:` to trigger verify runs when children closed without a PR. However, it only exempted `reasons.g…
- Check that now catches it (stated): New unit tests in `tests/test_close_parents.py` covering: 1. Parent with all boxes ticked and a child closed COMPLETED by the owner with an explanatory comment closes and completes (`parent -> done`). 2. Parent with all boxes ticked and a child closed COMPLETED without a PR where a verification run provides evidence citing merged PRs closes and com…
- Provisional failure class: parent-closing logic regression
- Mechanical-check evidence: tests/test_close_parents.py (cited in body)

### [#1668](https://github.com/mkny13/mahler/issues/1668) Failed items named in a shipped Mahler fix stay failed until someone comments /mahler go (gap in mahler#855)
- closedAt: 2026-11-22T22:43:42Z
- Fix: [#1687](https://github.com/mkny13/mahler/pull/1687) (a0dd892)
- Escape cause (stated): The existing `_resume_dependency_waits` (mahler#855) in `mahler/sync.py` only handles the forward direction: an item that `Depends on` a Mahler issue is released when that issue ships/done. The reverse direction — a Mahler issue naming failed/needs_you items in its title/body — is never scanned, so `sync.py` never re-queues them. Evidence: mahler#1…
- Check that now catches it (stated): A unit test in `tests/test_post_merge.py` drives a completing issue's post-merge check to smoke PASS with `app#5` named in its body and asserts: `app#5` (`failed`) → `ready` with an event and comment; `app#6` (unrelated `failed`) stays `failed`; `app#7` (named, `parked`) stays `parked`; nothing happens while the check is pending. Exercised via `pyt…
- Provisional failure class: missing reverse-direction state transition
- Mechanical-check evidence: tests/test_post_merge.py (cited in body)

### [#1704](https://github.com/mkny13/mahler/issues/1704) Shipped Mahler fix doesn't resume the item it names when the reference uses the project name (phish-in#842), n
- closedAt: 2026-11-23T18:04:04Z
- Fix: [#1710](https://github.com/mkny13/mahler/pull/1710) (bdbaa4b)
- Escape cause (stated): Why existing gates missed this bug: The test `test_reference_resolution` in `test_post_merge.py` only tests repo-name-based references (`app#5`, `owner/app#5`, `other/app#6`). It does not test project-key-based references where the key differs from the repo name (e.g., `phish-in` vs `couch-tour`). The bug exists because the config allows project ke…
- Check that now catches it (stated): Extend `test_reference_resolution` in `tests/test_post_merge.py` to include projects with differing keys and repo names (e.g., `{"name": "phish-in", "repo": "mkny13/couch-tour", "enabled": True}`) and assert that `referenced_items("phish-in#842", "mahler", projects)` returns `[("phish-in", 842)]`. Also add a test for `hockey#N` with repo `mkny13/ho…
- Provisional failure class: reference resolution (project key vs repo name)
- Mechanical-check evidence: tests/test_post_merge.py::test_reference_resolution (exists; extension cited)

### [#1711](https://github.com/mkny13/mahler/issues/1711) Console browser test fails intermittently when headless Chrome doesn't start in 45s, failing unrelated items (
- closedAt: 2026-11-23T22:15:50Z
- Fix: [#1717](https://github.com/mkny13/mahler/pull/1717) (7f7c8fa)
- Escape cause (stated): - `DiscussionBrowserTests.test_fake_worker_journeys_at_phone_and_desktop_widths` assumed headless Chrome always writes `DevToolsActivePort` within 45 seconds on a single launch and treated startup timeouts as test failures (`self.fail`) rather than retrying once with a fresh profile/port and skipping when Chrome cannot start. - In `tests/test_final…
- Check that now catches it (stated): - Unit tests in `tests/test_console.py` exercising the headless Chrome startup helper when the first launch fails to publish `DevToolsActivePort` (verifying retry with a fresh profile directory and port) and when both launch attempts fail to start (verifying `SkipTest` with a clear diagnostic reason and process-group cleanup). - Unit tests in `test…
- Provisional failure class: flaky environment-dependent test
- Mechanical-check evidence: tests/test_console.py Chrome-startup retry/skip tests (cited in body)

### [#1720](https://github.com/mkny13/mahler/issues/1720) Post-merge smoke fail: mahler#1711
- closedAt: 2026-11-24T00:36:31Z
- Fix: [#1721](https://github.com/mkny13/mahler/pull/1721) (998525c)
- Escape cause (stated): Existing gates missed this because `_pass_on_live_proof` (added/tightened in #1606, "revalidate and record Mahler live identity before PASS") requires the smoke-reobserved artifact to exactly equal the pinned `artifact_ref`. When the daemon self-updates to a newer commit that still contains the merge (a descendant), `exact_live` returns `mahler:<ne…
- Check that now catches it (stated): Regression test: live phase pins `artifact_ref = mahler:<merge_sha>` (exact); smoke phase reobserves `exact_live` returning a descendant `mahler:<newer>` that still contains the merge. Before the fix the check stayed pending until the deadline and failed `timeout`; after the fix it reaches PASS with `Identity: descendant`. Exercise via `python3 -m …
- Provisional failure class: post-merge smoke vs daemon self-update timing
- Mechanical-check evidence: tests/test_post_merge.py regression (cited in body)

### [#1724](https://github.com/mkny13/mahler/issues/1724) Parent stuck forever when a checklist criterion contains '|' — evidence line can't match it
- closedAt: 2026-11-24T15:42:14Z
- Fix: [#1725](https://github.com/mkny13/mahler/pull/1725) (11af77b)
- Escape cause (stated): unknown
- Check that now catches it (stated): unknown
- Provisional failure class: parser edge case ('|' in criterion)
- Mechanical-check evidence: unknown

### [#1726](https://github.com/mkny13/mahler/issues/1726) Parent mahler#1698 still stuck after #1724: evidence records marked done are never re-applied by the fixed par
- closedAt: 2026-11-25T14:20:26Z
- Fix: [#1729](https://github.com/mkny13/mahler/pull/1729) (4f4cb5e)
- Escape cause (stated): The existing gates missed this bug because: - The evidence record was created and marked `done` under the old parser (before #1724's parser improvements). - The `post_parent_evidence` function unconditionally sets `record["done"] = True` after `_apply_parent_evidence` runs, without checking whether any met entries were left unmatched. - The `_paren…
- Check that now catches it (stated): Add a test in `tests/test_close_parents.py::ParentEvidenceTests` that: 1. Creates a parent issue with a criterion that would be ambiguous/unmatched under the old parser but matchable under the new parser. 2. Inserts a `parent_evidence` KV record with `done: true` (simulating the old parser's behavior) and an entry that would go to `unmatched`. 3. R…
- Provisional failure class: stale persisted state not re-applied after parser fix
- Mechanical-check evidence: tests/test_close_parents.py::ParentEvidenceTests (cited in body)

### [#1731](https://github.com/mkny13/mahler/issues/1731) Record process exit time when finalization is delayed
- closedAt: 2026-11-25T17:08:47Z
- Fix: [#1735](https://github.com/mkny13/mahler/pull/1735) (f1aa44b)
- Escape cause (stated): The watchdog suite proves that a live process is stopped after 60 minutes, but no finalization test simulates a process exiting and the daemon reconciling it much later. Existing `_model_unavailable_fast` code reads the exit-file mtime only for classification, while the terminal run update unconditionally uses `led.now()`.
- Check that now catches it (stated): Add a finalization regression test whose exit file is timestamped five minutes after `started_at` and whose ledger clock is one day later; assert `ended_at` and `actual_mins` reflect five minutes. Add cases proving missing and invalid exit timestamps retain the safe current-time fallback. Exercise with `python3 -m unittest tests.test_finalize`.
- Provisional failure class: timestamp/clock semantics in finalization
- Mechanical-check evidence: tests/ finalization regression (cited in body; file unverified)

### [#1736](https://github.com/mkny13/mahler/issues/1736) Post-merge smoke fail: mahler#1732
- closedAt: 2026-11-25T19:47:28Z
- Fix: [#1738](https://github.com/mkny13/mahler/pull/1738) (a1e32ca)
- Escape cause (stated): The smoke phase conflated "deadline exceeded" with "live identity never matched"; awaiting-self-update (a legitimate transient) was not distinguished from a genuine timeout in the smoke path, so it failed at 1800s even though the daemon had not yet had a canary window to adopt the SHA.
- Check that now catches it (stated): Extend `tests/test_post_merge.py` with a case exercising a pending smoke row whose `exact_live` returns `AWAITING_SELF_UPDATE` across ticks up to and beyond 1800s, asserting no `timeout` failure and eventual PASS once launch_ok reaches the SHA.
- Provisional failure class: post-merge smoke vs daemon self-update timing
- Mechanical-check evidence: tests/test_post_merge.py (cited in body)

### [#1752](https://github.com/mkny13/mahler/issues/1752) Post-merge smoke fail: mahler#1742
- closedAt: 2026-11-26T12:09:30Z
- Fix: [#1753](https://github.com/mkny13/mahler/pull/1753) (492f1aa)
- Escape cause (stated): PR #1738 (#1736) introduced canary interval deferral in `_pass_on_live_proof`, but conditioned `deadline = self_update_deadline` on `if row["summary"] == "awaiting daemon self-update"`. In actual operation, `_observe_live` advances the row to `phase = "smoke"` without preserving that summary string, and any poll returning `None` overwrites `summary…
- Check that now catches it (stated): Add regression tests to `tests/test_post_merge.py`: 1. Test that a smoke row under `live_strategy = "mahler"` with summary `"exact live identity not yet verified"` does not fail with `timeout` at the initial deadline and remains pending until the 2x canary ceiling. 2. Test that a smoke row under `live_strategy = "mahler"` transitions to `PASS` when…
- Provisional failure class: post-merge smoke vs daemon self-update timing (incomplete fix of #1736)
- Mechanical-check evidence: tests/test_post_merge.py (cited in body)

### [#1754](https://github.com/mkny13/mahler/issues/1754) Build runs end with no STATUS line while waiting on background verify runners, burning attempts
- closedAt: 2026-11-26T17:01:54Z
- Fix: [#1762](https://github.com/mkny13/mahler/pull/1762) (8663553)
- Escape cause (stated): `_did_no_work` in `mahler/finalize.py` was introduced in mahler#1485 to avoid adopting old commits from dead runs, but it assumed that any run where `HEAD == launch_head` and the worktree was clean did no work. When a run replayed a prior snapshot with completed work and ran tests without making new commits, `_did_no_work` disqualified it from `_tr…
- Check that now catches it (stated): 1. Unit tests in `tests/test_verify_fallback.py` asserting that a run ending without a STATUS line when saved work exists and agent output indicates waiting on tests does not burn an attempt (`item["attempts"]` does not increment). 2. Unit tests in `tests/test_recipes.py` asserting the prompt text instructions for running long verify commands witho…
- Provisional failure class: no-work detection heuristic misjudges real work
- Mechanical-check evidence: tests/test_verify_fallback.py, tests/test_recipes.py (cited in body; files exist/verify_fallback exists)

### [#1755](https://github.com/mkny13/mahler/issues/1755) Dependency vetting blocks non-dependency build.gradle.kts edits (compileSdk DSL) as 'manifest change without l
- closedAt: 2026-11-26T15:00:41Z
- Fix: [#1760](https://github.com/mkny13/mahler/pull/1760) (755e8b3)
- Escape cause (stated): `mahler/dependency_vetting.py` treated any non-catalog Gradle manifest in `_GRADLE_MANIFESTS - {"libs.versions.toml"}` as a raw text diff requiring a corresponding lockfile change (`gradle.lockfile` or `gradle/dependency-locks/*.lockfile`). Existing unit tests in `tests/test_dependency_vetting.py` (`SwiftGradleTests`) only asserted behavior when `b…
- Check that now catches it (stated): A new unit test in `tests/test_dependency_vetting.py` exercising `vetting.changed_dependencies` on a `build.gradle.kts` diff containing the `compileSdk` DSL rewrite alongside a `libs.versions.toml` update without a lockfile, asserting it passes, while asserting that a diff adding literal `implementation("g:a:v")` without a lockfile raises `VettingE…
- Provisional failure class: dependency-vetting false positive
- Mechanical-check evidence: tests/test_dependency_vetting.py (cited in body)

### [#1756](https://github.com/mkny13/mahler/issues/1756) Review follow-ups that only ask to edit a merged PR's description can't be done by builders and fail after 3 a
- closedAt: 2026-11-26T18:05:31Z
- Fix: [#1765](https://github.com/mkny13/mahler/pull/1765) (b7a9397)
- Escape cause (stated): Why existing gates missed this bug: 1. `recipes/review.md` explicitly instructed: "PR-description content alone is never blocking. Required evidence such as audit output belongs in the repository or CI; a PR-description-only evidence request is a follow-up." Reviewers followed this rule and classified PR body/description omissions as `severity: fol…
- Check that now catches it (stated): Unit tests in `tests/test_review.py` and `tests/test_no_change.py`: - `tests/test_review.py:test_file_followups_skips_pr_metadata_findings` asserts that `file_followups` does not file an issue when a finding's location or scenario targets PR body/description/comment metadata. - `tests/test_no_change.py:test_followup_for_merged_pr_body_passes_as_moo…
- Provisional failure class: review rule vs reviewer behaviour mismatch
- Mechanical-check evidence: tests/test_review.py::test_file_followups_skips_pr_metadata_findings (exists), tests/test_no_change.py

### [#1772](https://github.com/mkny13/mahler/issues/1772) Correctness Bug Scan
- closedAt: 2026-11-27T12:37:05Z
- Fix: [#1773](https://github.com/mkny13/mahler/pull/1773) (fe761b6)
- Escape cause (stated): The existing `tests/test_mcp.py` coverage sends only dictionaries serialized by `json.dumps`; it does not exercise JSON decoding failures or decoded non-object values. The entrypoints catch decoding errors by continuing without output, and `serve` calls `.get()` before its tool-call exception handler, so current unit and CI gates neither assert the…
- Check that now catches it (stated): Extend `tests/test_mcp.py` with malformed-request contract tests for both `serve` and `serve_discussion`. Exercise one invalid JSON line and the finite decoded non-object cases `[]`, `null`, `"text"`, `1`, and `true`; assert exact error codes, `id: null`, continued processing of a following valid request, and no ledger mutation from malformed input…
- Provisional failure class: malformed-input handling (MCP)
- Mechanical-check evidence: tests/test_mcp.py malformed-request contract tests (cited in body)

### [#1774](https://github.com/mkny13/mahler/issues/1774) Reviews with severity high/low are discarded and retried forever (macrocosm#28 loops a Claude review every 4 m
- closedAt: 2026-11-27T15:57:17Z
- Fix: [#1777](https://github.com/mkny13/mahler/pull/1777) (2c1d6ae)
- Escape cause (stated): mahler#1079 added `count=False` to `_review_inconclusive()` in `_classified_review()` under the premise that parse rejections are formatting errors and should not penalize the PR head. However, because `review.parse()` strictly rejected standard LLM terminology (`high`, `low`) and `recipes/review.md` did not explicitly constrain the `severity` fiel…
- Check that now catches it (stated): - New unit tests in `tests/test_review.py` verifying normalisation of copilot-style (`{"severity":"high","class":"blocking"}`) and claude-style (`{"severity":"low"}`) payloads in `review.parse()`. - A new unit test in `tests/test_finalize.py` that simulates repeated parse-rejected review runs on the same PR head and verifies that retries terminate …
- Provisional failure class: parser rejects real LLM output vocabulary
- Mechanical-check evidence: tests/test_review.py, tests/test_finalize.py (cited in body)

### [#1775](https://github.com/mkny13/mahler/issues/1775) Kilo login expired but Mahler keeps routing to it: 'Your authentication token is invalid' isn't recognised as 
- closedAt: 2026-11-27T14:18:14Z
- Fix: [#1776](https://github.com/mkny13/mahler/pull/1776) (7fd8a27)
- Escape cause (stated): `tests/test_routing.py:test_kilo_auth_error_is_not_a_quota_hit` asserted `not r["quota_hit"]` for a mock 401 error, but never asserted `r["auth_denied"]`. Kilo's CLI error phrasing (`"Error: Your authentication token is invalid. Please sign in again."`) was absent from `AUTH_DENIED_WORDS`, so `is_auth_denied` returned `False`. Furthermore, `finaliz…
- Check that now catches it (stated): `tests/test_kilo_auth.py` tests `is_auth_denied` against Kilo's exact token invalidation output, verifies that `finalize` marks `stop_reason="auth_denied"`, verifies that item `attempts` remains 0, verifies `hold_reason` is `"auth"` with a lasting hold and a single notification naming `kilo auth`, and tests `probe_kilo` hold lifting in `refresh_cli…
- Provisional failure class: upstream CLI error phrasing not recognised
- Mechanical-check evidence: tests/test_kilo_auth.py (exists)

### [#1788](https://github.com/mkny13/mahler/issues/1788) Antigravity quota: epoch reset_time makes unused pools (agy-claude) permanently stale
- closedAt: 2026-11-28T05:21:26Z
- Fix: [#1791](https://github.com/mkny13/mahler/pull/1791) (951ce5b)
- Escape cause (stated): In `tests/test_routing.py:695`, `ParseTests.test_agy_usage` used a hand-crafted test fixture where `reset_time` was omitted entirely from the `Claude and GPT models` bucket rather than reproducing the real output of `agy /usage` (which returns `"reset_time": "1970-01-01T00:00:00Z"` for unused windows). Additionally, `test_agy_usage` only checked `u…
- Check that now catches it (stated): - New unit test assertions in `tests/test_routing.py` verifying that `parse_agy_usage` parses `"1970-01-01T00:00:00Z"` and non-positive reset timestamps to `None`. - New unit test in `tests/test_router.py` asserting that `router.usage_state` returns `("ok", ...)` for a fresh sample with `resets_at=None` and 0% utilization, and returns `("stale", "w…
- Provisional failure class: upstream output contract vs hand-written fixture
- Mechanical-check evidence: tests/test_routing.py, tests/test_router.py (cited in body)

### [#1789](https://github.com/mkny13/mahler/issues/1789) Antigravity quota: Gemini 4 Argon group missing in /usage (folded into Gemini Models in agy 1.5.18)
- closedAt: 2026-11-28T09:48:35Z
- Fix: [#1800](https://github.com/mkny13/mahler/pull/1800) (df7ff46)
- Escape cause (stated): Why existing gates missed this bug: Upstream CLI behavior changed in Antigravity 1.5.18, which silently removed the separate `"Gemini 4 Argon"` group and folded Argon into `"Gemini Models"`. Existing unit tests in `tests/test_router.py` (`ArgonWeeklyPoolTests`) used a synthetic fixture that mocked a separate `"Gemini 4 Argon"` group in the `/usage`…
- Check that now catches it (stated): Update `tests/test_router.py` to use a realistic `agy /usage` payload matching agy 1.5.18 output (where `"Gemini Models"` contains both `5h` and `weekly` buckets and `"Gemini 4 Argon"` is absent) and assert that `agy-argon` receives the `Gemini Models` samples and reports valid `router.usage_state` (`ok` under thresholds, `soft`/`hard` when exceede…
- Provisional failure class: upstream output contract vs hand-written fixture
- Mechanical-check evidence: tests/test_router.py (cited in body)

### [#1790](https://github.com/mkny13/mahler/issues/1790) Snapshots commit deletions of D44-suppressed lessons (temp index drops skip-worktree)
- closedAt: 2026-11-28T06:47:46Z
- Fix: [#1792](https://github.com/mkny13/mahler/pull/1792) (d1a87be)
- Escape cause (stated): Existing unit tests for `runner.snapshot` (`tests/test_runner.py::SnapshotTests`) only exercised clean trees or simple tracked/untracked test files (`a.txt`, `b.txt`, `new.txt`). No test combined `lessons.load` or `git update-index --skip-worktree` with `runner.snapshot`. Curation and consolidation tests (`tests/test_lessons.py`, `tests/test_consol…
- Check that now catches it (stated): New regression tests in `tests/test_runner.py` in `SnapshotTests`: - `test_snapshot_preserves_suppressed_lessons_when_clean`: Verifies that a worktree with a lesson suppressed via `skip-worktree` and removed from disk does not generate a snapshot commit when no other changes exist (returns `None`). - `test_snapshot_preserves_suppressed_lessons_with…
- Provisional failure class: untested interaction of two subsystems (snapshot x lesson suppression)
- Mechanical-check evidence: tests/test_runner.py::SnapshotTests::test_snapshot_preserves_suppressed_lessons_when_clean (exists)

### [#1804](https://github.com/mkny13/mahler/issues/1804) Dependency-vetting evidence never covers Gradle wrapper bumps, so reviewers block forever (phish-in#842)
- closedAt: 2026-11-28T19:26:16Z
- Fix: [#1808](https://github.com/mkny13/mahler/pull/1808) (d343c95)
- Escape cause (stated): Dependency vetting was built around package-manager manifests and lockfiles (npm, PyPI, Swift, Gradle libraries). The Gradle wrapper isn't a library dependency, so `_RELEVANT` never matched `gradle-wrapper.properties`, and no test ever covered a wrapper bump. Meanwhile `gh.py` `_CI_TOOLCHAIN_FILES` lists it as a toolchain file, and the reviewer pro…
- Check that now catches it (stated): New unit tests in `tests/test_dependency_vetting.py` cover: wrapper-only bump, wrapper + library bump, unparseable/non-official `distributionUrl` failing closed, checksum mismatch, and the two jar cases. A `tests/test_ship.py` case checks that the gate-evidence comment includes the wrapper line. Also add a test asserting `relevant_path("gradle/wrap…
- Provisional failure class: dependency-vetting coverage gap (Gradle wrapper)
- Mechanical-check evidence: tests/test_dependency_vetting.py, tests/test_ship.py (cited in body)

### [#1805](https://github.com/mkny13/mahler/issues/1805) Post-merge live fail: mahler#1793
- closedAt: 2026-11-28T16:46:48Z
- Fix: [#1807](https://github.com/mkny13/mahler/pull/1807) (8f0deb9)
- Escape cause (stated): The post-merge failure was observed only after merge #1799. Existing unit tests cover mocked `exact_live` outcomes and several recovery paths, but the live boundary between the installed daemon, `launch_ok`, the durable deadline, and the subsequent poll was not proven for this exact shipment. The precise runtime state at timeout is unknown because …
- Check that now catches it (stated): Extend `tests/test_post_merge.py` and, if the defect is in the detector contract, `tests/test_launch_health.py` with a temporary-app regression that starts from an older `launch_ok`, advances through the recorded live timeout boundary, then makes the merged or descendant proof available. Exercise it with the focused test command and the normal repo…
- Provisional failure class: post-merge live check vs daemon self-update timing
- Mechanical-check evidence: tests/test_post_merge.py, tests/test_launch_health.py (cited in body)

## Provisional class tally (batch 3 only)

- Post-merge live/smoke check vs daemon self-update timing: #1644, #1720, #1736, #1752, #1805
- Upstream CLI/output contract vs hand-written fixture or unrecognised phrasing: #1775, #1788, #1789, #696
- Dependency-vetting gaps: #1666, #1755, #1804
- Parent/state-machine transitions: #1636, #1667, #1668, #1704, #1724, #1726
- Other single-instance classes: #1647, #1656, #1665, #1711, #1731, #1754, #1756, #1772, #1774, #1790

Classes are provisional; the synthesis deduplicates across batches.
