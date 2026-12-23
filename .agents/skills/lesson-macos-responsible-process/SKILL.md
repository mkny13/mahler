---
name: lesson-macos-responsible-process
description: Use when writing or testing code that depends on which macOS process is "responsible" for privacy (TCC) permissions, such as launchers, detached children or responsibility_get_pid_responsible_for_pid checks.
metadata:
  mahler-id: b30ab3a1d3c0f03b
  created: 2026-12-22
  updated: 2026-12-22
  source: "mahler#2317"
---

## Trigger

You are deciding, or asserting in a test, which process macOS charges permissions to.

## What went wrong

A launcher skipped taking responsibility when
`responsibility_get_pid_responsible_for_pid(getpid())` returned its own pid. That is
also the answer once the inherited responsible process has exited, and then children are
**not** charged to the caller. The test passed while the spawning tick was alive and
failed after it exited.

## Corrective step

- A launcher must always disclaim (re-spawn once), guarded by a pid-specific marker.
- Judge by a child's or grandchild's responsible pid, never the process's own.
- Test the case where the inherited responsible process has already exited.
