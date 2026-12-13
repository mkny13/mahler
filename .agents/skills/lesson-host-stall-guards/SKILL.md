---
name: lesson-host-stall-guards
description: Use when adding or changing tick code that touches files, git, or other processes on project paths, worktrees, or external volumes. Pass budgets do not bound a call that blocks in the kernel, and a host fault must not be blamed on code or a platform.
metadata:
  mahler-id: f97e63439a77d174
  created: 2026-12-13
  updated: 2026-12-13
  source: "mahler#2158, mahler#1854, mahler#2073, mahler#2085"
---

## Trigger

You are writing tick-side code that opens, stats, chmods, removes or runs git on a path
under a project's `path` or `worktree_root`, especially one on an external volume.

## What went wrong

On macOS a removable-volume privacy check can hang, and then `open()`, `access()` or
`chmod()` block inside the kernel. The 300-second pass budget uses SIGALRM, whose handler
runs only after the system call returns, so the tick hung for over half an hour while
holding `tick.lock`. Each earlier incident was fixed at the call site that happened to
hang, and the same fault came back through another one. Separately, host faults were
counted as code failures (launcher rollback) and as platform failures (platform holds).

## Corrective step

- Run blocking filesystem or git work on project paths in a subprocess with a timeout, or
  behind the stall guard thread. Never rely on the pass budget alone.
- Before path work, check the per-tick access result from the scheduler's preflight and
  skip unreadable projects instead of probing again.
- Classify a timeout or EINTR/EPERM on a project path as a host fault: skip and notify
  once. Never hold a platform, fail a launch toward the breaker, or count it toward a
  rollback.
- Keep per-tick work proportional to active runs, never to history.
