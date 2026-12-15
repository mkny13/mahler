---
name: lesson-behaviour-tests-not-wording
description: When writing or reviewing tests, check that they verify observable behaviour rather than exact prose or test-tooling internals.
metadata:
  mahler-id: 66edfdd6e7487880
  created: 2026-12-14
  updated: 2026-12-14
  source: "mahler#2130"
---

## Trigger

Use this when writing or reviewing a test and you find yourself pinning prose wording or checking test-tooling internals.

## What goes wrong

Wording and meta tests can break on harmless edits while missing whether the code behaves correctly. Do not confuse them with tests of production validation rules or a test runner's observable contract.

## Corrective step

**Write behaviour tests, not wording or meta tests.** Assert parsed results, state changes, or externally observable outcomes.

## Bad → Good pairs

1. **Bad**: `tests/test_recipes.py::WordingGateRecipeTests.test_both_review_modes_block_added_wording_and_meta_tests` checks for literal recipe fragments. **Good**: `tests/test_plan_check.py::PlanCheckTests.test_parse_status` supplies STATUS output and checks the parsed status and findings.

2. **Bad**: Inspect `tests/run_strict.py` internals just to prove that CI runs the suite. **Good**: When a runner-specific guarantee matters, exercise its observable contract as `tests/test_suite_runners.py::StrictRunnerGateTests.test_resource_warning_exits_nonzero_and_identifies_cause` does with a fixture suite; rely on CI for ordinary suite execution.

3. **Bad**: Assert that `mahler/finalize.py` contains a particular list of credential-related words. **Good**: `tests/test_finalize.py::test_design_payload_rejects_credential_wording` sends unsafe and safe payloads through `_design_payload` and checks the rejection and acceptance results.

## Exception

AGENTS.md safety-boundary text may be asserted verbatim. This exception is limited to those safety boundaries; it does not apply to ordinary recipe, skill, or documentation prose.
