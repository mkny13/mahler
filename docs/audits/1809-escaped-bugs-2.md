# Escaped-bug evidence inventory, batch 2 — incomplete

Audit: mkny13/mahler#1809. Inventory task: mkny13/mahler#1810.

## Evidence status

The admitted task specifies **27 expected issues**, with the exact bounds
`2026-11-20T17:32:42Z < closedAt <= 2026-11-21T17:01:28Z`.
This is an expected count supplied by the task, not an independently reproduced
result. **Zero source issues have been inventoried.** No conclusion about escape
classes, coverage, or absence of gaps can be drawn from this document.

The run prompt supplies no qualifying issue numbers, source bodies, attributed
comments, closing relationships, or pagination results. It explicitly restricts
the build to admitted issue context and prohibits fetching raw issue comments.
No admitted source-evidence artifact was found in the workspace. Git history
cannot establish GitHub labels, closedAt timestamps, or comment contents.

The inventory and its acceptance checks remain pending. No GitHub enumeration,
comment fetch, or link-resolution check was performed. No gate-improvement issues
were filed. No production code or tests were changed.

## Verification checkpoint

The inventory check found zero source issue URLs, not the required 27. The
recorded query, reproduced result set and link checks are still unavailable.
`python3 -m unittest discover -s tests` initially failed four unrelated
synthetic bare-repository tests because the inherited Git configuration set
`safe.bareRepository=explicit`. The suite passed (4,085 tests, two skipped)
when the test process alone set `safe.bareRepository=all`; no Git configuration
file was changed. This does not verify the missing inventory.

Run 15830 rechecked the replayed branch: `python3 -m unittest discover -s tests`
passed (4,085 tests, two skipped, exit 0) without a command-level Git configuration
override, and `python3 -m mahler.repo_guard` passed. A direct count of unique
canonical source issue URLs in this document still returned **0, expected 27**
(exit 1). Query reproduction and GitHub link resolution remain unperformed.
No admitted handoff comment or source-evidence bundle was available in the
supplied context or workspace; raw comments were not fetched. This checkpoint
does not satisfy inventory acceptance and requires the conductor evidence
handoff below before the batch can be completed.

Run 15841 found the same evidence gap: the unique canonical source issue URL
count was 0, not 27. The unit suite initially failed four unrelated bare-repository
tests under `safe.bareRepository=explicit`; with a process-only
`safe.bareRepository=all` override it passed (4,097 tests, two skipped). This
does not verify the inventory, query, source evidence, or links.

## Conductor handoff

Run 16010: the inventory acceptance count failed again: **0 unique source issue
URLs, expected 27**. Neither source evidence nor an attributed latest handoff
was supplied in the admitted context; the workspace artifact search found no
evidence bundle. Raw comments were not fetched. Query reproduction, all source
analyses, and link resolution remain outstanding. The repository guard passed.
`python3 -m unittest discover -s tests` passed (4,142 tests, two skipped,
exit 0). Randomized, strict, and SDK packaging checks were not run for this
incomplete evidence checkpoint.
Resume with the admitted evidence bundle below; passing repository tests alone
cannot establish inventory completion. No production code or tests changed,
and no gate-improvement issues were filed.

Run 16007: the unit suite passed (4,142 tests, two skipped), but the inventory
acceptance count still failed: 0 unique source issue URLs, expected 27. The
prompt did not supply the admitted source-evidence bundle or latest handoff.
Query reproduction, source analysis, and link resolution remain outstanding;
resume with the evidence listed below. No gate-improvement issues were filed.

Run 15967 found 0 of 27 required source issue URLs (inventory count check
exit 1). The supplied context still lacks the source-evidence bundle and
attributed latest handoff; raw comments were not fetched. The paginated query
and link checks remain outstanding. `python3 -m unittest discover -s tests`
passed (4,138 tests, two skipped), but does not verify the inventory. Resume
with the admitted evidence below; this is a conductor evidence wait.

