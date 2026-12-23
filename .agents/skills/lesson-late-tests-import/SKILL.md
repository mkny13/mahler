---
name: lesson-late-tests-import
description: A test passes in the full suite but fails when its module runs alone, or the reverse. Also use when adding a test module that patches config paths or touches Mahler state.
metadata:
  mahler-id: 54c83bfb2c22bb07
  created: 2026-12-23
  updated: 2026-12-23
  source: "mahler#2345"
---

## Trigger

A test result depends on whether its module runs alone, or a new test module patches `config` paths.

## What goes wrong

Importing the `tests` package isolates state by assigning `config.RUNS_DIR` and other paths. If the first import happens part-way through a module (inside a `setUp`, or through a helper module), it silently overwrites the patches made in `setUpModule`. The full suite hides this because `tests` is already imported.

## Corrective step

Put `import tests  # noqa: F401` among the top-level imports of any test module that patches state or relies on the isolation guard, then run that module alone with `python3 -m unittest discover -s tests -p <module>.py`.
