# Escaped-bug evidence inventory, batch 1

**Bounded evidence review:** This inventory supports [#1809](https://github.com/mkny13/mahler/issues/1809). Local fix commits and concrete regression assertions have been inspected for all 28 entries, and the 28 source issue bodies have now been read through GitHub's public issue endpoint. Raw issue comments were not fetched or used. The source-body summaries below report what each body says; they do not independently verify every named check or claim that a proposed check was implemented. Fix relationships below remain local-history candidates unless explicitly supported by a source-number reference in the commit message. No gate-improvement issues were filed.

The review bounds are `2026-10-29T20:11:03.506194Z < closedAt <= 2026-11-20T17:32:42Z`. The search uses the current `type:bug` label and closed state, excludes pull requests, paginates, then applies the exact timestamp bounds locally. No additional scope filter was applied; the supplied project configuration does not establish a scope label.

Reproduce the selection without GitHub credentials:

```sh
python3 - <<'PY'
import datetime
import json
import urllib.parse
import urllib.request

query = 'repo:mkny13/mahler is:issue is:closed label:"type:bug" closed:2026-10-29..2026-11-20'
lower = datetime.datetime.fromisoformat('2026-10-29T20:11:03.506194+00:00')
upper = datetime.datetime.fromisoformat('2026-11-20T17:32:42+00:00')
results = []
page = 1
while True:
    url = 'https://api.github.com/search/issues?' + urllib.parse.urlencode({
        'q': query, 'per_page': 100, 'page': page,
    })
    request = urllib.request.Request(url, headers={
        'Accept': 'application/vnd.github+json',
        'User-Agent': 'mahler-evidence-inventory',
    })
    with urllib.request.urlopen(request) as response:
        data = json.load(response)
    if data['incomplete_results']:
        raise SystemExit('GitHub returned incomplete search results')
    items = data['items']
    for issue in items:
        closed = datetime.datetime.fromisoformat(issue['closed_at'].replace('Z', '+00:00'))
        if 'pull_request' not in issue and lower < closed <= upper:
            results.append((issue['number'], issue['html_url'], issue['closed_at']))
    if len(items) < 100:
        break
    page += 1
assert len(results) == len({row[0] for row in results}) == 28, results
for number, url, closed in sorted(results):
    print(number, url, closed)
PY
```

## Qualifying issues

The class descriptions below are provisional interpretations of issue titles only. They do not establish an escape cause, a linked fix, or an effective check.

| Issue | closedAt (UTC) | Provisional failure class |
|---|---|---|
| [#1472](https://github.com/mkny13/mahler/issues/1472) | 2026-10-31T12:45:48Z | Cascading post-merge failure bugs |
| [#1477](https://github.com/mkny13/mahler/issues/1477) | 2026-10-31T12:24:52Z | Gradle dependency vetting |
| [#1481](https://github.com/mkny13/mahler/issues/1481) | 2026-10-30T14:57:51Z | Unrelated flaky CI retry |
| [#1483](https://github.com/mkny13/mahler/issues/1483) | 2026-10-31T14:37:44Z | Post-merge pause recovery |
| [#1484](https://github.com/mkny13/mahler/issues/1484) | 2026-11-01T13:19:56Z | Post-merge lookup |
| [#1485](https://github.com/mkny13/mahler/issues/1485) | 2026-11-01T19:02:21Z | Expired Cline login and run accounting |
| [#1486](https://github.com/mkny13/mahler/issues/1486) | 2026-11-01T13:27:50Z | Stale review retry |
| [#1498](https://github.com/mkny13/mahler/issues/1498) | 2026-11-01T15:50:48Z | Post-merge permission failure reporting |
| [#1500](https://github.com/mkny13/mahler/issues/1500) | 2026-11-04T13:25:01Z | Superseded PR ownership |
| [#1502](https://github.com/mkny13/mahler/issues/1502) | 2026-11-14T13:22:08Z | Reviewer dependency-gate evidence |
| [#1506](https://github.com/mkny13/mahler/issues/1506) | 2026-11-01T22:48:46Z | Copilot authentication and attempt accounting |
| [#1507](https://github.com/mkny13/mahler/issues/1507) | 2026-11-01T20:30:07Z | Cline free-model selection |
| [#1512](https://github.com/mkny13/mahler/issues/1512) | 2026-11-02T00:03:27Z | Copilot login probe environment |
| [#1516](https://github.com/mkny13/mahler/issues/1516) | 2026-11-04T14:27:41Z | Stale conflicting PR recovery |
| [#1523](https://github.com/mkny13/mahler/issues/1523) | 2026-11-05T20:36:56Z | Launch retry after denied git fetch |
| [#1560](https://github.com/mkny13/mahler/issues/1560) | 2026-11-14T16:59:41Z | Dependency-vetting snapshot revisions |
| [#1561](https://github.com/mkny13/mahler/issues/1561) | 2026-11-15T13:23:35Z | Dependency-vetting wait recovery |
| [#1570](https://github.com/mkny13/mahler/issues/1570) | 2026-11-14T22:19:30Z | Dependency-vetting wake failure classification |
| [#1581](https://github.com/mkny13/mahler/issues/1581) | 2026-11-15T16:15:15Z | pnpm lockfile vetting |
| [#1582](https://github.com/mkny13/mahler/issues/1582) | 2026-11-15T14:16:44Z | Transitive lockfile vetting |
| [#1583](https://github.com/mkny13/mahler/issues/1583) | 2026-11-18T19:02:43Z | Leaked smoke helper processes |
| [#1589](https://github.com/mkny13/mahler/issues/1589) | 2026-11-17T13:44:35Z | Budget-refused platform scheduling |
| [#1593](https://github.com/mkny13/mahler/issues/1593) | 2026-11-19T14:00:15Z | Repo-wide CI blocker recovery |
| [#1594](https://github.com/mkny13/mahler/issues/1594) | 2026-11-18T15:51:00Z | Deploy workflow monitoring without post-merge |
| [#1597](https://github.com/mkny13/mahler/issues/1597) | 2026-11-19T02:52:55Z | Run descendant process cleanup |
| [#1610](https://github.com/mkny13/mahler/issues/1610) | 2026-11-19T15:12:15Z | Unrelated flaky CI retry regression |
| [#1612](https://github.com/mkny13/mahler/issues/1612) | 2026-11-20T16:53:35Z | Duplicate post-merge bug and needs-you recovery |
| [#1617](https://github.com/mkny13/mahler/issues/1617) | 2026-11-20T17:32:42Z | Verify-green watchdog budget |

## Evidence review method and limits

For each entry, inspected the local candidate commit message and test diff with
`git show <commit> -- tests`, then located the named assertion in that commit's
full test source. Immutable links below identify the exact method, not merely a
filename. These demonstrate regression scenarios encoded in tests; they do not
prove every path in a provisional failure class is covered or establish why the
original pre-merge checks missed the bug. The historical assertions describe the
fix revision; later changes may refine behavior (for example, vetting parks became
bounded waits). Closure timestamps select bugs, not test revisions.

The current [CI workflow](../../.github/workflows/ci.yml) runs Python 3.14 unittest
discovery, randomized discovery and strict discovery. All cited methods live in
`tests/test_*.py` and are discovered by those runners. Platform-specific process
tests may skip on other operating systems; mocked provider checks do not prove
live provider behavior. This inventory does not implement or propose gates.

The source-body fields below summarize the issue body's own Escape cause and
Check that now catches it sections where present. Issue #1512 has no sections
with those headings; its Problem/goal and Plan instead state the cause, intended
environment, regression assertion, and test command. The source describes a
check as stated even where its wording requests tests to be added; this is not
proof that the check exists. The separate mechanical-check evidence below is the
locally inspected regression assertion. Failure classes remain provisional
behavioral classifications supported by those assertions, not claims about the
author's source analysis.

### #1472

- **Source-body Escape cause:** Tests covered only identical check identities; no cross-merge deduplication, consecutive-failure breaker, or exclusion for post-merge bug fixes.
- **Source-body check:** The body names `tests/test_post_merge.py` tests for deduplication, breaker/reset behavior, skipping post-merge bug fixes, and holding notices while an upstream cause is open; it gives `python3 -m unittest tests/test_post_merge.py`.
- **Provisional failure class:** Repeated post-merge failures create duplicate incidents.
- **Fix evidence:** [PR #1474](https://github.com/mkny13/mahler/pull/1474), local commit `142e4405dfc5`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/142e4405dfc5009dc0b07c45b31c3e052e6dd680/tests/test_post_merge.py#L380), `test_post_merge_failure_dedupes_against_open_bug_with_comment`. Reports failures for two source items and retries the second; asserts one issue creation, one comment, preserved original title, and a consecutive-failure count of two. The same diff tests skipping post-merge registration for remediation bugs and a single pause alert.

### #1477

- **Source-body Escape cause:** Vetting assumed committed Gradle lockfiles and Maven Central, missed version catalogs and Google Maven, and ran only after review.
- **Source-body check:** The body names dependency-vetting and ship tests for version catalogs, Google Maven metadata, and parking unvettable changes before review; it gives `python3 -m unittest tests.test_dependency_vetting tests.test_ship`.
- **Provisional failure class:** Unsupported Gradle/Google Maven evidence.
- **Fix evidence:** [PR #1480](https://github.com/mkny13/mahler/pull/1480), local commit `750ac99f95a5`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/750ac99f95a50bbdff2c744d632d2ecf5c584c04/tests/test_dependency_vetting.py#L713), `test_google_maven_catalog_vetting`. Exercises Google Maven catalog vetting with fixture metadata; asserts no block, a publication date, Google publisher and source URL, then a blocking result for failing evidence. Adjacent cases reject missing or mismatched history.

### #1481

- **Source-body Escape cause:** A green base run/job for the same workflow was required; none existed for the failing `checks` job, so no rerun was selected. The body says the exact root cause is unconfirmed and calls this requirement the prime suspect.
- **Source-body check:** The body names `tests/test_gh.py` and `tests/test_ship.py` regressions for rerunning a failed head job without a green base baseline and not charging an attempt while that rerun is pending.
- **Provisional failure class:** CI retry selection without a green baseline.
- **Fix evidence:** [PR #1482](https://github.com/mkny13/mahler/pull/1482), local commit `d50fc07f59cf`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/d50fc07f59cf8db11f3ab959f1814980d8917df1/tests/test_ship.py#L1297), `test_ci_rerun_checks_without_baseline_precedes_fix_charge`. Asserts one failed-job rerun before any red-CI handling or fix launch and zero attempts charged; after the retry allowance is consumed, a fix starts and one attempt is charged.

### #1483

- **Source-body Escape cause:** The #1472 breaker added pause behavior but no resume/re-probe or visibility; it also missed that pending checks could expire during a pause.
- **Source-body check:** The body names post-merge tests for re-probing, overdue-check settlement and CLI resume, plus status-output coverage in `tests/test_cli_status.py`.
- **Provisional failure class:** Post-merge pause recovery and overdue state.
- **Fix evidence:** [PR #1489](https://github.com/mkny13/mahler/pull/1489), local commit `a87adf5824c6`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/a87adf5824c6251a0c27c27003e737a853f32091/tests/test_post_merge.py#L464), `test_resume_settles_overdue_checks_without_bug_or_streak_cascade`. Resumes a paused project; asserts an overdue check becomes FAIL/paused_expired, no additional bug is created, the failure streak resets, and a resume event records the settled count.

### #1484

- **Source-body Escape cause:** Earlier tests missed App-token HTTP 403 responses, while a broad exception handler masked the `GHError`; the App also lacked Deployments: Read-only permission.
- **Source-body check:** The body names tests simulating HTTP 403 from the deployments API and asserting sanitized diagnostics in the post-merge summary and event.
- **Provisional failure class:** Deployment lookup errors lose diagnostic class.
- **Fix evidence:** [PR #1491](https://github.com/mkny13/mahler/pull/1491), local commit `80f4abe94754`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/80f4abe94754ddfc83c73f63645591dadd5dd2ea/tests/test_post_merge.py#L158), `test_live_lookup_http_403_recorded_in_summary_and_failure_event_without_payload`. Injects a provider HTTP 403 containing a sentinel secret, then advances past timeout and recreates context; asserts the diagnostic survives into summary, issue and event without the payload secret.

### #1485

- **Source-body Escape cause:** Auth parsing matched Copilot's denial text but not Cline's JSON re-authentication error; verify fallback also accepted existing ahead-of-base commits without requiring this run to succeed or advance HEAD.
- **Source-body check:** The body names Cline-auth log/hold tests and verify-fallback tests rejecting a failed run that made no commit.
- **Provisional failure class:** Expired login misclassified as completed work.
- **Fix evidence:** [PR #1490](https://github.com/mkny13/mahler/pull/1490), local commit `a27ff3612034`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/a27ff36120341bc19bdf37ad1d2310f1df127df6/tests/test_cline_auth.py#L78), `test_reauth_holds_platform_lastingly_pings_once_and_costs_no_attempt`. Asserts reauthentication failure ends with auth_denied, costs zero attempts, persists an auth hold beyond 30 days and sends one high-priority login notification; a repeated failure does not notify again. Separate fallback cases distinguish errored runs with and without new work.

### #1486

- **Source-body Escape cause:** Existing unchanged-head review tests covered only successful `DONE` fixes, not `/mahler go` after a gate failure; the stale review verdict remained in SQLite across retries.
- **Source-body check:** The body names a ship test that retries the same head after the gate passes and asserts a fresh review, no stale verdict, and no premature `needs_you` transition.
- **Provisional failure class:** Stale review evidence survives explicit retry.
- **Fix evidence:** [PR #1495](https://github.com/mkny13/mahler/pull/1495), local commit `4d6453f1a75a`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/4d6453f1a75a05b07fa640b033289fbf235768a7/tests/test_ship.py#L6459), `test_retry_re_evaluates_gate_and_triggers_fresh_review_on_unchanged_head`. Retries an unchanged head; asserts the gate runs again, cached review and fix charge are cleared, a fresh review is selected and attempts remain zero without a repeated-blocking alert.

### #1498

- **Source-body Escape cause:** `_reprobe` omitted `return_reason=True` and collapsed exceptions to `False`; prior tests covered active lookup failures, not paused-state cause reporting. The body says the absence of an owner ping cannot be independently proved from the ledger.
- **Source-body check:** The body requests paused HTTP-403 coverage across ticks, restart, notification retry, and recovery, plus status/banner assertions for persisted diagnostics and permission guidance.
- **Provisional failure class:** Paused permission incidents hide actionable state.
- **Fix evidence:** [PR #1505](https://github.com/mkny13/mahler/pull/1505), local commit `3c33002c5bc3`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/3c33002c5bc361377e5ba1e3f480026936cc8b60/tests/test_post_merge.py#L74), `test_paused_permission_incident_retry_restart_and_recovery`. Checks HTTP 403 diagnosis and persistent permission request, failed notification retry, restart persistence and recovery. Recovery clears diagnosis and settles the overdue check as paused_expired rather than PASS.

### #1500

- **Source-body Escape cause:** A test enshrined completed-item PR ownership; sync skipped label mirroring for done issues, and the done retry loop only selected the shipped mirror label, leaving stale labels untested.
- **Source-body check:** The body requests ship and sync regressions for done/shipped orphan PRs, stale labels, notification and label-removal behavior, idempotence, and transient-failure retry.
- **Provisional failure class:** Completed-item PR ownership suppresses orphan handling.
- **Fix evidence:** [PR #1503](https://github.com/mkny13/mahler/pull/1503), local commit `9137c464b398`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/9137c464b39856b057cf4d39e5458186b17a27ca/tests/test_ship.py#L3805), `test_only_live_items_own_prs_including_shared_references`. Iterates item states and shared PR references; asserts only done/shipped ownership permits an unowned-PR notification and marker. This is ownership/notification coverage, not proof of eventual orphan closure (see #1516).

### #1502

- **Source-body Escape cause:** Passing dependency-vetting results were only logged, not stored, posted, or sent to reviewers; tests mocked success without checking that evidence or the missing-evidence review path.
- **Source-body check:** The body requests ship/review tests for exact-head vetting evidence delivery and for refusing a builder fix when reviewer findings report missing gate evidence.
- **Provisional failure class:** Missing conductor evidence repeatedly blocks review.
- **Fix evidence:** [PR #1569](https://github.com/mkny13/mahler/pull/1569), local commit `c30c450a67a0`. Related coverage only; the closing fix remains unknown.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/c30c450a67a0ce57c97f416ce2017b6f34a5ef44/tests/test_ship.py#L3853), `test_evidence_only_review_failure_gets_fresh_review_on_unchanged_head`. Creates an evidence-only failed review, verifies no fix launch and a dependency-vetting wait, then advances time; asserts cached review clears, clean gate evidence is stored and a fresh review starts on the unchanged head. This is related coverage, not an established closing fix for #1502.

### #1506

- **Source-body Escape cause:** Without a stored personal Copilot login, the CLI fell back to `gh auth token` from the App-backed `GH_CONFIG_DIR`; its 403 log format escaped narrow parsing and charged attempts.
- **Source-body check:** The body names Copilot-auth tests for 403 parsing, held-platform/no-attempt behavior, and keeping the App token out of Copilot's auth environment.
- **Provisional failure class:** Copilot App-token failure and attempt accounting.
- **Fix evidence:** [PR #1511](https://github.com/mkny13/mahler/pull/1511), local commit `c75164e7bf91`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/c75164e7bf9114000a2367fef4d2ea9813db3900/tests/test_copilot_auth.py#L227), `test_copilot_auth_failure_holds_platform_and_costs_no_attempt`. Injects the CLI-user-login 403; asserts auth_denied, zero attempts, a platform hold and one login notification. The same commit tests that personal Copilot receives neither App-token environment values nor a populated gh config.

### #1507

- **Source-body Escape cause:** `cline-free` pinned a model based on a one-time assumption; there was no free-list sync or audit, so the change to paid status went unnoticed.
- **Source-body check:** The body names free-list retrieval/fallback/error-classification tests and a platform-audit check for pinned models absent from the probed free catalog.
- **Provisional failure class:** Provider free-model status changes after selection.
- **Fix evidence:** [PR #1508](https://github.com/mkny13/mahler/pull/1508), local commit `3b4e8966ecca`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/3b4e8966ecca860fcef767ce2d1b093c0c120032/tests/test_cline_free.py#L92), `test_validated_candidate_is_reprobed_before_each_launch`. A previously valid model fails the next probe; asserts probing occurs again before selection, a second model is selected and the rejected model is persisted. Adjacent tests cover positive-cost logs and no remaining free models.

### #1512

- **Source-body Escape cause:** The default-account probe inherited the owner's personal `gh` login because `config.run_env` returned `None`, unlike App-backed runs with an empty `GH_CONFIG_DIR`; this could clear the Copilot hold prematurely.
- **Source-body check:** Although the body has no dedicated Escape cause/Check headings, its Plan and Test sections require an empty-`GH_CONFIG_DIR`, credential-free probe and name `tests.test_copilot_auth` coverage that a failed probe preserves the hold and HOLD record.
- **Provisional failure class:** Ambient identity contaminates authentication probe.
- **Fix evidence:** [PR #1513](https://github.com/mkny13/mahler/pull/1513), local commit `4167fb76fc8d`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/4167fb76fc8df0fa48148910747c078caf1efa6f/tests/test_copilot_auth.py#L123), `test_default_probe_cannot_use_ambient_credentials_to_release_hold`. Seeds another identity in ambient credentials; the fake subprocess would succeed if those leaked. Asserts a private empty gh directory, stripped credential variables, unchanged parent environment, cleanup, and retention of the auth hold on failed/indeterminate results.

### #1516

- **Source-body Escape cause:** After #1500 made done-item PRs eligible for orphan handling, a one-time marker silenced later alerts permanently and the path did not close unowned PRs. The body says it is unknown whether the initial ping preceded issue #757 closing.
- **Source-body check:** The body names a ship regression for one ping followed by one idempotent close, with safeguards for young, draft, bot-branch, dry-run, and rebuild-window PRs.
- **Provisional failure class:** Orphan notification lacks eventual closure.
- **Fix evidence:** [PR #1517](https://github.com/mkny13/mahler/pull/1517), local commit `3bbee0c3c79d`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/3bbee0c3c79d0c466cb498050c44ab8d87d4c928/tests/test_ship.py#L3992), `test_done_orphan_pings_then_closes_once`. Runs four scans of a conflicting PR owned by a done/shipped item; asserts one notification, closure only after the first scan, exactly one close event and a persisted closed marker. Adjacent negative cases protect live, young, draft and unrelated PRs.

### #1523

- **Source-body Escape cause:** Existing launch tests covered canary/breaker behavior but not item-level backoff/parking; fetch tests assumed valid remotes and missed SSH denial and HTTPS fallback.
- **Source-body check:** The body names runner tests for SSH-denial fallback and tick/launch-health tests for repeated failures progressing to waiting, parked, and a ping.
- **Provisional failure class:** Repeated launch preparation failure has no bounded recovery.
- **Fix evidence:** [PR #1524](https://github.com/mkny13/mahler/pull/1524), local commit `3a2b2be34025`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/3a2b2be34025c95ed160217eb4a9ef4671398ca4/tests/test_launch_health.py#L205), `test_item_backs_off_then_parks_with_ping_and_resume_resets`. Injects denied SSH fetch; asserts an initial launch wait, parking and notification after repeated failures, another item remains ready, and explicit resume clears the failure counter. A separate assertion checks increasing 15/30-minute delays.

### #1560

- **Source-body Escape cause:** `GH.dependency_files` rev-parsed refs rather than fetching them; existing fixtures used local commits or mocked the helper. The body says which SHA was absent in production is not established.
- **Source-body check:** The body requests a remote-only-head/stale-target regression and failed-fetch checks in `tests/test_ship.py`, plus repository checks.
- **Provisional failure class:** Dependency snapshot reads stale or missing Git revisions.
- **Fix evidence:** [PR #1568](https://github.com/mkny13/mahler/pull/1568), local commit `74cce61bd7ce`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/74cce61bd7cedac7c9a830860464878177d8b6c4/tests/test_ship.py#L4660), `test_dependency_files_fetches_remote_only_head_and_stale_target`. Uses disposable real Git repositories with a moved target and remote-only PR head. Asserts exact before/after package versions, unchanged consumer HEAD, and errors for invalid/missing heads and unavailable origin.

### #1561

- **Source-body Escape cause:** Tests required permanent parking rather than recovery; `waits.recheck` handled waiting but not parked items, and the hold text omitted upstream cause. Whether incidents were introduced by #1502 is stated as unproven.
- **Source-body check:** The body requests ship/waits lifecycle tests for recovery, backstop, persistence, fresh review, and negative migration cases, plus console diagnostics coverage.
- **Provisional failure class:** Dependency-vetting wait cannot recover.
- **Fix evidence:** [PR #1569](https://github.com/mkny13/mahler/pull/1569), local commit `c30c450a67a0`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/c30c450a67a0ce57c97f416ce2017b6f34a5ef44/tests/test_ship.py#L3750), `test_vetting_gate_failure_waits_then_recovers_on_same_head`. Injects snapshot lookup failure, verifies waiting with released lease and no merge, advances the retry clock and repairs the gate; asserts return to verifying on the same head, removal of the wait record and no duplicate comment.

### #1570

- **Source-body Escape cause:** Existing tests covered gate-detail failures and successful evidence wakes, but not a failing evidence-kind wake; `vetting_reason` selected by kind before reading detail.
- **Source-body check:** The body requests wait and ship tests for a failed evidence wake that preserves the unsupported-lockfile detail and escalation evidence.
- **Provisional failure class:** Wait wake classification erases concrete vetting cause.
- **Fix evidence:** [PR #1573](https://github.com/mkny13/mahler/pull/1573), local commit `ce98dafa77bb`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/ce98dafa77bbbea509c884905dc3baa409ad9fd3/tests/test_ship.py#L3798), `test_evidence_wait_failing_on_lockfile_keeps_cause_and_escalates_once`. Starts an evidence-kind wait whose wake fails on a lockfile; asserts the concrete path and fix text remain in persisted reasons, the original wait age survives, only one new comment appears and eventual escalation pings once.

### #1581

- **Source-body Escape cause:** `pnpm-lock.yaml` was explicitly unsupported in the initial vetting implementation, and the parser was not updated when a pnpm project was onboarded.
- **Source-body check:** The body names dependency-vetting tests for pnpm additions, version bumps, real-diff fixtures, and invalid/unsupported resolutions.
- **Provisional failure class:** pnpm direct dependency evidence unsupported.
- **Fix evidence:** [PR #1587](https://github.com/mkny13/mahler/pull/1587), local commit `d8a0868fbeda`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/d8a0868fbedabd036e637f43c6e80e8c71a25f3f/tests/test_dependency_vetting.py#L428), `test_registry_and_osv_pipeline`. Runs pnpm fixtures through registry and advisory lookups; asserts the exact resolved version reaches the request, one finding and two calls, and blocking when the package is too recent or vulnerable. Parser cases cover peer suffixes and ambiguous sources.

### #1582

- **Source-body Escape cause:** Vetting initially relied on manifests/direct dependencies and missed npm/Python lockfile-only transitive changes; wake logic treated a `None` gate result as resolved without checking evidence change.
- **Source-body check:** The body names tests for detecting a transitive `package-lock.json` change and escalating an unchanged-evidence wait instead of looping.
- **Provisional failure class:** Transitive-only lockfile changes omitted from evidence.
- **Fix evidence:** [PR #1584](https://github.com/mkny13/mahler/pull/1584), local commit `20c3f946b588`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/20c3f946b588cdfd5a6f8cfc3373435430f99c51/tests/test_dependency_vetting.py#L71), `test_transitive_npm_lock_changes_are_vetted`. Varies package-lock/shrinkwrap, nested locations and addition/version bump with an empty direct-dependency manifest; asserts one publisher finding and two metadata/advisory calls. The same commit covers uv/poetry transitive changes and refusal of custom registries.

### #1583

- **Source-body Escape cause:** The smoke trap killed the seed process before its cleanup `finally`; the detached `mahler.discuss` worker escaped the process-group kill, and CI checked only the journey's exit code.
- **Source-body check:** The body requests a discuss/seed or Supervisor test asserting the worker and its temporary DB are removed after the run.
- **Provisional failure class:** Background helper ownership and cleanup.
- **Fix evidence:** [PR #1607](https://github.com/mkny13/mahler/pull/1607), local commit `f13a55b6d694`. The commit message explicitly names #1583 as the earlier issue; this is follow-up coverage, not a confirmed original fix.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/f13a55b6d694960629b38898e39122c3af81cf99/tests/test_runner.py#L1440), `test_detached_child_after_leader_exit_is_reaped`. Creates a real detached helper, waits for its marker, verifies it is discoverable after leader exit and then that reaping leaves no matching processes. This commit explicitly identifies itself as a follow-up to #1583, not its original closing fix.

### #1589

- **Source-body Escape cause:** No-platform availability was only a tick-local transient log/hold; a permanently budget-refused or disabled pinned platform had no durable wait or operator notification.
- **Source-body check:** The body names a capacity test advancing past four hours and asserting one marked GitHub comment and high-priority ping, with cleanup on recovery.
- **Provisional failure class:** Hard platform pin silently stalls scheduling.
- **Fix evidence:** [PR #1590](https://github.com/mkny13/mahler/pull/1590), local commit `b0f462d2e3c9`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/b0f462d2e3c90cd1d15e26fdcc32aeb47c7ac121/tests/test_tick_capacity.py#L34), `test_pinned_hard_blocked_platform_alerts_and_comments_after_threshold`. Checks hard-blocked pins do not launch, initially record a timestamp without alerts, then comment and send one high-priority notification after the threshold while preserving the requested pin.

### #1593

- **Source-body Escape cause:** Repo-wide CI was checked only after max attempts and matched top-level check names, not failed steps; tests also omitted requeueing `ci_failed` items when base CI recovered.
- **Source-body check:** The body names CI-blocker/ship tests for same-step holds without attempt cost, different-step non-matches, one-time requeue on green base, and no repeated requeue.
- **Provisional failure class:** Repo-wide CI failure leaves failed dependents stranded.
- **Fix evidence:** [PR #1595](https://github.com/mkny13/mahler/pull/1595), local commit `691bd7f8ecdb`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/691bd7f8ecdb3df24beda69ccfd81d5d147914df/tests/test_ci_blockers.py#L255), `test_ci_failed_item_requeued_once_when_base_green`. Starts with a failed CI item and recovers the base; asserts the item returns to verifying with attempts reset. Adjacent tests retain failures while base is red, avoid repeated recovery and exclude other failure classes.

### #1594

- **Source-body Escape cause:** Post-merge monitoring was gated by a disabled-by-default project setting and watched deployments/custom commands, not default-branch GitHub Actions workflow runs.
- **Source-body check:** The body requests a test for a failing workflow on a project with default post-merge settings, asserting a linked bug and ping while green reruns stay quiet.
- **Provisional failure class:** Default-branch deploy monitoring depends on optional configuration.
- **Fix evidence:** [PR #1596](https://github.com/mkny13/mahler/pull/1596), local commit `c14e4fbd58d3`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/c14e4fbd58d392fe7c0972865ad9f51cb30e2411/tests/test_post_merge.py#L63), `test_default_branch_workflow_failure_noticed_without_post_merge_config`. Without a phased post-merge row, observes a failed deploy workflow and asserts a single labeled bug containing workflow/run evidence and a high-priority notification. Other cases suppress green/active reruns and test monitoring during a phased-check pause.

### #1597

- **Source-body Escape cause:** Existing reap tests covered children in the shell's process group, not detached sessions, PPID-1 descendants, or cleanup after normal exits.
- **Source-body check:** The body names runner/watchdog/janitor tests for detached run-marked children, out-of-group descendants, and PPID-1 cleanup while preserving active runs and host services.
- **Provisional failure class:** Descendant reaping needs stable process ownership.
- **Fix evidence:** [PR #1607](https://github.com/mkny13/mahler/pull/1607), local commit `f13a55b6d694`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/f13a55b6d694960629b38898e39122c3af81cf99/tests/test_runner.py#L1558), `test_pid_reuse_never_gets_signalled`. Asserts a reused PID is never signalled. Companion real detached-child tests exercise reaping after leader exit; janitor tests preserve active/reused/unrecorded processes, and watchdog tests enforce reaping before finalization. Darwin-native helper tests are platform-specific.

### #1610

- **Source-body Escape cause:** CI-RETRY was recorded as an ordinary failed attempt rather than routed to rerun, and an unchanged head was charged again without checking whether its failed job had been rerun.
- **Source-body check:** The body requests a ship/finalize regression where a CI-RETRY followed by an unchanged head triggers failed-job rerun rather than item failure.
- **Provisional failure class:** Retry selector confuses sibling workflow evidence.
- **Fix evidence:** [PR #1614](https://github.com/mkny13/mahler/pull/1614), local commit `217dd89b81ea`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/217dd89b81ea6e4c509dac2de0daa5c11d704d69/tests/test_ship.py#L1343), `test_unchanged_head_at_attempt_limit_reruns_with_sibling_workflow`. At the attempt limit with a sibling workflow on the unchanged head, asserts failed-job rerun of run 10, verifying state with attempts restored to two, and no fix launch. The finalize test also exercises the real selector handoff.

### #1612

- **Source-body Escape cause:** Workflow failure deduplication used a shared marker and exact generated-comment match, missing existing/manual issues; the watcher reported failures but did not detect green recovery or resume blocked items.
- **Source-body check:** The body names post-merge tests for reusing an existing issue and rechecking/resuming a `needs_you` item when the workflow turns green.
- **Provisional failure class:** Workflow incident deduplication and recovery identity.
- **Fix evidence:** [PR #1616](https://github.com/mkny13/mahler/pull/1616), local commit `f6fcbac548b1`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/f6fcbac548b154bfb33cd875a1db84f6c5eeeb7b/tests/test_post_merge.py#L260), `test_workflow_green_rechecks_and_resumes_needs_you_item`. After workflow recovery, asserts a needs-you item returns to inbox, stale sorting is cleared, one evidence comment appears and one recovery event is recorded. Companion tests dedupe an existing open issue and prevent old green evidence overriding newer red evidence.

### #1617

- **Source-body Escape cause:** Fallback tests mocked immediate verification and missed a slow verify inside `scheduler.run_pass`; the 300-second verify timeout matched the pass budget and could unwind before failure finalization.
- **Source-body check:** The body names fallback/watchdog tests for bounded verify timeout/finalization and concurrent completion of another project's run.
- **Provisional failure class:** Synchronous fallback verification exhausts watchdog budget.
- **Fix evidence:** [PR #1620](https://github.com/mkny13/mahler/pull/1620), local commit `d4f2b0ce84ce`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/d4f2b0ce84ce45817d3a3d2dae9a3b9b1d6a345c/tests/test_watchdog.py#L750), `test_timeout_does_not_block_other_project_and_never_restarts`. Runs a timed-out fallback alongside another project; asserts the other run ends and reaches verifying, fallback starts only once, timeout charges one attempt and returns its item to ready, and verifier state/children are cleared.

## Remaining evidence limits

Raw issue comments and closing cross-references were not fetched, so they do not
support this synthesis. The named checks above are source-body descriptions, not
an independent re-audit of each issue's final test diff; locally inspected
regression assertions remain listed separately. Do not treat either evidence set
as proof that every path in a provisional failure class is covered. In
particular, #1502 has related coverage but no established closing fix; #1583 has
follow-up coverage only. The final synthesis and any gate-improvement proposals
remain out of scope.