Run 15936 rechecked the replayed branch and found **0 of 27** required source
issue URLs (inventory acceptance exit 1). The repository guard passed. The
supplied context still contains neither an admitted source-evidence bundle nor
an attributed latest handoff; the workspace search found no such artifact.
Raw issue comments were not fetched. Query reproduction and link resolution
remain unperformed. Resume with the admitted evidence bundle listed below;
an unchanged retry cannot establish inventory completion.
`python3 -m unittest discover -s tests` completed with 4,133 tests, two skips,
and one failure (exit 1):
`test_ship.ShipTests.test_evidence_only_review_failure_gets_fresh_review_on_unchanged_head`
expected `verifying` but received `waiting` at `tests/test_ship.py:4287`, matching
the previously recorded failure. No production code or tests were changed.
Randomized, strict and SDK packaging checks were not run in this incomplete
checkpoint. The inventory acceptance failure is independent of the unit failure.

Run 15928 found 0 of the required 27 source issue URLs. No admitted source
evidence or latest handoff was supplied; the query, source comments and link
resolution remain unavailable. The unit suite ran 4,132 tests with two skips
and five failures: four synthetic bare-repository tests under
`safe.bareRepository=explicit`, and the previously recorded ship test
expecting `verifying` but receiving `waiting`. The five purge-history tests
passed with a process-only `safe.bareRepository=all` override; the isolated
ship test still failed. The repository guard passed. No production code or
tests changed. Resume with the admitted evidence bundle below, not another
unchanged retry; the inventory and its acceptance checks remain incomplete.

Run 15902 revalidated the replayed branch: the inventory acceptance check
returned 0 unique canonical source issue URLs, expected 27 (exit 1).
`python3 -m unittest discover -s tests` finished with 4,131 tests, two skipped,
and one failure (exit 1):
`test_ship.ShipTests.test_evidence_only_review_failure_gets_fresh_review_on_unchanged_head`
expected `verifying` but received `waiting` at `tests/test_ship.py:4287`.
`python3 -m mahler.repo_guard` passed. No production code or tests changed.
The supplied context contains no admitted source evidence or attributed latest
handoff; raw comments were not fetched. Query reproduction and link resolution
remain unperformed. Resume with the admitted evidence bundle below; this is a
conductor evidence wait, not inventory completion. Randomized, strict and SDK
packaging checks were not run in this incomplete checkpoint.

Run 15875 found the same evidence gap: 0 of 27 source issue URLs and no
admitted source bundle or attributed handoff in the supplied context. The
paginated query, source comments and link checks remain unperformed. The initial
unit suite failed four synthetic bare-repository tests under
`safe.bareRepository=explicit` and
`test_evidence_only_review_failure_gets_fresh_review_on_unchanged_head` in
`tests/test_ship.py` (expected `verifying`, got `waiting`); 4,128 tests ran,
two skipped. With a process-only `safe.bareRepository=all` override, the five
purge-history tests passed, while the ship test still failed in its module run.
The repository guard passed. No production code or tests changed; these failures
and the missing inventory remain outstanding.

Run 15867 revalidated the replayed branch: `python3 -m unittest discover -s tests`
passed (4,124 tests, two skipped, exit 0), and `python3 -m mahler.repo_guard`
passed. The inventory acceptance check failed with 0 unique canonical source
issue URLs, expected 27. No admitted source bundle or attributed latest handoff
was supplied or located in the workspace; raw comments were not fetched.
Query reproduction and link resolution remain unperformed. No production code
or tests changed. This is a conductor evidence wait, not inventory completion;
the admitted evidence listed below is required before another build can proceed.

Run 15865 again found 0 of the required 27 source issue URLs. The unit suite
failed four synthetic bare-repository tests under `safe.bareRepository=explicit`,
then passed (4,124 tests, two skipped) with a process-only
`safe.bareRepository=all` override; the repository guard passed. No source
evidence or attributed handoff was admitted in the prompt. Query reproduction,
link resolution, and the inventory remain outstanding. Another build retry
without the admitted evidence below cannot complete this task.

Run 15864 revalidated the replayed branch: `python3 -m unittest discover -s tests`
passed (4,124 tests, two skipped, exit 0) without a Git configuration override;
`python3 -m mahler.repo_guard` also passed. The inventory acceptance check failed
with 0 unique canonical source issue URLs, expected 27. No admitted source bundle
or latest handoff was supplied or located in the workspace; raw comments were
not fetched. Query reproduction and link resolution remain unperformed. No
production code or tests changed. Resume only with the admitted evidence below;
another unchanged build retry cannot establish the missing inventory evidence.

