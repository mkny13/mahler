# Build caches and disk hygiene (macOS host)

Mahler runs agents in isolated git worktrees. Xcode's default
`~/Library/Developer/Xcode/DerivedData` keys build artifacts by project path, so each
new worktree leaves another cache on the internal disk. On 2026-09-30, 24
`CouchTour-<hash>` folders created over 14 days occupied about 16 GB (700–830 MB each),
and the Mac mini's internal disk reached 99% full.

## Policy and fresh-machine setup

Use Xcode's relative DerivedData location so each project builds into its own
`<project>/DerivedData` inside the worktree. A project's `worktree_root` decides which
disk that is. This installation's own setup puts phish-in worktrees under
`/Volumes/ExtSSD160/.mahler-worktrees`, on external storage.
A single shared `-derivedDataPath` was rejected: concurrent agents would contend for
one index/build database. Separate worktrees need separate build output directories.

Apply these preferences as the macOS user who runs the builds:

```bash
defaults write com.apple.dt.Xcode IDEDerivedDataPathMode -int 1
defaults write com.apple.dt.Xcode IDECustomDerivedDataLocation -string DerivedData
```

These are **per-user machine preferences**, not repository settings. Re-apply them
on a fresh machine or for a different build user. An explicit `-derivedDataPath`
on a build command overrides this policy; keep any such path local to the worktree.

The host's global Git ignore file, `~/.config/git/ignore`, includes
`**/DerivedData/` to keep build output out of ordinary Git adds. On a fresh machine,
create the directory and add the rule if missing:

```bash
mkdir -p ~/.config/git
touch ~/.config/git/ignore
grep -qxF '**/DerivedData/' ~/.config/git/ignore || printf '%s\n' '**/DerivedData/' >> ~/.config/git/ignore
```

If Git uses a custom `core.excludesFile` or `XDG_CONFIG_HOME`, add the same rule to
that active global ignore file instead.

## Verify the build location

From the Xcode project directory in a worktree, run:

```bash
xcodebuild -showBuildSettings | grep OBJROOT
```

Supply the project's usual `-project` or `-workspace` and `-scheme` arguments when
needed. For example, from a couch-tour worktree:

```bash
xcodebuild -project macos/CouchTour.xcodeproj -scheme CouchTour -showBuildSettings | grep OBJROOT
```

Check that `OBJROOT` points inside that worktree's `DerivedData`, rather than
`~/Library/Developer/Xcode/DerivedData` or another worktree. Repeat this check after
changing Xcode versions or build-command overrides.

## Worktree lifecycle

[`runner.remove_worktree()`](../mahler/runner.py) checks that the worktree is inside
the configured worktree root, then calls `git worktree remove --force` followed by
`shutil.rmtree(..., ignore_errors=True)` to remove any remaining directory. This
also discards ignored and untracked build output such as `DerivedData` inside the
worktree. The temporary `-verify` checkout that fallback verification makes beside a run's
worktree is removed the same way when the run is closed out, and the janitor sweeps any
that was left behind. Global DerivedData folders from earlier builds are outside that
cleanup boundary and remain until separately cleaned up.

## Weekly cleanup

A host maintenance script, run weekly, is recommended. In this installation's own setup it is
`/Volumes/ExtSSD160/scripts/cache-cleanup/weekly-cache-cleanup.sh`, which handles:

- Legacy global `~/Library/Developer/Xcode/DerivedData` caches left from before the
  relative-path policy, reclaiming accumulated space on the internal disk.
- `DerivedData` and `macos/build` in worktrees idle more than 3 days.
- npm caches and `_npx`, and Gradle's `build-cache-1`.
- Runaway log truncation, including Claude remote-control and Cline hub logs.
- Stray processes: any same-user process whose executable path (`ps -axo pid=,comm=`,
  never its name) is under a worktree root for a removed worktree gets SIGTERM, then
  SIGKILL after a short grace. Mahler does this itself when a run ends, when a worktree
  is removed, and in the janitor (`reap_worktree_processes`, logged with the run id).

The script is host configuration, maintained outside this repository. Changing the
Xcode preferences does not move or delete old global caches; weekly maintenance
complements cleanup when worktrees are removed. On a fresh machine, restore the
maintenance script and its weekly schedule separately from the preferences above.

## Copilot and Kilo run state

