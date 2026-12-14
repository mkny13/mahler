---
name: lesson-behaviour-tests-not-wording
description: When writing or reviewing tests, assert behaviour and STATUS results, not exact prose wording or test-toolling internals. Prefer behaviour-level assertions that verify the agent's actions produce the expected outcome.
metadata:
  mahler-id: 35cdf3cb47ca4542
  created: 2025-01-01
  updated: 2025-01-01
  source: "mahler#2130"
---

## Trigger

You are writing or reviewing a test and catch yourself checking exact sentence text, asserting recipe wording, or validating the test runner/module internals.

## What goes wrong

Tests that pin prose wording or test the test tooling instead of verifying behaviour become brittle and miss the actual purpose: confirming the agent's actions produce the correct result.

## Corrective step

**Write behaviour tests, not wording or meta tests.**

Instead of asserting an exact recipe sentence, assert the parsed STATUS result or behavioural outcome. Instead of testing whether the test runner executes, rely on CI to run the suite and test the agent actions it triggers.

## Bad → Good pairs (drawn from this repo)

1. **Bad**: `tests/test_agent_docs.py:54` — `self.assertIn("implement, verify and commit locally, then end with a STATUS line", content)` asserts an exact recipe sentence. **Good**: Assert the parsed STATUS behaviour/result from the recipe output rather than the literal wording.

2. **Bad**: `tests/test_recipes.py:1362` — `test_both_review_modes_block_added_wording_and_meta_tests` checks for `"exact wording of prompts, recipes, skills or docs"` and other meta test patterns. **Good**: Focus the test on the behavioural outcome the recipe enforces (e.g., the STATUS result), not on whether wording or meta patterns are blocked.

3. **Bad**: A test that inspects `tests/run_strict.py` or `tests/run_random.py` internals to verify the test runner works. **Good**: Rely on CI to execute the test suite; write behaviour tests that verify the actual agent actions the suite triggers.

4. **Bad**: `tests/test_finalize.py:1725` — `test_design_payload_rejects_credential_wording` tests that specific word choices in justifications are rejected. **Good**: Test that secrets are not leaked and actions complete successfully, regardless of the precise phrasing used.

## Exception

AGENTS.md safety-boundary text may be asserted verbatim. This exception allows word-for-word checks of the AGENTS.md safety boundary itself; it does not extend to asserting any other prose, recipe sentences, or test output.