# Escaped-bug evidence inventory, batch 1

**Partial evidence review:** This inventory supports [#1809](https://github.com/mkny13/mahler/issues/1809). Local fix commits and concrete regression assertions have now been inspected for all 28 entries. Source issue bodies/comments were not supplied as admitted evidence; this run prohibits fetching raw issue comments. Their stated analysis remains **unknown (unreviewed)**, not absent. Fix relationships below are local-history candidates unless explicitly supported by a source-number reference in the commit message. The source body/comment review is still required before this inventory is complete. No gate-improvement issues were filed.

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

The repeated source-analysis fields below deliberately distinguish **unreviewed**
from **absent after inspection**. None can yet be marked absent. Failure classes
are provisional behavioral classifications supported by the inspected test, not
claims about the author's stated escape analysis.

### #1472

- **Body/comment evidence:** unknown (unreviewed); source is [#1472](https://github.com/mkny13/mahler/issues/1472), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Repeated post-merge failures create duplicate incidents.
- **Fix evidence:** [PR #1474](https://github.com/mkny13/mahler/pull/1474), local commit `142e4405dfc5`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/142e4405dfc5009dc0b07c45b31c3e052e6dd680/tests/test_post_merge.py#L380), `test_post_merge_failure_dedupes_against_open_bug_with_comment`. Reports failures for two source items and retries the second; asserts one issue creation, one comment, preserved original title, and a consecutive-failure count of two. The same diff tests skipping post-merge registration for remediation bugs and a single pause alert.

### #1477

- **Body/comment evidence:** unknown (unreviewed); source is [#1477](https://github.com/mkny13/mahler/issues/1477), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Unsupported Gradle/Google Maven evidence.
- **Fix evidence:** [PR #1480](https://github.com/mkny13/mahler/pull/1480), local commit `750ac99f95a5`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/750ac99f95a50bbdff2c744d632d2ecf5c584c04/tests/test_dependency_vetting.py#L713), `test_google_maven_catalog_vetting`. Exercises Google Maven catalog vetting with fixture metadata; asserts no block, a publication date, Google publisher and source URL, then a blocking result for failing evidence. Adjacent cases reject missing or mismatched history.

### #1481

- **Body/comment evidence:** unknown (unreviewed); source is [#1481](https://github.com/mkny13/mahler/issues/1481), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** CI retry selection without a green baseline.
- **Fix evidence:** [PR #1482](https://github.com/mkny13/mahler/pull/1482), local commit `d50fc07f59cf`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/d50fc07f59cf8db11f3ab959f1814980d8917df1/tests/test_ship.py#L1297), `test_ci_rerun_checks_without_baseline_precedes_fix_charge`. Asserts one failed-job rerun before any red-CI handling or fix launch and zero attempts charged; after the retry allowance is consumed, a fix starts and one attempt is charged.

### #1483

- **Body/comment evidence:** unknown (unreviewed); source is [#1483](https://github.com/mkny13/mahler/issues/1483), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Post-merge pause recovery and overdue state.
- **Fix evidence:** [PR #1489](https://github.com/mkny13/mahler/pull/1489), local commit `a87adf5824c6`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/a87adf5824c6251a0c27c27003e737a853f32091/tests/test_post_merge.py#L464), `test_resume_settles_overdue_checks_without_bug_or_streak_cascade`. Resumes a paused project; asserts an overdue check becomes FAIL/paused_expired, no additional bug is created, the failure streak resets, and a resume event records the settled count.

### #1484

- **Body/comment evidence:** unknown (unreviewed); source is [#1484](https://github.com/mkny13/mahler/issues/1484), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Deployment lookup errors lose diagnostic class.
- **Fix evidence:** [PR #1491](https://github.com/mkny13/mahler/pull/1491), local commit `80f4abe94754`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/80f4abe94754ddfc83c73f63645591dadd5dd2ea/tests/test_post_merge.py#L158), `test_live_lookup_http_403_recorded_in_summary_and_failure_event_without_payload`. Injects a provider HTTP 403 containing a sentinel secret, then advances past timeout and recreates context; asserts the diagnostic survives into summary, issue and event without the payload secret.

### #1485

- **Body/comment evidence:** unknown (unreviewed); source is [#1485](https://github.com/mkny13/mahler/issues/1485), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Expired login misclassified as completed work.
- **Fix evidence:** [PR #1490](https://github.com/mkny13/mahler/pull/1490), local commit `a27ff3612034`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/a27ff36120341bc19bdf37ad1d2310f1df127df6/tests/test_cline_auth.py#L78), `test_reauth_holds_platform_lastingly_pings_once_and_costs_no_attempt`. Asserts reauthentication failure ends with auth_denied, costs zero attempts, persists an auth hold beyond 30 days and sends one high-priority login notification; a repeated failure does not notify again. Separate fallback cases distinguish errored runs with and without new work.

### #1486

- **Body/comment evidence:** unknown (unreviewed); source is [#1486](https://github.com/mkny13/mahler/issues/1486), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Stale review evidence survives explicit retry.
- **Fix evidence:** [PR #1495](https://github.com/mkny13/mahler/pull/1495), local commit `4d6453f1a75a`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/4d6453f1a75a05b07fa640b033289fbf235768a7/tests/test_ship.py#L6459), `test_retry_re_evaluates_gate_and_triggers_fresh_review_on_unchanged_head`. Retries an unchanged head; asserts the gate runs again, cached review and fix charge are cleared, a fresh review is selected and attempts remain zero without a repeated-blocking alert.

### #1498

- **Body/comment evidence:** unknown (unreviewed); source is [#1498](https://github.com/mkny13/mahler/issues/1498), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Paused permission incidents hide actionable state.
- **Fix evidence:** [PR #1505](https://github.com/mkny13/mahler/pull/1505), local commit `3c33002c5bc3`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/3c33002c5bc361377e5ba1e3f480026936cc8b60/tests/test_post_merge.py#L74), `test_paused_permission_incident_retry_restart_and_recovery`. Checks HTTP 403 diagnosis and persistent permission request, failed notification retry, restart persistence and recovery. Recovery clears diagnosis and settles the overdue check as paused_expired rather than PASS.

### #1500

- **Body/comment evidence:** unknown (unreviewed); source is [#1500](https://github.com/mkny13/mahler/issues/1500), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Completed-item PR ownership suppresses orphan handling.
- **Fix evidence:** [PR #1503](https://github.com/mkny13/mahler/pull/1503), local commit `9137c464b398`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/9137c464b39856b057cf4d39e5458186b17a27ca/tests/test_ship.py#L3805), `test_only_live_items_own_prs_including_shared_references`. Iterates item states and shared PR references; asserts only done/shipped ownership permits an unowned-PR notification and marker. This is ownership/notification coverage, not proof of eventual orphan closure (see #1516).

### #1502

- **Body/comment evidence:** unknown (unreviewed); source is [#1502](https://github.com/mkny13/mahler/issues/1502), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Missing conductor evidence repeatedly blocks review.
- **Fix evidence:** [PR #1569](https://github.com/mkny13/mahler/pull/1569), local commit `c30c450a67a0`. Related coverage only; the closing fix remains unknown.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/c30c450a67a0ce57c97f416ce2017b6f34a5ef44/tests/test_ship.py#L3853), `test_evidence_only_review_failure_gets_fresh_review_on_unchanged_head`. Creates an evidence-only failed review, verifies no fix launch and a dependency-vetting wait, then advances time; asserts cached review clears, clean gate evidence is stored and a fresh review starts on the unchanged head. This is related coverage, not an established closing fix for #1502.

### #1506

- **Body/comment evidence:** unknown (unreviewed); source is [#1506](https://github.com/mkny13/mahler/issues/1506), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Copilot App-token failure and attempt accounting.
- **Fix evidence:** [PR #1511](https://github.com/mkny13/mahler/pull/1511), local commit `c75164e7bf91`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/c75164e7bf9114000a2367fef4d2ea9813db3900/tests/test_copilot_auth.py#L227), `test_copilot_auth_failure_holds_platform_and_costs_no_attempt`. Injects the CLI-user-login 403; asserts auth_denied, zero attempts, a platform hold and one login notification. The same commit tests that personal Copilot receives neither App-token environment values nor a populated gh config.

### #1507

- **Body/comment evidence:** unknown (unreviewed); source is [#1507](https://github.com/mkny13/mahler/issues/1507), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Provider free-model status changes after selection.
- **Fix evidence:** [PR #1508](https://github.com/mkny13/mahler/pull/1508), local commit `3b4e8966ecca`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/3b4e8966ecca860fcef767ce2d1b093c0c120032/tests/test_cline_free.py#L92), `test_validated_candidate_is_reprobed_before_each_launch`. A previously valid model fails the next probe; asserts probing occurs again before selection, a second model is selected and the rejected model is persisted. Adjacent tests cover positive-cost logs and no remaining free models.

### #1512

- **Body/comment evidence:** unknown (unreviewed); source is [#1512](https://github.com/mkny13/mahler/issues/1512), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Ambient identity contaminates authentication probe.
- **Fix evidence:** [PR #1513](https://github.com/mkny13/mahler/pull/1513), local commit `4167fb76fc8d`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/4167fb76fc8df0fa48148910747c078caf1efa6f/tests/test_copilot_auth.py#L123), `test_default_probe_cannot_use_ambient_credentials_to_release_hold`. Seeds another identity in ambient credentials; the fake subprocess would succeed if those leaked. Asserts a private empty gh directory, stripped credential variables, unchanged parent environment, cleanup, and retention of the auth hold on failed/indeterminate results.

### #1516

- **Body/comment evidence:** unknown (unreviewed); source is [#1516](https://github.com/mkny13/mahler/issues/1516), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Orphan notification lacks eventual closure.
- **Fix evidence:** [PR #1517](https://github.com/mkny13/mahler/pull/1517), local commit `3bbee0c3c79d`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/3bbee0c3c79d0c466cb498050c44ab8d87d4c928/tests/test_ship.py#L3992), `test_done_orphan_pings_then_closes_once`. Runs four scans of a conflicting PR owned by a done/shipped item; asserts one notification, closure only after the first scan, exactly one close event and a persisted closed marker. Adjacent negative cases protect live, young, draft and unrelated PRs.

### #1523

- **Body/comment evidence:** unknown (unreviewed); source is [#1523](https://github.com/mkny13/mahler/issues/1523), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Repeated launch preparation failure has no bounded recovery.
- **Fix evidence:** [PR #1524](https://github.com/mkny13/mahler/pull/1524), local commit `3a2b2be34025`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/3a2b2be34025c95ed160217eb4a9ef4671398ca4/tests/test_launch_health.py#L205), `test_item_backs_off_then_parks_with_ping_and_resume_resets`. Injects denied SSH fetch; asserts an initial launch wait, parking and notification after repeated failures, another item remains ready, and explicit resume clears the failure counter. A separate assertion checks increasing 15/30-minute delays.

### #1560

- **Body/comment evidence:** unknown (unreviewed); source is [#1560](https://github.com/mkny13/mahler/issues/1560), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Dependency snapshot reads stale or missing Git revisions.
- **Fix evidence:** [PR #1568](https://github.com/mkny13/mahler/pull/1568), local commit `74cce61bd7ce`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/74cce61bd7cedac7c9a830860464878177d8b6c4/tests/test_ship.py#L4660), `test_dependency_files_fetches_remote_only_head_and_stale_target`. Uses disposable real Git repositories with a moved target and remote-only PR head. Asserts exact before/after package versions, unchanged consumer HEAD, and errors for invalid/missing heads and unavailable origin.

### #1561

- **Body/comment evidence:** unknown (unreviewed); source is [#1561](https://github.com/mkny13/mahler/issues/1561), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Dependency-vetting wait cannot recover.
- **Fix evidence:** [PR #1569](https://github.com/mkny13/mahler/pull/1569), local commit `c30c450a67a0`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/c30c450a67a0ce57c97f416ce2017b6f34a5ef44/tests/test_ship.py#L3750), `test_vetting_gate_failure_waits_then_recovers_on_same_head`. Injects snapshot lookup failure, verifies waiting with released lease and no merge, advances the retry clock and repairs the gate; asserts return to verifying on the same head, removal of the wait record and no duplicate comment.

### #1570

- **Body/comment evidence:** unknown (unreviewed); source is [#1570](https://github.com/mkny13/mahler/issues/1570), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Wait wake classification erases concrete vetting cause.
- **Fix evidence:** [PR #1573](https://github.com/mkny13/mahler/pull/1573), local commit `ce98dafa77bb`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/ce98dafa77bbbea509c884905dc3baa409ad9fd3/tests/test_ship.py#L3798), `test_evidence_wait_failing_on_lockfile_keeps_cause_and_escalates_once`. Starts an evidence-kind wait whose wake fails on a lockfile; asserts the concrete path and fix text remain in persisted reasons, the original wait age survives, only one new comment appears and eventual escalation pings once.

### #1581

- **Body/comment evidence:** unknown (unreviewed); source is [#1581](https://github.com/mkny13/mahler/issues/1581), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** pnpm direct dependency evidence unsupported.
- **Fix evidence:** [PR #1587](https://github.com/mkny13/mahler/pull/1587), local commit `d8a0868fbeda`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/d8a0868fbedabd036e637f43c6e80e8c71a25f3f/tests/test_dependency_vetting.py#L428), `test_registry_and_osv_pipeline`. Runs pnpm fixtures through registry and advisory lookups; asserts the exact resolved version reaches the request, one finding and two calls, and blocking when the package is too recent or vulnerable. Parser cases cover peer suffixes and ambiguous sources.

### #1582

- **Body/comment evidence:** unknown (unreviewed); source is [#1582](https://github.com/mkny13/mahler/issues/1582), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Transitive-only lockfile changes omitted from evidence.
- **Fix evidence:** [PR #1584](https://github.com/mkny13/mahler/pull/1584), local commit `20c3f946b588`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/20c3f946b588cdfd5a6f8cfc3373435430f99c51/tests/test_dependency_vetting.py#L71), `test_transitive_npm_lock_changes_are_vetted`. Varies package-lock/shrinkwrap, nested locations and addition/version bump with an empty direct-dependency manifest; asserts one publisher finding and two metadata/advisory calls. The same commit covers uv/poetry transitive changes and refusal of custom registries.

### #1583

- **Body/comment evidence:** unknown (unreviewed); source is [#1583](https://github.com/mkny13/mahler/issues/1583), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Background helper ownership and cleanup.
- **Fix evidence:** [PR #1607](https://github.com/mkny13/mahler/pull/1607), local commit `f13a55b6d694`. The commit message explicitly names #1583 as the earlier issue; this is follow-up coverage, not a confirmed original fix.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/f13a55b6d694960629b38898e39122c3af81cf99/tests/test_runner.py#L1440), `test_detached_child_after_leader_exit_is_reaped`. Creates a real detached helper, waits for its marker, verifies it is discoverable after leader exit and then that reaping leaves no matching processes. This commit explicitly identifies itself as a follow-up to #1583, not its original closing fix.

### #1589

- **Body/comment evidence:** unknown (unreviewed); source is [#1589](https://github.com/mkny13/mahler/issues/1589), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Hard platform pin silently stalls scheduling.
- **Fix evidence:** [PR #1590](https://github.com/mkny13/mahler/pull/1590), local commit `b0f462d2e3c9`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/b0f462d2e3c90cd1d15e26fdcc32aeb47c7ac121/tests/test_tick_capacity.py#L34), `test_pinned_hard_blocked_platform_alerts_and_comments_after_threshold`. Checks hard-blocked pins do not launch, initially record a timestamp without alerts, then comment and send one high-priority notification after the threshold while preserving the requested pin.

### #1593

- **Body/comment evidence:** unknown (unreviewed); source is [#1593](https://github.com/mkny13/mahler/issues/1593), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Repo-wide CI failure leaves failed dependents stranded.
- **Fix evidence:** [PR #1595](https://github.com/mkny13/mahler/pull/1595), local commit `691bd7f8ecdb`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/691bd7f8ecdb3df24beda69ccfd81d5d147914df/tests/test_ci_blockers.py#L255), `test_ci_failed_item_requeued_once_when_base_green`. Starts with a failed CI item and recovers the base; asserts the item returns to verifying with attempts reset. Adjacent tests retain failures while base is red, avoid repeated recovery and exclude other failure classes.

### #1594

- **Body/comment evidence:** unknown (unreviewed); source is [#1594](https://github.com/mkny13/mahler/issues/1594), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Default-branch deploy monitoring depends on optional configuration.
- **Fix evidence:** [PR #1596](https://github.com/mkny13/mahler/pull/1596), local commit `c14e4fbd58d3`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/c14e4fbd58d392fe7c0972865ad9f51cb30e2411/tests/test_post_merge.py#L63), `test_default_branch_workflow_failure_noticed_without_post_merge_config`. Without a phased post-merge row, observes a failed deploy workflow and asserts a single labeled bug containing workflow/run evidence and a high-priority notification. Other cases suppress green/active reruns and test monitoring during a phased-check pause.

### #1597

- **Body/comment evidence:** unknown (unreviewed); source is [#1597](https://github.com/mkny13/mahler/issues/1597), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Descendant reaping needs stable process ownership.
- **Fix evidence:** [PR #1607](https://github.com/mkny13/mahler/pull/1607), local commit `f13a55b6d694`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/f13a55b6d694960629b38898e39122c3af81cf99/tests/test_runner.py#L1558), `test_pid_reuse_never_gets_signalled`. Asserts a reused PID is never signalled. Companion real detached-child tests exercise reaping after leader exit; janitor tests preserve active/reused/unrecorded processes, and watchdog tests enforce reaping before finalization. Darwin-native helper tests are platform-specific.

### #1610

- **Body/comment evidence:** unknown (unreviewed); source is [#1610](https://github.com/mkny13/mahler/issues/1610), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Retry selector confuses sibling workflow evidence.
- **Fix evidence:** [PR #1614](https://github.com/mkny13/mahler/pull/1614), local commit `217dd89b81ea`. The commit message explicitly references this source issue.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/217dd89b81ea6e4c509dac2de0daa5c11d704d69/tests/test_ship.py#L1343), `test_unchanged_head_at_attempt_limit_reruns_with_sibling_workflow`. At the attempt limit with a sibling workflow on the unchanged head, asserts failed-job rerun of run 10, verifying state with attempts restored to two, and no fix launch. The finalize test also exercises the real selector handoff.

### #1612

- **Body/comment evidence:** unknown (unreviewed); source is [#1612](https://github.com/mkny13/mahler/issues/1612), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Workflow incident deduplication and recovery identity.
- **Fix evidence:** [PR #1616](https://github.com/mkny13/mahler/pull/1616), local commit `f6fcbac548b1`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/f6fcbac548b154bfb33cd875a1db84f6c5eeeb7b/tests/test_post_merge.py#L260), `test_workflow_green_rechecks_and_resumes_needs_you_item`. After workflow recovery, asserts a needs-you item returns to inbox, stale sorting is cleared, one evidence comment appears and one recovery event is recorded. Companion tests dedupe an existing open issue and prevent old green evidence overriding newer red evidence.

### #1617

- **Body/comment evidence:** unknown (unreviewed); source is [#1617](https://github.com/mkny13/mahler/issues/1617), closedAt recorded in the selection table.
- **Escape cause (stated):** unknown (unreviewed).
- **Check that now catches it (stated):** unknown (unreviewed).
- **Provisional failure class:** Synchronous fallback verification exhausts watchdog budget.
- **Fix evidence:** [PR #1620](https://github.com/mkny13/mahler/pull/1620), local commit `d4f2b0ce84ce`. Candidate relationship inferred from the local commit subject and regression scenario; source closing link unverified.
- **Mechanical-check evidence (inspected):** [historical test](https://github.com/mkny13/mahler/blob/d4f2b0ce84ce45817d3a3d2dae9a3b9b1d6a345c/tests/test_watchdog.py#L750), `test_timeout_does_not_block_other_project_and_never_restarts`. Runs a timed-out fallback alongside another project; asserts the other run ends and reaches verifying, fallback starts only once, timeout charges one attempt and returns its item to ready, and verifier state/children are cleared.

## Outstanding source review

The source bodies, admitted comments, and closing cross-references for all 28
issues still need inspection. The conductor must supply those as admitted evidence;
this run cannot obtain raw comments under its instructions. Do not interpret that
restriction as missing analysis in the source, or the candidate tests as proof that
the entire escaped failure class is covered. In particular, #1502 has related
coverage but no established closing fix; #1583 has follow-up coverage only.
The final synthesis and any gate-improvement proposals remain out of scope.
