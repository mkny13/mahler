# Working on Mahler issues by hand

For interactive sessions. Autonomous runs follow [the repository instructions](../CLAUDE.md)
and leave shipping to the conductor (DESIGN D18).

## Working with Mahler from a project chat

For a chat with GitHub access but no local Mahler CLI:

- File an issue for code work instead of opening a code PR; Mahler takes it from
  the backlog. Docs-only PRs may merge directly.
- If a code PR already exists, make it non-draft and apply `mahler:ship` to hand
  it to the conductor. Include `Fixes #N` in the PR body when the issue is known;
  otherwise Mahler creates a tracking issue. See the [handoff details](commands.md#handing-a-pr-over-from-a-project-chat).
- Read Mahler's single marked wait-status comment on the issue when present
  (identified by `<!-- mahler:wait-status -->` in the comment source). Mahler
  updates it as the wait changes or resolves. It appears only for eligible long
  waits, so its absence does not mean work is running or there is no wait.
- Chats never reserve decision IDs or other shared IDs. If the chat cannot call
  the project's atomic ID allocator, leave an unnumbered placeholder or instruction
  for the builder; do not guess or claim a number. The builder allocates the next
  free ID at rebase or implementation time.

## Working on an issue by hand (interactive sessions)

If you're a chat session, not a Mahler run, take part in the lease protocol (DESIGN D6).
**Every change starts from an issue.** If there isn't one, file it (`mahler add mahler
"title"`) before you write code. A PR with no issue is invisible to the conductor.

```bash
mahler claim mahler#12        # before you start. If an agent held it, you win and it hands over
mahler heartbeat mahler#12    # if you've been quiet a while (leases lapse after 30 min idle)
mahler ship mahler#12         # when it's pushed: the conductor opens/watches the PR and merges it
mahler release mahler#12      # when you stop without finishing
```

`mahler release` puts the item back in the state it had when you claimed it (still unsorted,
parked, waiting on you, failed, or in review with its PR), not necessarily `ready`. An
expired claim does the same. You can't claim an item that is already `shipped` or `done`;
file a follow-up issue instead.

**Finish every task one of two ways**, never by leaving a PR open:

1. **`mahler ship <project>#N`** (the default). Run it after you push. It hands your
   branch, or its open PR (`--pr X`), to the conductor, which watches CI, starts a fix run
   if CI goes red, and squash-merges on green (D18). It adds `Fixes #N` to the PR if it's
   missing, and releases your claim.
2. **Merge it yourself**, following the protocol under "Before merging by hand" below.

For a parent-verification item, `mahler ship` requires `--evidence-file <path>`:
write a UTF-8 text file with one entry per parent criterion, copying the criterion
text exactly. For example:

```text
PARENT-EVIDENCE:
- met | Criterion text | Commands, results or links
- unmet | Another criterion | What is missing
END-PARENT-EVIDENCE
```

Run `mahler ship <project>#N --evidence-file <path>` after pushing. The conductor
posts the evidence and ticks the met criteria on the parent. Missing or malformed
evidence prevents the handoff; ordinary items must not use `--evidence-file`.

Use branch `mahler/<N>-short-slug` and put `Fixes #N` in the PR body. An open PR that no
item tracks gets you a "PR nobody is shipping" ping after 2 hours.

**Work in your own worktree, never by switching branches in `~/Mahler`.** Several sessions
often share that checkout. A `git checkout` or `reset` there carries off or wipes whatever
another session has uncommitted. This happened on 2026-09-12 (mahler#27).

Put it under the worktree root, never in the home directory. The default is
`~/.mahler/worktrees` (the runner's default, which the janitor also scans). To keep
worktrees elsewhere, such as an external volume, set `worktree_root` in your config and use
the same directory here.

```bash
WT=~/.mahler/worktrees   # or your configured worktree_root
git -C <your-mahler-checkout> worktree add "$WT/mahler-12" -b mahler/12-short-slug origin/main
```

**Before merging by hand**, inspect the PR's actual `baseRefName`, `headRefOid`, and
checks (`gh pr view <pr> --json baseRefName,headRefOid,statusCheckRollup`). Record the
checked head SHA and target; require successful checks (or no checks configured).
Fetch that head, then fetch the actual target with an explicit refspec:

```bash
git fetch origin <checked-head-sha>
git fetch origin +refs/heads/<base>:refs/remotes/origin/<base>
git rev-parse refs/remotes/origin/<base>
git merge-base --is-ancestor <fetched-base-sha> <checked-head-sha>
```

If ancestry exits 1, rebase/repush onto current base and wait for fresh checks on the
new head. Any lookup/Git error means stop the merge and retry verification. Re-read
the PR to confirm the same head, target and acceptable checks, repeat the base fetch
and ancestry check immediately before merging, then use
`gh pr merge <pr> --squash --match-head-commit <checked-head-sha>`.
This detects observed drift; an independent base push after the check remains a race
(D19). Build agents verify and commit locally; the conductor pushes and ships (D18).

Other useful commands: `mahler status`, `mahler usage --probe`, `mahler pause` / `resume`,
`mahler release <project>` (preview or `--version X.Y.Z --publish`),
`mahler add mahler "title" --body … [--label type:goal]`, `mahler next-id mahler <prefix>` (shared sequential IDs,
e.g. decision numbers — never invent one).

## macOS permissions on the mini

macOS checks privacy grants against a process's responsible process, so each
long-lived Mahler service runs under its own named binary in `~/.mahler/bin/`.
`launcher/install.sh` builds them (re-run it by hand after `launcher/` changes).
Grant only these, never python, node or a shell:

| Binary | What it runs | Permission |
|---|---|---|
| `mahler-launch` | the tick | Full Disk Access |
| `mahler-run` | agent runs | Full Disk Access |
| `mahler-run` | GUI-driving agent runs | Accessibility |
| `mahler-run` | GUI-driving agent runs | Automation → System Events |
| `mahler-serve` | the console | Full Disk Access |
| `mahler-poll` | the Trello poll | Full Disk Access |
| `mahler-gateway` | the API-credits gateway | Full Disk Access |

`mahler-run` needs all of its rows. Interactive desktop-gate callers also run
the authorization probe and GUI command through the installed `mahler-run` binary.
Its Accessibility grant replaces the one
made to python3.15 on 2026-12-21 for phish-in run 19403; remove python3.15 once
`mahler-run` is granted. A rebuilt binary loses its grants.

After installing, restart the console and poll jobs so they use their launchers:
`launchctl bootout gui/$(id -u)/local.mahler.serve` (and `.trello-poll`), then
the `launchctl bootstrap` commands `install.sh` prints.
