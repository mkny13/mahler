# Running more work safely

The host cap limits how many coding runs can run at once across all projects.
It defaults to **4**. `[host] max_concurrent_runs` can lower it or raise it as
far as **6**, never higher. Raising project or platform limits alone cannot
bypass it.

Run `mahler config check` to see the host cap, configured and effective total,
enabled project limits, shared quota-group limits, and effective maximum.
The smallest of those three totals determines how many runs the configuration
allows; available quota and other scheduling rules can reduce that further.
The command exits with code 1 if it finds warnings, or 0 if there are none.

Old or unsafe settings are reduced in memory when loaded, with warnings.
The file is not rewritten automatically. Mahler's settings writers refuse
unsafe values, so saving cannot accidentally raise the effective limit.

Mahler normally works on only **one change to itself at a time**. This keeps
conductor changes from colliding and protects the daemon that ships them.
More than one requires both `projects.mahler.allow_self_parallel = true` and
a future ISO datetime in `projects.mahler.allow_self_parallel_until`.
Use an explicit timezone (for example `2026-12-16T18:00:00Z`); an omitted
timezone means UTC. When permission expires, Mahler returns to one at load.
Even temporary permission cannot exceed the host cap.

## Temporary burn-week overrides

To be documented in #2166.
