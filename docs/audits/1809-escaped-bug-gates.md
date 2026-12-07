# Escaped-bug gate synthesis for #1809

Review window: **2026-10-29T20:11:03.506194Z < closedAt <=
2026-11-28T20:11:03.506194Z**. The public, unauthenticated search on
2026-12-04 returned **83 unique current `type:bug` issues**. No additional
scope label is established by `.mahler/project.toml`. Labels and closed state
are current search data, not a reconstruction of historical labels.

Evidence: [batch 1](1809-escaped-bugs-1.md), [batch 2](1809-escaped-bugs-2.md),
[batch 3](1809-escaped-bugs-3.md). Their individual entries contain source-body
escape causes, named checks, candidate fixes and precise regression evidence.
Batch 1's fixes are sometimes candidates; batch 2 checked tests at a recorded
main revision; batch 3 includes proposed checks. For the latter, this synthesis
also inspected the candidate test diffs where named below. Raw comments were
not admitted to this run and were not fetched: comment-only evidence and
closing relationships not established in the inventories remain **unknown**.
The test evidence describes specific scenarios, not comprehensive proof of each
subsystem or of live services.

**Status meanings:** covered = the specified historical failure scenario has
an identified mechanical regression, not every possible variation. Unknown =
the required source analysis or an adequate corresponding check is not
established. Uncovered = an identifiable class-level gate is absent despite
scenario regressions. Checks are run by CI unittest discovery unless otherwise
specified; mocks and offline fixtures do not establish live behavior.

## Class inventory

Each issue appears exactly once here. Individual details and immutable test/fix
links are in its numbered inventory entry; file/method names below identify
representative checks and the shared missing-case mechanism.

