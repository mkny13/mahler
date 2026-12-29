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
More than one requires either an active burst override (below), or both
`projects.mahler.allow_self_parallel = true` and a future ISO datetime in
`projects.mahler.allow_self_parallel_until`.
Use an explicit timezone (for example `2026-12-16T18:00:00Z`). In
`allow_self_parallel_until`, an omitted timezone means UTC; in
`burst_override.until` (below) it means the host's local time. When permission expires, Mahler returns to one at load.
Even temporary permission cannot exceed the host cap.

## Temporary burn-week overrides

Use a temporary override instead of changing the normal settings for a burn
week. For example, choose a future expiry and add:

```toml
[burst_override]
until = "YYYY-MM-DDTHH:MM:SS-05:00"  # replace with a future time

[burst_override.burst]
groups = ["claude"]
hard = 99
weekly_lead_hours = 168
human_quiet_minutes = 0

[burst_override.claude_peak]
enabled = false

[burst_override.concurrency]
total = 6

[burst_override.platforms.copilot]
max_runs = 4

[burst_override.projects.mahler]
max_parallel = 2
```

`groups` names the Claude quota groups shown by `mahler config check`. An empty
or omitted list targets all groups. Unlisted groups keep the base `[burst]`
lead times, lines, and human quiet period, so their normal bursts still work.

Only `max_runs` is supported under platforms, and only `max_parallel` under
projects. Other unknown keys are ignored with a warning. The host cap still
applies, including to Mahler's own parallelism. A `burst_override.until` without an
offset is the host's local time. At `until` the override switches itself off, normal settings resume,
and Mahler logs the change and pings once; the table can then be deleted.
Missing or invalid expiry disables the override. Set quiet minutes to zero or
disable Claude peak only inside an active override, not in the base config.
Run `mahler config check` to see the state, expiry, effective overrides and
warnings.
