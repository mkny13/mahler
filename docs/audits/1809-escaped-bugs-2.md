# Escaped-bug evidence inventory, batch 2

Supports [#1809](https://github.com/mkny13/mahler/issues/1809); inventory task
[#1810](https://github.com/mkny13/mahler/issues/1810).
Exact review bounds: `2026-11-20T17:32:42Z < closedAt <= 2026-11-21T17:01:28Z`.
Result: **27 unique issues**, matching the expected count.

## Evidence limits

Source issue **bodies** were read through the public, unauthenticated REST API
on 2026-12-03. Comments were not fetched or read; analysis that exists only in
comments is **unknown**. Missing body sections are also recorded as unknown,
not proof that a check is absent or that a class is covered.
The quoted sections below preserve up to the first 350 characters of each section
verbatim, stripping surrounding whitespace before and after truncation. A quote of 350 characters
may end mid-word; no ellipsis is part of the source quotation.
Other body evidence is summarized separately.

Selection uses current closed state and `type:bug` labels, excludes pull
requests, and filters exact `closed_at` timestamps locally, not merge/update
times. No additional scope label is established by `.mahler/project.toml`,
so none was applied. GitHub search is a current snapshot, not historical
label-state reconstruction.

Fixes below are **local-history candidates**, not independently verified
GitHub closing relationships. They were located with
`git log --all --extended-regexp --grep '#<N>([^0-9]|$)'` and title searches
over `git log --all --format='%h %s'`; the trailing `(#PR)` supplies the PR
number. A PR number by itself is not a source-issue reference. Commit subjects,
changed tests and current regression assertions support the candidate mapping.
No comments, issue timelines, or authenticated GitHub clients were used.

Mechanical checks marked **exists on origin/main** were confirmed with
`git grep -n '<method>' origin/main -- <path>` and their assertions inspected
with `git show origin/main:<path>`. The inspected `origin/main` revision is
`4110cd9b8b74c1bbea68bfd3a9cfa97fa2c0731f`; line numbers below refer to it.
This confirms specific encoded scenarios, not comprehensive class coverage or
live-provider behavior. Body proposals remain **cited in body**, not coverage,
unless independently confirmed below. Prose guidance and recipe wording alone
are not mechanical coverage. All named current tests are discoverable by
`python3 -m unittest discover -s tests`; `.github/workflows/ci.yml` runs discovery,
randomized and strict runners. This batch does not group across batches, file
gate-improvement issues, or implement gates.

## Reproducible selection and inventory check

Run from the repository root with Python's standard library and no credentials.
The search returns 33 broad-date matches across two pages (20 and 13);
exact bounds retain 27. The lower-bound issue is excluded and the upper-bound
issue, #1638, is included. This script prints every selected number, URL and
timestamp, then requires exactly one matching document entry per result.

```sh
python3 - <<'PY'
import datetime
import json
import pathlib
import re
import urllib.parse
import urllib.request

query = 'repo:mkny13/mahler is:issue is:closed label:"type:bug" closed:2026-11-20..2026-11-21'
lower = datetime.datetime.fromisoformat('2026-11-20T17:32:42+00:00')
upper = datetime.datetime.fromisoformat('2026-11-21T17:01:28+00:00')
results = []
page = 1
while True:
    url = 'https://api.github.com/search/issues?' + urllib.parse.urlencode({
        'q': query, 'per_page': 20, 'page': page,
    })
    request = urllib.request.Request(url, headers={
        'Accept': 'application/vnd.github+json',
        'User-Agent': 'mahler-evidence-inventory',
    })
    with urllib.request.urlopen(request, timeout=60) as response:
        data = json.load(response)
    if data['incomplete_results']:
        raise SystemExit('GitHub returned incomplete search results')
    items = data['items']
    for issue in items:
        closed = datetime.datetime.fromisoformat(issue['closed_at'].replace('Z', '+00:00'))
        if 'pull_request' not in issue and lower < closed <= upper:
            results.append((issue['number'], issue['html_url'], issue['closed_at']))
    if len(items) < 20:
        break
    page += 1
results.sort()
assert len(results) == len({row[0] for row in results}) == 27, results
for row in results:
    print(*row)
text = pathlib.Path('docs/audits/1809-escaped-bugs-2.md').read_text()
entries = re.findall(
    r'^### #(\d+)\n\nSource: (https://github\.com/mkny13/mahler/issues/\d+)'
    r' \| closedAt: (\S+)$', text, re.M,
)
actual = sorted((int(number), url, closed) for number, url, closed in entries)
assert actual == results, (actual, results)
assert len(re.findall(r'^### #\d+$', text, re.M)) == len(results)
print('PASS: document matches all 27 query results exactly once')
PY
```

For each selected number, the body read was a GET of
`https://api.github.com/repos/mkny13/mahler/issues/<N>` using the same two
headers and no Authorization header. Section extraction matches a Markdown
heading `Escape cause` or `Check that now catches it` through the next heading,
then applies `.strip()[:350].rstrip()`. No `/comments` endpoints were requested.

## Entries

### #657

Source: https://github.com/mkny13/mahler/issues/657 | closedAt: 2026-11-21T04:32:33Z

**Body evidence / provisional failure class:** Capacity and launch failures
incorrectly consume genuine-failure budgets; a fix that never starts clears
same-head charge deduplication.

**Escape cause (body):**
```text
An ended fix run was treated as a completed fix solely from its timestamp and non-capacity stop reason. A `runner.prepare` or `runner.launch` exception records an ended run with a `launch failed: ...` outcome but no capacity stop reason, so it cleared the same-head charge marker and allowed repeated transient launch failures to consume the genuine-
```
**Check that now catches it (body):**
```text
`tests/test_escalation.py::TierEscalationTests.test_fix_that_never_started_keeps_cycle_dedup` covers launch-failed, not-claimed, and missing-outcome fix runs and verifies that none clears the charged cycle. It is exercised by `python3 -m unittest discover -s tests`.
```
**Linked fix candidate:** [PR #662](https://github.com/mkny13/mahler/pull/662),
`be342abb` (title match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_escalation.py:157::test_fix_that_never_started_keeps_cycle_dedup`.
Launch-failed, not-claimed and missing-outcome runs preserve both cycle markers.

### #678

Source: https://github.com/mkny13/mahler/issues/678 | closedAt: 2026-11-21T02:10:58Z

**Body evidence / provisional failure class:** Classified review findings lack
durable follow-up filing and retry contracts; notes survive only as comments.

**Escape cause (body):**
```text
Existing recipe rule 4 allows notes, but finalize._review_passed stores only the verdict and _post_review_comment renders notes. There is no follow-up filing contract or classification parser test. Existing pass-note tests only assert comment rendering.
```
**Check that now catches it (body):**
```text
Extend tests/test_ship.py for classified pass/fail/mixed payloads, legacy and malformed output, citation requirements, follow-up-only merge, blocker-only fix handoff, API failure/retry, restart/duplicate suppression and stale-head rejection; extend tests/test_gh.py for marker lookup.
```
**Linked fix candidate:** [PR #690](https://github.com/mkny13/mahler/pull/690),
`ae763458` (title match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_ship.py:6068::test_followups_merge_without_fix_and_retries_preserve_links`.
Asserts merge without a fix, one linked follow-up creation, and retry deduplication.
The remainder of the body's proposed matrix is cited in body, not fully assessed here.

### #679

Source: https://github.com/mkny13/mahler/issues/679 | closedAt: 2026-11-21T04:08:40Z

**Body evidence / provisional failure class:** Review convergence tests encode
the old owner-escalation policy rather than bounded autonomous follow-ups.

**Escape cause (body):**
```text
ship._review_not_converging explicitly pauses after three disjoint-file failed reviews; tests/test_ship.py asserts that escalation. Existing tests encode that earlier policy rather than autonomous follow-up convergence.
```
**Check that now catches it (body):**
```text
Extend tests/test_ship.py with N-1/N/N+1 cases, different-file nonblockers merging with follow-ups, a new blocker still failing, unresolved blocker retention, duplicate/stale/missing verdicts, red CI, restart, same-head retries, manual re-ship continuity and new-PR reset; test configuration default/override/invalid values.
```
**Linked fix candidate:** [PR #693](https://github.com/mkny13/mahler/pull/693),
`5f74900f` (title match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_ship.py:6350::test_inclusive_threshold_and_different_file_followups_merge`.
Checks threshold 2/3 round counting, follow-up creation and merging without fixes.
It supplies already-nonblocking findings; it does not by itself prove the
same-file blocker-convergence behavior reported in #895.

### #680

Source: https://github.com/mkny13/mahler/issues/680 | closedAt: 2026-11-21T00:47:46Z

**Body evidence / provisional failure class:** Explicit manual re-ship retains
an exhausted attempt budget and misleading diagnostics. The body does not claim
to have reconstructed the historical executions.

**Escape cause (body):**
```text
cli.cmd_ship only writes branch/PR/title then sets verifying. failures.report formats the stored attempts against max_attempts directly. The exact historical couch-tour executions have not been reproduced; these code paths explain the reported over-budget display.
```
**Check that now catches it (body):**
```text
Extend tests/test_cli_ship.py and tests/test_ship.py to re-ship an exhausted item, fail the review again, and assert attempt 1 in the new cycle with the normal maximum enforced; extend tests/test_setup_failures.py for truthful diagnostics and per-cycle comment deduplication.
```
**Linked fix candidate:** [PR #689](https://github.com/mkny13/mahler/pull/689),
`4665019f` (explicit #680 subject reference).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_ship.py:3413::test_manual_reship_review_budget_is_fresh_once_and_still_bounded`.
Starts at six attempts, validates re-ship, then asserts same-head attempt 1
and bounded new-head progression. Current exhaustion enters a fresh-rebuild
wait; it is not the original historical terminal-state policy.

### #781

Source: https://github.com/mkny13/mahler/issues/781 | closedAt: 2026-11-21T05:10:50Z

**Body evidence / provisional failure class:** CI-audit classification conflates
sibling push filters and opaque extra runners with unconditional PR test execution.

**Escape cause (body):**
```text
The existing WORKFLOW fixture in tests/test_practices_audit.py has only a pull_request trigger and one direct unittest command. Separate tests cover opaque runners and conditional workflows, but not their combination with a proven direct test and sibling push filters. `_workflow` currently flags branches anywhere in the entire on block and ORs `_ex
```
**Check that now catches it (body):**
```text
Extend tests/test_practices_audit.py with a temp-repository scan_project regression for the current workflow and focused cases: (1) push-only branch filter plus unfiltered PR and direct unittest => pass; (2) direct unittest followed by opaque Python runner => pass; (3) opaque runner as the only possible test => unknown; (4) each of the five named P
```
**Linked fix candidate:** `7d3227ad` (explicit #781 subject reference),
with failing-first test commit `5db18827`. No trailing PR number was found
for these commits; **fixing PR unknown**.
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_practices_audit.py:1647::test_mahler_shaped_fixture_passes_and_cites_workflow_command`.
Scans the combined PR/push/direct-unittest/opaque-runner fixture and asserts
ci-tests passes with exact command evidence. This is classification coverage,
not evidence that previously missing PR tests were added.

### #805

Source: https://github.com/mkny13/mahler/issues/805 | closedAt: 2026-11-21T02:50:00Z

**Body evidence / provisional failure class:** Secret-scanner false positives
for binary assets, schema declarations, type annotations and non-secret lookups.

**Escape cause (body):**
```text
`_secrets` treated any null-byte file as an error rather than a non-text asset, and `_ASSIGNMENT` matched any line containing words like `token` or `password` followed by `:` or `=` and any non-whitespace token, capturing language types and schema function calls as secret values.
```
**Check that now catches it (body):**
```text
New regression tests in `tests/test_practices_audit.py` asserting that `_secrets` returns `pass` in repositories containing tracked images, schema column definitions, type annotations, and env lookups, while still returning `gap` for actual credential strings.
```
**Linked fix candidate:** [PR #835](https://github.com/mkny13/mahler/pull/835),
`86f88628` (title match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_practices_audit.py:977::test_tracked_binary_assets_and_clean_text_return_pass`
asserts pass for tracked binary assets plus clean text;
`:1071::test_actual_credential_token_and_private_key_report_gap_with_redacted_evidence`
retains a gap for real-shaped credentials without exposing their values.

### #837

Source: https://github.com/mkny13/mahler/issues/837 | closedAt: 2026-11-21T06:04:58Z

**Body evidence / provisional failure class:** Incidental decision-document
mentions are mistaken for explicit secret-scanner exemptions.

**Escape cause (body):**
```text
`_scan_markdown_exemptions` treats every matching mention in a decision file as sufficient (`is_decision_file`), so incidental references bypass the explicit exemption-language check. Existing tests cover documented exemptions but do not check that an incidental mention fails to suppress the finding.
```
**Check that now catches it (body):**
```text
Add a focused regression test in `tests/test_practices_audit.py` with a tracked secret candidate and a decision document that mentions `tracked-secrets` without exemption wording; assert the finding remains a gap. Exercise it with `python3 -m unittest discover -s tests -p test_practices_audit.py`. Retain an assertion that explicitly worded exemptio
```
**Linked fix candidate:** [PR #857](https://github.com/mkny13/mahler/pull/857),
`46490c01` (title match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_practices_audit.py:2035::test_incidental_decision_mention_does_not_suppress_tracked_secrets`.
Incidental/negative exemption wording preserves the gap; an explicit documented
synthetic-token exemption passes.

### #895

Source: https://github.com/mkny13/mahler/issues/895 | closedAt: 2026-11-21T08:09:26Z

**Body evidence / provisional failure class:** Same-file, same-criterion review
scope expansion bypasses the earlier disjoint-file convergence policy.

**Escape cause (body):**
```text
`review.start_context` announces the threshold, but `_review_gate` uses the reviewer's pass/fail verdict without a same-criterion convergence disposition. `review.parse` checks that a spec blocker quotes an exact Done-when line, not whether it expands the tested scope. `_review_not_converging` resets its disjoint-file drift signal on overlap, so `_
```
**Check that now catches it (body):**
```text
Extend `TestGreenReviewRounds` in `tests/test_ship.py` with a two-head same-file, same-criterion sequence: the first blocker is fixed; the second incoming REVIEW-FAIL contains a different edge case with valid convergence evidence. At N=2 assert one linked follow-up, no extra fix/design launch, and entry to the normal merge gate. Repeat for a moved
```
**Linked fix candidate:** [PR #899](https://github.com/mkny13/mahler/pull/899),
`be2bcdef` (same-criterion convergence subject and regression match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_ship.py:6235::test_same_file_incoming_blocker_converges`.
For thresholds 2/3 and moved lines, asserts one linked follow-up, effective
nonblocking severity, normal merge, no fix/design launch and restart deduplication.

### #911

Source: https://github.com/mkny13/mahler/issues/911 | closedAt: 2026-11-21T03:27:11Z

**Body evidence / provisional failure class:** Reviewer preference lacks an
elapsed-time fallback across provider capacity/reset boundaries. The body
preserves historical analysis but clarifies the builder checkout differed.

**Escape cause (body):**
```text
Builder checkout clarification: by the time run 11772 started, `_review_route` no longer returned an unconditional risk pin; `_start_review_run` used an immediate Claude preference. The planned six-hour durable preference and review tier floor were still absent. The historical escape analysis below is retained as incident context; `ReviewPinFallbac
```
**Check that now catches it (body):**
```text
Add a named `ReviewPinFallbackTests` group in `tests/test_ship.py`, using a mocked clock and real router gates, covering this finite matrix:
- Claude has a reset three days away and a free tier-2 alternative: no fallback at first observation or 5h59m59s; alternative launches on the first shipping tick at/after 6h, with no owner ping and one success
```
**Linked fix candidate:** [PR #989](https://github.com/mkny13/mahler/pull/989),
`7479306b` (title match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_ship.py:8102::test_six_hour_shipping_deadline_and_evidence`.
Mocked clock proves no launch at 5h59m59s, eligible alternative at six hours,
and one fallback event. It does not exercise a live provider's weekly reset.

### #974

Source: https://github.com/mkny13/mahler/issues/974 | closedAt: 2026-11-21T06:29:25Z

**Body evidence / provisional failure class:** Legacy parked no-change claims
strand mechanical checks as manual work; cross-repository runtime assumptions
prevent scanner-backed verification.

**Escape cause (body):**
```text
Evidence in this checkout: tests/test_no_change.py::ClaimTests.test_manual_pass_parks_durable_checks explicitly asserts phase=manual and state=parked, while no_change.advance treats manual as terminal and ship._ship_project selects only verifying items. The gate therefore enforces the stranded behavior. tests/test_practices_audit.py::test_proposal_
```
**Check that now catches it (body):**
```text
Extend test_no_change.py with a scheduler-entry regression that starts with a legacy parked/manual proposal and reaches a new independent verdict plus scanner-backed confirmed closure across repeated ticks. Add the finite branch matrix: mechanical pass, gap, unknown/exception, mixed pass plus owner question, genuine owner question alone, optional n
```
**Linked fix candidate:** [PR #1005](https://github.com/mkny13/mahler/pull/1005),
`dce1d6db` (no-change practices recovery subject and regression match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_no_change.py:388::test_legacy_scheduler_recovery_and_confirmed_closure`.
Starts parked/manual, launches fresh review, runs the mocked practices check,
recovers a lost close response, then asserts done with one close/comment and no PR.
The full cross-repository environment matrix is cited in body, not assessed here.

### #975

Source: https://github.com/mkny13/mahler/issues/975 | closedAt: 2026-11-21T04:52:45Z

**Body evidence / provisional failure class:** Parent-verification identity and
deduplication fail across sorting, changed fingerprints and closed follow-ups.

**Escape cause (body):**
```text
`_parent_verify` returns immediately for a stored fingerprint key and otherwise searches only the exact HTML marker, including closed issues. It does not reconcile an existing open item by parent or observe that previously created work has closed. `recipes/sort.md` explicitly preserves relationship lines but has no parent-verification metadata pres
```
**Check that now catches it (body):**
```text
Extend `CloseFinishedParentsTests` in `tests/test_close_parents.py` with these scenarios: (A) markerless sorted OPEN item with changed fingerprint, including `needs_you`; (B) managed blocker update preserving the sorted body and no-op on the next tick; (C) two legacy OPEN matches cause no third issue; (D) stale legacy KV plus CLOSED original create
```
**Linked fix candidate:** [PR #1007](https://github.com/mkny13/mahler/pull/1007),
`82a7879a` (explicit #975 subject reference).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_close_parents.py:209::test_markerless_reusable_item_reused_across_fingerprint_change`.
Checks open and reusable closed/needs-you items, changed blockers, preserved
sorted body and labels, no duplicate creation and no repeated unchanged update.
The historical method was named `test_markerless_open_item_reused_across_fingerprint_change`;
that old name is not a current check.

### #1023

Source: https://github.com/mkny13/mahler/issues/1023 | closedAt: 2026-11-21T05:43:40Z

**Body evidence / provisional failure class:** Stateless inconclusive-review
retry repeatedly selects the same platform. Why the model omitted STATUS is unknown.

**Escape cause (body):**
```text
`_review_inconclusive` was written as a stateless "try again" path (crash/timeout/quota) and no test exercised repeated inconclusive reviews with a router that keeps preferring the same platform. Unknown: why the kilo model skips the STATUS line (model behaviour).
```
**Check that now catches it (body):**
```text
Unit tests above: simulate repeated inconclusive reviews through finalize + `_review_route` and assert exclusion and the 3-run escalation.
```
**Linked fix candidate:** [PR #1041](https://github.com/mkny13/mahler/pull/1041),
`d165d0db` (title match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_finalize.py:3145::test_records_dedupes_and_escalates_on_third`.
Despite its historical name, the current assertion records four distinct runs,
deduplicates replayed run 1, retains an escalation marker and enters a
`review_inconclusive` wait on run 4 with no owner ping. The body-stated
three-run policy is not assumed to describe current behavior.

### #1076

Source: https://github.com/mkny13/mahler/issues/1076 | closedAt: 2026-11-21T10:47:35Z

**Body evidence / provisional failure class:** A tested consolidation predicate
has no executable PR gate; helper tests do not establish deployment into CI.

**Escape cause (body):**
```text
Evidence: repository search finds `check_consolidation` callers only in `tests/test_lessons.py`; `.github/workflows/ci.yml` invokes repo_guard and the three test runners but no lesson comparison gate. #1070 added helper-level coverage, and #1073 found that no executable PR path enforced it. Unit tests prove the predicate, not its deployment into CI
```
**Check that now catches it (body):**
```text
The `mahler.lesson_guard` CI step rejects committed consolidation changes without qualifying snapshots. `tests/test_lesson_guard.py` invokes this entry point in temporary Git repositories and asserts exit status and diagnostics, while a workflow contract test catches removal of the invocation or its event-ref wiring. Exercise with the focused test
```
**Linked fix candidate:** [PR #1078](https://github.com/mkny13/mahler/pull/1078),
`f6881da2` (title match).
**Mechanical-check evidence:** The quoted `mahler.lesson_guard` /
`tests/test_lesson_guard.py` names are **cited in body**, not verified current
paths. The implemented equivalents exist on origin/main:
`mahler/consolidation_gate.py`, `tests/test_consolidation_gate.py`, and the
workflow's `python -m mahler.consolidation_gate --base "$BASE_SHA" --head "$HEAD_SHA"`.
`tests/test_consolidation_gate.py:189::test_gate_is_in_test_job_with_explicit_event_refs`
asserts invocation and PR/merge-group/push ref wiring; the same file's
`test_rewrite_without_snapshot_fails` and `test_rewrite_with_snapshot_passes`
exercise rejection/acceptance in temporary repositories.

### #1081

Source: https://github.com/mkny13/mahler/issues/1081 | closedAt: 2026-11-21T08:31:03Z

**Body evidence / provisional failure class:** Parent closure confuses
verification items with build children and misses closed-unmerged recovery paths.

**Escape cause (body):**
```text
Existing tests in `tests/test_close_parents.py` tested verify items and child merge requirements in isolation:
- `test_checked_parent_closes_without_followup` created a mock verify item without `Part of #10`, missing the real-world case where sorting agents add `Part of #N` to verify items during sorting.
- `test_closed_unmerged_recorded_pr_is_not_
```
**Check that now catches it (body):**
```text
Three unit tests in `tests/test_close_parents.py`:
- `test_verify_item_with_part_of_does_not_block_parent`: exercises `_close_finished_parents_project` with a closed verify item carrying `Part of #N`.
- `test_closed_unmerged_child_feeds_parent_verify`: exercises `_close_finished_parents_project` when all children are closed and an unmerged child is
```
**Linked fix candidate:** [PR #1083](https://github.com/mkny13/mahler/pull/1083),
`31c96109` (title match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_close_parents.py:498::test_verify_item_with_part_of_does_not_block_parent`.
Open/closed verification items, identified by marker or label, do not require
their own closing PR and allow parent closure.

### #1099

Source: https://github.com/mkny13/mahler/issues/1099 | closedAt: 2026-11-21T01:30:02Z

**Body evidence / provisional failure class:** Persisted done/shipped state is
not reconciled when a legacy PR was closed without merging. Template prompts
remain in both quoted sections; they are not themselves analysis or coverage.

**Escape cause (body):**
```text
Why existing gates missed this bug; cite evidence or record what is unknown.

The state comparison only runs for new items or items not in `done`/`shipped`. For existing items in `done`/`shipped` whose issues are still open, `sync()` refreshes via `upsert_item` but never re-evaluates whether the recorded "shipped" event actually occurred (PR merged
```
**Check that now catches it (body):**
```text
Name the mechanical check to add or extend and how to exercise it: a test, CI step, lint, contract check, or smoke journey. If no feasible mechanical check exists, explicitly explain why here. Include this in Done when.

Add a mechanical check inside `sync()` (or a helper) that reconciles shipped-state items against GitHub: when an open issue has a
```
**Linked fix candidate:** [PR #1102](https://github.com/mkny13/mahler/pull/1102),
`19d85021` (title match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_sync.py:378::test_closed_unmerged_recovers_both_states_once`.
Both done and shipped recover to ready with cleared PR/branch and zero attempts;
the second sync creates neither another comment nor another recovery event.

### #1207

Source: https://github.com/mkny13/mahler/issues/1207 | closedAt: 2026-11-21T07:18:39Z

**Body evidence / provisional failure class:** Repo-wide CI failures are treated
as independent item failures, consuming attempts and stranding legacy waits.

**Escape cause (body):**
```text
1. `finalize._blocked_is_external` only recognized an external blocker if the exact reason was already in the issue body or repeated from an earlier run on the exact same base commit. When a fix agent diagnosed a new upstream blocker during execution (run 12751: "BLOCKED upstream dependency advisory GHSA-587h-7wmj-h5pm (vite) blocks pnpm audit acro
```
**Check that now catches it (body):**
```text
Unit tests in:
- `tests/test_finalize.py`: asserts that a run ending `STATUS: BLOCKED ... waiting for #N` updates `item["depends"]` with `#N`, leaves `attempts` unchanged, and records `ci_blocker:<project>` when repo-wide impact is stated.
- `tests/test_tick.py`: asserts that an active `ci_blocker` suppresses builds for other items in the project w
```
**Linked fix candidate:** [PR #1210](https://github.com/mkny13/mahler/pull/1210),
`43d845e4` (title match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_ship.py:453::test_ci_blocker_holds_without_timeout_then_resumes`.
Seeds a blocker, advances two days without red-CI handling/rerun, ships the
blocker, and asserts hold removal and resumed CI handling. Seeding the KV does
not test automatic detection; #1240 records that separate escape.

### #1240

Source: https://github.com/mkny13/mahler/issues/1240 | closedAt: 2026-11-21T10:11:22Z

**Body evidence / provisional failure class:** Repo-wide CI detection depends on
agent wording; mocked pre-existing holds miss fact-based detection failures.

**Escape cause (body):**
```text
PR #1210 implemented CI blocker tracking strictly around agent status text parsing in `mahler/finalize.py` (`waiting for #N` and `all prs|every pr|repo-wide|broken on main`) and assumed all blockers are tracked by local Mahler items. Unit tests in `tests/test_finalize.py` checked only literal regex matches, while `tests/test_ship.py` and `tests/tes
```
**Check that now catches it (body):**
```text
Unit tests in `tests/test_ship.py` and `tests/test_tick.py`:
- `test_ci_blocker_detected_from_duplicate_pr_failures`: verifies that two PR views failing the same check trigger `ci_blocker:<project>` without calling `_red_ci` or charging attempts.
- `test_ci_blocker_detected_from_base_branch_failure`: verifies that a failing check on the base branch
```
**Linked fix candidate:** [PR #1250](https://github.com/mkny13/mahler/pull/1250),
`e159e61f` (title match, explicit #1207 regression reference).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_ship.py:479::test_ci_blocker_detected_from_duplicate_pr_failures`.
Two red PR views create one blocker issue/KV without `_red_ci`, leave attempts
at zero and retain verifying state; this exercises detection rather than
seeding a hold.

### #1604

Source: https://github.com/mkny13/mahler/issues/1604 | closedAt: 2026-11-21T12:12:11Z

**Body evidence / provisional failure class:** Exact-preview Production policy
drifts between parent acceptance, implementation, fixtures and documentation.

**Escape cause (body):**
```text
The #746 criterion and implementation were later diverged by #1287: commit `758b7395bf1a1ba6f4062cf5f43306b9c370dc64` changed `exact_preview` and its fixtures to allow configured Production because Vercel can report `production_environment=false` for a Production deployment. No mechanical check required the parent criterion, implementation, tests,
```
**Check that now catches it (body):**
```text
Extend `tests/test_gh.py::test_exact_preview_fixtures` with the selected Production-policy cases and a non-production case carrying `production_environment=true`; retain explicit stale and ambiguous deployment/status fixtures. Exercise the focused test and the full repository verification suite. The check must fail if the implementation, tests, and
```
**Linked fix candidate:** [PR #1633](https://github.com/mkny13/mahler/pull/1633),
`844daa6b` (explicit #1604 subject reference).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_gh.py:392::test_exact_preview_documented_production_policy` asserts
the selected policy text in DESIGN and post-merge docs. The existing
`test_exact_preview_fixtures` tests detector fixtures; existence does not prove
every future parent acceptance criterion remains aligned.

### #1608

Source: https://github.com/mkny13/mahler/issues/1608 | closedAt: 2026-11-20T20:55:36Z

**Body evidence / provisional failure class:** Dependency vetting equates an
unindexed Maven artifact with missing metadata; registry transport recovery is
also part of the body's requested regression matrix.

**Escape cause (body):**
```text
The dependency gate treated a missing Solr `gav` document as missing Maven metadata, even when Maven Central had the exact POM. The existing Google fallback only runs when Solr returns `None`, so a valid but unindexed artifact is rejected; the reported KSP plugin-marker coordinate demonstrates this. The existing request helper converts transport fa
```
**Check that now catches it (body):**
```text
Extend `tests/test_dependency_vetting.py` with deterministic opener fixtures that return Solr `numFound: 0`, then valid Maven Central or Plugin Portal metadata and POM headers, plus negative and malformed cases. Add `tests/test_ship.py` coverage that injects a timeout and verifies at most two request attempts in one vetting call, no merge request,
```
**Linked fix candidate:** [PR #1625](https://github.com/mkny13/mahler/pull/1625),
`89361a54` (title match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_dependency_vetting.py:1025::test_unindexed_central_and_portal_versions`.
Fixture variants cover unindexed/old-index/marker/Plugin Portal artifacts,
assert publication and publisher evidence, and require repository HEAD lookup.
No live Maven/Portal service was exercised by this inventory.

### #1609

Source: https://github.com/mkny13/mahler/issues/1609 | closedAt: 2026-11-20T19:12:21Z

**Body evidence / provisional failure class:** Red grouped/minor bot updates
fall between classification, readiness and stale-base recovery branches.

**Escape cause (body):**
```text
The parser already recognizes grouped Dependabot updates as `minor`/`patch`, but `_dependency_prs` only treats `github-actions` classifications with red checks as issue-worthy. `_dependency_ready()` then rejects red minor/patch PRs before the ancestry/rebase branch, so no durable action or log is produced. Existing tests cover a red single-action P
```
**Check that now catches it (body):**
```text
Extend `tests/test_ship.py`'s dependency-pass tests and run the repository verification commands. The finite regression cases are: one grouped workflow-only Dependabot PR with failing checks; one red minor npm PR whose base is absent from its head; and one red minor PR whose base is present. Each test must assert the exact rebase/issue call count a
```
**Linked fix candidate:** [PR #1623](https://github.com/mkny13/mahler/pull/1623),
`db091575` (red bot-update remediation subject and regression match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_ship.py:7768::test_red_minor_bot_pr_current_base_creates_issue_once_and_dedups`.
Asserts one tracking issue and durable identity, no merge, and no repeated
issue/rebase/ping even after a new head for the same update identity.
Grouped/stale-base cases are cited in body; this named method covers current-base
minor-update tracking specifically.

### #1611

Source: https://github.com/mkny13/mahler/issues/1611 | closedAt: 2026-11-20T18:20:55Z

**Body evidence / provisional failure class:** Owner-decision classification
omits the review role, so technical permission/evidence questions escalate to owners.

**Escape cause (body):**
```text
When owner-category enforcement for `NEEDS-YOU` landed under DESIGN D52 (#1263 / commit `a33f4350`), category parsing and the two-strike `decide-yourself` re-routing in `mahler/finalize.py` and `mahler/prompt.py` was restricted to `e.run["role"] in ("sort", "build", "fix")`, omitting `"review"`. In addition, `recipes/review.md` was left with untagg
```
**Check that now catches it (body):**
```text
- `tests/test_finalize.py`: A review run returning untagged `STATUS: NEEDS-YOU` (e.g. asking "dispatch workflow or accept fallback") returns the item to `verifying` with `decide-yourself` populated and zero attempt count, without parking in `needs_you` or pinging.
- `tests/test_recipes.py`: Asserts `recipes/review.md` requires `[<category>]` and co
```
**Linked fix candidate:** [PR #1622](https://github.com/mkny13/mahler/pull/1622),
`5590018b` (title match; implementation `06429d9f` explicitly references #1611).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_finalize.py:1781::test_review_non_owner_question_returns_to_verifying`.
Untagged and invalid-category review questions retain verifying, zero attempts,
no ping and the persisted decide-yourself question. Recipe prose alone is not
counted as permission/evidence enforcement.

### #1615

Source: https://github.com/mkny13/mahler/issues/1615 | closedAt: 2026-11-20T20:25:59Z

**Body evidence / provisional failure class:** A terminal post-merge live timeout
cannot recover when delayed deployment identity finally becomes provable.

**Escape cause (body):**
```text
The post-merge live check is single-shot with a hard deadline: it probes each tick until `deadline_at`, then fails terminally, and `update_post_merge_check` treats non-`pending` rows as immutable so nothing re-opens a `FAIL` row. #1610's check was registered before `~/.mahler/launch_ok` advanced to its merge SHA, so `exact_live()` returned `None` e
```
**Check that now catches it (body):**
```text
A unit test in `tests/test_post_merge.py`: seed a `live`/`FAIL`/`timeout` post-merge row for a merge whose `launch_health.exact_live` now returns `mahler:<merge_sha>`; run `post_merge.advance`; assert the row is re-opened exactly once (pending/live, fresh deadline) and progresses to `PASS` through `_observe_live` → smoke → `_pass_on_live_proof`, an
```
**Linked fix candidate:** [PR #1624](https://github.com/mkny13/mahler/pull/1624),
`dc8dd23a` (exact failure-title match; #1610/#1614 in the body describe the
original incident, not this remediation).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_post_merge.py:518::test_failed_live_recovers_once_through_normal_smoke_after_restart`.
Proves fresh deadline, restart, normal smoke then PASS, evidence-file creation
and exactly one live-reopened event under mocked live identity.

### #1618

Source: https://github.com/mkny13/mahler/issues/1618 | closedAt: 2026-11-20T23:25:53Z

**Body evidence / provisional failure class:** Permanent transferred/missing
issue errors are retried as transient done-label failures forever.

**Escape cause (body):**
```text
Existing unit tests in `tests/test_sync_uat.py` only simulated transient network errors (`GHError("offline")`) to verify cursor pagination bounds, and did not test permanent missing or transferred issue errors from GitHub GraphQL queries.
```
**Check that now catches it (body):**
```text
Unit test in `tests/test_sync_uat.py` (e.g. `test_done_cleanup_transferred_or_missing_issue_retires_once`) mocking `gh.issue_labels` raising `GHError("GraphQL: Could not resolve to an issue or pull request with the number of 343. (repository.issue)")`, asserting one retirement event, mirror cleared, `done-labels` KV set, and zero subsequent calls o
```
**Linked fix candidate:** [PR #1627](https://github.com/mkny13/mahler/pull/1627),
`dbde249f` (explicit #1618 subject reference).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_sync_uat.py:246::test_done_cleanup_transferred_or_missing_issue_retires_once`.
Asserts cleared mirror, retirement cursor/event and no second fetch for the
transferred issue; a separate offline issue retains its mirror and retries.

### #1619

Source: https://github.com/mkny13/mahler/issues/1619 | closedAt: 2026-11-20T22:11:27Z

**Body evidence / provisional failure class:** State-label provisioning is
hardcoded to one state and misses labels introduced after repository setup.

**Escape cause (body):**
```text
When `mahler:shipped` was added in mahler#634, older repos lacked the label, so `GH.set_state_label` was patched with a hardcoded `if state == "shipped": self._gh("label", "create", ...)` check. When `mahler:waiting` was added in mahler#1260 (DESIGN D52), it was added to `STATE_LABELS` and `LABEL_COLORS`, but `GH.set_state_label` was not updated to
```
**Check that now catches it (body):**
```text
Unit tests in `tests/test_gh.py` that simulate a repo without `mahler:waiting` (raising a missing-label error on `gh issue edit`) and verify that `GH.set_state_label` creates `mahler:waiting` with `--color fbca04` and retries the edit. Exercise via `python3 -m unittest tests.test_gh`.
```
**Linked fix candidate:** [PR #1626](https://github.com/mkny13/mahler/pull/1626),
`6dc2fd5d` (missing-state-label remediation subject and regression match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_gh.py:622::test_set_state_label_missing_label_creates_and_retries`.
Exact mocked call sequence is failed edit, create waiting label with `fbca04`,
then retry the edit preserving removal of the old working label.

### #1621

Source: https://github.com/mkny13/mahler/issues/1621 | closedAt: 2026-11-21T12:39:55Z

**Body evidence / provisional failure class:** Async fallback finalization
re-entry duplicates saved-work snapshots and handoff comments.

**Escape cause (body):**
```text
Why existing gates missed this bug:
- The fallback verification path is async (spans multiple ticks), so unit tests that mock `_try_verify_fallback` to return `True` immediately don't exercise the re-entry path.
- The watchdog integration test `test_success_across_ticks` verifies the final state but doesn't check for duplicate handoff comments.
- N
```
**Check that now catches it (body):**
```text
Extend `tests/test_watchdog.py::FallbackVerificationTests.test_success_across_ticks` to assert that exactly one handoff comment is posted (i.e., `len([c for c in gh.comments if "mahler:agent handoff" in c]) == 1`) after `finish()`. This will fail before the fix and pass after.
```
**Linked fix candidate:** [PR #1635](https://github.com/mkny13/mahler/pull/1635),
`48f30e7e` (duplicate-fallback-handoff subject and changed assertion match).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_watchdog.py:778::test_success_across_ticks` asserts exactly one
`mahler:agent handoff` comment after tick/finish, plus verifying state and no
verify-failed marker. This directly catches duplicate comments, not every
possible redundant snapshot operation.

### #1637

Source: https://github.com/mkny13/mahler/issues/1637 | closedAt: 2026-11-21T16:24:11Z

**Body evidence / provisional failure class:** No-change review lacks
conductor-verified GitHub facts and confuses inaccessible evidence with failure.

**Escape cause (body):**
```text
Existing gates (independent review + CI green) treated reviewer inability to reach GitHub as a blocking failure instead of conductor-verified evidence; no fallback for overtaken Done-when or misclassified failure class.
```
**Check that now catches it (body):**
```text
Extend tests/test_no_change.py with a case where the only unmet criteria are GitHub-side and the conductor's GitHub check is green, asserting the claim is accepted; verify failure class is not `ci_failed`.
```
**Linked fix candidate:** [PR #1641](https://github.com/mkny13/mahler/pull/1641),
`798bb9ab` (title match; `66d83533` and `a80528c2` explicitly reference #1637).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_no_change.py:104::test_github_only_criteria_pass_when_conductor_verifies_ci_and_pr`.
Mocked successful base CI and merged PR advance the claim to done with
conductor-verified evidence. This is not a live private-repository permissions test.

### #1638

Source: https://github.com/mkny13/mahler/issues/1638 | closedAt: 2026-11-21T17:01:28Z

**Body evidence / provisional failure class:** Loose workflow-name matching
clears an unrelated owner question on green main CI. The body names the
`tracks_workflow` fallback and explicitly requests a negative recovery test,
but has no Escape cause or Check that now catches it headings.

**Escape cause (body):** unknown

**Check that now catches it (body):** unknown

**Linked fix candidate:** [PR #1642](https://github.com/mkny13/mahler/pull/1642),
`e87a6918` (title match; #1648 in local history is a later post-merge incident).
**Mechanical-check evidence:** Exists on origin/main:
`tests/test_post_merge.py:287::test_green_ci_does_not_clear_unrelated_review_followup`.
After two green-workflow ticks, the misleadingly titled review follow-up stays
needs-you and no comment is created. Current test evidence does not fill the
missing body analysis, which remains unknown.

## Verification

The initial inventory acceptance check failed: zero entries, expected 27.
Revalidated on 2026-12-04: the recorded paginated query matched all 27 entries
exactly once; all 54 body sections matched their public issue bodies (including
unknown sections); all 55 distinct cited repository URLs returned HTTP 200 to
unauthenticated HEAD requests. Each entry's primary mechanical-check test symbol
also exists on current `origin/main` (`9f0fb8c6d4eed4adaf9d77e6151e3a0a4e54c416`).
The original inspected revision and line numbers above remain historical evidence.
No gate-improvement issues were filed; missing comment analysis is an evidence
limit, not a pending handoff or reason to wait.

Repository verification on 2026-12-04 passed: `python3 -m mahler.repo_guard`;
`python3 -m unittest discover -s tests` (4,274 tests, two existing skips);
`python3 tests/run_random.py` (seed `283280333`, 4,274 tests, two existing skips);
`python3 -X dev tests/run_strict.py` (4,274 tests, two existing skips, plus
five strict regression tests); and `/bin/sh scripts/verify_sdk_runner.sh`.
No test files or production behavior were changed.