| Primary failure class and source issues | Escape cause and present check evidence | Status |
|---|---|---|
| CI retry selection: [#1481](https://github.com/mkny13/mahler/issues/1481), [#1610](https://github.com/mkny13/mahler/issues/1610), [#1711](https://github.com/mkny13/mahler/issues/1711) | No green baseline, sibling workflows, or browser-startup failure were modeled in the original retry paths. `tests/test_ship.py` retry-selection regressions and `tests/test_console.py::test_chrome_startup_helper_retries_and_succeeds_on_second_attempt` cover their distinct paths; browser journey availability remains conditional. | covered |
| CI-wide blocker identification/recovery: [#1593](https://github.com/mkny13/mahler/issues/1593), [#1207](https://github.com/mkny13/mahler/issues/1207), [#1240](https://github.com/mkny13/mahler/issues/1240) | Item-only or wording-only failure detection missed common failed steps and green-base recovery. `tests/test_ci_blockers.py::test_ci_failed_item_requeued_once_when_base_green` and `tests/test_ship.py::test_ci_blocker_detected_from_duplicate_pr_failures` exercise recovery and fact-based detection. | covered |
| Post-merge incident lifecycle: [#1472](https://github.com/mkny13/mahler/issues/1472), [#1483](https://github.com/mkny13/mahler/issues/1483), [#1484](https://github.com/mkny13/mahler/issues/1484), [#1498](https://github.com/mkny13/mahler/issues/1498), [#1594](https://github.com/mkny13/mahler/issues/1594), [#1612](https://github.com/mkny13/mahler/issues/1612) | Duplicate incident identity, pause/recovery, denied lookups and default workflow monitoring were absent or too narrowly tested. `tests/test_post_merge.py` covers cross-item dedupe, overdue resume, redacted 403s, pause retry/restart, workflow detection and green recovery; the batch 1 entries identify each method. | covered |
| Daemon live identity and deadline transitions: [#1615](https://github.com/mkny13/mahler/issues/1615), [#1644](https://github.com/mkny13/mahler/issues/1644), [#1720](https://github.com/mkny13/mahler/issues/1720), [#1736](https://github.com/mkny13/mahler/issues/1736), [#1752](https://github.com/mkny13/mahler/issues/1752), [#1805](https://github.com/mkny13/mahler/issues/1805) | Mocked exact-live success missed delayed updates, descendant identity, transient summary changes and timeouts. `tests/test_post_merge.py` includes `test_mahler_self_update_deferral`, `test_mahler_smoke_passes_when_daemon_advances_to_descendant`, and `test_transitioning_live_exact_proof_after_restart`, plus ceiling and recovery cases. The last uses a temporary Git app and real detector, not the installed daemon. | covered |
| Preview policy divergence: [#1604](https://github.com/mkny13/mahler/issues/1604) | Parent policy, detector and fixtures diverged. `tests/test_gh.py::test_exact_preview_documented_production_policy` and `test_exact_preview_fixtures` check the selected policy and detector cases, not arbitrary future criteria. | covered |
| Authentication failures and probe identity: [#1485](https://github.com/mkny13/mahler/issues/1485), [#1506](https://github.com/mkny13/mahler/issues/1506), [#1775](https://github.com/mkny13/mahler/issues/1775) | Provider-specific denial phrases and credential environment were omitted from prior fixtures. `tests/test_cline_auth.py`, `tests/test_copilot_auth.py`, and `tests/test_kilo_auth.py` assert holds, no attempt charge and representative denial/probe cases. These are replayed messages, not a live-provider contract. | covered |
| Ambient probe identity with missing headed analysis: [#1512](https://github.com/mkny13/mahler/issues/1512) | Body plan identifies ambient `gh` contamination but lacks the requested analysis headings. `tests/test_copilot_auth.py::test_default_probe_cannot_use_ambient_credentials_to_release_hold` is concrete negative evidence; absent headed source analysis remains unknown. | unknown |
| Upstream quota schema drift: [#1788](https://github.com/mkny13/mahler/issues/1788), [#1789](https://github.com/mkny13/mahler/issues/1789) | Hand-written/obsolete `agy /usage` fixtures omitted epoch reset and changed pool grouping. `tests/test_routing.py::test_agy_inactive_reset_times` and `tests/test_router.py::test_shared_pool_readings_are_headroom_not_stale` cover known payloads offline, but no scheduled assertion detects a changed live upstream shape. See proposal below. | uncovered |
| Free-model price drift: [#1507](https://github.com/mkny13/mahler/issues/1507) | A pinned free model later became paid without refreshing the catalog. `tests/test_cline_free.py::test_validated_candidate_is_reprobed_before_each_launch` checks reprobe and selection; it does not prove a live catalog is available. | covered |
| Vibe stream analysis unavailable: [#696](https://github.com/mkny13/mahler/issues/696) | Inventory reports an unfilled body and no established mechanical check; candidate PR #702 is a snapshot of an issue body rather than a test fix. Neither a cause nor coverage is established. | unknown |
| Capacity, routing and launch recovery: [#911](https://github.com/mkny13/mahler/issues/911), [#1523](https://github.com/mkny13/mahler/issues/1523), [#1589](https://github.com/mkny13/mahler/issues/1589), [#1665](https://github.com/mkny13/mahler/issues/1665) | Untested elapsed deadlines, repeated preparation failures, permanent pins and omitted sort roles caused stalls. `tests/test_ship.py::test_six_hour_shipping_deadline_and_evidence`, `tests/test_launch_health.py`, `tests/test_tick_capacity.py` and `tests/test_escalation.py::test_sort_escalation_respects_esc_tier` exercise the named cases. | covered |
| Attempt accounting and delayed finalization: [#657](https://github.com/mkny13/mahler/issues/657), [#680](https://github.com/mkny13/mahler/issues/680), [#1617](https://github.com/mkny13/mahler/issues/1617), [#1621](https://github.com/mkny13/mahler/issues/1621), [#1731](https://github.com/mkny13/mahler/issues/1731), [#1754](https://github.com/mkny13/mahler/issues/1754) | Tests omitted non-started fixes, re-ship cycles, async fallback re-entry, slow verification, delayed exit timestamps and inherited work. `tests/test_escalation.py`, `tests/test_ship.py`, `tests/test_watchdog.py`, `tests/test_finalize.py::test_delayed_finalization_records_process_exit_time`, and `tests/test_verify_fallback.py::test_inherited_work_waiting_on_verify_can_fall_back` cover these scenarios. | covered |
| Review evidence and convergence: [#678](https://github.com/mkny13/mahler/issues/678), [#679](https://github.com/mkny13/mahler/issues/679), [#895](https://github.com/mkny13/mahler/issues/895), [#1023](https://github.com/mkny13/mahler/issues/1023), [#1486](https://github.com/mkny13/mahler/issues/1486), [#1611](https://github.com/mkny13/mahler/issues/1611), [#1756](https://github.com/mkny13/mahler/issues/1756), [#1774](https://github.com/mkny13/mahler/issues/1774) | Existing review tests did not model follow-up durability, same-criterion convergence, inconclusive retries, stale-head evidence, review-role owner routing, metadata-only findings or real severity vocabulary. `tests/test_ship.py`, `tests/test_finalize.py`, `tests/test_review.py` and `tests/test_no_change.py` contain the specific named cases in the inventories, including `test_same_file_incoming_blocker_converges` and `test_reviewer_severity_aliases`. | covered |
| Reviewer dependency evidence: [#1502](https://github.com/mkny13/mahler/issues/1502) | Successful vetting was not delivered to reviewers. The related `tests/test_ship.py::test_evidence_only_review_failure_gets_fresh_review_on_unchanged_head` tests a retry, but the inventory did not establish the closing fix or the entire delivery contract. | unknown |
| Dependency inputs and registry evidence: [#1477](https://github.com/mkny13/mahler/issues/1477), [#1560](https://github.com/mkny13/mahler/issues/1560), [#1581](https://github.com/mkny13/mahler/issues/1581), [#1582](https://github.com/mkny13/mahler/issues/1582), [#1608](https://github.com/mkny13/mahler/issues/1608), [#1755](https://github.com/mkny13/mahler/issues/1755), [#1804](https://github.com/mkny13/mahler/issues/1804) | Vetting omitted specific manifest, lockfile, wrapper, remote-revision or registry shapes, or treated non-dependency edits as changes. `tests/test_dependency_vetting.py` includes `test_google_maven_catalog_vetting`, `test_transitive_npm_lock_changes_are_vetted`, `test_unindexed_central_and_portal_versions`, `test_gradle_compile_sdk_rewrite_with_catalog_bump_without_lock` and `GradleWrapperTests`; `tests/test_ship.py::test_dependency_files_fetches_remote_only_head_and_stale_target` uses real temporary Git repositories. Network metadata remains mocked. | covered |
| Dependency wait and update lifecycle: [#1561](https://github.com/mkny13/mahler/issues/1561), [#1570](https://github.com/mkny13/mahler/issues/1570), [#1609](https://github.com/mkny13/mahler/issues/1609), [#1666](https://github.com/mkny13/mahler/issues/1666) | Parked/failed waits, lost failure details, red minor updates and age-based eligibility were missing from earlier lifecycle cases. `tests/test_ship.py` exercises same-head recovery, preserved lockfile cause and red-update dedupe; `tests/test_waits.py::test_vetting_wait_age_only_does_not_escalate_at_72h_and_resumes_at_eligible_plus_margin` checks delayed eligibility. | covered |
| Completion and parent evidence lifecycle: [#974](https://github.com/mkny13/mahler/issues/974), [#975](https://github.com/mkny13/mahler/issues/975), [#1081](https://github.com/mkny13/mahler/issues/1081), [#1099](https://github.com/mkny13/mahler/issues/1099), [#1636](https://github.com/mkny13/mahler/issues/1636), [#1637](https://github.com/mkny13/mahler/issues/1637), [#1667](https://github.com/mkny13/mahler/issues/1667), [#1726](https://github.com/mkny13/mahler/issues/1726) | Synthetic states omitted parked manual claims, changed identity, owner-closed children, unmerged PRs, closed linked bugs and legacy evidence replay. `tests/test_no_change.py`, `tests/test_sync.py`, `tests/test_sync_uat.py` and `tests/test_close_parents.py::test_legacy_done_record_replays_and_closes_parent_once` cover the named cases. | covered |
| Parent criterion parser with missing headed analysis: [#1724](https://github.com/mkny13/mahler/issues/1724) | Body lacks both headed analyses; `tests/test_close_parents.py::test_criterion_containing_pipes_parses_and_ticks` nevertheless checks the concrete parser case. Cause analysis remains unknown. | unknown |
| Cross-project named-failure release: [#1668](https://github.com/mkny13/mahler/issues/1668), [#1704](https://github.com/mkny13/mahler/issues/1704) | Only forward dependencies and repository-name references were covered. `tests/test_post_merge.py::test_live_pass_releases_only_named_failures_once` and `test_reference_resolution` cover selective release and differing project keys. | covered |
| Orphan PR ownership: [#1500](https://github.com/mkny13/mahler/issues/1500), [#1516](https://github.com/mkny13/mahler/issues/1516) | Done items incorrectly retained ownership and a one-time notice did not close or retry orphan handling. `tests/test_ship.py::test_only_live_items_own_prs_including_shared_references` and `test_done_orphan_pings_then_closes_once` exercise ownership and eventual closure. | covered |
| Missing provider resources and labels: [#1618](https://github.com/mkny13/mahler/issues/1618), [#1619](https://github.com/mkny13/mahler/issues/1619) | Tests assumed transient errors or a single hardcoded state label. `tests/test_sync_uat.py::test_done_cleanup_transferred_or_missing_issue_retires_once` distinguishes permanent and transient errors; `tests/test_gh.py::test_set_state_label_missing_label_creates_and_retries` checks provisioning. | covered |
| Practices and CI gate classification: [#781](https://github.com/mkny13/mahler/issues/781), [#805](https://github.com/mkny13/mahler/issues/805), [#837](https://github.com/mkny13/mahler/issues/837), [#1076](https://github.com/mkny13/mahler/issues/1076) | Workflow trigger mixtures, false secret matches, incidental exemptions and a helper not actually wired into CI escaped narrower fixtures. `tests/test_practices_audit.py` checks each classification; `tests/test_consolidation_gate.py::test_gate_is_in_test_job_with_explicit_event_refs` checks the deployed CI contract as well as gate behavior. | covered |
| Resource cleanup and snapshot interactions: [#1597](https://github.com/mkny13/mahler/issues/1597), [#1656](https://github.com/mkny13/mahler/issues/1656), [#1790](https://github.com/mkny13/mahler/issues/1790) | Process-group-only cleanup, exception paths before descriptor cleanup and skip-worktree interactions were not exercised. `tests/test_runner.py` covers detached descendants, PID reuse, `MarkerDescriptorTests` fault injection and `test_snapshot_preserves_suppressed_lessons_when_clean`; Darwin-specific cases are platform dependent. | covered |
| Smoke helper lifecycle: [#1583](https://github.com/mkny13/mahler/issues/1583) | Smoke seed termination escaped cleanup. `tests/test_runner.py::test_detached_child_after_leader_exit_is_reaped` is a later related regression, but the inventory does not establish that the specific smoke seed and temporary DB cleanup are checked. | unknown |
| Credential redaction: [#1647](https://github.com/mkny13/mahler/issues/1647) | Existing stderr tests only covered credentials embedded in URLs, not decoded standalone values. `tests/test_backup.py::test_standalone_credentials_are_not_disclosed_by_failed_dump` covers the latter with a fake dump. | covered |
| Malformed MCP protocol: [#1772](https://github.com/mkny13/mahler/issues/1772) | Tests only serialized dictionaries and omitted invalid JSON/non-object requests. `tests/test_mcp.py::test_malformed_requests_get_protocol_errors_and_server_continues` checks both entry points and subsequent processing. | covered |
| Unrelated workflow recovery with missing headed analysis: [#1638](https://github.com/mkny13/mahler/issues/1638) | The body identifies loose name matching but lacks the requested headings. `tests/test_post_merge.py::test_green_ci_does_not_clear_unrelated_review_followup` is negative regression evidence, not a substitute for missing source analysis. | unknown |

## Uncovered gate and deduplication

The quota schema drift class is **uncovered at the live-contract boundary**,
although its two known payloads have offline regression tests. The earlier
[upstream contract audit](1698-upstream-contracts.md) explicitly found no
scheduled assertion; it is a report, not an implementation issue. Existing
production polling is not an assertion and does not guarantee drift detection.
Live login access must remain on the mini and unavailable access must never
be reported as a pass.

Public GitHub issue searches, with no state restriction, were attempted on
2026-12-04 for `"upstream" "contract"`, `"fixture" "agy"`, `"quota" "drift"`,
`"agy" "contract"`, `"1698-upstream-contracts"`, `"1701" "fixture"`, and
`"scheduled" "decoder"`. They returned [#1701](https://github.com/mkny13/mahler/issues/1701)
and its parent audit, plus source fixes, but no clearly adequate implementation
proposal among the inspected local evidence. Search results are not exhaustive.

**Deduplication follow-up (2026-12-06, #1982):** the title search
`"Detect Antigravity quota output contract drift"` (all states) returned no
issues. Further all-state searches for `agy quota drift`, `quota schema contract`
and `agy usage contract` returned only [#1788](https://github.com/mkny13/mahler/issues/1788),
[#1789](https://github.com/mkny13/mahler/issues/1789) (source fixes, closed),
[#1701](https://github.com/mkny13/mahler/issues/1701) and
[#1698](https://github.com/mkny13/mahler/issues/1698) (audits, closed), and
unrelated issues. None proposes a scheduled live-contract check, so there is
nothing to reuse and the proposal below is **new**. This run holds no GitHub
write token, so it did not file it; the conductor must file exactly one issue
with the content below (`mahler add mahler`, then labels) and link it from
#1982. Until then the proposal link is pending, not filed.

**Title:** Detect Antigravity quota output contract drift before routing

**Labels:** `type:feature`, `size:m`, `p2` (no `mahler:*` label).

```markdown
## Problem / goal
The offline regressions for #1788 and #1789 replay known agy quota payloads,
but no scheduled check detects future upstream schema changes. This is the
uncovered quota-schema class from #1809.

## Plan
Implement an on-mini scheduled, bounded contract check using the existing
per-account agy probe environment, without exporting credentials. Check the
current /usage shape and required 5h/weekly pool mappings using the production
decoder. Report unavailable authentication separately from success and report
shape drift once, with recovery clearing the alert. Add offline fixtures and
fault-injection tests; do not store live credentials or raw sensitive payloads.

## Done when
- [ ] A deterministic test drives valid, missing/renamed group, malformed
  bucket, timeout and signed-out outputs through the scheduled check. Drift
  alerts once, recovery clears it, and unavailable never passes.
- [ ] `python3 -m unittest discover -s tests -p 'test_*agy*.py'` plus the
  explicitly named new test module exercises the check; document the exact
  command and assert that the schedule invokes it.
- [ ] No credential or unsanitized provider payload is persisted or exported.

## Needs a human to check
Nothing.
```

The check is technically feasible with a mocked subprocess and scheduler
fixture; actual live access and upstream compatibility are separate evidence,
not inferred from an offline pass. The proposal does not authorize using
ambient credentials. No speculative proposal is filed for unknown classes.

## Reproduce accounting

Run the paginated, unauthenticated query below from the repository root.
It filters exact UTC timestamps after the coarse date search, rejects incomplete
search results and compares all three inventories and the class table. GitHub
rate limits or subsequent label/state changes can prevent reproduction or
change the result; neither is evidence of a valid 83-entry match.

```sh
python3 - <<'PY'
import datetime, json, pathlib, re, urllib.parse, urllib.request
lo = datetime.datetime.fromisoformat('2026-10-29T20:11:03.506194+00:00')
hi = datetime.datetime.fromisoformat('2026-11-28T20:11:03.506194+00:00')
q = 'repo:mkny13/mahler is:issue is:closed label:"type:bug" closed:2026-10-29..2026-11-28'
results, page = [], 1
while True:
    url = 'https://api.github.com/search/issues?' + urllib.parse.urlencode(
        {'q': q, 'per_page': 100, 'page': page})
    req = urllib.request.Request(url, headers={'User-Agent': 'mahler-gate-review'})
    with urllib.request.urlopen(req, timeout=60) as response:
        data = json.load(response)
    if data['incomplete_results']:
        raise SystemExit('incomplete search results')
    for issue in data['items']:
        closed = datetime.datetime.fromisoformat(issue['closed_at'].replace('Z', '+00:00'))
        if 'pull_request' not in issue and lo < closed <= hi:
            results.append(issue['number'])
    if len(data['items']) < 100:
        break
    page += 1
root = pathlib.Path('docs/audits')
inventory = []
for n in (1, 2, 3):
    text = (root / f'1809-escaped-bugs-{n}.md').read_text()
    pattern = r'^### \[#(\d+)\]' if n == 3 else r'^### #(\d+)$'
    inventory.extend(map(int, re.findall(pattern, text, re.M)))
report = (root / '1809-escaped-bug-gates.md').read_text()
table = report.split('## Class inventory\n', 1)[1].split('\n## ', 1)[0]
assigned = list(map(int, re.findall(
    r'\[#\d+\]\(https://github\.com/mkny13/mahler/issues/(\d+)\)', table)))
assert len(results) == len(set(results)) == 83
assert len(inventory) == len(set(inventory)) == 83
assert len(assigned) == len(set(assigned)) == 83
assert set(results) == set(inventory) == set(assigned)
print('PASS: 83 query results, inventory entries and assignments agree')
PY
```
