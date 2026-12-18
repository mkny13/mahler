---
name: mini-status
description: Show what Mahler is doing right now, in one short summary. Use when asked "what is Mahler doing", "what's the holdup", "why is nothing happening on <project>", "what needs me", or "is Mahler stuck".
---

# mini-status

Prints a summary of at most 40 lines from the machine that runs Mahler: needs the owner,
blocked or failed (with reason), running, next up, quota per platform, conductor and
console health with time since the last tick, errors from the last 24 hours, and a
shipped count.

**Read-only.** Never ship, claim, release, pause, resume, unhold, restart or edit anything
from this skill. It only runs `mahler status --summary`.

## Run

```bash
~/.claude/skills/mini-status/mini-status.sh [host] [project]
```

- The SSH host is the first argument, or the `MAHLER_MINI_HOST` environment variable
  (an ssh alias or `user@host`). No host is stored in this repository.
- The optional project limits output to that project and says why nothing runs there.
- If the host is unreachable it prints one line within about 10 seconds and exits nonzero.
  Report that line; do not retry with other commands.

Summarize the output for the user, leading with anything under "Needs you".
