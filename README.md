# Mahler

Mahler conducts coding agents through GitHub-issue backlogs. It sorts new work,
routes it to an available CLI according to capability and quota, gives every run
an isolated git worktree, preserves handoffs, and lets a deterministic conductor
open, verify, and merge the resulting pull request.

Supported runners currently include Claude Code, Antigravity (`agy`), Cline,
GitHub Copilot CLI, Codex CLI, Kilo, and opt-in Kiro CLI, Mistral Vibe CLI,
Jetstream through Cline, and the separately installed Agent SDK runner (D41). A project chooses which authenticated
accounts and runners it may spend; unavailable CLIs are skipped.

Mahler is currently a macOS, single-operator service. Its control plane uses
Python's standard library, SQLite, `git`, and the GitHub CLI. The stable daemon
runs one scheduler tick every 60 seconds under `launchd`; `mahler serve` is a
separate optional console process.

## What is built today

- GitHub Issues as the backlog, with sorting, planning, dependency and parent
  handling, platform pins, and comment commands.
- Quota-aware routing, multi-account isolation, leases, pre-emption, worktree
  isolation, snapshots, retries, and cross-platform handoffs.
- Conductor-owned pushes, PR creation, CI watching and transient-check reruns,
  independent head-bound review, merge confirmation, post-merge checks, and revert PRs.
- A phone and desktop console for status, backlog, capture, needs-you answers,
  live logs, stop-and-handoff, quota controls, merge reverts, What changed, and optional failure reports.
  Shipments complete on automated evidence or after 14 quiet days; adverse evidence
  within that window reopens early automated completions and creates fix work.
- Optional Builds board on Trello (cards per ask, monthly Done clearing); standalone
  polls can deliver queued answers independently of the tick. See [docs/trello-handoff.md](docs/trello-handoff.md).
- Phone notifications via ntfy for questions, handoffs, shipped work, and
  quota exhaustion alerts.
- A small local MCP server for queue and lease operations, plus operator-started
  discussions with a separate, restricted issue-only tool surface.
- External waits and typed holds, timed project priority, account-scoped GitHub identity,
  screenshot evidence delivery, scanned lessons/history, Atlas inventory, and measured
  scorecard/capacity reports. The API-credit gateway spends against the active grant, hand-entered or synthesized monthly, and status and the console show "credits first" with that source.
- Scheduled backups, digests, cleanup, calibration, and recurring maintenance
  reviews.

[ARCHITECTURE.md](ARCHITECTURE.md) maps the system as shipped. The longer-term
design in [DESIGN.md](DESIGN.md) is a decision record and also contains planned
capabilities. See the current-state section of [ROADMAP.md](ROADMAP.md) before
treating a design statement as shipped behavior.

## Requirements

