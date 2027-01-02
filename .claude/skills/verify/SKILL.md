---
name: verify
description: Run Mahler's eight CLAUDE.md verify commands in order and report the first failure.
disable-model-invocation: true
---

Before running anything, choose the Git refs for the consolidation gate. `<base>`
and `<head>` below are placeholders: replace both with existing refs for the change
being verified, and never pass them to the shell literally (it reads the angle
brackets as redirections). For a branch cut from `origin/main`, when both refs
exist, command 2 is normally:

```bash
python3 -m mahler.consolidation_gate --base origin/main --head HEAD
```

The gate compares committed trees only, so it cannot verify uncommitted edits.
Commit the change first, or report that the gate did not cover the uncommitted part.

Run the numbered commands from the repo root, one at a time, in this order. Stop at
the first non-zero exit and report which command failed with its relevant output. Do not
run the later commands after a failure.

1. `python3 -m mahler.repo_guard`
2. `python3 -m mahler.consolidation_gate --base <base> --head <head>`
3. `python3 -m unittest discover -s tests`
4. `python3 -m unittest discover -s "$PWD/tests"`
5. `python3 tests/run_random.py`
6. `python3 -X dev tests/run_strict.py`
7. `/bin/sh scripts/verify_sdk_runner.sh`
8. `python3 scripts/bench_console.py --synthetic`

Report success only if all eight exit 0: say so in one line, naming the refs the
consolidation gate compared. If the randomized runner fails, include the seed it printed
(reproduce with `python3 tests/run_random.py <seed>`).