Run 15863 found the inventory acceptance check still returns 0 unique canonical
source issue URLs, expected 27. The unit suite failed four synthetic
bare-repository tests under the inherited `safe.bareRepository=explicit`, then
passed (4,124 tests, two skipped) with a process-only
`safe.bareRepository=all` override; the repository guard passed. No source
evidence or latest handoff comment was admitted in the prompt or found in the
workspace, and raw issue comments were not fetched. The paginated query and
link resolution remain unperformed. This is a conductor evidence wait, not
completion.

Run 15862 revalidated the replayed branch: `python3 -m unittest discover -s tests`
passed (4,124 tests, two skipped, exit 0), and `python3 -m mahler.repo_guard`
passed. The inventory acceptance check still returned 0 unique canonical source
issue URLs, expected 27 (exit 1). No admitted source-evidence bundle or latest
handoff comment was present in the supplied context or found in the workspace;
raw comments were not fetched. Query reproduction and link resolution remain
unperformed. No production code or tests changed. This remains a conductor
evidence wait; passing unit tests does not establish inventory completion.

Run 15861 found the inventory still contains 0 of the required 27 source issue
URLs; the query, source evidence, and link resolution remain unverified. The
unit suite failed four synthetic bare-repository tests with the inherited
`safe.bareRepository=explicit` setting, then passed (4,124 tests, two skipped)
with a process-only `safe.bareRepository=all` override. The repository guard
passed. No admitted source evidence or handoff was supplied, and raw issue
comments were not fetched. This is a conductor evidence wait, not completion.

Run 15860 revalidated the replayed branch: `python3 -m unittest discover -s tests`
passed (4,124 tests, two skipped, exit 0), and `python3 -m mahler.repo_guard`
passed. The inventory acceptance check returned 0 unique canonical source issue
URLs, expected 27 (exit 1). The supplied context and workspace still contain no
admitted source-evidence bundle or latest handoff comment; raw comments were not
fetched. Query reproduction and link resolution remain unperformed. No production
code or tests changed. This remains a conductor evidence wait, not a completed
inventory or an owner decision.

Run 15851 revalidated the replayed branch: the unit suite passed (4,112 tests,
two skipped, exit 0), and `python3 -m mahler.repo_guard` passed. The inventory
acceptance check still found **0 unique canonical source issue URLs, expected
27**. No admitted handoff comment or source bundle was supplied; raw comments
were not fetched. Query reproduction and link resolution remain unperformed.
This run yields for the conductor evidence handoff, not an owner decision;
passing repository tests does not establish inventory completion.

Resume with an admitted evidence bundle containing:

1. All pages of the repository's closed-issue enumeration, including pagination
   metadata and the exact query/variables used. Exclude pull requests, require
   the `type:bug` label, and apply the strict lower/inclusive upper UTC bounds
   above to `closedAt`. Include the project's applicable scope label, or an
   explicit statement that none applies. Do not substitute merge or update times.
2. The resulting issue numbers, canonical URLs and closedAt timestamps, plus each
   issue's body and admitted, attributed comments. Preserve whether an analysis
   section is absent versus unavailable for inspection.
3. Linked fixing issues/PRs and changed test or CI evidence, including immutable
   revisions and concrete check paths. Guidance alone is not mechanical coverage.
4. A second execution of the same paginated query and resolution results for
   every GitHub link cited by the completed inventory.

For each qualifying issue, record body/comment/fix evidence, stated `Escape
cause`, stated `Check that now catches it`, provisional failure class, and
mechanical-check evidence. Use `unknown` for absent or unsupported analysis;
do not turn unknowns into claims that a class is covered or uncovered.

Before completion, compare the document's unique issue numbers and timestamps
against both query results and require exactly 27 matching entries. Record the
actual executed query and verification results here. Cross-batch synthesis,
proposal filing, and gate implementation remain outside this batch.

Run 15994 rechecked: unit suite passed (4,139 tests, two skipped); unique source
issue URL count 0 of 27. Still no admitted evidence bundle; raw comments not
fetched. Conductor evidence wait, unchanged.

Run 16013: unit suite passed (4,142 tests, two skipped); repo guard passed; unique source issue URL count 0 of 27. No admitted evidence bundle supplied; raw comments not fetched. Conductor evidence wait, unchanged.