- macOS with `launchd`
- Xcode Command Line Tools (`clang` and `codesign` build and sign the launchers)
- Python 3.14 or newer
- `git` and [GitHub CLI](https://cli.github.com/) with a configured project identity
  (account-scoped CLI credentials, GitHub App or fine-grained PAT; DESIGN D25/D47)
- a GitHub repository for every managed project
- at least one supported agent CLI, installed and authenticated
- optional: ntfy for notifications and Tailscale for private phone access

The optional `sdk_runner/` package has separate installation/dependency requirements;
the conductor and console remain standard library only. Work Claude accounts require
their own `CLAUDE_CONFIG_DIR`; work GitHub identity must be explicitly scoped.

Mahler runs agent CLIs unattended in isolated worktrees. Read
[DESIGN.md](DESIGN.md), especially D6, D8, D12, D18, and D25, before enabling it
on a repository with sensitive data or multiple accounts.

## Install the daemon

Clone your fork or trusted copy, then run:

```bash
git clone <your-mahler-repository> Mahler
cd Mahler
launcher/install.sh
```

The installer creates or updates the app clone at `~/.mahler/app`, copies and
builds the launchers in `~/.mahler/bin`, creates `~/.mahler/config.toml` from
`config.example.toml` if needed, and links `mahler` into `~/.local/bin`. It
writes three files in `~/Library/LaunchAgents`: `local.mahler.plist` (tick),
`local.mahler.trello-poll.plist` (Trello poll), and `local.mahler.serve.plist`
(console). The installer starts none of them.

The installer asks for macOS permissions for the named launchers; see the
[permissions table](docs/by-hand.md#macos-permissions-on-the-mini). Grant
permissions only to those launchers, never Python, Node or a shell. The config
may contain a Trello token, so restrict its permissions:

```bash
chmod 600 ~/.mahler/config.toml
```

Ensure `~/.local/bin` is on your `PATH`, edit the config, then start the tick
with the printed command:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.mahler.plist
```

The service follows `origin/main` of the repository you cloned. It advances
only after GitHub checks and its local unit suite pass, records a known-good
commit, and rolls back after two crashed ticks or when a launch-failure breaker
opens (DESIGN D17). Files under `launcher/` are
hand-installed; after changing them, rerun `launcher/install.sh`.

All three plists load and start at the next login unless their services have
been disabled. To prevent an unwanted service from loading, disable its label
(`local.mahler`, `local.mahler.trello-poll`, or `local.mahler.serve`), for example:

```bash
launchctl disable gui/$(id -u)/local.mahler.serve
```

This persists across logins and reboots. If the service is already running,
also stop it with `launchctl bootout gui/$(id -u)/local.mahler.serve`. To undo
the disable and start it now:

```bash
launchctl enable gui/$(id -u)/local.mahler.serve
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.mahler.serve.plist
```

Alternatively, remove an unwanted plist; rerunning the installer recreates it.
To stop the tick for the current login session:

```bash
launchctl bootout gui/$(id -u)/local.mahler
```

`bootout` alone does not prevent the service from loading at the next login.

## Configure a project

Nothing is managed until a project explicitly has `enabled = true`. The installer
copies `config.example.toml` to `~/.mahler/config.toml`; its `[projects.example]` entry
ships disabled. Add your own entry (or edit that one) with a real `repo` and `path`, and
set `enabled = true` only once they are correct:

```toml
[projects.myapp]
enabled = true
repo = "my-org/myapp"
path = "/absolute/path/to/myapp"
max_parallel = 1
verify = "python3 -m unittest discover -s tests"
```

Then create Mahler's labels (the project must be enabled and `gh` authenticated) and
inspect a dry scheduler pass:

```bash
mahler labels myapp
mahler tick --dry-run
mahler status
```

`mahler status` warns when the installed daemon has been continuously blocked
from updating for at least 24 hours and is still behind its locally fetched
`origin/main`. The warning shows commits behind, elapsed blocked time, and the
latest launcher reason with an action to investigate. It reads
`$MAHLER_HOME/logs/update.log` (default `~/.mahler/logs/update.log`) and the
installed app's local Git refs only: it never fetches or changes update gates.
Recent delays, a caught-up checkout, and missing or unreadable diagnostics
produce no warning. Structured decisions require the launcher from #666 to
be hand-installed with `launcher/install.sh`. With `--json`, an active warning
appears as `daemon_update_stall`, including `commits_behind`, `blocked_since`,
`blocked_seconds`, `reason`, and `action`; the key is otherwise omitted.

For interactive Claude Code participation, install the repository-local lease
hooks:

```bash
mahler hooks myapp
```

Default routes are defined in `mahler/config.py`. Override `[routing]`, or an
account's `routing`, so it names only the logins you intend Mahler to spend.
Codex is deliberately opt-in. Work-account configuration fails closed; see D25
and the commented examples in `config.example.toml`.

### Optional: Jetstream2 through Cline

`jetstream` is an opt-in, unmetered platform that runs `muse-glimmer` on
Jetstream2's inference service through Cline's OpenAI-compatible provider. It
ships disabled and is in no default routing list. Mahler passes Cline
`-P openai-compatible -m muse-glimmer`; the API key never appears in Mahler
config, git or logs.

1. Install or update the Cline CLI (`npm install -g cline`).
2. Run `cline auth` interactively and choose "Bring your own provider (API key or local server)", then
   "OpenAI Compatible". Set base URL `https://llm.jetstream-cloud.org/api/` and
   model `muse-glimmer`, and paste the Jetstream key when Cline asks. Cline
   stores it in its own credential storage; don't put it in TOML or an env
   var you type into a shell.
3. Jetstream is a **work** resource (mahler#625). Put it on a work account so
   personal projects can never spend it (DESIGN D25), enable it, and route it
   only through work groups, never through a personal one:

   ```toml
   [platforms.work-jetstream]
   from = "jetstream"
   enabled = true
   account = "work"

   [groups]
   work-tail = ["work-copilot", "work-jetstream", "work-codex-gpt1-astra"]
   ```

4. Check it with `mahler usage --probe`, then run one small item pinned to
   `jetstream`.

`gpt-oss-120b` is also served but currently fails tool calls through Jetstream,
so builds end empty; use `muse-glimmer` unless that is fixed.

The direct tokenless Jetstream URLs work only from Jetstream or IU networks, or
through a tunnel. The authenticated API proxy above is the right choice for a
Mac mini elsewhere. It takes size `s` items only.

### Optional: Kiro CLI

`kiro` is an opt-in platform that runs `kiro-cli chat`. It ships disabled
(`enabled = false`) and is in no default routing list. Kiro bills in monthly
credits (KIRO FREE = 50/month); the `/usage` probe parses its credit line
automatically. Kiro has no deny-list flag — runs use
`--trust-tools read,write,glob,grep` (no `shell`), so Mahler's DENY_STEMS are
unreachable.

1. Install Kiro CLI (`brew install kiro` or the app bundle; the `kiro-cli`
   binary must be on PATH or in `~/.local/bin` or `/opt/homebrew/bin`).
2. Run `kiro-cli login` once interactively.
3. Enable and route it in your config:

   ```toml
   [platforms.kiro]
   enabled = true

   [routing]
   build = ["agy-claude", "agy-gemini", "kilo", "kiro", "claude"]
   ```

4. Check it with `mahler usage --probe`, then run one small item pinned to
   `kiro`.

Like `copilot` and `kilo`, it takes size `s` items only.

## Filing issues from a machine without the CLI

The `file-mahler-issue` Claude Code skill files one correctly formed issue: it reads the
repo, scope label and GitHub identity from Mahler's `config.toml` (local, or over SSH with
`MAHLER_SSH_HOST`), checks duplicates, labels and public-repo hygiene, and uses
`mahler add` when available, else `gh issue create`. Install it on another machine with:

```bash
mkdir -p ~/.claude/skills && curl -fsSL https://codeload.github.com/mkny13/mahler/tar.gz/main | tar -xz -C ~/.claude/skills --strip-components=3 mahler-main/.claude/skills/file-mahler-issue
```

## Operate Mahler

`mahler status --summary [--project P]` prints a read-only digest of at most 40 lines.
To check it from another machine, install the `mini-status` Claude Code skill there with
one command, then set `MAHLER_MINI_HOST` to the ssh host:

```bash
mkdir -p ~/.claude/skills && curl -fsSL https://codeload.github.com/mkny13/mahler/tar.gz/main | tar -xz -C ~/.claude/skills --strip-components=3 mahler-main/.claude/skills/mini-status
```

Useful local CLI commands:

```bash
mahler status
mahler usage --probe
mahler warmup --dry-run                   # inspect idle-window nudges without spending
mahler add myapp "Describe the work"
mahler pause
mahler resume
mahler unhold kilo --dry-run              # inspect an explicit platform hold
mahler unhold kilo                        # clear it after fixing the cause
mahler version
mahler prioritize myapp 1h                # temporary scheduling priority
mahler history myapp "quota" --limit 5    # project-scoped retained run evidence
mahler capacity --days 14                 # observed historical capacity
mahler release myapp                      # preview rolling draft release
mahler release myapp --version X.Y.Z --publish  # publish git tag and GitHub release
```

Run `mahler --help` (or `mahler <command> --help`) for the full local CLI reference.

Warm-up chains idle five-hour windows from 05:00 to midnight on weekdays for
configured Antigravity Gemini and work ChatGPT logins.
Set `[warmup] enabled = false` to disable it, or replace `warmup.targets` with
entries containing `name`, `kind`, `account`, `platform`, `start`, `end`, and
`days` (`weekdays`, `daily`, or `off`). Times use the Mini's local timezone.
`mahler warmup <target>` requests a nudge now, even outside scheduled hours;
active windows, pause, exhausted quota, and retry guards still prevent spending.
`--dry-run` only reads quota and reports what that manual request would do.


On a managed GitHub issue, these comments take effect on the next tick:

- `/mahler go` — retry or make the item ready
- `/mahler park` — park it and stop active work
- `/mahler platform <name>` — pin the next run
- `/mahler platform auto` — clear a pin

A normal human comment on a `needs-you` item supplies the answer and sends the
item back through sorting. The reference for GitHub issue comment commands is in
[docs/commands.md](docs/commands.md).

## Desktop gate for GUI-driving work

XCUITest, `scripts/smoke/run-mac.sh`, `run-smoke.sh` and computer-use take over the mini's
mouse and keyboard, so the build, fix and review recipes route them through the gate (D40):

```bash
mahler desktop [--project NAME] [--scheduled]        # advisory: exit 0 if it would run now
mahler desktop run [--project NAME] [--scheduled] -- <cmd> [args...]
```

`run` takes one host-wide lock (`~/.mahler/desktop.lock`, shared by every project), makes a
single fresh check, then runs the command in the foreground and returns its exit status. It
launches only when `ioreg -c IOHIDSystem` reports `HIDIdleTime` of at least `gui_idle_minutes`
(default 15); a missing, malformed or failed reading denies. `--scheduled` additionally
requires the local time to be inside `gui_window` (default `00:00-06:00, Mon-Fri 11:30-13:30`; `""` disables).
Both settings live under `[defaults]` with `[projects.<name>]` overrides; the project comes
from `--project`, then `MAHLER_PROJECT`, then the global defaults (an unknown project fails).
The gate also requires a usable console session. It may wake a sleeping display only
when no password is required, then rechecks; it never types a password (D50).
Exit codes: 0 permitted, 75 deferred with `mahler desktop: GATE-DENIED` (nothing launched),
2 invalid invocation/config. A launched command's status passes through: its own exit 75
is an ordinary failure, not deferral. The gate does not interrupt a running test.
Detached GUI jobs are unsupported; a denied check is outstanding coverage, never a pass.

## Operator console

Run the console in the foreground:

```bash
mahler serve                  # http://127.0.0.1:8787
mahler serve --port 9000
```

Host and port can also be set in `~/.mahler/config.toml`:

```toml
[serve]
host = "127.0.0.1"
port = 8787
```

The console's write endpoints accept only loopback or Tailscale source
addresses and JSON with `X-Mahler-Console: 1`. A supplied foreign Origin is
rejected; missing Origin is accepted for non-browser callers. Ordinary read
endpoints do not authenticate; `/api/chat` uses the request guard. They can expose issue titles, events,
attachments, and live agent logs. Keep the default loopback binding unless the
network is trusted; do not expose `mahler serve` directly to the public internet.

Local settings changes apply directly. GitHub/process actions go through the tick's
outbox; answers have a 60-second Undo grace. Operator-started discussion workers are
D43's narrow exception: they can read bounded project evidence and mutate issues,
with no build, lease or merge tools. The HTTP server and tick make no model calls.

For private phone access, proxy the loopback listener through your tailnet:

```bash
tailscale serve http://127.0.0.1:8787
```

Then open the HTTPS URL reported by Tailscale. To stop sharing:

```bash
tailscale serve --https=443 off
```

The installer writes the console plist (KeepAlive, logs to
`~/.mahler/logs/serve.*.log`). To start it now, use the printed command:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.mahler.serve.plist
```

## MCP server

`mahler mcp` exposes `list_items`, `add_item`, `claim`, `heartbeat`, `release`,
`handoff`, and `next_id` over standard input/output. For example:

```bash
claude mcp add mahler-mcp mahler mcp
agy mcp add mahler-mcp mahler mcp
```

Cline configuration:

```json
{
  "mcpServers": {
    "mahler-mcp": {
      "command": "mahler",
      "args": ["mcp"]
    }
  }
}
```

The MCP server is a privileged local operator interface, not a multi-user API.
Discussions use a separate allowlisted MCP entry point with no fallback to these tools. Planned tools such as
`ask_user`, `report_progress`, and `get_context` are not implemented yet.

## Develop and verify

```bash
python3 -m mahler.repo_guard
python3 -m mahler.consolidation_gate --base <base> --head <head>
python3 -m unittest discover -s tests
python3 -m unittest discover -s "$PWD/tests"
python3 tests/run_random.py
python3 -X dev tests/run_strict.py
/bin/sh scripts/verify_sdk_runner.sh
python3 scripts/bench_console.py --synthetic
```

CI runs all eight checks: tracked-state and consolidation guards, both unit-test
discovery modes, order isolation, strict resource-leak checks, SDK packaging, and
the synthetic console benchmark.
The consolidation gate compares committed trees; replace `<base>` and `<head>`
with the relevant refs. The SDK packaging check may download build requirements,
the runtime dependency, and its transitive dependencies; it imports the SDK
without testing inference or requiring credentials.
Python 3.14+ and the standard library are the supported
control-plane runtime. Tests must not
touch live `~/.mahler` state. Contributor and agent rules live in
[AGENTS.md](AGENTS.md); the system map in [ARCHITECTURE.md](ARCHITECTURE.md); design
decisions in [DESIGN.md](DESIGN.md); current and planned work in
[ROADMAP.md](ROADMAP.md).

### Historical run accounting

After upgrading, run `mahler backfill-usage --dry-run` to preview recovery from
ended runs' saved logs, then `mahler backfill-usage` once to store it. Repeating
the command is safe: processed runs are skipped, including credit-only logs.
Launch failures, active runs, missing logs, and removed platforms are skipped.
Old logs without a model use the platform's current configured model; new runs
snapshot the configured model at launch and prefer a model reported in the log.

Run rows store uncached input, cached input, output and reasoning tokens,
CLI-reported credits and available Claude quota-window deltas. Missing usage
stays NULL. Costs use a CLI-reported dollar amount when available, otherwise
`[prices."<exact model id>"]` rates (`in`, `cached_in`, `out`, USD per million).
Cached input defaults to the input rate; reasoning uses the output rate. Unknown
models remain unpriced. These are raw API-equivalent costs, before any scorecard
quota-group weighting, and do not represent subscription charges.

### Historical free-capacity report

Run `mahler capacity [--days N]` to inspect retained queue intervals and request
accounting (mahler#736). The reporting window defaults to 30 days and accepts an
integer range of 1–90 days.

```bash
mahler capacity
mahler capacity --days 14
```

Semantics and limits:
- **Observed opportunity, not guaranteed throughput:** $X$ is union wall-clock hours
  where waiting work had no eligible routed platform and at least one free platform
  blocked solely by quota or exhausted credit; it is not predicted agent runtime.
  $Y$ is distinct observed launch run IDs linked to those waiting episodes, not a
  prediction of how many hypothetical runs would finish.
- **Structural and unknown blockers are excluded:** waiting intervals with item-level
  blockers (e.g. dependencies, paused, busy concurrency slots, area collisions) or
  platform structural mismatches (size, tier, generic hold, disabled, restricted accounts)
  contribute zero opportunity hours.
- **Coverage bounds:** queries bound intervals strictly to the requested UTC window
  and recorded history. Gaps over 120 seconds and missing history are never extrapolated.
- **Replacement pool assumption:** an extra pool is assumed to match the exhausted
  candidate's account eligibility, role, and size support.
- **Diversions:** lists runs launched on Claude-kind or paid-class routes for which a
  free candidate was unavailable solely due to quota/credit at launch time.
- **Request accounting:** aggregates complete timestamped model-call buckets into peak
  UTC daily requests per platform and model with observed 429/limit evidence. Partial
  streams, unknown-day totals, and unknown-model counts are displayed separately and
  never claimed as daily maximums or provider-wide limits. An absence of observed 429s
  does not infer an actual provider rate limit.
