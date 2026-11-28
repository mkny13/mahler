# Escaped-bug evidence inventory, batch 1

**Incomplete:** This is a metadata and candidate-fix inventory for [#1809](https://github.com/mkny13/mahler/issues/1809), not a completed evidence review. The run was supplied only the admitted context for #1812 and prohibited fetching raw issue comments. Source issue bodies and comments have not been inspected. In every row below, the stated **Escape cause**, **Check that now catches it**, body/comment evidence, confirmed linked fix, and mechanical-check evidence are **unknown**. A title-derived class is a lead for the synthesis, not a verified cause or coverage claim. No gate-improvement issues were filed.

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

## Local history leads

These are **candidate** fixes, matched by title or issue number in the local first-parent commit history, not confirmed links from the source issues. The listed test files changed in the corresponding commits; their presence alone does not establish a check for the escape. Other tests may also be relevant. No candidate was established for #1484, #1502, or #1582. For #1583, #1607 is a title-described follow-up, not necessarily its original fix.

| Source | Candidate PR | Changed test files |
|---|---|---|
| #1472 | [#1474](https://github.com/mkny13/mahler/pull/1474) | `tests/test_post_merge.py` |
| #1477 | [#1480](https://github.com/mkny13/mahler/pull/1480) | `tests/test_dependency_vetting.py`, `tests/test_review.py`, `tests/test_ship.py` |
| #1481 | [#1482](https://github.com/mkny13/mahler/pull/1482) | `tests/test_gh.py`, `tests/test_ship.py` |
| #1483 | [#1489](https://github.com/mkny13/mahler/pull/1489) | `tests/test_cli_status.py`, `tests/test_console_boundary.py`, `tests/test_console_state.py`, `tests/test_post_merge.py` |
| #1485 | [#1490](https://github.com/mkny13/mahler/pull/1490) | `tests/test_cline_auth.py`, `tests/test_verify_fallback.py` |
| #1486 | [#1495](https://github.com/mkny13/mahler/pull/1495) | `tests/test_cli_ship.py`, `tests/test_ship.py` |
| #1498 | [#1505](https://github.com/mkny13/mahler/pull/1505) | `tests/test_cli_status.py`, `tests/test_console_state.py`, `tests/test_post_merge.py`, `tests/test_serve.py` |
| #1500 | [#1503](https://github.com/mkny13/mahler/pull/1503) | `tests/test_born_ready.py`, `tests/test_ship.py`, `tests/test_sync.py`, `tests/test_sync_pin.py`, `tests/test_sync_uat.py` |
| #1506 | [#1511](https://github.com/mkny13/mahler/pull/1511) | `tests/test_copilot_auth.py` |
| #1507 | [#1508](https://github.com/mkny13/mahler/pull/1508) | `tests/test_cline_free.py`, `tests/test_console.py`, `tests/test_escalation.py`, `tests/test_finalize.py`, `tests/test_platform_audit.py`, `tests/test_platforms.py` |
| #1512 | [#1513](https://github.com/mkny13/mahler/pull/1513) | `tests/test_copilot_auth.py` |
| #1516 | [#1517](https://github.com/mkny13/mahler/pull/1517) | `tests/test_ship.py` |
| #1523 | [#1524](https://github.com/mkny13/mahler/pull/1524) | `tests/test_launch_health.py`, `tests/test_runner.py`, `tests/test_tick_capacity.py` |
| #1560 | [#1568](https://github.com/mkny13/mahler/pull/1568) | `tests/test_ship.py` |
| #1561 | [#1569](https://github.com/mkny13/mahler/pull/1569) | `tests/test_console_state.py`, `tests/test_ship.py`, `tests/test_waits.py` |
| #1570 | [#1573](https://github.com/mkny13/mahler/pull/1573) | `tests/test_ship.py`, `tests/test_waits.py` |
| #1581 | [#1587](https://github.com/mkny13/mahler/pull/1587) | `tests/test_dependency_vetting.py` |
| #1583 | [#1607](https://github.com/mkny13/mahler/pull/1607) (follow-up) | `tests/test_janitor.py`, `tests/test_runner.py`, `tests/test_watchdog.py` |
| #1589 | [#1590](https://github.com/mkny13/mahler/pull/1590) | `tests/test_tick_capacity.py` |
| #1593 | [#1595](https://github.com/mkny13/mahler/pull/1595) | `tests/test_ci_blockers.py` |
| #1594 | [#1596](https://github.com/mkny13/mahler/pull/1596) | `tests/test_gh.py`, `tests/test_post_merge.py` |
| #1597 | [#1607](https://github.com/mkny13/mahler/pull/1607) | `tests/test_janitor.py`, `tests/test_runner.py`, `tests/test_watchdog.py` |
| #1610 | [#1614](https://github.com/mkny13/mahler/pull/1614) | `tests/test_finalize.py`, `tests/test_gh.py`, `tests/test_ship.py` |
| #1612 | [#1616](https://github.com/mkny13/mahler/pull/1616) | `tests/test_post_merge.py` |
| #1617 | [#1620](https://github.com/mkny13/mahler/pull/1620) | `tests/test_finalize.py`, `tests/test_verify_fallback.py`, `tests/test_verify_timeout.py`, `tests/test_watchdog.py` |

## Remaining evidence

The conductor must arrange admitted source evidence before synthesis can establish each issue's stated analysis, relevant fix and concrete check. Until then, neither a missing analysis nor a title-derived class is evidence that a gate exists or that one is missing. This inventory does not make the requested coverage assessment.

## Resumed verification (2026-11-28)

Re-executed the Python selection query above and compared its `(number, URL,
closedAt)` tuples against the qualifying-issues table: exactly 28 unique results,
with exact set equality. All 53 distinct cited GitHub URLs returned HTTP 200 to
unauthenticated HEAD requests. Link resolution verifies existence only; it does
not verify the uninspected body/comment analysis or candidate-fix relationships.
The evidence limitations above remain outstanding.

Run 15819 repeated the query/table comparison (28 exact unique tuples) and all
53 GitHub URL HEAD checks successfully. `python3 -m unittest discover -s tests`
passed: 4,085 tests in 399.321 seconds, with two existing skips. No tests or
implementation were changed. This verification checkpoint follows the requested
resume procedure; it does not complete the outstanding source-evidence review.
