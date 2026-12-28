# Agent guidance calibration — #2519

Follow-up to [#1769](1769-agent-guidance.md), using the assigned checkout at
`e748fb2f5e384aa3a065e405c35f0d16433de049`. Counts are newline counts / UTF-8
bytes (`wc -lc`), before and after this change. `AGENTS.md` is a symlink to
`CLAUDE.md`, not another physical file.

| File | Before | After | Decision and reason |
| --- | ---: | ---: | --- |
| CLAUDE.md (AGENTS.md) | 124 / 7765 | 126 / 7854 | Change: distinguish interactive Builds board work from autonomous runs. |
| recipes/sort.md | 156 / 10605 | 156 / 10605 | Keep: intake, scope and acceptance contracts remain role-specific. |
| recipes/plan-check.md | 24 / 1238 | 24 / 1238 | Keep: independent plan-check and status contract remain needed. |
| recipes/build.md | 137 / 10425 | 136 / 10319 | Change: remove the repeated 403 instruction while retaining the handoff and evidence. |
| recipes/fix.md | 134 / 10565 | 133 / 10416 | Change: merge duplicate completion and blocker wording into existing rules. |
| recipes/review.md | 275 / 19426 | 277 / 19485 | Change: name the actual safety boundaries in both review modes; compress nearby wording without changing exemptions. |
| recipes/design.md | 52 / 4077 | 52 / 4077 | Follow-up: access wording remains a candidate below, with no observed failure. |
| recipes/discuss.md | 40 / 2956 | 40 / 2956 | Keep: account, tool and JSON boundaries remain role-specific. |
| recipes/console_walkthrough.md | 19 / 1607 | 19 / 1607 | Follow-up: desktop gate wording remains a candidate below, with no observed failure. |

## Named checks

- **~150 lines:** effective root guidance is 126 lines, below the 150-line
  practices-audit limit. The review recipe's two modes are not root guidance.
- **Directory tree dumps:** none in root guidance or the recipes. Root guidance
  points to `ARCHITECTURE.md`; #1769 removed the duplicated layout inventory.
- **Style rules already enforced by a configured linter:** none identified.
  Rechecked `.github/workflows/ci.yml`, `.mahler/project.toml`, tracked
  configuration filenames and `sdk_runner/pyproject.toml`: they configure
  verification and packaging, not a style linter. Test isolation, safety and
  verification are operational requirements, not cosmetic style rules.

## Rules that compensate for older models

The admitted ledger summary counts build runs started since 2026-11-27 with no
recorded stop reason; 5.6 runs start on 2026-12-22. No live state was queried.

| Model | Build runs | No STATUS line |
| --- | ---: | ---: |
| claude-sonnet-5-6 | 111 | 0 |
| claude-sonnet-5-5 | 434 | 20 |
| gemini-4-hydrogen-medium | 291 | 5 |
| gpt-6.1-terra | 177 | 6 |
| cline-free/nemotron-3.5-super-vl | 25 | 19 |
| nvidia/nemotron-3.5-lightning-free | 14 | 10 |

| Rule | Introducing commit | Evidence | Decision |
| --- | --- | --- | --- |
| Never end your turn while verification runners are active (build and fix) | `8663553b` (#1762) | The missing-STATUS counts above, particularly 60 across the five other models. | Keep in both shared recipes; five days of 5.6 evidence is short, and other models still miss STATUS. |
| Keep working until a final STATUS line applies (build 3a, fix 4a) | `1c4fb5b1` (#574) | The same missing-STATUS counts across the shared pool. | Keep in both; other models still miss STATUS. |
| Checkpoint constantly (build 1, fix 4) | `d2e03065` (bootstrap build); `79186db1` (#43, fix) | The same missing-STATUS counts show runs can still end without a final handoff. | Keep in both to preserve progress when runs stop. |
| not training memory (build 2b, fix 2a) | `54d121f5` (#1750) | The same missing-STATUS counts show shared-pool reliability remains uneven; five days of 5.6 is short. | Keep in both: retain current-source checks rather than calibrating only to 5.6. |

Per-platform recipes are not worth adding for this evidence. The admitted
context also records 29 malformed manual-steps sections on 2026-12-03 through
2026-12-05, and none since; the manual-steps contract is unchanged.

## Merged sentences

- Build rule 4's second "Never end `NEEDS-YOU` or `BLOCKED` over an HTTP 403
  GitHub write; finish the work and end `STATUS: DONE`" is covered by its first
  paragraph's expected 403, no escalation over push or issue-write access, and
  completion instruction. `MAHLER_PR_BODY_FILE`, merged-PR comments and parent
  evidence remain in its second paragraph.
- Fix rule 3's "Once the issue's work is complete and its checks pass, checkpoint
  with a local commit, and report" is covered by rule 5's fix-and-verify condition,
  local commit and DONE report; rule 3 still prohibits unrequested work.
- Fix rule 1's "Other blockers retain `STATUS: BLOCKED <reason>`" is covered by
  rule 1a's two-approach ending, rule 4a's CI-retry and owner-blocker distinctions,
  rule 7's other owner-dependent environment blockers, and the final STATUS
  choices. The special CI-RETRY condition remains in rule 1.

## Open follow-up candidates

The #1769 candidates remain open, not changes in this audit: the desktop gate
wording in `recipes/console_walkthrough.md` needs its manual invocation context
examined, and `recipes/design.md` could distinguish owner-provided access from
conductor-owned permissions. Neither has an observed failure attributed to it.
The admitted context notes open PR #2520 also touches the walkthrough's code.

## Budget and test evidence

With `RecipeByteBudgetTests.FIXED_SUBSTITUTIONS`, rendered bytes before / after:
build 11269 / 11163; fix 11442 / 11293; review 10994 / 10990. Build and fix
budgets are now 11300 each; review stays at 11000. The tightened budget failed
first on fix (11442 > 11300) before the recipe edits. Existing wording assertions
were adjusted only for the reworded review boundaries and moved fix completion
instruction; the completion check still verifies its condition, local commit and
DONE report. No tests were removed. Status lines and JSON contracts are unchanged.