Mahler gives each Copilot (including aliases) and Kilo run private storage at
`<configured worktree_root>/.mahler-cli-state/<run-id>/`, outside the Git worktree
and conductor snapshots. An external worktree root moves this storage with it
(in this installation, couch-tour's is on an external SSD); use the configured root,
not a hardcoded volume path. A missing
root fails the launch rather than falling back to the internal account store.
Only the child environment changes: `COPILOT_HOME` points to `copilot/` and
`XDG_DATA_HOME` to `data/` inside that run directory.

Bootstrap copies only Copilot `config.json`, `settings.json`, `mcp-config.json`,
or Kilo `auth.json` from the selected account. Files are private (0600), directories
0700; symlinks, foreign-owned files and files over 4 MiB are refused. Session
folders, snapshots and `kilo.db` are never copied. Non-personal accounts must
explicitly configure `COPILOT_HOME` or `XDG_DATA_HOME` in their account environment;
missing paths are rejected before bootstrap, never inferred from personal HOME
or inherited XDG data. Personal runs retain their configured/default source.
Account source files remain unchanged. Kilo's `XDG_CONFIG_HOME` and `KILO_CONFIG`
remain authoritative, including `small_model` and free-model settings. Copilot's
existing `keep_copilot_login` removes project GitHub token overlays without creating
a hosts.yml fallback; account-supplied runtime tokens retain their existing policy.

Ownership manifests in both the retained run directory and private store bind
cleanup to the run, project, storage root and random nonce. Watchdog completion
and launch-failure recovery dispose of bulk state only after writers exit and are
reaped. The janitor retries ended-run cleanup every pass, even when ordinary log
retention is not due. Failed deletion emits `CLI state cleanup deferred` and keeps
ownership evidence for retry. Dry runs, live writers, mismatched manifests and
symlink redirects preserve data. Logs, prompts, exit evidence and worktrees retain
their existing lifecycle. Existing shared interactive stores are never pruned.

Ended Kilo stores cannot support native resume. A requested resume raises
`ResumeUnsupported`, is recorded as `resume_rejected`, and uses the conductor's
existing fresh-run/handoff route. Same-run nudges may reuse their validated store
while it still exists. Claude, Codex and Vibe resume behavior is unchanged.

### CLI contract evidence (2026-12-04)

Credential-free probes used temporary HOME, XDG data/config/cache directories and
COPILOT_HOME, with no inference or account login. The installed executable reported
Copilot **1.0.106-2** (the npm loader's package.json separately says 1.0.83) and Kilo
**7.8.8**. Recheck executable versions when repeating these probes.

- `copilot help environment` documents COPILOT_HOME as the configuration/state
  root and token precedence (`COPILOT_GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_TOKEN`,
  then stored credentials).
- `copilot mcp --help` identifies user `mcp-config.json`; `copilot mcp list` with
  a harmless fixture server in the temporary COPILOT_HOME listed that server.
  This verifies MCP discovery without launching a server or making an inference.
- `kilo debug paths` resolved data, logs and repos beneath temporary
  `$XDG_DATA_HOME/kilo`, with configuration beneath `$XDG_CONFIG_HOME/kilo`.
  `kilo auth list` identified `$XDG_DATA_HOME/kilo/auth.json` (zero credentials).
- `kilo debug config` read fixture `model` and `small_model` values of
  `kilo/auto-free` from `$XDG_CONFIG_HOME/kilo/kilo.json`, independently of the
  redirected data directory. No real credential contents were inspected.

The isolated fake-CLI regression in `tests/test_runner.py::CLIStateTests` writes
16 MiB per launch, checks three sequential runs per kind and two concurrent runs,
and verifies unchanged shared-store sentinels. It also exercises stop/timeout,
spawn failure, janitor retry after restart, and rejected Kilo resume followed by a
fresh launch. These checks establish the lifecycle contract, not the upstream
reason Copilot copies a particular Swift build directory.

### Conductor rollout measurement

For the next conductor-launched couch-tour build/review on each kind:

1. Record the run ID, executable version and configured worktree root. Before
   launch, record `du -sk ~/.copilot/session-state` and
   `du -sk ~/.local/share/kilo/snapshot ~/.local/share/kilo/kilo.db*` (use the
   selected account's explicit source paths when different). Record active
   interactive sessions so unrelated writes are not attributed to this run.
2. During the run, inspect only paths and sizes: confirm its private directory is
   under the external root and outside the worktree. Record `du -sk` for that
   directory. Do not print copied configuration or credentials.
3. After completion and writer reaping, repeat the shared-store measurements.
   Copilot shared session-state growth must be at most **5 MiB**; Kilo shared
   snapshot/database growth attributable to the run must be **zero**. Include
   SQLite WAL/SHM files in the Kilo comparison.
4. Confirm the run-owned directory is absent while agent.log, prompt and exit
   evidence remain available. If cleanup was deferred, retain the logged reason
   and verify removal on the next janitor pass; do not report an absent payload
   until checked. Record before/after sizes with the conductor run evidence.

Live couch-tour measurements remain rollout corroboration. Builder tests use
fake credentials and temporary directories and do not mutate the real shared
stores or run paid inference.
