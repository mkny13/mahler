---
name: lesson-suite-runners-one-at-a-time
description: Use when running Mahler's verify commands, or when tests that pass under plain discovery fail with an unexpected extra notification. Some tests read the real machine load, so concurrent suite runs can make them fail.
metadata:
  mahler-id: 2f661fef4dc060ad
  created: 2026-12-23
  updated: 2026-12-23
  source: "mahler#2332"
---

## Trigger

Running several of the full-suite verify commands, or investigating a failure where a test
expects no notification (or one) and gets an extra "host pressure back-off" one.

## What goes wrong

Tests that drive a whole tick can read the real load average. Running suite runners side by
side raises it past the back-off limit, so unrelated tests fail. Each run also takes longer
than a 600 s foreground limit allows when they compete.

## Corrective step

Run the full-suite commands one at a time. Before treating such a failure as a code fault,
rerun the failing tests with `os.getloadavg` patched to a low value; if they pass, rerun the
whole runner alone (`tests/run_random.py <seed>` repeats the same order).
