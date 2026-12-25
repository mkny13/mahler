---
name: lesson-bare-remote-git-in-tests
description: Use when a test runs git against a bare repository it created, such as a temp remote. Agent sandboxes can set safe.bareRepository=explicit, which refuses discovery there.
metadata:
  mahler-id: c2db28067de91119
  created: 2026-12-25
  updated: 2026-12-25
  source: "mahler#2361"
---

## Trigger

A test reads or writes a temporary bare repository with `git -C <remote>` or with `cwd=<remote>`.

## What goes wrong

The test passes in CI and in an ordinary shell, then exits 128 under an agent sandbox or review run that sets `safe.bareRepository=explicit`. A helper that turns a failed command into `None` hides the cause behind an unrelated-looking assertion.

## Corrective step

Name the repository outright: `git --git-dir=<remote> ...`. This holds however the override reaches git. Before finishing, run the changed test modules with that setting added through `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_<i>` and `GIT_CONFIG_VALUE_<i>`, appended after any overrides already present.
