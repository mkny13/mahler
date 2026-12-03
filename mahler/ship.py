"""The conductor ships (DESIGN D18).

The mechanical tail of a build run, in code: push the branch, open the PR,
watch CI across ticks, start a fix run when CI goes red, and squash-merge on
green. Only executing runs take capacity; conductor watch leases do not.
Never merge once the item's lease has gone to a session (D6).
"""

import hashlib
import json
import re
import subprocess
from datetime import timedelta

from . import redact, waits, dependency_vetting, capacity, ci_blockers, config, failures, no_change, platforms, review, review_stall, router, runner, screenshot_delivery, screenshots
from .finalize import CAPACITY_STOPS, retry_or_fail
from . import gh as gh_module
from .gh import GHError, checks_state, failing_checks, needs_human_of, non_required_failures, pr_body, pr_summary_of
from .ledger import CONDUCTOR, iso, parse, row_get
from .tick import busy_platforms, start


def _required_checks(ctx, project, base_branch):
    """Retrieve and cache required status checks for a project's base branch."""
    if not base_branch:
        return set()
    cache = getattr(ctx, "_required_checks_cache", None)
    if cache is None:
        cache = {}
        ctx._required_checks_cache = cache
    key = (project, base_branch)
    if key in cache:
        return set(cache[key])
    gh = ctx.gh(project)
    if not hasattr(gh, "required_status_checks"):
        return set()
    checks = set(gh.required_status_checks(base_branch) or ())
    cache[key] = checks
    return set(checks)


def _required_checks_or_defer(ctx, project, item, pr, view):
    """Return authoritative requirements, or record an API uncertainty wait."""
    base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
    try:
        return _required_checks(ctx, project, base)
    except (GHError, ValueError, TypeError) as exc:
        _ci_pending(ctx, project, item, pr, view,
                    reason=f"required check discovery failed: {exc}", lookup=True)
        return None



def ship(ctx, projects):
    """One pass over every project's finished-but-unmerged changes."""
    for p in projects:
        try:
            _ship_project(ctx, p["name"])
        except Exception as e:                  # noqa: BLE001 — a tick must not break
            ctx.say(f"{p['name']}: ship pass failed — {e}")
        try:
            _dependency_prs(ctx, p["name"])
        except Exception as e:                  # one project must not stop the tick
            ctx.say(f"{p['name']}: dependency-PR pass failed — {e}")
        try:
            _close_superseded_bot_prs(ctx, p["name"])
        except Exception as e:                  # noqa: BLE001 — a tick must not break
            ctx.say(f"{p['name']}: superseded bot-PR closure failed — {e}")
        try:
            _unowned_prs(ctx, p["name"])
        except Exception as e:                  # noqa: BLE001 — a tick must not break
            ctx.say(f"{p['name']}: unowned-PR check failed — {e}")


UNOWNED_SCAN_MINUTES = 15
_BOT_BRANCHES = ("dependabot/", "renovate/")
RERUN_ATTEMPT_GRACE_MINUTES = 5
# Conductor reruns of cancelled-only CI per PR head before it waits (mahler#1530).
# Each wake from that wait allows one more.
CANCELLED_RERUN_LIMIT = 2
_PERMANENT_RERUN_ERRORS = re.compile(r"\b(403|404|422)\b")


def _notify_rerun_403(ctx, project):
    key = f"ci-rerun-403:{project}"
    last = ctx.led.get_kv(key)
    if last:
        try:
            if ctx.led.now() - parse(last) < timedelta(days=1):
                return
        except Exception:
            pass
    ctx.led.set_kv(key, iso(ctx.led.now()))
    ctx.ping(
        f"GitHub Actions rerun refused — {project}",
        "GitHub returned HTTP 403: the conductor needs Actions: write permission "
        "to rerun failed workflows; falling back to fix runs.",
        project=project, priority="high", tags="warning")


_VERSION = r"v?\d+\.\d+(?:\.\d+)?"


def _version_pair(before, after):
    """Return comparable (old, new) tuples, or (None, None) without safe evidence.

    Accepts exact x.y.z versions, and pip lower-bound ranges (`>=A[,<U]`) whose
    upper bound is identical on both sides, so the bound is never read as a
    released version. Anything else (other operators, changed caps) is unsafe.
    """
    def parts(v):
        core, _, tail = v.lstrip("v").partition("-")
        nums = tuple(map(int, core.split(".")))
        return nums + (0,) * (3 - len(nums)) + tuple(map(int, tail.split(".")) if tail else ())
    if all(re.fullmatch(r"v?\d+\.\d+(?:\.\d+)?(?:-\d+(?:\.\d+)*)?", v) for v in (before, after)):
        return parts(before), parts(after)
    def bounds(v):
        specs = [x.strip() for x in v.split(",")]
        lows = [re.fullmatch(rf">=\s*({_VERSION})", x) for x in specs]
        caps = [re.fullmatch(r"<\s*(\d+(?:\.\d+)*)", x) for x in specs]
        if len(specs) not in (1, 2) or sum(map(bool, lows)) != 1 \
                or sum(map(bool, lows)) + sum(map(bool, caps)) != len(specs):
            return None
        return next(m.group(1) for m in lows if m), next((m.group(1) for m in caps if m), None)
    ranges = [bounds(v) for v in (before, after)]
    if all(ranges) and ranges[0][1] == ranges[1][1]:
        return parts(ranges[0][0]), parts(ranges[1][0])
    return None, None


def _grouped_dependabot_updates(opening, body, title=""):
    """Collect (dep, from, to, None) from a grouped/range Dependabot body.

    Reads the `| Package | From | To |` table and `Updates X from A to B` lines.
    Incomplete (fewer than the announced N updates, or a package with no
    from/to) or conflicting evidence returns [] so the PR stays unmerged.
    """
    if not re.match(r"(Bumps the .+ group|Updates the requirements on )", opening):
        return []
    found = {}
    names = set()
    rows = lines = 0

    def add(dep, before, after):
        if found.setdefault(dep, (before, after)) != (before, after):
            raise ValueError(dep)

    unwrap = lambda v: v.strip().strip("`").strip().rstrip(".")
    link = lambda v: (re.fullmatch(r"\[([^\]\n]+)\]\([^\s)]+\)", v.strip()) or [None, v.strip().strip("`")])[1]
    try:
        table = re.search(r"(?m)^\| Package \| From \| To \|[^\n]*\n\|[- :|]+\n((?:\|[^\n]+\n?)+)", body)
        if table:
            for line in table.group(1).splitlines():
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if len(cells) != 3 or not all(cells):
                    return []
                dep = link(cells[0])
                rows += 1
                names.add(dep)
                add(dep, unwrap(cells[1]), unwrap(cells[2]))
        for m in re.finditer(r"(?m)^Updates `([^`\n]+)` from (.+?) to (.+?)\s*$", body):
            names.add(m.group(1))
            lines += 1
            add(m.group(1), unwrap(m.group(2)), unwrap(m.group(3)))
        for m in re.finditer(r"(?m)^Updates `([^`\n]+)` to \S.*$", body):
            names.add(m.group(1))
    except ValueError:
        return []
    tm = re.fullmatch(r"(?:Bump|Update)s? (\S+) requirement from (.+?) to (.+)", title.strip())
    if tm and opening.startswith("Updates the requirements on"):
        try:
            names.add(tm.group(1))
            add(tm.group(1), unwrap(tm.group(2)), unwrap(tm.group(3)))
        except ValueError:
            return []
    count = re.search(r"with (\d+) updates?\b", opening)
    if (not found or names != set(found) or "" in names
            or (count and max(len(found), rows, lines) < int(count.group(1)))):
        return []
    return [(dep, before, after, None) for dep, (before, after) in found.items()]


def _with(update, with_versions, versions):
    return {**update, "versions": versions} if with_versions else update


def _dependency_update(view):
    return _dependency_update_full(view, with_versions=False)


def _dependency_identity(view):
    """Stable (classification, package/version pairs) identity; survives rebases."""
    update = _dependency_update_full(view, with_versions=True)
    return json.dumps([update["classification"], update["versions"]]) if update else None


def _dependency_update_full(view, with_versions):
    """Recognize complete, single Dependabot bumps or Renovate update tables.

    Titles and labels are not version evidence. Unknown/grouped body formats
    deliberately wait for manual handling rather than guessing their risk.
    """
    branch = view.get("headRefName", "")
    login = (view.get("author") or {}).get("login")
    if view.get("isCrossRepository") is not False or not (
            branch.startswith("dependabot/") and login in ("dependabot[bot]", "app/dependabot")
            or branch.startswith("renovate/") and login in ("renovate[bot]", "app/renovate")):
        return None
    body = view.get("body") or ""
    files = [f.get("path", "") for f in view.get("files", [])]
    actions_only = bool(files) and all(
        re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", f) for f in files)
    updates = []
    if branch.startswith("dependabot/"):
        opening = ""
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith("<!--") or line.startswith("[//]:"):
                continue
            opening = line
            break
        match = re.fullmatch(r"Bumps (\[[^\]\n]+\]\([^\s]+\)|[^\s]+) from `?([^`\s]+)`? to `?([^`\s]+?)`?\.?", opening)
        if not match:
            updates = _grouped_dependabot_updates(opening, body, view.get("title") or "")
            if not updates:
                return None
        else:
            dep, before, after = match.groups()
            updates.append((dep, before, after, None))
        if branch.startswith("dependabot/github_actions/") and actions_only:
            return _with(
                {"classification": "github-actions", "dependencies": [u[0] for u in updates]},
                with_versions, [[u[0], u[1], u[2]] for u in updates])
    else:
        # The first markdown table is Renovate's complete package/update table.
        table = re.search(r"(?m)^\| Package \|[^\n]*\n\|[- :|]+\n((?:\|[^\n]+\n?)+)", body)
        if not table:
            return None
        headers = [c.strip() for c in table.group(0).splitlines()[0].strip('|').split('|')]
        if not {"Package", "Update", "Change"}.issubset(headers):
            return None
        for line in table.group(1).splitlines():
            cells = [c.strip() for c in line.strip('|').split('|')]
            if len(cells) != len(headers):
                return None
            row = dict(zip(headers, cells))
            if row.get("Type") == "action" and actions_only:
                revs = re.fullmatch(r"`([^`\n]+)` → `([^`\n]+)`", row["Change"])
                before, after = revs.groups() if revs else (None, None)
                updates.append((row["Package"], before, after, "github-actions"))
                continue
            versions = re.fullmatch(r"`(v?\d+\.\d+\.\d+)` → `(v?\d+\.\d+\.\d+)`", row["Change"])
            if not versions:
                return None
            updates.append((row["Package"], *versions.groups(), row["Update"]))
    kinds = []
    for dep, before, after, declared in updates:
        if declared == "github-actions":
            kinds.append(declared)
            continue
        old, new = _version_pair(before, after)
        if old is None:
            return None
        if new <= old:
            if len(updates) > 1:
                continue
            return None
        kind = "major" if new[0] != old[0] else "minor" if new[1] != old[1] else "patch"
        if declared and declared != kind:
            return None
        kinds.append(kind)
    if not kinds:
        return None
    kind = next((k for k in ("major", "minor", "patch", "github-actions") if k in kinds))
    return _with({"classification": kind, "dependencies": [u[0] for u in updates]},
                 with_versions, [[u[0], u[1], u[2]] for u in updates])


def _dependency_ready(view, required=None):
    return (view.get("state") == "OPEN" and view.get("isDraft") is False
            and view.get("mergeable") == "MERGEABLE"
            and bool(view.get("headRefOid")) and bool(view.get("baseRefName"))
            and checks_state(view.get("statusCheckRollup"), required=required) == "green")



DEPENDENCY_REBASE_TIMEOUT_MINUTES = 60


def _dependency_rebase_waits(ctx, project, gh):
    """Reconcile before admission gates; rebase waits reserve no capacity."""
    led = ctx.led
    prefix = f"dependency-rebase:{project}:"
    for row in led.q("SELECT key, value FROM kv WHERE substr(key, 1, ?)=?",
                     (len(prefix), prefix)):
        try:
            request = json.loads(row["value"])
            if request.get("resolved_at") or request.get("alerted_at"):
                continue
            view = gh.dependency_pr_view(request["pr"])
            if (view.get("state") in ("CLOSED", "MERGED")
                    or (view.get("headRefOid") and view["headRefOid"] != request["sha"])):
                request["resolved_at"] = iso(led.now())
                led.set_kv(row["key"], json.dumps(request))
                continue
            elapsed = led.now() - parse(request["requested_at"])
            if (view.get("state") != "OPEN" or view.get("headRefOid") != request["sha"]
                    or elapsed < timedelta(minutes=DEPENDENCY_REBASE_TIMEOUT_MINUTES)):
                continue
            request["alerted_at"] = iso(led.now())
            led.set_kv(row["key"], json.dumps(request))
            led.event("dependency_rebase_stalled", project, None, request)
            ctx.ping(f"Dependency rebase stalled — {project} PR #{request['pr']}",
                     f"{request['url']} remains on {request['sha']} after "
                     f"{int(elapsed.total_seconds() // 60)} minutes. "
                     f"Request outcome: {request['outcome']}. "
                     f"{request.get('error', '')}", tags="hourglass")
        except Exception as exc:
            ctx.say(f"{project}: dependency rebase reconciliation failed — {exc}")


def _request_dependency_rebase(ctx, project, gh, view):
    led = ctx.led
    n, sha = view["number"], view["headRefOid"]
    key = f"dependency-rebase:{project}:{n}:{sha}"
    if led.get_kv(key):
        return
    request = dict(pr=n, sha=sha, bot=view["headRefName"].split("/")[0],
                   target=view["baseRefName"], url=view["url"],
                   requested_at=iso(led.now()), outcome="uncertain")
    # Intent survives a crash or uncertain response; never retry this head.
    led.set_kv(key, json.dumps(request))
    try:
        gh.request_dependency_rebase(n, request["bot"])
        request["outcome"] = "accepted"
    except Exception as exc:
        request.update(outcome="failed", error=str(exc))
        ctx.say(f"{project}: dependency PR #{n} rebase request failed — {exc}")
    led.set_kv(key, json.dumps(request))
    led.event("dependency_rebase_requested", project, None, request)


def _is_bot_pr(view):
    branch, login = view.get("headRefName", ""), (view.get("author") or {}).get("login")
    return view.get("isCrossRepository") is False and (
        branch.startswith("dependabot/") and login in ("dependabot[bot]", "app/dependabot")
        or branch.startswith("renovate/") and login in ("renovate[bot]", "app/renovate"))


def _adopt_ambiguous_dependency(ctx, project, gh, pol, n, view):
    """Hand a bot PR whose version evidence is ambiguous (e.g. pre-release to
    stable) to an adoption issue, like a major bump (mahler#1499). Never merged."""
    led = ctx.led
    issue_key = f"dependency-issue:{project}:{n}"
    if led.get_kv(issue_key):
        return
    marker = f"<!-- mahler:dependency-pr:{n} -->"
    issue = gh.issue_by_marker(marker)
    if not issue:
        labels = ["type:chore", "size:m", "p2"]
        if pol.get("scope") == "label":
            labels.append(pol["scope_label"])
        url = view.get("url", "")
        issue = gh.create_issue(
            f"Check dependency update with unclear version: {view.get('title', '')}",
            f"{marker}\n\n## Problem / goal\n"
            f"Mahler could not tell from {url} how large the version change is "
            "(for example a pre-release to stable bump), so it will not merge it. "
            "Validate and adopt it.\n\n"
            "## Done when\n- Inspect the dependency migration requirements and resolve breakage.\n"
            "- Apply the update, run the project's full verification, and ship through independent review.\n"
            f"- Supersede or close the original bot PR {url} after shipping.\n\n"
            "## Needs a human to check\nNothing\n", labels)
    led.set_kv(issue_key, issue)


def _note_ambiguous_dependency(ctx, project, n, view):
    """One ping per PR head for unparseable bot metadata; never merged."""
    key = f"dependency-ambiguous:{project}:{n}"
    sha = view.get("headRefOid") or ""
    if ctx.led.get_kv(key) == sha:
        return
    ctx.led.set_kv(key, sha)
    ctx.ping(f"Dependency PR needs a look — {project}#{n}",
             f"{view.get('title', '')}: version evidence is ambiguous, so Mahler "
             f"will not merge it. {view.get('url', '')}", tags="warning")


def _dependency_prs(ctx, project):
    """Adopt low-risk bot PRs after ordinary work, with durable queue recovery."""
    pol, led = ctx.policy(project), ctx.led
    if ctx.dry_run or not pol.get("dependency_prs", True):
        return
    gh = ctx.gh(project)
    _dependency_rebase_waits(ctx, project, gh)
    key = f"dependency-pending:{project}"
    pending = _kv_json(led, key)
    # A single durable outstanding request reserves the project until resolved.
    if pending:
        view = gh.dependency_pr_view(pending["pr"])
        if view.get("state") == "MERGED" and view.get("headRefOid") == pending["sha"]:
            existing = led.q("SELECT detail FROM events WHERE project=? AND kind=?",
                             (project, "dependency_adopted"))
            if not any(json.loads(r["detail"])["pr"] == pending["pr"] for r in existing):
                led.event("dependency_adopted", project, None, {
                    **pending, "result": "merged", "merged_at": view.get("mergedAt") or iso(led.now())})
            led.set_kv(key, None)
            ctx.say(f"{project}: adopted dependency PR #{pending['pr']}")
        elif view.get("state") == "CLOSED" or view.get("headRefOid") != pending["sha"]:
            led.set_kv(key, None)
        elif (view.get("state") == "OPEN" and pending.get("requested_at")
              and led.now() - parse(pending["requested_at"]) > timedelta(
                  minutes=pol["verify_timeout_minutes"])):
            # A rejected/lost request or ejected queue entry is retryable, but
            # only through all fresh metadata, CI, cap and ancestry gates below.
            led.set_kv(key, None)
        else:
            ctx.say(f"{project}: dependency PR #{pending['pr']} merge request pending")
            return
        if view.get("state") != "OPEN":
            return
    if ctx.merge_requested or led.items(project, ["verifying"]):
        return
    occupied = led.q("SELECT number FROM leases WHERE project=? AND capacity=1 AND expires_at>?",
                     (project, iso(led.now())))
    active = {r["number"] for r in occupied}
    active.update(r["number"] for r in led.active_runs() if r["project"] == project and r["role"] != "sort")
    if len(active) >= pol["max_parallel"]:
        return
    today = led.now().astimezone().date()
    adopted = [json.loads(r["detail"]) for r in led.q(
        "SELECT detail FROM events WHERE project=? AND kind=?", (project, "dependency_adopted"))]
    count = sum(parse(e["merged_at"]).astimezone().date() == today for e in adopted)
    tracked = {it["pr"] for it in led.items(project) if it["pr"]}
    for pr in gh.open_prs():
        n = pr["number"]
        if n in tracked or not (pr.get("headRefName") or "").startswith(_BOT_BRANCHES):
            continue
        try:
            view = gh.dependency_pr_view(n)
            update = _dependency_update(view)
            if not update:
                if _is_bot_pr(view) and view.get("state") == "OPEN" \
                        and view.get("isDraft") is False:
                    _adopt_ambiguous_dependency(ctx, project, gh, pol, n, view)
                else:
                    _note_ambiguous_dependency(ctx, project, n, view)
                continue
            if view.get("state") != "OPEN" or view.get("isDraft") is not False:
                continue
            marker = f"<!-- mahler:dependency-pr:{n} -->"
            issue_key = f"dependency-issue:{project}:{n}"
            identity_key = f"dependency-identity:{project}:{n}"
            base = view.get("baseRefName") or pol.get("base", "main")
            try:
                req = _required_checks(ctx, project, base)
            except (GHError, ValueError, TypeError) as exc:
                ctx.say(f"{project}: dependency PR #{n} — required check discovery "
                        f"failed; deferring: {exc}")
                continue
            identity = _dependency_identity(view)
            is_red = checks_state(view.get("statusCheckRollup"), required=req) == "red"
            if led.get_kv(issue_key):
                stored = led.get_kv(identity_key)
                if stored == identity:
                    continue
                if stored is None:
                    # Marker predates identity tracking: the original update is unknown.
                    # Keep suppressing only while the PR still needs an issue; a
                    # now-adoptable update (e.g. rewritten to a patch) is reclassified.
                    if update["classification"] == "major" or is_red:
                        led.set_kv(identity_key, identity)
                        continue
                # Dependabot rewrote this PR to a different update: reclassify it.
                led.set_kv(issue_key, None)
            if update["classification"] == "major":
                issue = gh.issue_by_marker(marker)
                if not issue:
                    labels = ["type:chore", "size:m", "p2"]
                    if pol.get("scope") == "label":
                        labels.append(pol["scope_label"])
                    url = view["url"]
                    issue = gh.create_issue(
                        f"Check major dependency update: {view['title']}",
                        f"{marker}\n\n## Problem / goal\n"
                        f"Validate and adopt {url}.\n\n"
                        "## Done when\n- Inspect the dependency migration requirements and resolve breakage.\n"
                        "- Apply the update, run the project's full verification, and ship through independent review.\n"
                        f"- Supersede or close the original bot PR {url} after shipping.\n\n"
                        "## Needs a human to check\nNothing\n", labels)
                led.set_kv(issue_key, issue)
                led.set_kv(identity_key, identity)
                continue
            if is_red:
                sha = view.get("headRefOid")
                base_ref = view.get("baseRefName")
                if not sha or not base_ref:
                    continue
                ancestry = gh.base_in_head(pol["path"], base_ref, sha)
                if ancestry is False:
                    _request_dependency_rebase(ctx, project, gh, {**view, "number": n})
                    continue
                if ancestry is not True:
                    continue
                issue = gh.issue_by_marker(marker)
                if not issue:
                    labels = ["type:chore", "size:m", "p2"]
                    if pol.get("scope") == "label":
                        labels.append(pol["scope_label"])
                    url = view["url"]
                    title = (f"Fix failing GitHub Actions update: {view['title']}"
                             if update["classification"] == "github-actions"
                             else f"Fix failing dependency update: {view['title']}")
                    issue = gh.create_issue(
                        title,
                        f"{marker}\n\n## Problem / goal\n"
                        f"Fix the failing checks on {url}.\n\n"
                        "## Done when\n- Inspect the dependency migration requirements and resolve breakage.\n"
                        "- Apply the update, run the project's full verification, and ship through independent review.\n"
                        f"- Supersede or close the original bot PR {url} after shipping.\n\n"
                        "## Needs a human to check\nNothing\n", labels)
                led.set_kv(issue_key, issue)
                led.set_kv(identity_key, identity)
                continue
            if count >= pol.get("dependency_prs_daily_cap", 3) or not _dependency_ready(view, required=req):
                continue
            fresh = gh.dependency_pr_view(n)
            if (not _dependency_ready(fresh, required=req) or _dependency_update(fresh) != update
                    or any(fresh.get(k) != view.get(k) for k in
                           ("headRefOid", "baseRefName", "headRefName"))):
                continue
            sha = fresh["headRefOid"]
            ancestry = gh.base_in_head(pol["path"], fresh["baseRefName"], sha)
            if ancestry is not True:
                if ancestry is False:
                    _request_dependency_rebase(ctx, project, gh, {**fresh, "number": n})
                continue
            # Persist before the request: an uncertain API response must not allow
            # another adoption or lose a merge that succeeded before a crash.
            led.set_kv(key, json.dumps({"pr": n, "sha": sha,
                                         "requested_at": iso(led.now()), **update}))
            ctx.merge_requested = True
            gh.pr_merge(n, sha)
            _dependency_prs(ctx, project)  # confirm synchronous merges, or retain queue state
            return
        except Exception as exc:  # isolate bot metadata/API failures
            ctx.say(f"{project}: dependency PR #{n} adoption failed — {exc}")
            if ctx.merge_requested:
                return


def _close_superseded_bot_prs(ctx, project):
    """Close a major-update bot PR once its tracked item shipped with a merged
    PR (mahler#979). Idempotent: a durable marker records each closure."""
    if ctx.dry_run:
        return
    led = ctx.led
    prefix = f"dependency-issue:{project}:"
    rows = led.q("SELECT key, value FROM kv WHERE key LIKE ?", (prefix + "%",))
    gh = None
    for row in rows:
        try:
            bot = int(row["key"][len(prefix):])
            issue = int(str(row["value"]).rstrip("/").rsplit("/", 1)[-1])
        except (ValueError, TypeError):
            continue
        done_key = f"dependency-closed:{project}:{bot}"
        if led.get_kv(done_key):
            continue
        item = led.item(project, issue)
        if not item or item["state"] != "shipped" or not item["pr"]:
            continue
        try:
            gh = gh or ctx.gh(project)
            if not pr_merged(gh.pr_merge_info(item["pr"])):
                continue
            if gh.dependency_pr_view(bot).get("state") == "OPEN":
                gh.pr_close(bot, f"Superseded by #{item['pr']}, which shipped the tracked "
                                 f"update ({project}#{issue}). Closing this bot PR.")
            led.set_kv(done_key, iso(led.now()))
            led.event("dependency_pr_closed", project, issue, {"bot_pr": bot, "pr": item["pr"]})
            ctx.say(f"{project}: closed superseded bot PR #{bot} (shipped via #{item['pr']})")
        except Exception as exc:  # isolate per-PR API failures; retried next tick
            ctx.say(f"{project}: closing bot PR #{bot} failed — {exc}")


def _fixes_matches(body):
    body = re.sub(r"<!--.*?-->", lambda m: re.sub(r"[^\n]", " ", m.group()),
                  body, flags=re.DOTALL)
    fenced = None
    offset = 0
    for line in body.splitlines(keepends=True):
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            token = fence.group(1)
            if fenced is None:
                fenced = token
            elif token[0] == fenced[0] and len(token) >= len(fenced):
                fenced = None
        elif not fenced and not line.lstrip().startswith(">") and not line.startswith(("    ", "\t")):
            masked = re.sub(r"(`+).*?\1", lambda m: " " * len(m.group()), line)
            for match in re.finditer(r"(?i)\bfixes[ \t]+#([1-9]\d*)\b", masked):
                yield offset + match.start(), offset + match.end(), int(match.group(1))
        offset += len(line)


def _fixes_issue(body):
    return next((number for _, _, number in _fixes_matches(body)), None)


def _protect_parent_targets(ctx, project, item, pr, gh, view):
    """Keep a goal with open children from being closed by this shipment."""
    from .sync import _parent_children

    body = view.get("body") or ""
    matches = list(_fixes_matches(body))
    protected = set()
    try:
        for number in {number for _, _, number in matches}:
            target = ctx.led.item(project, number)
            if not target or not (target["state"] == "parent" or
                                  set(json.loads(target["labels"] or "[]")) &
                                  {"type:goal", "mahler:parent"}):
                continue
            children = _parent_children(gh.issue_body(number), ctx.policy(project)["repo"])
            children.update(gh.sub_issues(number))
            children.update(it["number"] for it in ctx.led.items(project) if it["parent"] == number)
            children.discard(number)
            for child in sorted(children):
                state = gh.issue_state(child)
                if state not in {"OPEN", "CLOSED"}:
                    raise GHError(f"unknown state for child #{child}")
                if state == "OPEN":
                    protected.add(number)
                    break
        if not protected:
            return True
        if item["number"] in protected:
            ctx.led.set_kv(f"parent-ship:{project}#{item['number']}", str(pr))
        updated = body
        for start, end, number in reversed(matches):
            if number in protected:
                updated = updated[:start] + "Refs" + updated[start + 5:end] + updated[end:]
        gh.pr_edit_body(pr, updated)
        if (gh.pr_view(pr).get("body") or "") != updated:
            raise GHError("PR body edit could not be confirmed")
        ctx.say(f"{project}#{item['number']}: PR #{pr} — preserved parent issue "
                + ", ".join(f"#{number}" for number in sorted(protected)))
        return True
    except (GHError, ValueError, TypeError, KeyError) as exc:
        ctx.say(f"{project}#{item['number']}: PR #{pr} — parent protection failed; "
                f"merge held: {exc}")
        return False


def _adopt_labelled_pr(ctx, project, gh, pr):
    """Adopt a labelled chat PR, retrying GitHub operations after interruptions."""
    from .cli import _record_ship_handoff

    led = ctx.led
    number = pr["number"]
    adopted_key = f"ship-label-adopted:{project}#{number}"
    if not led.get_kv(adopted_key):
        body = pr.get("body") or ""
        linked_issue = _fixes_issue(body)
        issue_key = f"ship-label-issue:{project}#{number}"
        issue = led.get_kv(issue_key)
        if not issue and linked_issue:
            issue = linked_issue
        if not issue:
            marker = f"<!-- mahler:ship-pr:{number} -->"
            url = gh.issue_by_marker(marker)
            if not url:
                pol = ctx.policy(project)
                labels = ["type:chore", "size:m", "p2"]
                if pol.get("scope") == "label":
                    labels.append(pol["scope_label"])
                pr_url = pr.get("url") or f"https://github.com/{pol['repo']}/pull/{number}"
                url = gh.create_issue(f"Ship PR #{number}: {pr.get('title', '')}"[:240],
                                      f"{marker}\n\nTrack and ship {pr_url}.\n", labels)
            issue = str(int(url.rstrip("/").rsplit("/", 1)[-1]))
        issue = int(issue)
        led.set_kv(issue_key, str(issue))
        if linked_issue != issue:
            gh.pr_edit_body(number, f"Fixes #{issue}\n\n{body}")
        branch = pr.get("headRefName")
        if not branch:
            raise ValueError(f"PR #{number} has no head branch")
        try:
            worktree = runner.find_worktree_for_branch(ctx.policy(project)["path"], branch)
        except (runner.GitError, OSError, subprocess.SubprocessError) as exc:
            ctx.say(f"{project}: couldn't record worktree for cleanup — {exc}")
            worktree = None
        with led._tx():
            item = led.item(project, issue)
            lease = led.lease(project, issue)
            if item and item["state"] == "done":
                raise ValueError(f"{project}#{issue} is already done")
            if lease and lease["kind"] != "interactive":
                raise ValueError(f"{project}#{issue} is held by {lease['holder']}")
            _record_ship_handoff(led, project, issue, number, branch,
                                 (item["title"] if item else None) or pr.get("title"),
                                 "labelled PR", worktree=worktree, lease=lease)
            led.set_kv(adopted_key, str(issue))
            led.event("ship_label_adopted", project, issue, {"pr": number})
        ctx.say(f"{project}: adopted labelled PR #{number} for issue #{issue}")
    gh.remove_label(number, "mahler:ship")


def _unowned_prs(ctx, project):
    """Ping once for each open PR no live item tracks (mahler#407).
    On a later scan, close orphans tracked by done/shipped items (mahler#1516).
    Sessions that
    open a PR and neither merge it nor `mahler ship` it leave it open, and
    nothing here would otherwise notice: the ship pass only watches items a
    build (or `mahler ship`) put in `verifying`. Checked every 15 min, and
    only for PRs older than `unowned_pr_hours` (default 2)."""
    if ctx.dry_run:
        return
    led = ctx.led
    key = f"unowned-scan:{project}"
    last = led.get_kv(key)
    if last and led.now() - parse(last) < timedelta(minutes=UNOWNED_SCAN_MINUTES):
        return
    led.set_kv(key, iso(led.now()))
    hours = ctx.policy(project).get("unowned_pr_hours", 2)
    items = led.items(project)
    tracked = {it["pr"] for it in items
               if it["pr"] and it["state"] not in ("done", "shipped")}
    done = {it["pr"]: it for it in items
            if it["pr"] and it["state"] in ("done", "shipped")}
    gh = ctx.gh(project)
    # A rebuild marker lingers once the rebuild re-adopts its PR; a done item
    # still recording the PR is no rebuild window, so the marker doesn't shield it.
    for pr in gh.open_prs():
        n = pr["number"]
        if (pr.get("isDraft")
                or (pr.get("headRefName") or "").startswith(_BOT_BRANCHES)
                or led.get_kv(f"unowned-closed:{project}#{n}")):
            continue
        if "mahler:ship" in gh_module.label_names(pr):
            if n not in tracked or led.get_kv(f"ship-label-adopted:{project}#{n}"):
                try:
                    _adopt_labelled_pr(ctx, project, gh, pr)
                except Exception as exc:  # isolate each PR and retry on the next scan
                    ctx.say(f"{project}: adopting labelled PR #{n} failed — {exc}")
            continue
        if (n in tracked
                or led.now() - parse(pr["createdAt"]) < timedelta(hours=hours)
                or (n not in done and led.get_kv(f"unowned-rebuild:{project}#{n}"))):
            continue
        if led.get_kv(f"unowned:{project}#{n}"):
            item = done.get(n)
            if item:
                issue = item["number"]
                try:
                    gh.pr_close(n, f"Closing this orphan PR because {project}#{issue} is "
                                f"{item['state']} and no live item is shipping it. "
                                "The conductor previously reported it as unowned.")
                    with led._tx():
                        led.set_kv(f"unowned-closed:{project}#{n}", iso(led.now()))
                        led.event("unowned_pr_closed", project, issue, {"pr": n})
                    ctx.say(f"{project}: closed orphan PR #{n} ({project}#{issue} is {item['state']})")
                except Exception as exc:  # retry API failures on the next scan
                    ctx.say(f"{project}: closing orphan PR #{n} failed — {exc}")
            continue
        led.set_kv(f"unowned:{project}#{n}", iso(led.now()))
        led.event("unowned_pr", project, None, {"pr": n, "branch": pr.get("headRefName")})
        ctx.ping(f"PR nobody is shipping — {project} PR #{n}",
                 f"“{pr.get('title', '')}” has been open {hours}h+ and no item tracks it. "
                 f"Merge it, close it, or `mahler ship {project}#<issue> --pr {n}`.",
                 tags="hourglass")
        ctx.say(f"{project}: PR #{n} is open with no item tracking it — pinged")


_LEGACY_RERUN_WAIT = re.compile(
    r"^PR #\d+: waiting for failed-job rerun attempt after \d+ min$")


def unstick(ctx, project):
    """Re-evaluate recognized conductor waits, never arbitrary owner questions."""
    if ctx.dry_run:
        return 0
    led, changed = ctx.led, 0
    with led._tx():
        blocker = ci_blockers.active(led, project)
        for item in led.items(project, ["needs_you", "parked"]):
            n = item["number"]
            legacy = bool(item["pr"] and _LEGACY_RERUN_WAIT.fullmatch(item["question"] or ""))
            dependency = ci_blockers.recorded(led, project, n)
            if not legacy and not (dependency and item["state"] == "parked"
                    and not ci_blockers.pending(led, project, n)
                    and (not blocker or blocker.get("number") == n)):
                continue
            if legacy:
                prefix = f"ci-rerun:{project}#{n}:{item['pr']}:"
                for row in led.q("SELECT key, value FROM kv WHERE substr(key, 1, ?)=?",
                                 (len(prefix), prefix)):
                    record = json.loads(row["value"] or "{}")
                    record.update(done=True, unavailable=True)
                    led.set_kv(row["key"], json.dumps(record))
                led.set_kv(f"ci:{project}#{n}:{item['pr']}", None)
            led.set_state(project, n, "verifying" if item["pr"] else "ready",
                          "re-evaluating conductor wait", question=None, options="[]")
            changed += 1
    return changed


def _pr_fails_check(gh, pr, check, required=None):
    """True if PR `pr` is not open or its CI check rollup fails `check`."""
    if not pr:
        return False
    try:
        view = gh.pr_view(pr)
        if view.get("state") != "OPEN":
            return True
        return check in gh_module.failing_checks(view.get("statusCheckRollup"), required)
    except (GHError, ValueError):
        return True


def _bot_pr_relevant(check, pr, view):
    if not check:
        return False
    c = check.casefold()
    title = (pr.get("title") or "") or (view.get("title") or "")
    branch = (pr.get("headRefName") or "") or (view.get("headRefName") or "")
    body = view.get("body") or ""
    words = set(re.findall(r"[a-z0-9]+", f"{title} {branch} {body}".casefold()))
    return c in words


def _bot_pr(gh, led, project, check):
    """A relevant, open, untracked bot PR whose own CI doesn't fail `check`."""
    tracked = {i["pr"] for i in led.items(project) if i["pr"]}
    candidates = []
    for pr in sorted(gh.open_prs(), key=lambda p: p["number"]):
        login = ((pr.get("author") or {}).get("login") or "").lower()
        if pr["number"] in tracked or pr.get("isDraft") or not (
                "dependabot" in login or "renovate" in login):
            continue
        try:
            view = gh.pr_view(pr["number"])
        except (GHError, ValueError):
            continue
        if view.get("state") not in (None, "OPEN"):
            continue
        if check not in gh_module.failing_checks(view.get("statusCheckRollup")):
            candidates.append((pr, view))
    if not candidates:
        return None
    relevant = [pr for pr, view in candidates if _bot_pr_relevant(check, pr, view)]
    if relevant:
        return relevant[0]["number"]
    return None


def refresh_ci_blocker(ctx, project):
    """Clear a fact-based hold once its bot PR is gone or the base is green again."""
    led = ctx.led
    blocker = ci_blockers.active(led, project)
    if not blocker:
        return blocker
    gh = ctx.gh(project)
    try:
        if blocker.get("bot_pr") and gh.pr_view(blocker["bot_pr"])["state"] == "MERGED":
            ci_blockers.clear_hold(led, project, blocker)
            return None
        base = blocker.get("base") or ctx.policy(project).get("base", "main")
        rollup = gh.base_checks(base)
        required = _required_checks(ctx, project, base)
        if checks_state(rollup, required=required or None) in ("green", "none"):
            ci_blockers.clear_hold(led, project, blocker)
            return None
        if blocker.get("parked_number"):
            # Agent reports may have no structured check name. A path-named review
            # follow-up can identify the repair even when the blocker reason is generic.
            terms = set(gh_module.failing_checks(rollup, required))
            if blocker.get("check"):
                terms.add(blocker["check"])
            terms.update(re.findall(r"[\w.-]+(?:/[\w.-]+)+\.[\w]+", blocker.get("reason", "")))
            for item in led.items(project, ["ready"]):
                title = item["title"] or ""
                text = f"{title} {item['issue_body'] or ''}".casefold()
                matches_failure = any(
                    re.search(r"(?<!\w)" + re.escape(term.casefold()) + r"(?!\w)", text)
                    for term in terms)
                path_named_follow_up = (
                    re.search(r"\breview follow[- ]up\b", title, re.IGNORECASE)
                    and re.search(r"[\w.-]+(?:/[\w.-]+)+\.[\w]+", title))
                if ((matches_failure or path_named_follow_up)
                        and not any(_pr_fails_check(gh, item['pr'], check, required)
                                    for check in terms)):
                    blocker['number'] = item['number']
                    blocker.pop('parked_number', None)
                    led.set_kv(f"ci_blocker:{project}", json.dumps(blocker))
                    break
    except (GHError, ValueError, TypeError, AttributeError) as exc:
        ctx.say(f"{project}: CI blocker refresh failed — {exc}")
    return blocker


def _same_step_on_prs(gh, check, red_by_pr, rollups, required):
    """>=2 PRs fail `check` in the same step, or with a step that can't be read
    (mahler#1593): two PRs failing different steps of one job are their own failures."""
    steps = []
    for pr, names in red_by_pr.items():
        if check in names:
            url = gh_module.failing_check_urls(rollups.get(pr), required).get(check)
            steps.append(_failed_step(gh, url))
    if any(s is None for s in steps):
        return len(steps) >= 2
    counts = {}
    for s in steps:
        counts[s.casefold()] = counts.get(s.casefold(), 0) + 1
    return any(c >= 2 for c in counts.values())


def _base_step_shared(gh, check, base_url, red_by_pr, rollups, required):
    """A base-red `check` is a repo-wide blocker unless an open PR red on it fails
    a different, known step (mahler#1593): that PR's failure is its own, and a
    blocker would hold it instead of letting it enter the normal fix flow."""
    base_step = _failed_step(gh, base_url)
    if base_step is None:
        return True
    for pr, names in red_by_pr.items():
        if check in names:
            url = gh_module.failing_check_urls(rollups.get(pr), required).get(check)
            step = _failed_step(gh, url)
            if step is not None and step.casefold() != base_step.casefold():
                return False
    return True


def detect_ci_blocker(ctx, project):
    """Record a project CI hold from observable failures: one required check red
    on >=2 open PRs, or red on the base branch (mahler#1240)."""
    led = ctx.led
    if ci_blockers.active(led, project):
        return
    gh = ctx.gh(project)
    base = ctx.policy(project).get("base", "main")
    try:
        base_rollup = gh.base_checks(base) if hasattr(gh, "base_checks") else []
        prs = [i["pr"] for i in led.items(project, ["verifying"]) if i["pr"]]
        if len(prs) < 2 and not gh_module.failing_checks(base_rollup):
            return
        required = _required_checks(ctx, project, base)
        base_red = gh_module.failing_checks(base_rollup, required)
        stale = json.loads(led.get_kv(f"ci_blocker_stale:{project}") or "{}")
        red_by_pr, heads, rollups = {}, {}, {}
        for pr in prs:
            view = gh.pr_view(pr)
            if view.get("state") == "OPEN":
                sha = view.get("headRefOid") or ""
                # a PR head already seen red when a base-sourced hold cleared is stale
                red_by_pr[pr] = ([] if sha and stale.get(str(pr)) == sha else
                                 gh_module.failing_checks(view.get("statusCheckRollup"), required))
                heads[str(pr)] = sha
                rollups[pr] = view.get("statusCheckRollup")
        base_urls = gh_module.failing_check_urls(base_rollup, required)
        found = [c for c in ci_blockers.repo_wide_checks(red_by_pr, base_red)
                 if _same_step_on_prs(gh, c, red_by_pr, rollups, required)
                 or (c in base_red
                     and _base_step_shared(gh, c, base_urls.get(c), red_by_pr, rollups,
                                           required))]
        if not found:
            return
        check = found[0]
        number = None
        bot_pr = None
        for it in led.items(project):
            if (it["state"] in ("inbox", "ready", "working", "verifying")
                    and check.casefold() in (it["title"] or "").casefold()
                    and it["pr"] not in red_by_pr
                    and not _pr_fails_check(gh, it["pr"], check, required)):
                number = it["number"]
                break
        if number is None:
            bot_pr = _bot_pr(gh, led, project, check)
        if number is None and not bot_pr:
            for it in led.items(project):
                if (it["state"] in ("inbox", "ready", "working", "verifying")
                        and it["pr"] not in red_by_pr
                        and not _pr_fails_check(gh, it["pr"], check, required)):
                    number = it["number"]
                    break
        if number is None and not bot_pr:
            prs = ", ".join(f"#{p}" for p, names in red_by_pr.items() if check in names)
            title = f"Repo-wide CI failure: {check} is red"
            body = (f"The required check `{check}` fails repo-wide "
                    f"(open PRs: {prs or 'none'}; `{base}` red: {check in base_red}), "
                    "so every PR is red for the same reason. Mahler holds new builds and "
                    "fix runs in this project until it is fixed.\n\n"
                    f"Done when `{check}` passes on `{base}`.")
            pol = ctx.policy(project)
            scope = (pol["scope_label"],) if pol.get("scope") == "label" else ()
            try:
                url = gh.create_issue(title, body,
                                      labels=("type:chore", "size:m", "p2") + scope)
            except GHError:
                url = gh.create_issue(title, body, labels=scope) if scope else \
                    gh.create_issue(title, body)
            m = re.search(r"/(\d+)\s*$", url or "")
            number = int(m.group(1)) if m else None
    except (GHError, ValueError, TypeError) as exc:
        ctx.say(f"{project}: CI blocker detection failed — {exc}")
        return
    led.set_kv(f"ci_blocker:{project}", json.dumps({
        "number": number, "bot_pr": bot_pr, "check": check, "base": base,
        "source": "base" if check in base_red else "prs", "heads": heads,
        "reason": f"required check {check} fails repo-wide", "since": iso(led.now())}))
    ctx.say(f"{project}: repo-wide CI failure ({check}) — holding builds and fix runs")


def _ship_project(ctx, project):
    if not ctx.dry_run:
        refresh_ci_blocker(ctx, project)
        detect_ci_blocker(ctx, project)
        try:
            requeue_ci_failed(ctx, project)
        except Exception as e:                  # noqa: BLE001 — never break the pass
            ctx.say(f"{project}: ci_failed re-queue failed — {e}")
    unstick(ctx, project)
    no_change.recover_legacy(ctx, project)
    try:
        waits.migrate_legacy(ctx, project)
    except Exception as e:                      # noqa: BLE001 — never break the pass
        ctx.say(f"{project}: wait migration failed — {e}")
    try:
        waits.migrate_vetting_parks(ctx, project)
    except Exception as e:                      # noqa: BLE001 — never break the pass
        ctx.say(f"{project}: vetting-park migration failed — {e}")
    migrate_capacity_waits(ctx, project)
    recover_capacity_waits(ctx, project)
    try:
        waits.recheck(ctx, project)
    except Exception as e:                      # noqa: BLE001 — never break the pass
        ctx.say(f"{project}: wait recheck failed — {e}")
    ctx.merge_requested = False
    for item in ctx.led.items(project, ["verifying"]):
        try:
            _ship_item(ctx, project, item)
        except Exception as e:                  # noqa: BLE001 — one item can't stop the rest
            ctx.say(f"{project}#{item['number']}: shipping failed — {e}")
        # One conductor serializes merge requests; next tick rechecks base freshness.
        if ctx.merge_requested:
            break
    try:
        review_stall.refresh(ctx, project)
    except Exception as e:                      # noqa: BLE001 — diagnostics never stop shipping
        ctx.say(f"{project}: review-stall tracking failed — {e}")


def _ship_lease(ctx, project, item):
    """Take the conductor's lease on an item that is ready to ship.
    -> True when we hold it; each refusal says why and leaves the PR alone."""
    led, n = ctx.led, item["number"]
    lease, info = led.claim(project, n, CONDUCTOR, "auto",
                            ctx.policy(project)["auto_lease_minutes"], capacity=False)
    if lease is not None:
        return True
    if "unavailable" in info:
        ctx.say(f"{project}#{n}: canonical lease host unavailable — shipping skipped")
    else:                                       # a session pre-empted the item (D6)
        pr = f"PR #{item['pr']}" if item["pr"] else "its PR (not yet open)"
        led.set_state(project, n, "working",
                      f"handed to {info['held_by']['holder']} — {pr} stays open, unmerged")
        ctx.ping(f"Handoff to you — {project} #{n}",
                 "you hold this item now; the conductor won't merge " + pr,
                 project, n, priority="low")
    return False


def _rebuild_on_base(ctx, project, item, pr, base, *, stale=False):
    """The base moved under the PR: drop it and build again on current base
    (D19). No attempt is counted — the work was fine, the ground moved."""
    led, n = ctx.led, item["number"]
    reason = f"does not contain current {base}" if stale else f"conflicts with {base}"
    # The PR stays open while the item briefly has no PR link.  Remember that
    # this is a conductor-owned transition so the unowned-PR backstop does not
    # mistake the rebuild window for an abandoned interactive session.
    led.set_kv(f"unowned-rebuild:{project}#{pr}", iso(led.now()))
    led.upsert_item(project, n, pr=None)
    led.set_state(project, n, "ready", f"PR #{pr} {reason} — rebuilding on it")
    led.release(project, n, holder=CONDUCTOR)
    ctx.ping(f"Rebuilding — {project} #{n}",
             f"PR #{pr} {reason}; the next build starts on current {base}",
             project, n, priority="low")


def _update_reviewed_pr(ctx, project, item, pr, view):
    """Keep reviewed work on its PR; never turn update uncertainty into a build."""
    led, n = ctx.led, item["number"]
    key = f"review:{project}#{n}"
    info = _kv_json(led, key)
    passed = (review.effective(info, pr=pr, sha=view.get("headRefOid")) == "pass")
    retained_key = f"reviewed-pr:{project}#{n}"
    if not passed and led.get_kv(retained_key) != str(pr):
        return False
    led.set_kv(retained_key, str(pr))
    gh = ctx.gh(project)
    def authorize():
        fresh = gh.pr_view(pr)
        return (fresh.get("state") == "OPEN"
                and all(fresh.get(k) == view.get(k) for k in
                        ("headRefOid", "headRefName", "baseRefName"))
                and _ship_lease(ctx, project, item))
    try:
        result = gh.update_reviewed_branch(
            ctx.policy(project)["path"], view.get("headRefName"),
            view.get("baseRefName"), view["headRefOid"], authorize)
        if not _ship_lease(ctx, project, item):
            return True
        if result is None:
            if not authorize():
                raise GHError("update: PR or lease changed before conflict fix")
            _review_triggered_fix(ctx, project, item, pr, view,
                f"Merge origin/{view['baseRefName']} into this PR's existing branch, "
                "resolve conflicts while preserving the reviewed work, verify and push "
                "to the same PR. Do not reset to base or open a replacement PR.",
                base_conflict=True)
            return True
        sha, unchanged = result
        if unchanged and passed:
            led.set_kv(key, json.dumps({**info, "sha": sha, "updated_from": info["sha"]}))
        else:
            led.set_kv(key, json.dumps({"sha": sha, "verdict": "required"}))
        _ci_pending(ctx, project, item, pr, {**view, "headRefOid": sha},
                    reason="PR branch updated; waiting for fresh CI and base verification")
    except (GHError, ValueError) as exc:
        _ci_pending(ctx, project, item, pr, view, reason=f"PR update failed: {exc}")
    return True


def _closed_pr(ctx, project, item, pr, view):
    """Recover an unmerged closure without recording any shipped evidence."""
    led, n = ctx.led, item["number"]
    pending = _kv_json(led, f"fresh-rebuild-closing:{project}#{n}")
    if pending.get("pr") == pr and not ctx.dry_run:
        if _ship_lease(ctx, project, item):
            _finish_fresh_rebuild(ctx, project, item, pending)
        return
    head = view.get("headRefName") or item["branch"]
    replacement = None
    if head:
        try:
            replacement = ctx.gh(project).pr_for_head(head)
        except (GHError, ValueError) as e:
            ctx.say(f"{project}#{n}: PR #{pr} closed, but replacement lookup failed — {e}")
            if not ctx.dry_run:
                led.release(project, n, holder=CONDUCTOR)
            return
    reason = f"PR #{pr} was closed without merging"
    if replacement and replacement != pr:
        if not ctx.dry_run:
            if not _ship_lease(ctx, project, item):
                return
            led.upsert_item(project, n, pr=replacement, branch=head)
        action = f"verifying replacement PR #{replacement}"
    else:
        action = "failed" if item["attempts"] + 1 >= ctx.policy(project)["max_attempts"] else "ready"
        if not ctx.dry_run:
            if not _ship_lease(ctx, project, item):
                return
            snapshot = led.get_kv(f"ship_snapshot:{project}#{n}")
            led.upsert_item(project, n, pr=None, branch=snapshot or item["branch"])
            retry_or_fail(ctx, project, n, item, None, reason)
    ctx.say(f"{project}#{n}: {reason} — {'would go to ' if ctx.dry_run else ''}{action}")
    if not ctx.dry_run:
        led.release(project, n, holder=CONDUCTOR)


def _missing_remote_ref(error, ref):
    message = str(error).lower()
    return (bool(ref) and f"refs/heads/{ref}".lower() in message
            and ("couldn't find remote ref" in message or
                 "could not find remote ref" in message))


def _mergeability_observation(ctx, project, item, pr, view):
    """Nudge GitHub across ticks; REST is only a trigger, never merge evidence."""
    led = ctx.led
    key = f"mergeability:{project}#{item['number']}:{pr}"
    info = _kv_json(led, key)
    identity = {"sha": view.get("headRefOid"), "base": view.get("baseRefName")}
    if view.get("state") != "OPEN" or view.get("mergeable") != "UNKNOWN":
        led.set_kv(key, "")
        return view
    if any(info.get(k) != v for k, v in identity.items()) or not info:
        info = dict(identity, observations=0, refreshes=0, since=iso(led.now()))
    info["observations"] += 1
    due = (info["observations"] > 2 and
           (not info.get("last_refresh") or
            (info["refreshes"] < 3 and not info.get("error")) or
            led.now() - parse(info["last_refresh"]) >= timedelta(minutes=5)))
    if due:
        info["refreshes"] += 1
        info["last_refresh"] = iso(led.now())
        # Persist before network work, including failed requests, for restart safety.
        led.set_kv(key, json.dumps(info))
        try:
            ctx.gh(project).pr_refresh_mergeability(pr)
            fresh = ctx.gh(project).pr_view(pr)
        except (GHError, ValueError) as exc:
            info["error"] = f"mergeability refresh failed: {exc}"
        else:
            info.pop("error", None)
            if (fresh.get("state") != "OPEN" or fresh.get("mergeable") != "UNKNOWN"):
                led.set_kv(key, "")
                return fresh
            fresh_identity = {"sha": fresh.get("headRefOid"), "base": fresh.get("baseRefName")}
            if fresh_identity != identity:
                info = dict(fresh_identity, observations=1, refreshes=0, since=iso(led.now()))
            view = fresh
    led.set_kv(key, json.dumps(info))
    return view


def _watch_pr(ctx, project, item, pr):
    """One step of the open PR's state machine, one step per tick: gone,
    conflicting, CI still running, CI red, or green and (queued to be)
    merged."""
    led, n = ctx.led, item["number"]
    gh = ctx.gh(project)
    try:
        view = gh.pr_view(pr)
    except (GHError, ValueError) as e:
        _ci_pending(ctx, project, item, pr, {}, reason=f"PR lookup failed: {e}",
                    lookup=True)
        return
    if not _ship_lease(ctx, project, item):
        return
    view = _mergeability_observation(ctx, project, item, pr, view)
    if not _ship_lease(ctx, project, item):
        return
    if view["state"] == "MERGED":
        led.set_kv(f"pr-lookup:{project}#{n}:{pr}", None)
        _shipped(ctx, project, n, pr, led.item(project, n), view, merged=False)
        return
    if view["state"] != "OPEN":
        led.set_kv(f"pr-lookup:{project}#{n}:{pr}", None)
        _closed_pr(ctx, project, item, pr, view)
        return
    view = _apply_run_pr_body(led, project, item, pr, gh, view)
    blocker = ci_blockers.active(led, project)
    waiting = ci_blockers.pending(led, project, n)
    if waiting:
        _ci_pending(ctx, project, item, pr, view,
                    reason=f"held waiting for CI blocker {waiting}", held=True)
        return
    req = _required_checks_or_defer(ctx, project, item, pr, view)
    if req is None:
        return
    led.set_kv(f"pr-lookup:{project}#{n}:{pr}", None)
    if (ci_blockers.holds(blocker, n) and
            checks_state(view.get("statusCheckRollup"), required=req) == "red"):
        _ci_pending(ctx, project, item, pr, view,
                    reason=f"held waiting for CI blocker {ci_blockers.label(blocker)}", held=True)
        return
    if _missing_ci(ctx, project, item, pr, view, req):
        return
    if view.get("mergeable") == "CONFLICTING":
        base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
        if not _update_reviewed_pr(ctx, project, item, pr, view):
            _rebuild_on_base(ctx, project, item, pr, base)
        return
    if _stale_red_behind_base(ctx, project, item, pr, view, req):
        return
    if _ci_rerun(ctx, project, item, pr, view, req):
        return
    if _ci_cancelled(ctx, project, item, pr, view, req):
        return
    if not _ship_lease(ctx, project, item):
        return
    state = checks_state(view.get("statusCheckRollup"), required=req)
    if _body_rerun_pending(ctx, project, item, pr, view, req):
        return
    body_failure = None
    if state == "red":
        body_failure = _pr_body_failure_runs(gh, view, req)
        if _rerun_pr_body_failure(
                ctx, project, item, pr, view, req, failure=body_failure):
            return
    # Keep the console's explanation in step with the state this watcher saw.
    # The timestamp for a pending head is initialized by _ci_pending; recording
    # the terminal state here prevents an old pending timestamp from being
    # mistaken for the current wait after CI finishes.
    if state == "pending":
        _ci_pending(ctx, project, item, pr, view)
        return
    ci_key = f"ci:{project}#{item['number']}:{pr}"
    ci_seen = led.get_kv(ci_key)
    ci_info = json.loads(ci_seen) if ci_seen else {}
    ci_info["state"] = state
    ci_info["base"] = view.get("baseRefName")
    if view.get("headRefOid"):
        ci_info["sha"] = view["headRefOid"]
    if req is not None:
        non_req = non_required_failures(view.get("statusCheckRollup"), required=req)
        if non_req:
            ci_info["non_required_failures"] = non_req
        else:
            ci_info.pop("non_required_failures", None)
    led.set_kv(ci_key, json.dumps(ci_info))
    if state == "red":
        # D18 (mahler#18): red CI starts a fix run from the PR branch, with the
        # failing log in its prompt. The conductor's lease goes to the run.
        red_key = f"red:{project}#{n}:{pr}:{view.get('headRefOid') or ''}"
        body_fix = bool(body_failure and not led.get_kv(f"{red_key}:body-fix"))
        _red_ci(ctx, project, item, pr, view, allow_exhausted=body_fix)
        return
    if view.get("mergeable") == "UNKNOWN":
        wait = _kv_json(led, f"mergeability:{project}#{n}:{pr}")
        detail = f"; {wait['error']}" if wait.get("error") else ""
        ctx.say(f"{project}#{n}: PR #{pr} — mergeability unknown{detail}")
        return
    screenshots.capture(ctx, project, item, pr, view)
    screenshot_delivery.deliver(ctx, project, item, pr, view)
    _review_gate(ctx, project, item, pr, view, req)


def _ship_item(ctx, project, item):
    led, n = ctx.led, item["number"]
    if no_change.advance(ctx, project, item):
        return
    branch = item["branch"]
    has_snapshot = bool(branch and branch.startswith("mahler/snapshot/"))
    if ctx.dry_run:
        if item["pr"] and not has_snapshot:
            view = ctx.gh(project).pr_view(item["pr"])
            if view["state"] not in ("OPEN", "MERGED"):
                _closed_pr(ctx, project, item, item["pr"], view)
                return
        ctx.say(f"{project}#{n}: would ship "
                f"{'PR #' + str(item['pr']) if (item['pr'] and not has_snapshot) else '(opening the PR)'}")
        return
    if not _ship_lease(ctx, project, item):
        return
    if item["pr"] and not has_snapshot:
        _watch_pr(ctx, project, item, item["pr"])
        return
    # no PR yet, or a rebuild finished with a snapshot: open it — its CI is watched from the next tick
    unconfirmed = bool(led.get_kv(f"unconfirmed:{project}#{n}"))
    _open_pr(ctx, project, item, ctx.gh(project), ctx.policy(project),
             unconfirmed=unconfirmed)


def _apply_run_pr_body(led, project, item, pr, gh, view):
    key = f"pr-body:{project}#{item['number']}"
    addition = led.get_kv(key) or ""
    manual = row_get(item, "manual_steps")
    if manual is not None:
        addition = gh_module.merge_pr_body(addition, "## Manual steps for the owner\n" + manual)
    if not addition:
        return view
    body = view.get("body") or ""
    updated = gh_module.merge_pr_body(body, addition)
    if updated != body:
        gh.pr_edit_body(pr, updated)
    led.set_kv(key, None)
    return {**view, "body": updated}


def _pr_body_failure_runs(gh, view, required):
    """Actions runs only when every relevant failure asks for a missing body section."""
    failures = gh_module.failing_check_urls(
        view.get("statusCheckRollup"), required=required or None)
    if not failures or not hasattr(gh, "failed_job_logs"):
        return None
    runs = []
    for url in failures.values():
        match = gh_module._RUN_URL.search(url or "")
        if not match:
            return None
        run_id = int(match.group(1))
        try:
            logs = gh.failed_job_logs(run_id)
        except GHError as exc:
            # Actions logs may be inaccessible to this project's token (403)
            # or already expired (404).  That only prevents classifying the
            # failure as body-only; it must not suppress the ordinary red-CI
            # fix path.
            if re.search(r"\bHTTP\s+(?:403|404)\b", str(exc), re.IGNORECASE):
                return None
            raise
        section = gh_module.pr_body_missing_section(logs)
        if not section:
            return None
        if not any(row["id"] == run_id for row in runs):
            runs.append({"id": run_id, "section": section})
    return runs


def _refund_body_only_ci_attempt(led, project, n, pr, sha):
    key = f"red:{project}#{n}:{pr}:{sha or ''}"
    if not led.get_kv(f"{key}:charged"):
        return
    try:
        before = json.loads(led.get_kv(f"{key}:before") or "{}")
    except (TypeError, ValueError):
        return
    counters = ("attempts", "esc_tier", "esc_fails")
    if set(before) == set(counters):
        fix_run = led.last_run(project, n, roles=("fix",))
        if not fix_run:
            return
        try:
            attribution = json.loads(led.get_kv(f"ci-fix:{fix_run['id']}") or "{}")
        except (TypeError, ValueError):
            return
        current = led.item(project, n)
        if (attribution.get("cycle") != key
                or attribution.get("before") != before
                or attribution.get("after") != {name: current[name] for name in counters}):
            return
        led.upsert_item(project, n, **before)
        led.set_kv(f"{key}:charged", None)


def _body_rerun_key(project, n, pr):
    return f"pr-body-rerun:{project}#{n}:{pr}"


def _body_rerun_pending(ctx, project, item, pr, view, required):
    key = _body_rerun_key(project, item["number"], pr)
    raw = ctx.led.get_kv(key)
    if not raw:
        return False
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        ctx.led.set_kv(key, None)
        return False
    if not isinstance(record, dict) or not isinstance(record.get("runs"), list):
        ctx.led.set_kv(key, None)
        return False
    if "previous_sha" in record:
        sha = view.get("headRefOid")
        if sha not in (record["sha"], record["previous_sha"]):
            ctx.led.set_kv(key, None)
            return False
        if sha == record["sha"]:
            state = checks_state(view.get("statusCheckRollup"), required=required or None)
            old_runs = {row["id"] for row in record["runs"]}
            fresh_checks = {}
            for check in view.get("statusCheckRollup") or []:
                match = gh_module._RUN_URL.search(
                    check.get("detailsUrl") or check.get("targetUrl") or "")
                name = check.get("name") or check.get("context")
                if name and match and int(match.group(1)) not in old_runs:
                    fresh_checks[name] = int(match.group(1))
            expected = record.get("checks")
            # Records written by older conductors lack check names.
            appeared = (set(expected).issubset(fresh_checks) if expected
                        else len(set(fresh_checks.values())) >= len(old_runs))
            if appeared and state != "pending":
                ctx.led.set_kv(key, None)
                return False
        _ci_pending(ctx, project, item, pr, view,
                    reason="waiting for fresh CI after PR-body update")
        return True
    if record.get("sha") != view.get("headRefOid"):
        ctx.led.set_kv(key, None)
        return False
    try:
        expired = ctx.led.now() - parse(record["since"]) > timedelta(
            minutes=RERUN_ATTEMPT_GRACE_MINUTES)
    except (KeyError, TypeError, ValueError):
        ctx.led.set_kv(key, None)
        return False
    if checks_state(view.get("statusCheckRollup"), required=required or None) != "red":
        ctx.led.set_kv(key, None)
        return False
    gh = ctx.gh(project)
    try:
        runs = [gh.actions_run(row["id"]) for row in record["runs"]]
    except (GHError, ValueError, TypeError, KeyError) as exc:
        _ci_pending(ctx, project, item, pr, view, reason=f"PR-body CI rerun lookup failed: {exc}")
        return True
    if any(run.get("status") != "completed" for run in runs):
        _ci_pending(ctx, project, item, pr, view, reason="rerunning CI after PR-body update")
        return True
    same_attempt = any(int(run.get("run_attempt") or 0) <= row["attempt"]
                       for run, row in zip(runs, record["runs"]))
    if same_attempt:
        if expired:
            ctx.led.set_kv(key, None)
            return False
        _ci_pending(ctx, project, item, pr, view, reason="rerunning CI after PR-body update")
        return True
    if all(run.get("conclusion") in ("success", "neutral", "skipped") for run in runs):
        if expired:
            ctx.led.set_kv(key, None)
            return False
        _ci_pending(ctx, project, item, pr, view, reason="CI rerun passed; refreshing PR checks")
        return True
    ctx.led.set_kv(key, None)
    return False


def _push_empty_commit_for_rerun(gh, path, branch, head, *, authorize=None, before_push=None):
    if not branch or not head:
        raise GHError("PR branch and head are required to trigger fresh CI")
    gh._git(path, "fetch", "--quiet", "origin", f"refs/heads/{branch}")
    actual = gh._git(path, "rev-parse", "FETCH_HEAD")
    if actual != head:
        raise GHError("PR branch changed before triggering fresh CI")
    tree = gh._git(path, "rev-parse", f"{head}^{{tree}}")
    sha = gh._git(path, "commit-tree", tree, "-p", head, "-m", "chore: trigger CI")
    if before_push is not None:
        before_push(sha, True)
    if authorize is not None and not authorize():
        raise GHError("PR or lease changed before triggering fresh CI")
    return gh.push_branch(path, branch, sha, expected_head=head)


def _rerun_pr_body_failure(ctx, project, item, pr, view, required, *, failure=None):
    gh = ctx.gh(project)
    failure = failure or _pr_body_failure_runs(gh, view, required)
    if not failure or not hasattr(gh, "actions_run") or not hasattr(gh, "push_branch"):
        return False
    body = view.get("body") or ""
    if any(not re.search(
            rf"^#{{1,6}}\s+{re.escape(row['section'])}\s*#*\s*$",
            body, re.IGNORECASE | re.MULTILINE) for row in failure):
        return False
    run_ids = [row["id"] for row in failure]
    done_key = (f"pr-body-rerun-done:{project}#{item['number']}:{pr}:"
                f"{view.get('headRefOid') or ''}")
    if ctx.led.get_kv(done_key):
        return False
    runs = []
    for run_id in run_ids:
        current = gh.actions_run(run_id)
        if current.get("status") != "completed" or not current.get("run_attempt"):
            return False
        runs.append({"id": run_id, "attempt": int(current["run_attempt"])})
    key = _body_rerun_key(project, item["number"], pr)
    pol = ctx.policy(project)
    branch = view.get("headRefName") or ""
    old_sha = view.get("headRefOid")
    try:
        new_sha = _push_empty_commit_for_rerun(gh, pol["path"], branch, old_sha)
    except (GHError, ValueError):
        ctx.led.set_kv(key, None)
        raise
    _refund_body_only_ci_attempt(ctx.led, project, item["number"], pr, old_sha)
    checks = list(gh_module.failing_check_urls(
        view.get("statusCheckRollup"), required=required or None))
    record = {"sha": new_sha, "previous_sha": old_sha, "runs": runs, "checks": checks,
              "since": iso(ctx.led.now())}
    ctx.led.set_kv(key, json.dumps(record))
    ctx.led.set_kv(done_key, "1")
    ctx.led.set_kv(f"pr-body-rerun-done:{project}#{item['number']}:{pr}:{new_sha}", "1")
    _ci_pending(ctx, project, item, pr, {**view, "headRefOid": new_sha},
                reason="waiting for fresh CI after PR-body update")
    return True


MISSING_CI_GRACE = timedelta(minutes=10)


def _missing_ci(ctx, project, item, pr, view, required):
    """Reserve one recovery per absent-CI episode, including its resulting head.

    Persist the exact candidate before pushing so a lost response cannot make
    our own head look external, while genuinely external heads get a new episode.
    """
    led, n = ctx.led, item["number"]
    key = f"ci-missing:{project}#{n}:{pr}"
    sha = view.get("headRefOid")
    if not required or view.get("statusCheckRollup") != [] or not sha:
        if not ctx.dry_run and isinstance(view.get("statusCheckRollup"), list):
            led.set_kv(key, None)
        return False
    if ctx.dry_run:
        return True
    rec = _kv_json(led, key)
    if not rec or sha not in (rec.get("original"), rec.get("recovery_sha")):
        rec = {"original": sha, "since": iso(led.now())}
        led.set_kv(key, json.dumps(rec))
    if rec.get("reserved") and sha == rec.get("recovery_sha") and not rec.get("reconciled"):
        rec["reconciled"] = True
        led.set_kv(key, json.dumps(rec))
    if not rec.get("reserved"):
        if led.now() - parse(rec["since"]) < MISSING_CI_GRACE:
            ctx.say(f"{project}#{n}: PR #{pr} — waiting for CI to start")
            return True
        gh = ctx.gh(project)
        def authorize():
            fresh = gh.pr_view(pr)
            return (fresh.get("state") == "OPEN"
                    and all(fresh.get(k) == view.get(k) for k in
                            ("headRefOid", "headRefName", "baseRefName", "baseRefOid"))
                    and fresh.get("statusCheckRollup") == []
                    and _ship_lease(ctx, project, item))
        if not authorize():
            return True
        rec.update(reserved=True, requested_at=iso(led.now()), outcome="recovery response uncertain")
        led.set_kv(key, json.dumps(rec))
        def before_push(candidate, unchanged):
            rec.update(recovery_sha=candidate)
            led.set_kv(key, json.dumps(rec))
        try:
            if view.get("mergeStateStatus") == "BEHIND":
                result = gh.update_reviewed_branch(
                    ctx.policy(project)["path"], view.get("headRefName"),
                    view.get("baseRefName"), sha, authorize, before_push=before_push)
                if result is None:
                    raise GHError("branch update conflicts with base")
                recovered, unchanged = result
            else:
                recovered = _push_empty_commit_for_rerun(
                    gh, ctx.policy(project)["path"], view.get("headRefName"), sha,
                    authorize=authorize, before_push=before_push)
                unchanged = True
            rec.update(recovery_sha=recovered, reconciled=True, outcome="recovery pushed")
            info = _kv_json(led, f"review:{project}#{n}")
            if unchanged and review.effective(info, pr=pr, sha=sha) == "pass":
                info.update(sha=recovered, updated_from=sha)
            else:
                info = {"sha": recovered, "verdict": "required"}
            led.set_kv(f"review:{project}#{n}", json.dumps(info))
        except (GHError, ValueError, AttributeError) as exc:
            rec["outcome"] = f"recovery unavailable or uncertain: {exc}"
            # Read-only reconciliation on later ticks also covers a process crash.
            try:
                fresh = gh.pr_view(pr)
                if (fresh.get("state") == "OPEN"
                        and fresh.get("headRefOid") == rec.get("recovery_sha")):
                    rec.update(reconciled=True, outcome="recovery push confirmed after uncertain response")
            except (GHError, ValueError):
                pass
            rec["failed"] = not rec.get("reconciled", False)
        led.set_kv(key, json.dumps(rec))
    if not rec.get("failed") and led.now() - parse(rec["requested_at"]) < MISSING_CI_GRACE:
        return True
    if not _ship_lease(ctx, project, item):
        return True
    rec.setdefault("hold_since", iso(led.now()))
    led.set_kv(key, json.dumps(rec))
    waits.hold(led, project, n, "ci_missing",
               f"PR #{pr}: CI never started; {rec['outcome']}", resume="verifying",
               since=rec["hold_since"], wake={"pr": pr, "sha": rec.get("recovery_sha") or sha,
                                              "original": rec["original"]})
    led.release(project, n, holder=CONDUCTOR)
    return True


def _ci_pending(ctx, project, item, pr, view, *, reason="CI still running", lookup=False, held=False):
    """CI still running. It is watched across ticks (the 30s loop never blocks
    a tick), but a hung CI must not park the item silently: past
    verify_timeout_minutes it goes to ``waiting`` (cause ci_stalled, D52). A new head SHA
    (e.g. a fix run's push) restarts the wait, because CI starts over.
    Lookup outages have their own timer, cleared by a successful lookup, so
    a single network failure cannot inherit hours spent watching CI."""
    if not _ship_lease(ctx, project, item):
        return
    led, n = ctx.led, item["number"]
    pol = ctx.policy(project)
    key = f"{'pr-lookup' if lookup else 'ci'}:{project}#{n}:{pr}"
    sha = view.get("headRefOid") or ""
    seen = led.get_kv(key)
    info = json.loads(seen) if seen else None
    if not info or not info.get("since") or (sha and info.get("sha") != sha):
        info = {"sha": sha, "since": iso(led.now())}
    if held or info.pop("held", False):
        info["since"] = iso(led.now())
    info["state"] = "pending"
    if held:
        info["held"] = True
    led.set_kv(key, json.dumps(info))
    if led.now() - parse(info["since"]) <= timedelta(minutes=pol["verify_timeout_minutes"]):
        ctx.say(f"{project}#{n}: PR #{pr} — {reason}")
        return
    elapsed = int((led.now() - parse(info["since"])).total_seconds() // 60)
    last = led.last_run(project, n, roles=("build", "fix"))
    if (last and (last["outcome"] or "").startswith("launch failed:")
            and last["ended_at"] and parse(last["ended_at"]) >= parse(item["state_changed_at"])):
        reason = last["outcome"]
    reason = f"PR #{pr}: {reason} after {elapsed} min"
    waits.hold(led, project, n, "ci_stalled", reason, resume="verifying", wake={"pr": pr})
    led.release(project, n, holder=CONDUCTOR)


def _merge_queued(ctx, project, item, pr, view, required=None):
    """Checks are acceptable: request the merge, then watch for it to land.

    mahler#211 — GitHub's native merge queue (once enabled on the base branch)
    re-tests the PR against the *actual* combined state before merging, not
    just the PR in isolation, so `gh pr merge` may only enqueue it rather than
    merge it on the spot. Re-viewing right after the request catches the
    common case (no queue, or the queue was empty and free) in the same tick,
    the same way a direct merge always has. A PR that stays open and green
    past `verify_timeout_minutes` — the queue's re-test failed and it was
    kicked back out, or the queue is stuck — goes to ``waiting`` (cause
    merge_queue, D52) and retries with backoff, rather than waiting silently forever."""
    led, n = ctx.led, item["number"]
    gh = ctx.gh(project)
    pol = ctx.policy(project)
    key = f"queue:{project}#{n}:{pr}"
    sha = view.get("headRefOid") or ""
    seen = led.get_kv(key)
    info = json.loads(seen) if seen else None
    if not info or info.get("sha") != sha:
        try:
            fresh = gh.pr_view(pr)
            if (not sha or not view.get("baseRefName") or
                    fresh.get("headRefOid") != sha or
                    fresh.get("baseRefName") != view.get("baseRefName") or
                    fresh.get("state") != "OPEN" or
                    fresh.get("mergeable") != "MERGEABLE" or
                    checks_state(fresh.get("statusCheckRollup"), required=required) not in ("green", "none")):
                _ci_pending(ctx, project, item, pr, fresh,
                            reason="PR changed or metadata incomplete; retrying verification")
                return
            contains = gh.base_in_head(pol["path"], fresh["baseRefName"], sha)
            if contains is not True and contains is not False:
                raise GHError("freshness: ancestry is unknown")
        except (GHError, ValueError) as e:
            _ci_pending(ctx, project, item, pr, view, reason=f"freshness check failed: {e}")
            return
        # Fetch/API calls can take long enough for an interactive claim (D6).
        if not _ship_lease(ctx, project, item):
            return
        if not contains:
            if not _update_reviewed_pr(ctx, project, item, pr, fresh):
                _rebuild_on_base(ctx, project, item, pr, fresh["baseRefName"], stale=True)
            return
        if not _vet_pr_dependencies(ctx, project, item, pr, gh, fresh):
            return
        if not _protect_parent_targets(ctx, project, item, pr, gh, fresh):
            return
        if not _ship_lease(ctx, project, item):
            return
        ctx.merge_requested = True  # even an uncertain API failure consumes this tick
        gh.pr_merge(pr, sha)
        led.set_kv(key, json.dumps({"sha": sha, "since": iso(led.now())}))
        after = gh.pr_view(pr)
        if after["state"] == "MERGED":
            _shipped(ctx, project, n, pr, led.item(project, n), after)
        elif after["state"] != "OPEN":
            _closed_pr(ctx, project, item, pr, after)
        else:
            ctx.say(f"{project}#{n}: PR #{pr} — checks acceptable, merge requested; waiting for GitHub")
        return
    if led.now() - parse(info["since"]) <= timedelta(minutes=pol["verify_timeout_minutes"]):
        ctx.say(f"{project}#{n}: PR #{pr} — waiting for the merge queue")
        return
    elapsed = int((led.now() - parse(info["since"])).total_seconds() // 60)
    reason = (f"PR #{pr} passed checks but hasn't merged in {elapsed} min — "
              "check the merge queue")
    waits.hold(led, project, n, "merge_queue", reason, resume="verifying", wake={"pr": pr})
    led.release(project, n, holder=CONDUCTOR)


def _unpack_vet_gate(res):
    if res is None:
        return None, None
    if isinstance(res, tuple):
        detail = res[0]
        eligible_at = res[1] if len(res) > 1 else None
        return detail, eligible_at
    if hasattr(res, "detail"):
        return res.detail, getattr(res, "eligible_at", None)
    return str(res), None


def _vet_pr_dependencies(ctx, project, item, pr, gh, view):
    """Hold an agent PR merge when changed dependencies lack safe evidence."""
    detail, eligible_at = _unpack_vet_gate(_vet_gate(ctx, project, item, pr, gh, view))
    if detail is None:
        return True
    _hold_dependency_vetting(ctx, project, item, pr, gh, view, detail, eligible_at=eligible_at)
    return False


def _vet_gate(ctx, project, item, pr, gh, view):
    """Run the dependency-vetting gate: (None, None) when it passes (evidence recorded),
    else (detail, eligible_at). Never parks or holds, so waits can re-run it."""
    n = item["number"]
    sha = view.get("headRefOid") or ""
    evidence_key = f"dependency-vetting-evidence:{project}#{n}:{pr}:{sha}"
    try:
        before, after = gh.dependency_files(
            ctx.policy(project)["path"], view["baseRefName"], view["headRefOid"])
        if not dependency_vetting.changed_dependencies(before, after):
            if sha:
                ctx.led.set_kv(evidence_key, json.dumps({
                    "sha": sha,
                    "clean": True,
                    "findings": [],
                }))
            return None, None
        vet_result = dependency_vetting.vet(before, after)
        findings, blocked = vet_result[0], vet_result[1]
        eligible_at = getattr(vet_result, "eligible_at", None)
    except (GHError, dependency_vetting.VettingError, KeyError, ValueError) as exc:
        ctx.say(f"{project}#{n}: PR #{pr} — dependency vetting failed; merge held: {exc}")
        return dependency_vetting.VettingDetail(
            str(exc), transient=dependency_vetting.is_transient_error(exc)), None
    for finding in findings:
        ctx.say(f"{project}#{n}: PR #{pr} — {finding.report()}")
    if blocked:
        ctx.say(f"{project}#{n}: PR #{pr} — dependency vetting blocked merge: {blocked}")
        return str(blocked), eligible_at

    serialized_findings = [
        {
            "ecosystem": f.dependency.ecosystem,
            "name": f.dependency.name,
            "version": f.dependency.version,
            "declaration": f.dependency.declaration,
            "revision": f.dependency.revision,
            "first_published": f.first_published,
            "publisher": f.publisher,
            "source": f.source,
            "advisories": list(f.advisories),
            "blocked": f.blocked,
            "recent": f.recent,
            "eligible_at": f.eligible_at,
            "report": f.report(),
        }
        for f in findings
    ]
    if sha:
        ctx.led.set_kv(evidence_key, json.dumps({
            "sha": sha,
            "clean": False,
            "findings": serialized_findings,
        }))
        comment_key = f"dependency-vetting-comment:{project}#{n}:{pr}:{sha}"
        marker = f"<!-- mahler:dependency-vetting sha={sha} -->"
        already_commented = bool(ctx.led.get_kv(comment_key))
        if not already_commented and hasattr(gh, "find_comment"):
            try:
                already_commented = bool(gh.find_comment(pr, marker))
            except Exception:
                pass
        if not already_commented:
            reports = "\n".join(f"- {f.report()}" for f in findings)
            comment_body = (
                f"<!-- mahler:agent -->\n"
                f"{marker}\n"
                f"**Conductor Dependency-Vetting Gate Evidence (head `{sha}`)**:\n\n"
                f"{reports}"
            )
            gh.comment(pr, comment_body)
            ctx.led.set_kv(comment_key, "1")
    return None, None


_UNSUPPORTED_LOCKFILE = re.compile(r"unsupported dependency lockfile change: (\S+)")


def vetting_reason(pr, detail, kind="gate"):
    """The persisted wait reason: the cause plus one concrete action (mahler#1561)."""
    if kind == "evidence" and not detail:
        return (f"PR #{pr}: review blocked because conductor dependency-vetting gate evidence "
                "was missing or disputed. Check gate evidence for this head, then resume shipping. "
                "Mahler regenerates the evidence and requests a fresh review automatically.")
    m = _UNSUPPORTED_LOCKFILE.search(detail or "")
    if m:
        return (f"PR #{pr} dependency vetting blocked: {detail}. Fix path: PR #{pr} changes "
                f"unsupported lockfile {m.group(1)}. Revert that dependency/lockfile update "
                "together, or add vetted support for the format to the conductor, then push "
                "the corrected head. The format is never accepted automatically.")
    return (f"PR #{pr} dependency vetting blocked: {detail}. "
            "Provide resolvable exact dependency pins and publication/advisory evidence, "
            "or replace the blocked dependency, then resume shipping. "
            "Mahler re-runs the gate automatically.")


def _hold_dependency_vetting(ctx, project, item, pr, gh, view, detail, *, kind="gate",
                             comment_key=None, eligible_at=None):
    """Hold a PR in a bounded D52 wait instead of a permanent park. The original
    since/check count carry across resumes so the escalation timeout cannot restart."""
    n, led = item["number"], ctx.led
    sha = view.get("headRefOid") or ""
    reason = vetting_reason(pr, detail, kind)
    key = comment_key or f"dependency-vetting:{project}#{n}:{pr}:{sha}"
    if not led.get_kv(key):
        try:
            gh.comment(pr, "<!-- mahler:agent -->\n" + reason)
        except Exception:                       # noqa: BLE001 — the wait is what matters
            pass
        led.set_kv(key, "commented")
    since, checks = waits.vetting_carry(led, project, n, pr, kind)
    wake = {"pr": pr, "kind": kind, "sha": sha}
    if eligible_at:
        wake["eligible_at"] = eligible_at
    if kind == "evidence":
        wake["evidence"] = waits.vetting_evidence(led, project, n, pr, sha)
    waits.hold(led, project, n, "dependency_vetting", reason, resume="verifying",
               wake=wake, since=since, checks=checks,
               transient=dependency_vetting.is_transient_error(detail))
    waits.save_vetting_carry(led, project, n, pr, kind, since, checks)
    led.release(project, n, holder=CONDUCTOR)


def _review_required(item):
    """DESIGN D11 / BACKLOG's resolved trigger for the adversarial review:
    the default for size:m and size:l items, and anything the same risk
    keywords used for escalation (router.risk_min_tier) flag as touching
    data, migrations, or another high-risk surface — a chore-sized diff with
    none of those signals ships on CI green alone, same as today."""
    labels = json.loads(row_get(item, "labels", "[]"))
    size = next((l.split(":", 1)[1] for l in labels if l.startswith("size:")), None)
    if size in ("m", "l"):
        return True
    return router.risk_min_tier(row_get(item, "title", "")) > 0


def _format_design_plan(plan):
    """Format a finite design plan into actionable instructions for a fix run."""
    summary = (plan.get("summary") or "").strip()
    files = plan.get("files") or []
    steps = plan.get("steps") or []
    tests = (plan.get("tests") or "").strip()
    lines = []
    if summary:
        lines.append(f"Summary: {summary}\n")
    if files:
        lines.append("Affected files:")
        lines.extend(f"- {f}" for f in files)
        lines.append("")
    if steps:
        lines.append("Ordered implementation steps:")
        lines.extend(f"{i}. {s}" for i, s in enumerate(steps, 1))
        lines.append("")
    if tests:
        lines.append(f"Verification:\n{tests}")
    return "\n".join(lines).strip()


_PROTECTED_CATEGORIES = {"security", "done-when", "data-loss", "credential", "credentials", "secret"}
_PROTECTED_PROSE = re.compile(
    r"\[blocking\s*/\s*(security|data[\s_-]*loss|credentials?|secrets?)\s*\]"
    r"|\[blocking(?:\s*/[^\]]*)?\][\s:(]*done[\s-]*when", re.I)


def _is_protected_blocker(finding):
    """Return True if a finding is explicitly classified as a protected blocker.

    Protected blockers (security, unsatisfied Done-when, or data loss) cannot
    enter the design follow-up merge path (DESIGN D18, Rule 6).
    """
    if not isinstance(finding, dict):
        return False
    category = re.sub(r"[\s_]+", "-", str(finding.get("category") or "").strip().lower())
    if category in _PROTECTED_CATEGORIES:
        return True
    if (finding.get("done_when") and str(finding.get("done_when")).strip()) or (
            finding.get("done-when") and str(finding.get("done-when")).strip()):
        return True
    pb = finding.get("protected_blocker")
    if pb is True or (isinstance(pb, str) and re.sub(r"[\s_]+", "-", pb.strip().lower()) in {
            "true", "yes"} | _PROTECTED_CATEGORIES):
        return True
    severity = re.sub(r"[\s_]+", "-", str(finding.get("severity") or "").strip().lower())
    if severity in _PROTECTED_CATEGORIES:
        return True
    return False


def _handle_design_followups(ctx, project, item, pr, view, sha, design_record, info, required=None,
                             owner_approved=False):
    """Handle followups disposition from a completed design run (issue #715).

    Returns True if handled (either queued for merge or waiting on filing),
    False if rejected (protected blocker present, falling through to fix).
    """
    led, n = ctx.led, item["number"]
    findings = design_record.get("findings", [])
    justification = design_record.get("justification", "")

    # Rule 6: Never accept followups for security, unsatisfied Done-when, or data loss
    if not owner_approved and any(_is_protected_blocker(f) for f in findings if isinstance(f, dict)):
        ctx.say(f"{project}#{n}: PR #{pr} — design followups refused due to protected blocker "
                "(security, Done-when, or data loss); remaining on fix path")
        return False

    review_classified = info.get("classified") or []
    if isinstance(review_classified, list) and not owner_approved:
        if any(isinstance(rf, dict) and rf.get("severity") == "blocking" and _is_protected_blocker(rf)
               for rf in review_classified):
            ctx.say(f"{project}#{n}: PR #{pr} — design followups refused due to protected blocker "
                    "(security, Done-when, or data loss); remaining on fix path")
            return False
    if not owner_approved and not review_classified and _PROTECTED_PROSE.search(str(info.get("findings") or "")):
        ctx.say(f"{project}#{n}: PR #{pr} — design followups refused: review prose has a blocking "
                "protected tag; remaining on fix path")
        return False

    # Ingest findings into reviewresults for deduplicated follow-up filing
    key = f"reviewresults:{project}#{n}"
    records = _kv_json(led, key)
    rid = str(design_record.get("run_id") or f"design-{sha[:8]}")
    if rid not in records:
        rows = []
        for f in findings:
            if isinstance(f, dict):
                f_copy = dict(f)
                f_copy["severity"] = "follow-up"
                marker = hashlib.sha256(json.dumps([project, n, f_copy], sort_keys=True).encode()).hexdigest()
                f_copy["marker"] = f"<!-- mahler:review-follow-up:{marker} -->"
                rows.append(f_copy)
        reason = f"Classified as nonblocking follow-ups by design pass: {justification}"
        records[rid] = {
            "run_id": design_record.get("run_id"),
            "sha": sha,
            "pr": pr,
            "findings": rows,
            "text": justification,
            "reason": reason,
        }
        led.set_kv(key, json.dumps(records))

    # File deduplicated follow-ups
    if not review.file_followups(ctx, project, item):
        ctx.say(f"{project}#{n}: PR #{pr} — filing design follow-up issues pending")
        return True

    # Post classification reason as PR evidence if not already posted
    evidence_key = f"design-evidence:{project}#{n}:{pr}:{sha}"
    if not led.get_kv(evidence_key):
        try:
            ctx.gh(project).comment(
                pr,
                f"Design pass classified remaining review findings as follow-ups on head `{sha[:8]}`:\n\n"
                f"{justification}\n\n"
                "Follow-up issues have been filed. Proceeding to merge."
            )
            led.set_kv(evidence_key, "1")
        except Exception as e:
            ctx.say(f"{project}#{n}: posting design evidence comment skipped — {e}")

    # Merge once current-head review, green CI, and safety gates pass
    _merge_queued(ctx, project, item, pr, view, required)
    return True


def _maybe_start_design(ctx, project, item, pr, view, sha, info):
    """Route non-converging blocking reviews through a single design pass (issue #715, #1179).

    Returns True if design routing handled the current gate pass (a run was started,
    capacity wait was recorded, or launch was attempted and will be retried),
    False if design routing was not applicable.
    """
    led = ctx.led
    n = item["number"]
    # Do not start design if a design run is already active
    if any(r["project"] == project and r["number"] == n and r["role"] == "design" for r in led.active_runs()):
        return True
    # Avoid duplicate design for the same PR/head
    design_kv_key = f"design:{project}#{n}:{pr}:{sha}"
    if led.get_kv(design_kv_key):
        return False
    if led.q("SELECT 1 FROM kv WHERE key LIKE ? LIMIT 1", (f"design:{project}#{n}:{pr}:%",)):
        return False
    if led.q("SELECT 1 FROM runs WHERE project=? AND number=? AND role='design' AND base_ref=? LIMIT 1",
              (project, n, sha)):
        return False

    # Require review failure round threshold and drift or attempt exhaustion evidence
    pol = ctx.policy(project)
    threshold = pol.get("review_green_rounds", 2)
    rounds = review.window(led, project, n, pr)
    round_num = review.round_number(rounds, sha)
    if round_num < threshold:
        return False

    has_drift = bool(led.get_kv(f"reviewdrift:{project}#{n}:{pr}"))
    explore_failure = _explored_head(led, project, n)
    fix_key = f"reviewfix:{project}#{n}:{pr}:{sha}"
    attempts = item["attempts"]
    if not led.get_kv(f"{fix_key}:charged"):
        attempts += (0 if explore_failure else 1)
    exhausted = not explore_failure and attempts >= pol["max_attempts"]

    if not (has_drift or exhausted):
        return False

    cfg = ctx.cfg
    active = led.active_runs()
    busy = busy_platforms(cfg, active)
    size = next((l.split(":", 1)[1] for l in json.loads(row_get(item, "labels", "[]"))
                 if l.startswith("size:")), None)
    wait_key = f"design-wait:{project}#{n}"
    capacity = router.capacity_recovery(
        cfg, led, pol, "design", pin=None, busy=busy, size=size,
        burst_lines=ctx.burst_lines)
    full = len(active) >= cfg["concurrency"]["total"]
    if full or not capacity[0] or capacity[2]:
        _capacity_wait(ctx, project, item, wait_key, sha,
                       "every run slot is busy" if full else "no eligible platform for design",
                       "design", (capacity[0], None, None) if full else capacity)
        return True

    # Pick a design platform via routing.plan
    platform, reasons = router.pick_for_project(
        cfg, led, pol, "design", pin=None, busy=busy,
        size=size, burst_lines=ctx.burst_lines, min_tier=0, exclude=(),
        scorecard_rows=getattr(ctx, "scorecard_rows", None), item=item
    )
    if not platform:
        detail = "; ".join(reasons) or "no eligible platform for design"
        ctx.say(f"{project}#{n}: no platform for design pass — {detail}")
        _capacity_wait(ctx, project, item, wait_key, sha, detail, "design", capacity)
        return True

    # Build context: classified findings, prior dispositions, diff/head, issue acceptance criteria, review_context
    review_ctx = review.start_context(ctx, project, item, pr, sha)
    try:
        issue_body = ctx.gh(project).issue_body(n)
    except Exception:
        issue_body = ""
    diff_head = f"PR #{pr} head {sha} — title: {view.get('title','')} — state: {view.get('state','')}"
    context = (
        "Design review routing for non-converging blocking review (issue #715).\n\n"
        f"{diff_head}\n\n"
        "Issue acceptance criteria:\n"
        f"{issue_body}\n\n"
        "Effective review_context (from #713):\n"
        f"{review_ctx}\n\n"
        "Prior review dispositions and classified findings are included above. "
        "Supply design input covering every classified finding in the current PR window, "
        "prior dispositions, current diff/head, and issue acceptance criteria."
    )
    conductor = led.lease(project, n)
    handoff_from = ((CONDUCTOR, conductor["epoch"])
                    if conductor and (conductor["holder"] == CONDUCTOR
                                      or conductor["holder"].endswith("/conductor")) else None)
    head = view.get("headRefName") or item.get("branch")
    ok = start(ctx, project, {**item, "branch": head, "pr": pr}, "design", platform,
               handoff_from=handoff_from, size=size, context=context)
    if ok:
        led.set_kv(wait_key, "")
        ctx.say(f"{project}#{n}: started design pass on {platform} for non-converging review")
    return True


def reset_review_cycle(led, project, number):
    """Invalidate pre-retry evidence, including late completion of an old run."""
    latest = led.q1("SELECT max(id) AS id FROM runs WHERE project=? AND number=?",
                     (project, number))
    led.set_kv(f"review-cycle:{project}#{number}", str(latest["id"] or 0))
    led.set_kv(f"review:{project}#{number}", None)
    prefix = f"reviewfix:{project}#{number}:"
    for saved in led.q("SELECT key FROM kv WHERE substr(key, 1, ?)=?", (len(prefix), prefix)):
        led.set_kv(saved["key"], None)


def _review_in_cycle(led, project, number, info, *, completed=False):
    boundary = led.get_kv(f"review-cycle:{project}#{number}")
    if boundary is None:
        return True  # Legacy evidence remains usable until an explicit retry.
    run = led.run(info["run_id"]) if info.get("run_id") else None
    return bool(run and run["id"] > int(boundary)
                and run["project"] == project and run["number"] == number
                and run["role"] == "review"
                and (not completed or (run["status"] == "ended"
                     and run["outcome"] in ("REVIEW-PASS", "REVIEW-FAIL"))))


def _review_gate(ctx, project, item, pr, view, required=None):
    """Between CI-green and merge, DESIGN D11's independent review: CI-green
    proves the tests that exist pass, not that the diff is sound, so a
    review run on a platform other than the builder's gates the merge
    alongside it. Low-risk items (`_review_required` false) skip straight to
    `_merge_queued`, same as before this existed."""
    led, n = ctx.led, item["number"]
    if (not _review_required(item)
            and led.get_kv(f"reviewed-pr:{project}#{n}") != str(pr)):
        _merge_queued(ctx, project, item, pr, view, required)
        return
    if not _vet_pr_dependencies(ctx, project, item, pr, ctx.gh(project), view):
        return
    sha = view.get("headRefOid") or ""
    key = f"review:{project}#{n}"
    seen = led.get_kv(key)
    info = json.loads(seen) if seen else {}
    if not _review_in_cycle(led, project, n, info,
                            completed=info.get("verdict") in ("pass", "fail")):
        led.set_kv(key, None)
        info = {}
    if checks_state(view.get("statusCheckRollup"), required=required) not in {"green", "none"}:
        return
    status = review.effective_for_item(led, project, n, pr=pr, sha=sha)
    if status in {"pass", "fail"}:
        review.record_green(ctx, project, item, pr, info)
        info = review.apply_dispositions(ctx, project, item, info)
        status = info["verdict"]
        _review_not_converging(ctx, project, item, pr, view)
    if status == "pass":
        if not review.file_followups(ctx, project, item):
            return
        _merge_queued(ctx, project, item, pr, view, required)
        return
    if status == "fail":
        if any(r["project"] == project and r["number"] == n and r["role"] == "design"
               for r in led.active_runs()):
            ctx.say(f"{project}#{n}: PR #{pr} — design pass in progress")
            return

        if led.get_kv(f"owner-followups:{project}#{n}") == str(pr):
            history = [r for r in _kv_json_list(led, f"reviewfindings:{project}#{n}")
                       if r.get("pr", pr) == pr]
            classified = next((r["classified"] for r in reversed(history)
                               if isinstance(r.get("classified"), list)), [])
            record = {"disposition": "followups", "run_id": f"owner-{sha[:8]}",
                      "findings": [f for f in classified if isinstance(f, dict)
                                   and f.get("severity") == "blocking"],
                      "justification": "The owner chose to merge with these findings tracked "
                                       "as follow-ups."}
            if record["findings"] and _handle_design_followups(
                    ctx, project, item, pr, view, sha, record, info, required, owner_approved=True):
                return

        design_key = f"design:{project}#{n}:{pr}:{sha}"
        design_record = _kv_json(led, design_key)
        if design_record:
            disposition = design_record.get("disposition")
            if disposition == "followups":
                if _handle_design_followups(ctx, project, item, pr, view, sha, design_record, info, required):
                    return
            elif disposition == "fix":
                consumed = (design_record.get("consumed")
                            or bool(led.get_kv(f"design-consumed:{project}#{n}:{pr}:{sha}")))
                if not consumed:
                    plan = design_record.get("plan")
                    if plan:
                        _review_triggered_fix(ctx, project, item, pr, view, info.get("findings", ""),
                                              design_plan=plan)
                        return

        if _maybe_start_design(ctx, project, item, pr, view, sha, info):
            return
        if not _unchanged_done_review(ctx, project, item, pr, sha, info):
            _review_triggered_fix(ctx, project, item, pr, view, info.get("findings", ""))
            return
    if any(r["project"] == project and r["number"] == n and r["role"] == "review"
           for r in led.active_runs()):
        ctx.say(f"{project}#{n}: PR #{pr} — independent review in progress")
        return
    _start_review_run(ctx, project, item, pr, view, sha)


def _kv_json(led, key):
    try:
        value = json.loads(led.get_kv(key) or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _unchanged_done_review(ctx, project, item, pr, sha, info):
    """Consume one durable same-head allowance, before reopening fix accounting.

    Record the exact launched fix and failed verdict, not merely a historical
    DONE. Writing the allowance before invalidation makes interrupted ticks
    replayable; a new verdict can never reuse that allowance.
    """
    led, n = ctx.led, item["number"]
    key = f"reviewfix:{project}#{n}:{pr}:{sha}"
    allowance = f"reviewdone:{project}#{n}:{pr}:{sha}"
    used = _kv_json(led, allowance)
    if used:
        if used.get("verdict") != info:
            return False
    else:
        launched = _kv_json(led, f"{key}:run")
        if not led.get_kv(key) or launched.get("verdict") != info:
            return False
        run = led.last_run(project, n, roles=("build", "fix"))
        if (not run or run["id"] != launched.get("run_id")
                or run["role"] != "fix" or run["status"] != "ended"
                or run["outcome"] != "DONE" or run["stop_reason"]):
            return False
        previous = led.last_run(project, n, roles=("review",))
        led.set_kv(allowance, json.dumps({
            "fix_run": run["id"], "verdict": info,
            "reviewer": previous["platform"] if previous else None}))
    led.set_kv(f"review:{project}#{n}", None)
    ctx.say(f"{project}#{n}: PR #{pr} — fix DONE without a new head; re-reviewing once")
    return True


def _clear_charged_if_fix_completed(led, project, number, key):
    """Reopen a failure cycle after a genuine fix run completed.

    The cycle key and its ``:charged`` marker keep capacity-interrupted fixes
    from spending the attempt budget again. An ended fix that actually ran
    and was not a capacity interruption means the unchanged failing head is
    a new failure cycle and must count normally.
    """
    cycle_ts = led.get_kv(key)
    if not cycle_ts:
        return
    launched = _kv_json(led, f"{key}:run")
    run_id = launched.get("run_id")
    accounted = led.get_kv(f"{key}:accounted")
    if run_id and accounted == str(run_id):
        return
    run = led.q1(
        "SELECT id FROM runs WHERE project=? AND number=? AND role='fix' "
        "AND status='ended' AND ((? IS NOT NULL AND id=?) OR (? IS NULL AND started_at > ?)) "
        "AND outcome IS NOT NULL AND outcome != 'not claimed' "
        "AND outcome NOT LIKE 'launch failed:%' "
        f"AND coalesce(stop_reason, '') NOT IN ({', '.join('?' * len(CAPACITY_STOPS))}, "
        "'resume_rejected') LIMIT 1",
        (project, number, run_id, run_id, run_id, cycle_ts, *CAPACITY_STOPS))
    if run:
        led.set_kv(f"{key}:accounted", str(run["id"]))
        led.set_kv(key, None)
        led.set_kv(f"{key}:charged", None)
        led.set_kv(f"{key}:resume", None)


def _mark_capacity_wait(led, project, item, role):
    # Tie the marker to this particular pause, so a later owner decision cannot
    # inherit it. Question wording is deliberately not part of recovery.
    led.set_kv(f"capacity-stranded:{project}#{item['number']}", json.dumps({
        "role": role, "pr": item["pr"], "at": item["state_changed_at"],
    }))


def migrate_capacity_waits(ctx, project):
    """Recognize the old conductor messages once per project, never heuristically."""
    led = ctx.led
    key = f"capacity-stranded-migrated:{project}"
    if ctx.dry_run or led.get_kv(key):
        return
    for item in led.items(project, ["needs_you"]):
        if not item["pr"]:
            continue
        marker = f"capacity-stranded:{project}#{item['number']}"
        if led.get_kv(marker):
            continue
        pr = item["pr"]
        question = item["question"] or ""
        role = None
        if re.fullmatch(rf"No fix run could start for PR #{pr} after \d+ minutes: .+",
                        question):
            role = "fix"
        elif re.fullmatch(rf"(?:Review waiting[ —:]+)?PR #{pr} is CI-green but no review "
                          rf"could start for over \d+ minutes: .+", question):
            role = "review"
        # #654 already persisted structured escalations before this migration.
        for candidate, prefix in (("fix", "reviewfix-status"), ("review", "review-wait"),
                                  ("design", "design-wait")):
            status = _kv_json(led, f"{prefix}:{project}#{item['number']}")
            if status.get("state") in ("missing_tier", "capacity_wait_expired"):
                # These records predate an explicit pause marker: only adopt
                # the exact question the conductor generated for that role.
                if (question.startswith(f"No configured eligible platform for {candidate} ")
                        or question.startswith(f"{candidate.capitalize()} capacity wait exceeded ")):
                    role = candidate
        if role:
            _mark_capacity_wait(led, project, item, role)
    led.set_kv(key, "1")


def recover_capacity_waits(ctx, project):
    """Drain legacy ``capacity-stranded:`` markers into ``capacity`` waits (D52);
    the route-availability check itself lives in ``waits.WAKES["capacity"]``."""
    if ctx.dry_run:
        return
    led = ctx.led
    for item in led.items(project, ["needs_you"]):
        n = item["number"]
        key = f"capacity-stranded:{project}#{n}"
        marker = _kv_json(led, key)
        if not marker:
            continue
        if (marker.get("role") not in ("fix", "review", "design")
                or marker.get("at") != item["state_changed_at"] or marker.get("pr") != item["pr"]):
            led.set_kv(key, "")
            continue
        try:
            waits.hold(led, project, n, "capacity", item["question"] or f"{marker['role']} capacity",
                       resume="verifying", wake={"role": marker["role"]})
            led.set_kv(key, "")
            ctx.say(f"{project}#{n}: legacy {marker['role']} capacity pause — now waiting")
        except Exception as exc:  # one bad record must not stop other items
            ctx.say(f"{project}#{n}: capacity migration skipped — {exc}")


def _pr_authors(led, project, number):
    """Original builder and every subsequent PR author, newest first."""
    opened = led.q1("SELECT at FROM events WHERE project=? AND number=? AND kind='pr_opened' "
                    "ORDER BY id DESC LIMIT 1", (project, number))
    runs = led.q("SELECT * FROM runs WHERE project=? AND number=? AND role IN ('build','fix') "
                 "AND coalesce(outcome, '') NOT LIKE 'launch failed:%' "
                 "AND coalesce(outcome, '') != 'not claimed' "
                 "AND coalesce(stop_reason, '') != 'resume_rejected' ORDER BY id DESC",
                 (project, number))
    authors = set()
    for run in runs:
        authors.add(run["platform"])
        if opened:
            if (run["started_at"] or "") < opened["at"]:
                break  # include the author of the head that opened the PR
        elif run["role"] == "build":
            break
    return authors - {None}


def _kv_json_list(led, key):
    try:
        v = json.loads(led.get_kv(key) or "[]")
    except ValueError:
        return []
    return [r for r in v if isinstance(r, dict)] if isinstance(v, list) else []


def _review_route(ctx, project, item, sha):
    """Share reviewer independence and risk routing with capacity recovery."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    # A failed/inconclusive review remains the latest run, but it did not
    # produce the PR head. Always fence against the latest builder/fixer so a
    # retry can never let the builder grade its own work (DESIGN D11).
    last = _code_source(led, project, n, item["branch"])
    if last is None:
        last = led.q1("SELECT * FROM runs WHERE project=? AND number=? "
                      "AND role IN ('build','fix') AND coalesce(stop_reason, '') != 'resume_rejected' "
                      "AND coalesce(outcome, '') NOT LIKE 'launch failed:%' "
                      "AND coalesce(outcome, '') != 'not claimed' ORDER BY id DESC LIMIT 1",
                      (project, n))
    builder_platform = last["platform"] if last else None
    size = next((l.split(":", 1)[1] for l in json.loads(row_get(item, "labels", "[]"))
                 if l.startswith("size:")), None)
    # Risk-based preferences are selected later through ordinary routing gates.
    exclude = {builder_platform} if builder_platform else set()
    dup = _kv_json(led, f"reviewdup:{project}#{n}")
    if (dup.get("sha") == sha and dup.get("reviewer")
            and not led.get_kv(f"reviewdone:{project}#{n}:{item['pr']}:{sha}")):
        exclude.add(dup["reviewer"])     # a repeat finding needs a different reviewer
    exclude |= {r.get("platform") for r in _kv_json_list(led, f"reviewinconclusive:{project}#{n}:{sha}")
                if r.get("platform")}
    # Platforms whose reviews came back without a verdict before a review_inconclusive
    # wait are a soft preference only: avoided when others can review (mahler#1261).
    avoid = {r.get("platform") for r in
             _kv_json_list(led, f"reviewinconclusive-avoid:{project}#{n}:{sha}")} - {None}
    authors = _pr_authors(led, project, n) | exclude | avoid
    # Prefer independence from every author. If the configured route cannot
    # supply that, the latest author and any mandatory second opinion stay fenced.
    if router.capacity_recovery(cfg, led, ctx.policy(project), "review",
                                size=size, exclude=authors)[0]:
        exclude = authors
    return None, size, exclude


REVIEW_PIN_WAIT = timedelta(hours=6)
REVIEW_STALL_PING = timedelta(minutes=30)


def _review_preference(ctx, project, item, sha, busy=(), *, persist=False):
    """Resolve the automatic risk preference; diagnostics only read its clock."""
    led, cfg = ctx.led, ctx.cfg
    pin, size, exclude = _review_route(ctx, project, item, sha)
    route = dict(pin=pin, size=size, exclude=exclude, min_tier=0)
    if led.get_kv(f"reviewescalate:{project}#{item['number']}:{sha}"):
        route["min_tier"] = 2     # repeated inconclusive reviews: ask a stronger reviewer
    key = f"review-pin:{project}#{item['number']}:{item['pr']}:{sha}"
    if (not router.risk_min_tier(row_get(item, "title", ""))
            or router.platform_slot(cfg, "claude") in
            {router.platform_slot(cfg, name) for name in exclude}):
        return route, key, {}, False
    # Do not turn a preference into approval, or bypass account/route gates.
    preferred = router.preferred_for_project(
        cfg, led, ctx.policy(project), "review", "claude", busy=busy,
        size=size, burst_lines=ctx.burst_lines, exclude=exclude)
    if preferred:
        route["pin"] = preferred
        return route, key, _kv_json(led, key), False
    wait = _kv_json(led, key)
    if not wait:
        diag = router.diagnose(cfg, led, ctx.policy(project), "review",
                               busy=busy, size=size, exclude=exclude,
                               burst_lines=ctx.burst_lines)
        wait = {"at": iso(led.now()), "reason": ", ".join(diag.get("claude", ["missing"]))}
        if persist and not ctx.dry_run:
            led.set_kv(key, json.dumps(wait))
    expired = led.now() - parse(wait["at"]) >= REVIEW_PIN_WAIT
    route.update(pin=None if expired else "claude", min_tier=2 if expired else 0)
    return route, key, wait, expired


def _start_review_run(ctx, project, item, pr, view, sha):
    """Start DESIGN D11's review run: a different platform from whichever
    one produced this PR's last build/fix run, so the review is a genuine
    second opinion rather than the builder grading its own work."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    pol = ctx.policy(project)
    head = view.get("headRefName") or item["branch"]
    active = led.active_runs()
    busy = busy_platforms(cfg, active)
    if ctx.dry_run or any(r["project"] == project and r["number"] == n for r in active):
        return
    route, pin_key, pin_wait, fallback = _review_preference(
        ctx, project, item, sha, busy, persist=True)
    pin, size, exclude = route["pin"], route["size"], route["exclude"]
    tier = route["min_tier"]
    wait_key, ping_key = f"review-wait:{project}#{n}", f"review-pinged:{project}#{n}"
    capacity = router.capacity_recovery(
        cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
        burst_lines=ctx.burst_lines, exclude=exclude)
    full = len(active) >= cfg["concurrency"]["total"]
    previous = _kv_json(led, f"reviewdone:{project}#{n}:{pr}:{sha}").get("reviewer")
    platform, reasons, stall_escalation = None, [], None
    due = _stall_due(ctx, project, item, "review")
    if due and not full:
        platform, reasons = router.pick_for_project(
            cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
            scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines,
            exclude=exclude | ({previous} if previous else set()), item=item)
        if not platform and previous:
            platform, reasons = router.pick_for_project(
                cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
                scorecard_rows=getattr(ctx, "scorecard_rows", None),
                burst_lines=ctx.burst_lines, exclude=exclude, item=item)
        if not platform:
            platform, reasons, stall_escalation = _stall_soft_candidate(
                ctx, project, item, "review", pin, busy, size, tier,
                exclude | ({previous} if previous else set()))
            if not platform and previous:
                platform, reasons, stall_escalation = _stall_soft_candidate(
                    ctx, project, item, "review", pin, busy, size, tier, exclude)
    if pin_wait and pin and not router.preferred_for_project(
            cfg, led, pol, "review", "claude", busy=busy, size=size,
            burst_lines=ctx.burst_lines, exclude=exclude):
        if platform:
            pass
        else:
            deadline = parse(pin_wait["at"]) + REVIEW_PIN_WAIT
            recovery = min(capacity[1], deadline) if capacity[1] else deadline
            retry = min(capacity[2], deadline) if capacity[2] else None
            _capacity_wait(ctx, project, item, wait_key, sha, pin_wait["reason"],
                           "review", (["claude"], recovery, retry))
            _stall_ping(ctx, project, item, "review", reasons)
            return
    if not platform and (full or not capacity[0] or capacity[2]):
        _capacity_wait(ctx, project, item, wait_key, sha,
                       "every run slot is busy" if full else "no eligible platform for review",
                       "review", (capacity[0], None, None) if full else capacity, tier)
        if not full:
            _review_wait_followup(ctx, project, item, wait_key, ping_key, pol, pin, busy,
                                  size, tier, exclude, sha, pr)
        _stall_ping(ctx, project, item, "review", reasons)
        return
    # Prefer another reviewer for a metadata-only fix, but never turn that
    # preference into a capacity wait or weaken builder/slot independence.
    if not platform:
        platform, reasons = router.pick_for_project(
            cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
            scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines,
            exclude=exclude | ({previous} if previous else set()), item=item)
        if not platform and previous:
            platform, reasons = router.pick_for_project(
                cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
                scorecard_rows=getattr(ctx, "scorecard_rows", None),
                burst_lines=ctx.burst_lines, exclude=exclude, item=item)
    if not platform:
        detail = "; ".join(reasons) or "no eligible platform for review"
        _capacity_wait(ctx, project, item, wait_key, sha, detail, "review", capacity, tier)
        _review_wait_followup(ctx, project, item, wait_key, ping_key, pol, pin, busy,
                              size, tier, exclude, sha, pr, reasons)
        _stall_ping(ctx, project, item, "review", reasons)
        return
    conductor = led.lease(project, n)
    handoff_from = ((CONDUCTOR, conductor["epoch"])
                    if conductor and (conductor["holder"] == CONDUCTOR
                                      or conductor["holder"].endswith("/conductor")) else None)
    if start(ctx, project, {**item, "branch": head}, "review", platform,
             handoff_from=handoff_from, size=size,
             context=review.start_context(ctx, project, item, pr, sha)):
        led.set_kv(f"review:{project}#{n}", json.dumps({"sha": sha, "pr": pr,
            "run_id": row_get(led.last_run(project, n, roles=("review",)) or {}, "id")}))
        if fallback:
            evidence_key = pin_key + ":launched"
            if not led.get_kv(evidence_key):
                led.event("review_pin_fallback", project, n, json.dumps({
                    "pr": pr, "sha": sha, "pin": "claude", "reason": pin_wait["reason"],
                    "wait_seconds": (led.now() - parse(pin_wait["at"])).total_seconds(),
                    "reviewer": platform,
                }))
                led.set_kv(evidence_key, "1")
        if stall_escalation:
            _stall_escalation_event(ctx, project, item, "review", platform,
                                    *stall_escalation)
        led.set_kv(pin_key, "")
        led.set_kv(wait_key, "")
        led.set_kv(ping_key, "")
    else:
        _stall_ping(ctx, project, item, "review", reasons)


def _review_wait_followup(ctx, project, item, wait_key, ping_key, pol, pin, busy,
                          size, tier, exclude, sha, pr, reasons=None):
    """After a review wait is recorded: note which non-excluded candidates are
    stale so `refresh_usage` re-probes exactly those next tick, and ping the
    owner once when the wait passes REVIEW_STALL_PING. Never widens the
    candidate set (D11 exclusion and free-first routing are untouched)."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    wait = _kv_json(led, wait_key)
    if wait.get("state") not in ("capacity_wait", None) or not wait:
        return
    try:
        stale = router.stale_candidates(cfg, led, pol, "review", pin, busy, size=size,
                                        min_tier=tier, exclude=exclude,
                                        burst_lines=ctx.burst_lines)
    except Exception as e:                      # noqa: BLE001 — never break the pass
        ctx.say(f"{project}#{n}: stale-candidate lookup failed — {e}")
        stale = []
    if wait.get("stale") != stale:
        led.set_kv(wait_key, json.dumps({**wait, "stale": stale}))
    if review_stall.current(ctx, project):
        return
    if (led.get_kv(ping_key)
            or led.now() - parse(wait["at"]) < REVIEW_STALL_PING):
        return
    if reasons is None:
        try:
            _, reasons = router.pick_for_project(
                cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
                burst_lines=ctx.burst_lines, exclude=exclude, item=item)
        except Exception:                       # noqa: BLE001
            reasons = []
    groups = "; ".join(f"{kind}: {', '.join(names)}"
                       for kind, names in router.reason_groups(reasons or []).items())
    minutes = int((led.now() - parse(wait["at"])).total_seconds() // 60)
    led.set_kv(ping_key, iso(led.now()))
    ctx.ping(f"Review waiting {minutes} min — {project} #{n}",
             f"No eligible reviewer for PR #{pr} after {minutes} minutes."
             + (f" Blockers — {groups}." if groups else ""),
             project, n, priority="high", tags="warning,hourglass")


def _capacity_wait(ctx, project, item, status_key, cycle, reason, role,
                   capacity, required_tier=None):
    """Persist a retryable wait; only configuration or unknown backstop escalates."""
    led, n = ctx.led, item["number"]
    if role == "fix":
        led.release(project, n, holder=CONDUCTOR)
    previous = _kv_json(led, status_key)
    at = previous.get("at") if previous.get("sha") == cycle else None
    at = at if router._ts(at) else iso(led.now())
    eligible, recovery, retry = capacity
    state = "capacity_wait" if eligible else "missing_tier"
    hours = ctx.policy(project).get("capacity_wait_max_hours", 24)
    pr = row_get(item, "pr")
    ci = _kv_json(led, f"ci:{project}#{n}:{pr}") if pr else {}
    if eligible and recovery is None and led.now() - parse(at) >= timedelta(hours=hours):
        state = "capacity_wait_expired"
    led.set_kv(status_key, json.dumps({
        "state": state, "sha": cycle, "at": at, "reason": reason,
        "role": role, "pr": pr, "head": ci.get("sha"),
        "tier": required_tier, "retry_at": iso(retry) if retry else None,
        "recovery_at": iso(recovery) if recovery else None,
    }))
    _observe_wait(ctx, project, item, role, required_tier)
    ctx.say(f"{project}#{n}: PR #{item['pr']} — {role} waiting: {reason}")
    if state == "capacity_wait":
        return
    why = (f"No configured eligible platform for {role}"
           f" at required tier {required_tier or 0} on PR #{item['pr']}: {reason}"
           if state == "missing_tier" else
           f"{role.capitalize()} capacity wait exceeded {hours} hours with no known recovery "
           f"for PR #{item['pr']}: {reason}")
    waits.hold(led, project, n, "capacity", why, resume="verifying", wake={"role": role})


def _stall_due(ctx, project, item, role):
    evidence = review_stall.current(ctx, project)
    saved = review_stall.episode(ctx, project)
    if (not evidence or not saved or evidence["number"] != item["number"]
            or evidence["role"] != role):
        return None
    try:
        elapsed = ctx.led.now() - parse(saved["since"])
    except (TypeError, ValueError):
        return None
    if elapsed < timedelta(hours=ctx.policy(project).get("review_stall_hours", 2)):
        return None
    return evidence, saved, elapsed


def _stall_soft_candidate(ctx, project, item, role, pin, busy, size, min_tier,
                          exclude=()):
    due = _stall_due(ctx, project, item, role)
    if not due or ctx.dry_run:
        return None, [], None
    evidence, saved, elapsed = due
    platform, reasons = router.pick_for_project(
        ctx.cfg, ctx.led, ctx.policy(project), role, pin, busy, size=size,
        min_tier=min_tier, exclude=exclude, burst_lines=ctx.burst_lines,
        scorecard_rows=getattr(ctx, "scorecard_rows", None), item=item,
        allow_soft_quota=True)
    return ((platform, reasons, (evidence, saved, elapsed)) if platform
            else (None, reasons, None))


def _stall_escalation_event(ctx, project, item, role, platform, evidence, saved, elapsed):
    ctx.led.event("review_stall_escalation", project, item["number"], json.dumps({
        "role": role, "pr": evidence["pr"], "head": evidence["head"],
        "platform": platform,
        "episode_since": saved["since"],
        "reason": "project review/fix stall exceeded "
        f"{ctx.policy(project).get('review_stall_hours', 2)} hours",
        "elapsed_seconds": int(elapsed.total_seconds()),
        "blocked_build_numbers": evidence["build_numbers"],
    }))


def _stall_unblock(reasons, recovery_at, now):
    for reason in reasons:
        match = re.search(r"login expired: run `([^`]+)`", reason)
        if match:
            return f"run `{match.group(1)}` to restore that supported login"
    recovery = router._ts(recovery_at)
    if recovery and recovery > now:
        return ("wait for the earliest known capacity recovery around "
                f"{recovery.astimezone():%b %d %H:%M %Z}")
    return "no known recovery or supported no-cost login action"


def _stall_ping(ctx, project, item, role, reasons=None):
    due = _stall_due(ctx, project, item, role)
    if not due or ctx.dry_run:
        return
    evidence, saved, elapsed = due
    if saved.get("pinged"):
        return
    if reasons is None:
        try:
            _, reasons = router.pick_for_project(
                ctx.cfg, ctx.led, ctx.policy(project), role, busy=busy_platforms(
                    ctx.cfg, ctx.led.active_runs()), burst_lines=ctx.burst_lines,
                item=item)
        except Exception as exc:                  # noqa: BLE001 — diagnostics are advisory
            ctx.say(f"{project}#{item['number']}: stall diagnostics failed — {exc}")
            reasons = []
    blockers = "; ".join(reasons) or evidence.get("reason") or "no eligible route"
    queue = ", ".join(f"#{number}" for number in evidence["build_numbers"])
    unblock = _stall_unblock(reasons, evidence.get("recovery_at"), ctx.led.now())
    message = (f"{project} #{item['number']} is waiting for {role} on PR "
               f"#{evidence['pr']} ({evidence['head'][:8]}). Build items blocked by "
               f"the in-flight gate: {queue}. Platform blockers: {blockers}. "
               f"Cheapest actionable unblock: {unblock}.")
    if evidence.get("recovery_at"):
        message += f" Capacity recovery estimate: {evidence['recovery_at']}."
    else:
        message += " No capacity recovery estimate is known."
    minutes = int(elapsed.total_seconds() // 60)
    try:
        sent = ctx.ping(f"Project stalled — {project} #{item['number']}",
                        f"No build slot has opened for {minutes} minutes. {message}",
                        project, item["number"], priority="high", tags="warning,hourglass")
    except Exception as exc:                    # noqa: BLE001 — other projects still proceed
        ctx.say(f"{project}#{item['number']}: project-stall notification failed — {exc}")
        return
    if not sent:
        ctx.say(f"{project}#{item['number']}: project-stall notification failed — "
                "delivery unavailable")
        return
    saved["pinged"] = True
    ctx.led.set_kv(review_stall.EPISODE_KEY + project, json.dumps(saved))


def _observe_wait(ctx, project, item, role, required_tier):
    """Record a persisted fix/review wait for the capacity history (mahler#734):
    read-only, never forces a retry and never blocks the wait itself."""
    try:
        cfg, led = ctx.cfg, ctx.led
        pol = ctx.policy(project)
        busy = busy_platforms(cfg, led.active_runs())
        size = next((l.split(":", 1)[1] for l in json.loads(row_get(item, "labels", "[]"))
                     if l.startswith("size:")), None)
        effective_size = size
        pin, exclude, tier = item["pin"], (), required_tier or 0
        if role == "review":
            wait = _kv_json(led, f"review-wait:{project}#{item['number']}")
            route, _, _, _ = _review_preference(
                ctx, project, item, wait.get("sha", ""), busy)
            pin, effective_size, exclude, tier = (route[k] for k in
                                                 ("pin", "size", "exclude", "min_tier"))
        elif role == "design":
            pin, tier = None, 0
        elif size == "l" or (tier >= 2 and size == "s"):
            effective_size = "m"
        diag = router.diagnose(cfg, led, pol, role, pin, busy, size=effective_size,
                               burst_lines=ctx.burst_lines, min_tier=tier, exclude=exclude)
        capacity.of(ctx).observe(project, item["number"], role, blockers=["shipping_wait"],
                                 diag=diag, routing_role=router.route_role(role), size=size,
                                 effective_size=effective_size, required_tier=tier)
    except Exception as e:                      # noqa: BLE001 — telemetry only
        ctx.say(f"{project}#{item['number']}: capacity diagnosis failed — {e}")


def _fix_wait(ctx, project, item, key, reason, *, required_tier=None, capacity=None):
    if capacity is None:
        capacity = (["busy"], None, None)
    _capacity_wait(ctx, project, item, f"reviewfix-status:{project}#{item['number']}",
                   key, reason, "fix", capacity, required_tier)


def _finding_files(findings):
    """Return each finding's leading repo-relative location without line numbers.

    The review recipe separates findings with `` | `` and requires each one to
    name its file.  Only the leading ``file:`` location is structural; dotted
    expressions later in the prose (for example ``json.loads``) are not files.
    Unknown or malformed locations are inconclusive rather than evidence of
    divergence.
    Directory paths and every dotted filename component remain significant:
    ``src/a/index.test.ts`` and ``src/b/index.test.tsx`` are distinct files.
    Extensions are optional, and leading-dot basenames are valid:
    ``Dockerfile``, ``build/Makefile``, and ``.gitignore`` all count.
    """
    locations = set()
    for finding in re.split(r"\s+\|\s+", findings or ""):
        match = re.match(
            r"\s*(?:[-*]\s+)?`?(?P<path>(?:[\w@+.-]+/)*"
            r"\.?[\w@+-]+(?:\.[\w@+-]+)*)`?:",
            finding)
        if match:
            locations.add(match.group("path"))
    return locations


def _finding_locations(findings):
    """Every finding's leading ``file:line`` as a set of (file, line), or None
    when any finding lacks one — such a review can't be judged a repeat."""
    locations = set()
    for finding in re.split(r"\s+\|\s+", findings or ""):
        if not finding.strip():
            continue
        match = re.match(r"\s*(?:[-*]\s+)?`?(?P<path>[\w@+./-]+?):(?P<line>\d+)`?\b",
                         finding)
        if not match:
            return None
        locations.add((match.group("path"), int(match.group("line"))))
    return locations or None


def _repeat_finding(ctx, project, n, view):
    """Whether this failed review repeats the previous round's finding: every
    finding names a file:line the previous round also named, on a different
    PR head, and the cited source line reads the same at both heads. A
    reviewer misreading masked tool output (`******`, mahler#628) re-fails the
    same unchanged line every round; a real regression or a changed line is
    never a repeat. Anything unreadable counts as not a repeat."""
    led, sha = ctx.led, view.get("headRefOid")
    history = [r for r in json.loads(led.get_kv(f"reviewfindings:{project}#{n}") or "[]")
               if r.get("pr", led.item(project, n)["pr"]) == led.item(project, n)["pr"]]
    if len(history) < 2 or history[-1]["sha"] != sha:
        return None
    prev, cur = history[-2], history[-1]
    if not prev.get("sha") or prev["sha"] == sha:
        return None
    if cur.get("classified") is not None or prev.get("classified") is not None:
        if (cur.get("classified") is None or prev.get("classified") is None
                or not review.same_findings(prev["classified"], cur["classified"])):
            return None
    now, before = _finding_locations(cur["findings"]), _finding_locations(prev["findings"])
    if not now or not before or not now <= before:
        return None
    gh, path = ctx.gh(project), ctx.policy(project)["path"]
    try:
        for file, line in now:
            old = gh.source_line(path, prev["sha"], file, line)
            if old is None or old != gh.source_line(path, sha, file, line):
                return None
    except GHError:
        return None
    return cur


def _review_not_converging(ctx, project, item, pr, view):
    """Record two divergent transitions as evidence, without stopping shipping."""
    led, n = ctx.led, item["number"]
    window = review.window(led, project, n, pr)
    rounds = [{"sha": r["sha"], "findings": review.render(r["reviews"][-1]["classified"])
               if r["reviews"][-1].get("classified") is not None
               else r["reviews"][-1].get("findings") or ""} for r in window]
    # Legacy failed-review evidence remains useful during rollout.
    if len(rounds) < 3:
        history = json.loads(led.get_kv(f"reviewfindings:{project}#{n}") or "[]")
        rounds = [r for r in history[int(led.get_kv(f"reviewconvergence:{project}#{n}") or 0):]
                  if r.get("pr", pr) == pr]
    if len(rounds) < 3 or rounds[-1]["sha"] != view.get("headRefOid"):
        if not ctx.dry_run and len(rounds) < 3:
            led.set_kv(f"reviewdrift:{project}#{n}:{pr}", None)
        return False

    # A location-less review is inconclusive. Overlap with any earlier round
    # means the latest problem is not new, so it resets the divergence streak.
    seen_files = set()
    divergent = 0
    for round_ in rounds:
        files = _finding_files(round_["findings"])
        if not files or files & seen_files:
            divergent = 0
        elif seen_files:
            divergent += 1
        seen_files.update(files)
    if divergent < 2:
        if not ctx.dry_run:
            led.set_kv(f"reviewdrift:{project}#{n}:{pr}", None)
        return False

    # File drift is diagnostic evidence, never a reason to demote a blocker
    # or ask the owner to arbitrate review scope.
    if not ctx.dry_run:
        led.set_kv(f"reviewdrift:{project}#{n}:{pr}", json.dumps({
            "sha": view.get("headRefOid"), "rounds": rounds,
            "reason": "Different files signal scope drift; classified evidence decides blocking."}))
    return True


def _explored_head(led, project, n):
    """Whether the PR head now failing came from an exploration run (mahler#423).

    Judged by the run that pushed it — the latest build/fix that ended DONE —
    not the latest row: a fix that failed to launch or died on quota leaves a
    newer row with explore=0, and must not turn an explored failure into a
    spent attempt on the next tick."""
    run = led.q1("SELECT explore FROM runs WHERE project=? AND number=? "
                 "AND role IN ('build','fix') AND outcome='DONE' "
                 "ORDER BY id DESC LIMIT 1", (project, n))
    return bool(run and run["explore"])


def _code_source(led, project, number, branch):
    return led.q1("SELECT * FROM runs WHERE project=? AND number=? AND branch=? "
                  "AND role IN ('build','fix') AND status='ended' AND outcome='DONE' "
                  "AND coalesce(stop_reason, '') NOT IN ('resume_rejected', 'preempted', 'lost-lease') "
                  "ORDER BY id DESC LIMIT 1", (project, number, branch))


def _resume_source(ctx, project, item, head, key, busy, size, min_tier):
    # Reserving the cycle before launch bounds retries even across a crash.
    if ctx.led.get_kv(f"{key}:resume"):
        return None
    source = _code_source(ctx.led, project, item["number"], head)
    if not source or not row_get(source, "session_id"):
        return None
    name = source["platform"]
    if not platforms.supports_resume(ctx.cfg["platforms"].get(name, {})):
        return None
    if router.preferred_for_project(
            ctx.cfg, ctx.led, ctx.policy(project), "fix", name, item["pin"], busy,
            size=size, min_tier=min_tier, burst_lines=ctx.burst_lines):
        return source
    return None


def _accumulated_findings(led, project, n, pr, latest):
    """Every distinct blocking finding the reviewers raised on this PR."""
    seen, parts = set(), []
    history = [r for r in _kv_json_list(led, f"reviewfindings:{project}#{n}")
               if r.get("pr", pr) == pr]
    for text in [r.get("findings") or "" for r in history] + [latest or ""]:
        if text and text not in seen:
            seen.add(text)
            parts.append(text)
    return "\n\n".join(f"- {t}" for t in parts)


def _kv_json_list(led, key):
    try:
        val = json.loads(led.get_kv(key) or "[]")
    except ValueError:
        return []
    return [r for r in val if isinstance(r, dict)] if isinstance(val, list) else []


def _finish_fresh_rebuild(ctx, project, item, marker):
    """Second half of the fresh rebuild, after the PR is closed: drop its branch, then
    spend the single allowance and queue the build. False means retry on a later tick."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    pol, pr = ctx.policy(project), marker["pr"]
    try:
        if marker.get("branch"):
            ctx.gh(project).delete_branch(marker["branch"])
    except GHError as e:
        ctx.say(f"{project}#{n}: fresh rebuild of PR #{pr}: branch cleanup deferred — {e}")
        return False
    # One local transaction: any failure rolls back to the pending marker and the tracked
    # PR, so `_closed_pr` retries the whole handoff instead of failing a closed PR.
    with led._tx():
        led.set_kv(f"fresh-rebuild:{project}#{n}", f"{pr}@{marker.get('sha', '')}")
        led.set_kv(f"rebuild-context:{project}#{n}", marker.get("findings", ""))
        led.set_kv(f"unowned-rebuild:{project}#{pr}", iso(led.now()))
        led.upsert_item(project, n, pr=None, attempts=0, esc_fails=0, branch=None,
                        esc_tier=router.cap_escalation(cfg, pol, 99, marker.get("size"),
                                                       pin=item["pin"]))
        waits.hold(led, project, n, "review_nonconvergent",
                   f"PR #{pr} kept failing review; rebuilding from base at the top tier",
                   resume="ready")
        rec = waits.load(led, project, n) or {}
        rec["next_at"] = iso(led.now() + timedelta(minutes=30))
        led.set_kv(waits.key(project, n), json.dumps(rec))
        led.set_kv(f"fresh-rebuild-closing:{project}#{n}", None)
    led.release(project, n, holder=CONDUCTOR)
    return True


def _review_exhausted(ctx, project, item, pr, view, findings, size):
    """A review that will not converge never ends in `failed` (mahler#1262): merge
    with follow-ups when nothing protected blocks, else one fresh rebuild from
    base at the top tier with the accumulated findings, else one owner question."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    pol = ctx.policy(project)
    sha = view.get("headRefOid") or ""
    info = _kv_json(led, f"review:{project}#{n}")
    if (not _review_in_cycle(led, project, n, info, completed=True)
            or (led.get_kv(f"review-cycle:{project}#{n}") is not None
                and (info.get("sha") != sha or info.get("pr") != pr))):
        if not _review_in_cycle(led, project, n, info):
            led.set_kv(f"review:{project}#{n}", None)
        _review_gate(ctx, project, item, pr, view)
        return True
    history = [r for r in _kv_json_list(led, f"reviewfindings:{project}#{n}")
               if r.get("pr", pr) == pr]
    classified = next((r["classified"] for r in reversed(history)
                       if isinstance(r.get("classified"), list)), None)
    blocking = [f for f in (classified or []) if isinstance(f, dict)
                and f.get("severity") == "blocking"]
    protected = [f for f in blocking if _is_protected_blocker(f)]
    if classified is None and _PROTECTED_PROSE.search(str(findings or "")):
        protected = [{"location": "review", "scenario": str(findings)[:120]}]
    try:
        base = view.get("baseRefName") or pol.get("base", "main")
        green = checks_state(view.get("statusCheckRollup"),
                             required=_required_checks(ctx, project, base)) == "green"
    except (GHError, ValueError, TypeError):
        green = False
    if classified is not None and blocking and not protected and green:
        record = {"disposition": "followups", "findings": blocking,
                  "run_id": f"exhausted-{sha[:8]}",
                  "justification": "Review did not converge after the maximum fix attempts; "
                                   "no remaining blocker is protected and CI is green."}
        led.set_kv(f"design:{project}#{n}:{pr}:{sha}", json.dumps(record))
        if _handle_design_followups(ctx, project, item, pr, view, sha, record,
                                    _kv_json(led, f"review:{project}#{n}")):
            return True

    if not led.get_kv(f"fresh-rebuild:{project}#{n}"):
        # Close the PR and drop its branch before the item moves on: a surviving remote
        # branch would make the next build start from the rejected work. The marker lets a
        # later tick finish the job (`_closed_pr`) if a step fails after the PR is closed.
        gh = ctx.gh(project)
        marker = {"pr": pr, "sha": sha, "branch": view.get("headRefName") or item["branch"],
                  "findings": _accumulated_findings(led, project, n, pr, findings), "size": size}
        led.set_kv(f"fresh-rebuild-closing:{project}#{n}", json.dumps(marker))
        try:
            try:
                gh.pr_close(
                    pr, "Closing: independent review did not converge on this branch; the "
                        "conductor is rebuilding from base with all accumulated findings.")
            except GHError:
                if gh.pr_view(pr).get("state") == "OPEN":
                    raise
        except GHError as e:
            led.set_kv(f"fresh-rebuild-closing:{project}#{n}", None)
            ctx.say(f"{project}#{n}: fresh rebuild of PR #{pr} deferred — {e}")
            return False
        return _finish_fresh_rebuild(ctx, project, item, marker)

    summary = "; ".join(f"{f.get('location', '?')}: {f.get('scenario', '')}"
                        for f in protected[:3]) or str(findings or "see the review comments")[:200]
    question = (f"Review keeps blocking PR #{pr} on: {summary}. Merge and track these as "
                "follow-ups, or rethink the issue?")
    options = ["merge with follow-ups", "rethink issue"]
    led.set_state(project, n, "needs_you", question, question=question, options=json.dumps(options))
    ctx.ping(f"Needs you — {project} #{n}", question, project, n, priority="high", tags="warning")
    led.release(project, n, holder=CONDUCTOR)
    return True


def _is_missing_gate_evidence_finding(text):
    text = str(text)
    has_evidence_ref = bool(re.search(
        r"conductor.*(?:dependency[- ]vetting|gate)|"
        r"dependency[- ]vetting(?:\s+gate)?|"
        r"gate\s+evidence",
        text, re.I))
    has_missing_ref = bool(re.search(
        r"missing|lack[s]?|not (?:posted|provided|found|given|run)|no (?:gate )?evidence|absent|unavailable|without",
        text, re.I))
    return has_evidence_ref and has_missing_ref


def _all_missing_gate_evidence(findings, led=None, project=None, number=None):
    blocker_texts = []
    if led and project and number is not None:
        try:
            info = json.loads(led.get_kv(f"review:{project}#{number}") or "{}")
            classified = info.get("classified")
            if isinstance(classified, list) and classified:
                for f in classified:
                    if isinstance(f, dict) and f.get("severity") == "blocking":
                        blocker_texts.append(
                            f"{f.get('scenario', '')} {f.get('consequence', '')} "
                            f"{f.get('location', '')} {f.get('done_when', '')}"
                        )
        except Exception:
            pass

    if not blocker_texts and findings:
        if isinstance(findings, list):
            for item in findings:
                if isinstance(item, dict):
                    if item.get("severity") == "blocking":
                        blocker_texts.append(
                            f"{item.get('scenario', '')} {item.get('consequence', '')} "
                            f"{item.get('location', '')} {item.get('done_when', '')}"
                        )
                elif isinstance(item, str) and item.strip():
                    blocker_texts.append(item.strip())
        elif isinstance(findings, str) and findings.strip():
            raw = findings.strip()
            if " | " in raw:
                parts = raw.split(" | ")
            elif "\n" in raw:
                parts = raw.splitlines()
            else:
                parts = [raw]
            for p in parts:
                cleaned = p.strip().lstrip("-* ").strip()
                if not cleaned:
                    continue
                if re.search(r"\[\s*nonblocking\b", cleaned, re.I):
                    continue
                blocker_texts.append(cleaned)

    if not blocker_texts:
        return False

    return all(_is_missing_gate_evidence_finding(t) for t in blocker_texts)


def _review_triggered_fix(ctx, project, item, pr, view, findings, *, base_conflict=False, design_plan=None):
    """A failed review feeds back as a fix round (BACKLOG's resolved "output
    shape"): the same routing and attempts/escalation bookkeeping as a red-CI
    fix (`_red_ci`), except the fix prompt carries the review's findings
    instead of a failing-log tail, and the dedup key is its own so a review
    failure and a CI failure on the same sha are never double-counted as one
    event. Left as its own function rather than sharing `_red_ci`'s body
    (mahler#232's per-cycle dedup fix lives there) so this new path can never
    perturb that already-hardened one."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    sha = view.get("headRefOid") or ""
    # A lost lease or replayed tick must not launch alongside an existing fix.
    if any(r["project"] == project and r["number"] == n and r["role"] == "fix"
           for r in led.active_runs()):
        ctx.say(f"{project}#{n}: PR #{pr} — review fix still in progress")
        return
    if not base_conflict and not design_plan and _all_missing_gate_evidence(findings, led=led, project=project, number=n):
        ctx.say(f"{project}#{n}: PR #{pr}: review blocked because conductor dependency-vetting "
                "gate evidence was missing or disputed")
        _hold_dependency_vetting(
            ctx, project, item, pr, ctx.gh(project), view, "", kind="evidence",
            comment_key=f"review-missing-gate-evidence:{project}#{n}:{pr}:{sha}")
        return
    dup_key = f"reviewdup:{project}#{n}"
    if (not base_conflict and _kv_json(led, dup_key).get("sha") != sha
            and not led.get_kv(f"reviewdone:{project}#{n}:{pr}:{sha}")):
        repeated = _repeat_finding(ctx, project, n, view)
        if repeated:
            # Same finding on the same unchanged line: a second opinion, not
            # another fix run, ping or tier escalation. If the alternate
            # reviewer fails it too, the record above lets the normal fix flow run.
            led.set_kv(dup_key, json.dumps({
                "sha": sha, "reviewer": repeated.get("platform")}))
            led.set_kv(f"review:{project}#{n}", None)
            ctx.say(f"{project}#{n}: PR #{pr} — review repeats its previous finding on an "
                    "unchanged line; asking a reviewer on another platform")
            led.event("review_repeat", project, n,
                      {"sha": sha, "reviewer": repeated.get("platform")})
            return
    pol = ctx.policy(project)
    head = view.get("headRefName") or item["branch"]
    last = led.last_run(project, n, roles=("build", "fix"))
    explore_failure = base_conflict or _explored_head(led, project, n)
    attempts = item["attempts"] + (0 if explore_failure else 1)
    size = next((l.split(":", 1)[1] for l in json.loads(row_get(item, "labels", "[]"))
                 if l.startswith("size:")), None)
    cur_tier = router.cap_escalation(cfg, pol, row_get(item, "esc_tier", 0),
                                     size, pin=item["pin"])
    if cur_tier != row_get(item, "esc_tier", 0):
        led.upsert_item(project, n, esc_tier=cur_tier)
    key = f"reviewfix:{project}#{n}:{pr}:{view.get('headRefOid') or ''}"
    launched = _kv_json(led, f"{key}:run")
    previous_fix = led.run(launched["run_id"]) if launched.get("run_id") else None
    if previous_fix and (previous_fix["status"] != "ended" or not previous_fix["outcome"]):
        return  # finalization has not accounted for this run yet
    _clear_charged_if_fix_completed(led, project, n, key)
    if led.get_kv(f"{key}:charged"):
        attempts = item["attempts"]
    if not led.get_kv(key):
        led.set_kv(key, iso(led.now()))

        cur_fails = row_get(item, "esc_fails", 0)
        new_fails = cur_fails + (0 if explore_failure else 1)
        new_tier = cur_tier
        last_platform = last["platform"] if last else None
        run_tier = router.tier_of(cfg.get("platforms", {}).get(last_platform, {})) if last_platform else 1
        if not explore_failure and new_fails >= 2:
            # At the highest eligible tier cap_escalation returns the same
            # tier.  Keep the ordinary retry path: max_attempts, not the
            # escalation cap, decides when this becomes Stuck.
            new_tier = router.cap_escalation(cfg, pol, max(cur_tier, run_tier) + 1,
                                              size, pin=item["pin"])
            new_fails = 0
            ctx.say(f"{project}#{n}: escalated to tier {new_tier} after a failed review on tier <= {max(cur_tier, run_tier)}")
            led.event("escalated", project, n, {"tier_from": cur_tier, "tier_to": new_tier,
                      "platform": last_platform, "reason": "failed review"})

        if not explore_failure and attempts >= pol["max_attempts"]:
            if not design_plan and _maybe_start_design(ctx, project, item, pr, view, sha, {"findings": findings}):
                return
            if not design_plan:
                if not _review_exhausted(ctx, project, item, pr, view, findings, size):
                    led.set_kv(key, None)       # nothing was spent; retry next tick
                return

        led.upsert_item(project, n, esc_tier=new_tier, esc_fails=new_fails)
        cur_tier = new_tier
        ctx.ping(f"{'Base conflict' if base_conflict else 'Review failed'} — {project} #{n}",
                 (f"PR #{pr}: conflicts with its target; " if base_conflict else
                  f"PR #{pr}: the independent review found blocking issues; ") +
                 "the conductor starts a fix run on it",
                 project, n, priority="high", tags="warning")

    active = led.active_runs()
    effective_min_tier = max(cur_tier, router.risk_min_tier(row_get(item, "title", "")))
    busy = busy_platforms(cfg, active)
    real_size = size
    if size == "l":
        size = "m"
    if effective_min_tier >= 2 and size == "s":
        size = "m"
    if len(active) >= cfg["concurrency"]["total"]:
        ctx.say(f"{project}#{n}: PR #{pr} — review failed, but every run slot is busy; "
                "the fix waits for the next tick")
        due = _stall_due(ctx, project, item, "fix")
        reasons = []
        if due:
            _, reasons = router.pick_for_project(
                cfg, led, pol, "fix", item["pin"], busy, size=size,
                min_tier=effective_min_tier, burst_lines=ctx.burst_lines, item=item)
            _, soft_reasons, _ = _stall_soft_candidate(
                ctx, project, item, "fix", item["pin"], busy, size,
                effective_min_tier)
            reasons = soft_reasons or reasons
        _fix_wait(ctx, project, item, key, "every run slot is busy",
                  required_tier=effective_min_tier)
        _stall_ping(ctx, project, item, "fix", reasons)
        return
    capacity = router.capacity_recovery(
        cfg, led, pol, "fix", item["pin"], busy, size=size,
        min_tier=effective_min_tier, burst_lines=ctx.burst_lines)
    source = _resume_source(ctx, project, item, head, key, busy, size, effective_min_tier)
    stall_escalation = None
    platform = source["platform"] if source else router.explore_for_project(
        cfg, led, pol, item, "fix", busy, size=real_size,
        scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines, min_tier=effective_min_tier)
    explore = source is None and platform is not None
    reasons = []
    if explore:
        size = real_size
        ctx.say(f"{project}#{n}: trying {platform} (fix exploration)")
    elif source is None:
        if not capacity[0] or capacity[2]:
            if not _stall_due(ctx, project, item, "fix"):
                _fix_wait(ctx, project, item, key, "no eligible route with capacity",
                          required_tier=effective_min_tier, capacity=capacity)
                return
        platform, reasons = router.pick_for_project(
            cfg, led, pol, "fix", item["pin"], busy, size=size,
            scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines, min_tier=effective_min_tier,
            item=item)
        if not platform and _stall_due(ctx, project, item, "fix"):
            platform, reasons, stall_escalation = _stall_soft_candidate(
                ctx, project, item, "fix", item["pin"], busy, size, effective_min_tier)
    if not platform:
        ctx.say(f"{project}#{n}: PR #{pr} — review failed, no platform for a fix run — "
                f"{'; '.join(reasons)}")
        _fix_wait(ctx, project, item, key, "; ".join(reasons) or "no eligible route",
                  required_tier=effective_min_tier, capacity=capacity)
        _stall_ping(ctx, project, item, "fix", reasons)
        return
    led.upsert_item(project, n, branch=head)
    conductor = led.lease(project, n)
    handoff_from = ((CONDUCTOR, conductor["epoch"])
                    if conductor and (conductor["holder"] == CONDUCTOR
                                      or conductor["holder"].endswith("/conductor")) else None)
    if design_plan:
        plan_text = _format_design_plan(design_plan)
        context = (
            "- a design pass produced this implementation plan for the blocking review issues; "
            f"execute every step, verify, commit locally, and end with STATUS: DONE; "
            f"the conductor pushes the branch:\n\n{plan_text}"
        )
    elif findings:
        context = ("- an independent review of this PR found blocking issues (posted as a PR "
                   f"comment already); address every one of them, verify, commit locally, "
                   f"and end with STATUS: DONE; the conductor pushes the branch:\n\n{findings}")
    else:
        context = ("- an independent review of this PR found blocking issues (see the PR "
                   "comments); address them, verify, commit locally, and end with STATUS: DONE; "
                   "the conductor pushes the branch")
    if previous_fix:
        context = (f"- the previous fix run (run {previous_fix['id']}) left no new commit on "
                   f"`{head}`. Commit your work locally; the conductor pushes the PR branch.\n" +
                   context)
    if base_conflict:
        context = findings
    if start(ctx, project, {**item, "branch": head}, "fix", platform,
             handoff_from=handoff_from, size=size, context=context, fix_reason="review",
             **({"explore": True} if explore else {}),
             **({"resume_from": source["id"], "resume_cycle": key} if source else {})):
        led.set_kv(f"reviewfix-status:{project}#{n}", None)
        before = {k: item[k] for k in ("attempts", "esc_tier", "esc_fails")}
        led.upsert_item(project, n, attempts=attempts)
        led.set_kv(f"{key}:charged", "1")
        _record_fix_charge(led, project, n, key, before)
        fix_run = led.last_run(project, n, roles=("fix",))
        if fix_run:
            trigger = "merge conflicts" if base_conflict else "review findings"
            led.set_kv(f"fix-trigger:{fix_run['id']}", trigger)
        if design_plan:
            design_key = f"design:{project}#{n}:{pr}:{sha}"
            rec = _kv_json(led, design_key)
            if rec:
                rec["consumed"] = True
                led.set_kv(design_key, json.dumps(rec))
            led.set_kv(f"design-consumed:{project}#{n}:{pr}:{sha}", "1")
            ctx.say(f"{project}#{n}: PR #{pr} — consumed design plan for fix run on head {sha[:8]}")
        if not base_conflict:
            run = led.last_run(project, n, roles=("fix",))
            verdict = _kv_json(led, f"review:{project}#{n}")
            led.set_kv(f"{key}:run", json.dumps({
                "run_id": run["id"] if run else None,
                "verdict": verdict}))
            review_run_id = verdict.get("run_id")
            if not review_run_id:
                last_rev = led.last_run(project, n, roles=("review",))
                if last_rev:
                    review_run_id = last_rev["id"]
            if run and review_run_id:
                fix_run_id = run["id"]
                reviewed_sha = verdict.get("sha") or sha
                existing = led.q(
                    "SELECT detail FROM events WHERE project=? AND number=? AND kind='review_fix_trigger'",
                    (project, n)
                )
                already_linked = False
                for erow in existing:
                    try:
                        d = json.loads(erow["detail"] or "{}")
                        if d.get("fix_run") == fix_run_id and d.get("review_run") == review_run_id:
                            already_linked = True
                            break
                    except (ValueError, TypeError):
                        pass
                if not already_linked:
                    led.event("review_fix_trigger", project, n, {
                        "version": 1,
                        "fix_run": fix_run_id,
                        "review_run": review_run_id,
                        "reviewed_sha": reviewed_sha,
                        "pr": pr,
                    })
        if stall_escalation:
            _stall_escalation_event(ctx, project, item, "fix", platform,
                                    *stall_escalation)
    else:
        _stall_ping(ctx, project, item, "fix", reasons)


def _stale_red_behind_base(ctx, project, item, pr, view, required):
    """A red PR against a green base may be stale even when GitHub reports
    BLOCKED or UNSTABLE instead of BEHIND; update its branch before handling red CI."""
    if (ctx.dry_run
            or view.get("mergeStateStatus") not in ("BEHIND", "BLOCKED", "UNSTABLE")
            or checks_state(view.get("statusCheckRollup"), required=required) != "red"):
        return False
    base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
    try:
        gh = ctx.gh(project)
        rollup = gh.base_checks(base)
        if checks_state(rollup, required=required or None) != "green":
            return False
        if (view.get("mergeStateStatus") != "BEHIND"
                and gh.base_in_head(ctx.policy(project)["path"], base,
                                    view.get("headRefOid")) is not False):
            return False
    except (GHError, ValueError, TypeError, AttributeError):
        return False
    ctx.led.set_kv(f"reviewed-pr:{project}#{item['number']}", str(pr))
    return _update_reviewed_pr(ctx, project, item, pr, view)


def _ci_rerun(ctx, project, item, pr, view, required=None):
    """One durable allowance; uncertain POSTs are reconciled, never replayed."""
    if ctx.dry_run:
        return False
    led, gh = ctx.led, ctx.gh(project)
    sha, n = view.get("headRefOid"), item["number"]
    key = f"ci-rerun:{project}#{n}:{pr}:{sha}"
    record = _kv_json(led, key)
    if record.get("done"):
        return False
    try:
        if not record:
            if checks_state(view.get("statusCheckRollup"), required=required) != "red":
                return False
            selected = gh.ci_retry_runs(sha, view.get("baseRefName"))
            if not selected:
                return False
            record = {"runs": selected, "since": iso(led.now())}
            led.set_kv(key, json.dumps(record))
            led.set_kv(f"ci:{project}#{n}:{pr}", json.dumps({"sha": sha, "since": record["since"]}))
        pending = False
        conclusions = []
        for run in record["runs"]:
            if not run.get("requested"):
                fresh = gh.pr_view(pr)
                if (fresh.get("state") != "OPEN" or fresh.get("headRefOid") != sha
                        or fresh.get("baseRefName") != view.get("baseRefName")
                        or not _ship_lease(ctx, project, item)):
                    return True
                # Reserve before POST: a crash or lost response cannot duplicate it.
                run["requested"] = True
                run["requested_at"] = iso(led.now())
                led.set_kv(key, json.dumps(record))
                gh.rerun_failed_jobs(run["id"])
                pending = True
                continue
            observed = gh.actions_run(run["id"])
            if observed.get("run_attempt", 0) <= run["attempt"]:
                req_str = run.get("requested_at") or record.get("since") or iso(led.now())
                try:
                    elapsed = led.now() - parse(req_str)
                except Exception:
                    elapsed = timedelta(0)
                if elapsed >= timedelta(minutes=RERUN_ATTEMPT_GRACE_MINUTES):
                    record["done"] = True
                    record["unavailable"] = True
                    led.set_kv(key, json.dumps(record))
                    return False
                pending = True
            elif (observed.get("head_sha") != sha
                    or observed.get("status") != "completed"):
                pending = True
            conclusions.append(observed.get("conclusion"))
        rollup = checks_state(view.get("statusCheckRollup"), required=required)
        selected_ids = {str(run["id"]) for run in record["runs"]}
        unmatched_red = False
        for check in view.get("statusCheckRollup") or []:
            if required:
                name = check.get("name")
                context = check.get("context")
                if not ((name and name in required) or (context and context in required)):
                    continue
            if checks_state([check]) != "red":
                continue
            match = re.search(r"/actions/runs/(\d+)(?:/|$)", check.get("detailsUrl") or "")
            if not match or match[1] not in selected_ids:
                unmatched_red = True
        # Only red results belonging to the rerun workflows can be stale.
        # Other failures (including external checks) still need a normal fix.
        if not pending and (any(c not in {"success", "failure", "timed_out", "cancelled"}
                                    for c in conclusions)
                            or (all(c == "success" for c in conclusions)
                                and rollup == "red" and not unmatched_red)
                            or (any(c != "success" for c in conclusions) and rollup != "red")):
            pending = True
        if not pending:
            record["done"] = True
            led.set_kv(key, json.dumps(record))
            return False
    except (GHError, ValueError, TypeError) as exc:
        if isinstance(exc, GHError) and _PERMANENT_RERUN_ERRORS.search(str(exc)):
            if re.search(r"\b403\b", str(exc)):
                _notify_rerun_403(ctx, project)
            if not record:
                record = {"runs": [], "since": iso(led.now())}
            record["done"] = True
            record["unavailable"] = True
            led.set_kv(key, json.dumps(record))
            _ci_pending(ctx, project, item, pr, view,
                        reason=f"CI rerun unavailable: {exc}")
            return True
        _ci_pending(ctx, project, item, pr, view, reason=f"CI rerun lookup/request uncertain: {exc}")
        return True
    _ci_pending(ctx, project, item, pr, view, reason="waiting for failed-job rerun attempt")
    return True


def _ci_cancelled(ctx, project, item, pr, view, required=None):
    """Red CI whose only bad checks were cancelled (mahler#1530).

    A cancelled check (a runner that never came, a concurrency cancel, an
    Actions outage or billing stop) has no code cause, so a fix run cannot help
    and must not spend an attempt. The conductor reruns the cancelled workflow
    runs itself, ``CANCELLED_RERUN_LIMIT`` times per head, reserving each
    request durably before the POST like ``_ci_rerun``. When the budget is
    spent it waits (D52, cause ``ci_cancelled``) with no charge; each wake
    allows one more rerun, and the usual backstop asks the owner after
    ``wait_escalate_hours``. True when this tick is handled."""
    if ctx.dry_run:
        return False
    rollup = view.get("statusCheckRollup")
    if not gh_module.cancelled_only(rollup, required):
        return False
    led, n, sha = ctx.led, item["number"], view.get("headRefOid") or ""
    key = f"ci-cancel:{project}#{n}:{pr}:{sha}"
    rec = _kv_json(led, key)
    if not rec:
        rec = {"reruns": [], "since": iso(led.now())}
    reruns = rec.setdefault("reruns", [])
    gh = ctx.gh(project)
    try:
        last = reruns[-1] if reruns else None
        if last and not last.get("settled"):
            waiting = False
            for run in last["runs"]:
                observed = gh.actions_run(run["id"])
                if (observed.get("run_attempt", 0) <= run["attempt"]
                        or observed.get("status") != "completed"):
                    waiting = True
            try:
                elapsed = led.now() - parse(last["requested_at"])
            except Exception:
                elapsed = timedelta(0)
            if waiting and elapsed < timedelta(minutes=RERUN_ATTEMPT_GRACE_MINUTES):
                _ci_pending(ctx, project, item, pr, view,
                            reason="waiting for the rerun of cancelled CI")
                return True
            last["settled"] = True
            led.set_kv(key, json.dumps(rec))
        run_ids = gh_module.cancelled_run_ids(rollup, required)
        limit = rec.get("limit", CANCELLED_RERUN_LIMIT)
        if run_ids and len(reruns) < limit:
            fresh = gh.pr_view(pr)
            if (fresh.get("state") != "OPEN" or fresh.get("headRefOid") != sha
                    or fresh.get("baseRefName") != view.get("baseRefName")
                    or not _ship_lease(ctx, project, item)):
                return True
            runs = []
            for run_id in run_ids:
                observed = gh.actions_run(run_id)
                if observed.get("head_sha") != sha:
                    runs = []
                    break
                runs.append({"id": run_id, "attempt": observed.get("run_attempt", 0)})
            if runs:
                # Reserve before POST: a crash or lost response cannot repeat it.
                reruns.append({"runs": runs, "requested_at": iso(led.now())})
                led.set_kv(key, json.dumps(rec))
                for run in runs:
                    gh.rerun_run(run["id"])
                led.event("ci_cancelled_rerun", project, n,
                          {"pr": pr, "sha": sha, "runs": [r["id"] for r in runs],
                           "rerun": len(reruns)})
                _ci_pending(ctx, project, item, pr, view,
                            reason=f"CI was cancelled; conductor rerun {len(reruns)} "
                                   f"of {limit} (no attempt charged)")
                return True
    except (GHError, ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, GHError) and _PERMANENT_RERUN_ERRORS.search(str(exc)):
            if re.search(r"\b403\b", str(exc)):
                _notify_rerun_403(ctx, project)
            rec["limit"] = len(reruns)        # no more POSTs for this head until a wake
            led.set_kv(key, json.dumps(rec))
        else:
            _ci_pending(ctx, project, item, pr, view,
                        reason=f"cancelled-CI rerun lookup/request uncertain: {exc}")
            return True
    # Nothing left to try for this head: wait without charging an attempt.
    held = rec.get("held") or {}
    reason = (f"PR #{pr}: CI was cancelled before it could report, and "
              f"{len(reruns)} conductor rerun(s) did not help. This is not a code "
              "failure: check that the workflow's runs-on label is still a supported image "
              "(GitHub retires old macOS/Ubuntu labels), runner availability, or Actions billing")
    rec["held"] = {"since": held.get("since") or iso(led.now()),
                   "checks": int(held.get("checks") or 0) + (1 if held else 0)}
    led.set_kv(key, json.dumps(rec))
    waits.hold(led, project, n, "ci_cancelled", reason, resume="verifying",
               wake={"pr": pr, "sha": sha}, since=rec["held"]["since"],
               checks=rec["held"]["checks"])
    led.release(project, n, holder=CONDUCTOR)
    ctx.say(f"{project}#{n}: PR #{pr} — CI keeps getting cancelled; waiting without "
            "charging an attempt")
    return True


def _red_ci(ctx, project, item, pr, view, *, allow_exhausted=False):
    """Red CI on a verifying item: a fix run (D18's second run role) starts on
    the PR's head branch, its prompt carrying the failing-log tail (runner
    fetches it). Routing is the build routing (D8), and `max_attempts` caps
    build and fix runs together — each red cycle counts as an attempt — then
    escalation as today (retry_or_fail's stuck branch). A body-only failure
    gets one provisional fix past that ceiling so the run can supply the
    required section; the conductor refunds it when rerunning that check.

    This runs every tick while the PR stays red, so the counting above must
    fire once per CI cycle, not once per tick (mahler#232): the same head sha
    is re-observed on every tick that a fix run couldn't start (no free slot,
    no platform), and previously re-incremented esc_fails/esc_tier and
    re-evaluated the max_attempts cutoff each time. It's now gated behind the
    same per-sha key already used to dedupe the ping. Ticks after the first
    still retry starting a fix run — a platform may free up — without
    counting a cycle already counted.
    """
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    pol = ctx.policy(project)
    head = view.get("headRefName") or item["branch"]
    last = led.last_run(project, n, roles=("build", "fix"))
    explore_failure = _explored_head(led, project, n)
    attempts = item["attempts"] + (0 if explore_failure else 1)
    size = next((l.split(":", 1)[1] for l in json.loads(row_get(item, "labels", "[]"))
                 if l.startswith("size:")), None)
    cur_tier = router.cap_escalation(cfg, pol, row_get(item, "esc_tier", 0),
                                     size, pin=item["pin"])
    if cur_tier != row_get(item, "esc_tier", 0):
        led.upsert_item(project, n, esc_tier=cur_tier)
    key = f"red:{project}#{n}:{pr}:{view.get('headRefOid') or ''}"
    _clear_charged_if_fix_completed(led, project, n, key)
    if led.get_kv(f"{key}:charged"):
        attempts = item["attempts"]
    if not led.get_kv(key):
        led.set_kv(f"{key}:before", json.dumps({k: item[k] for k in ("attempts", "esc_tier", "esc_fails")}))
        led.set_kv(key, iso(led.now()))

        # Red on the same job and step as the base branch is not this PR's
        # failure: hold on any attempt, before charging or escalating (mahler#1593).
        if not explore_failure and repo_wide_red(ctx, project, view):
            hold_repo_wide(ctx, project, n, pr, key,
                           f"CI red on PR #{pr}, but the same check fails on the base "
                           "branch: the failure is repo-wide")
            if not ci_blockers.active(led, project):
                try:
                    detect_ci_blocker(ctx, project)
                except Exception as e:          # noqa: BLE001 — the hold already stands
                    ctx.say(f"{project}: CI blocker detection failed — {e}")
            return

        cur_fails = row_get(item, "esc_fails", 0)
        new_fails = cur_fails + (0 if explore_failure else 1)
        new_tier = cur_tier
        last_platform = last["platform"] if last else None
        run_tier = router.tier_of(cfg.get("platforms", {}).get(last_platform, {})) if last_platform else 1
        if not explore_failure and new_fails >= 2:
            # Reaching the highest eligible tier does not end retries; the
            # normal max_attempts guard below remains the stopping condition.
            new_tier = router.cap_escalation(cfg, pol, max(cur_tier, run_tier) + 1,
                                              size, pin=item["pin"])
            new_fails = 0
            ctx.say(f"{project}#{n}: escalated to tier {new_tier} after red CI on tier <= {max(cur_tier, run_tier)}")
            led.event("escalated", project, n, {"tier_from": cur_tier, "tier_to": new_tier,
                      "platform": last_platform, "reason": "red CI"})

        if not explore_failure and attempts >= pol["max_attempts"] and not allow_exhausted:
            led.set_state(project, n, "failed",
                          f"CI still red on PR #{pr} after {attempts} attempts",
                          attempts=attempts, esc_tier=new_tier, esc_fails=new_fails)
            _record_ci_failed(ctx, project, n, pr, view)
            failures.report(ctx, project, n, "ci_failed", run=last, branch=head)
            ctx.ping(f"Stuck — {project} #{n}",
                     f"CI stayed red ({attempts} attempts). Comment `/mahler go` to retry.",
                     project, n, priority="high", tags="warning")
            led.release(project, n, holder=CONDUCTOR)
            return

        led.upsert_item(project, n, esc_tier=new_tier, esc_fails=new_fails)
        cur_tier = new_tier
        ctx.ping(f"CI red — {project} #{n}",
                 f"PR #{pr} failed CI; the conductor starts a fix run on it",
                 project, n, priority="high", tags="warning")

    active = led.active_runs()
    effective_min_tier = max(cur_tier, router.risk_min_tier(row_get(item, "title", "")))
    busy = busy_platforms(cfg, active)
    real_size = size
    if size == "l":
        size = "m"
    if effective_min_tier >= 2 and size == "s":
        size = "m"
    if len(active) >= cfg["concurrency"]["total"]:
        ctx.say(f"{project}#{n}: PR #{pr} — CI red, but every run slot is busy; "
                "the fix waits for the next tick")
        reasons = []
        if _stall_due(ctx, project, item, "fix"):
            _, reasons = router.pick_for_project(
                cfg, led, pol, "fix", item["pin"], busy, size=size,
                min_tier=effective_min_tier, burst_lines=ctx.burst_lines, item=item)
            _, soft_reasons, _ = _stall_soft_candidate(
                ctx, project, item, "fix", item["pin"], busy, size,
                effective_min_tier)
            reasons = soft_reasons or reasons
        _fix_wait(ctx, project, item, key, "every run slot is busy",
                  required_tier=effective_min_tier)
        _stall_ping(ctx, project, item, "fix", reasons)
        return
    # For fix runs, treat size:l as size:m so a CI fix never needs Opus by size alone (DESIGN D21)
    # D26: route within the project's declared accounts: fallback order,
    # equal round-robin, or an explicit cross-account priority.
    capacity = router.capacity_recovery(
        cfg, led, pol, "fix", item["pin"], busy, size=size,
        min_tier=effective_min_tier, burst_lines=ctx.burst_lines)
    source = _resume_source(ctx, project, item, head, key, busy, size, effective_min_tier)
    stall_escalation = None
    platform = source["platform"] if source else router.explore_for_project(
        cfg, led, pol, item, "fix", busy, size=real_size,
        scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines, min_tier=effective_min_tier)
    explore = source is None and platform is not None
    reasons = []
    if explore:
        size = real_size
        ctx.say(f"{project}#{n}: trying {platform} (fix exploration)")
    elif source is None:
        if not capacity[0] or capacity[2]:
            if not _stall_due(ctx, project, item, "fix"):
                _fix_wait(ctx, project, item, key, "no eligible route with capacity",
                          required_tier=effective_min_tier, capacity=capacity)
                return
        platform, reasons = router.pick_for_project(
            cfg, led, pol, "fix", item["pin"], busy, size=size,
            scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines, min_tier=effective_min_tier,
            item=item)
        if not platform and _stall_due(ctx, project, item, "fix"):
            platform, reasons, stall_escalation = _stall_soft_candidate(
                ctx, project, item, "fix", item["pin"], busy, size, effective_min_tier)
    if not platform:
        ctx.say(f"{project}#{n}: PR #{pr} — CI red, no platform for a fix run — "
                f"{'; '.join(reasons)}")
        _fix_wait(ctx, project, item, key, "; ".join(reasons) or "no eligible route",
                  required_tier=effective_min_tier, capacity=capacity)
        _stall_ping(ctx, project, item, "fix", reasons)
        return
    led.upsert_item(project, n, branch=head)
    conductor = led.lease(project, n)
    handoff_from = ((CONDUCTOR, conductor["epoch"])
                    if conductor and (conductor["holder"] == CONDUCTOR
                                      or conductor["holder"].endswith("/conductor")) else None)
    if start(ctx, project, {**item, "branch": head}, "fix", platform,
             handoff_from=handoff_from, size=size, fix_reason="ci",
             **({"explore": True} if explore else {}),
             **({"resume_from": source["id"], "resume_cycle": key} if source else {})):
        led.set_kv(f"reviewfix-status:{project}#{n}", None)
        led.upsert_item(project, n, attempts=attempts)
        led.set_kv(f"{key}:charged", "1")
        if allow_exhausted:
            # One PR-body-only fix may cross the ordinary attempt ceiling so
            # it can supply the section. A successful body update refunds its
            # provisional charge before the conductor reruns CI.
            led.set_kv(f"{key}:body-fix", "1")
        launched = led.last_run(project, n, roles=("fix",))
        if launched:
            failing = failing_checks(view.get("statusCheckRollup"))
            trigger = ", ".join(failing) if failing else "failing checks"
            led.set_kv(f"fix-trigger:{launched['id']}", trigger)
            led.set_kv(f"ci-fix:{launched['id']}", json.dumps({
                "cycle": key, "pr": pr, "sha": view.get("headRefOid"),
                "before": _kv_json(led, f"{key}:before"),
                "after": {k: led.item(project, n)[k] for k in ("attempts", "esc_tier", "esc_fails")}}))
        _record_fix_charge(led, project, n, key, _kv_json(led, f"{key}:before"))
        if stall_escalation:
            _stall_escalation_event(ctx, project, item, "fix", platform,
                                    *stall_escalation)
    else:
        _stall_ping(ctx, project, item, "fix", reasons)


def repo_wide_red(ctx, project, view):
    """True when a red PR's failure is not its own (mahler#1261): a project CI hold is
    active, or a check failing on the PR also fails on the base branch's latest run,
    in the same failing step when both steps are known (mahler#1593)."""
    led = ctx.led
    if ci_blockers.active(led, project):
        return True
    base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
    try:
        gh = ctx.gh(project)
        if not hasattr(gh, "base_checks"):
            return False
        required = _required_checks(ctx, project, base)
        return bool(shared_failures(gh, view.get("statusCheckRollup"),
                                    gh.base_checks(base), required))
    except (GHError, ValueError, TypeError, AttributeError) as exc:
        ctx.say(f"{project}: repo-wide CI check failed — {exc}")
        return False


def _failed_step(gh, url):
    """The failing step behind a check's detailsUrl; None when unknown."""
    if not url or not hasattr(gh, "failed_step"):
        return None
    try:
        step = gh.failed_step(url)
    except (GHError, ValueError, TypeError, KeyError):
        return None
    return step if isinstance(step, str) and step else None


def shared_failures(gh, rollup, other, required=None):
    """Checks failing in both rollups on the same job and step (mahler#1593).

    Steps are compared only when both are known (Actions jobs); a check whose
    step can't be read on either side matches by job name, as before."""
    mine = gh_module.failing_check_urls(rollup, required)
    theirs = gh_module.failing_check_urls(other, required)
    shared = []
    for name in mine:
        if name not in theirs:
            continue
        a, b = _failed_step(gh, mine[name]), _failed_step(gh, theirs[name])
        if a is None or b is None or a.casefold() == b.casefold():
            shared.append(name)
    return shared


def _record_ci_failed(ctx, project, n, pr, view):
    """Remember what a `ci_failed` park saw, so the item can be re-queued once
    if its failing check later passes on a newer base commit (mahler#1593)."""
    led = ctx.led
    base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
    base_sha = None
    try:
        gh = ctx.gh(project)
        required = _required_checks(ctx, project, base)
        if hasattr(gh, "branch_sha"):
            base_sha = gh.branch_sha(base)
    except (GHError, ValueError, TypeError, AttributeError, KeyError):
        required = set()
    checks = gh_module.failing_checks(view.get("statusCheckRollup"), required or None)
    led.set_kv(f"ci_failed:{project}#{n}", json.dumps({
        "pr": pr, "sha": view.get("headRefOid") or "", "base": base,
        "base_sha": base_sha if isinstance(base_sha, str) else None, "checks": checks,
        "changed_at": led.item(project, n)["state_changed_at"]}))


_PASSING = {"SUCCESS", "NEUTRAL", "SKIPPED"}


def requeue_ci_failed(ctx, project):
    """Re-queue an item parked with `ci_failed` once its failing checks pass on a
    newer base commit: the red was likely repo-wide (a dependency advisory, a
    broken base), and its dependents otherwise wait forever (mahler#1593).
    Fires at most once per failed PR head."""
    led = ctx.led
    if getattr(ctx, "dry_run", False):
        return 0
    seen, changed = {}, 0
    for item in led.items(project, ["failed"]):
        n = item["number"]
        try:
            rec = json.loads(led.get_kv(f"ci_failed:{project}#{n}") or "null")
        except ValueError:
            rec = None
        if not isinstance(rec, dict) or rec.get("changed_at") != item["state_changed_at"]:
            continue                        # failed for another reason since
        marker = f"ci_failed_auto_retried:{project}#{n}:{rec.get('sha') or ''}"
        if led.get_kv(marker):
            continue
        base = rec.get("base") or ctx.policy(project).get("base", "main")
        try:
            if base not in seen:
                gh = ctx.gh(project)
                seen[base] = (gh.branch_sha(base), gh.base_checks(base),
                              _required_checks(ctx, project, base))
            base_sha, rollup, required = seen[base]
        except (GHError, ValueError, TypeError, AttributeError, KeyError) as exc:
            ctx.say(f"{project}#{n}: base check lookup for ci_failed re-queue failed — {exc}")
            return changed
        if not isinstance(base_sha, str) or not base_sha or base_sha == rec.get("base_sha"):
            continue                        # no newer base evidence yet
        checks = rec.get("checks") or []
        if checks:
            states = {}
            for c in rollup or []:
                name = c.get("name") or c.get("context")
                states.setdefault(name, []).append(
                    (c.get("conclusion") or c.get("state") or c.get("status") or "").upper())
            green = all(states.get(name) and all(s in _PASSING for s in states[name])
                        for name in checks)
        else:
            green = checks_state(rollup, required=required or None) == "green"
        if not green:
            continue
        with led._tx():
            from .sync import resume_item       # sync imports ship
            led.set_kv(marker, iso(led.now()))
            led.set_kv(f"ci_failed:{project}#{n}", None)
            red = f"red:{project}#{n}:{rec.get('pr')}:{rec.get('sha') or ''}"
            for suffix in ("", ":before", ":charged"):   # count the head's next red afresh
                led.set_kv(f"{red}{suffix}", None)
            resume_item(led, project, n, why="CI check passed on base branch")
            led.event("ci_failed_requeued", project, n,
                      {"pr": rec.get("pr"), "sha": rec.get("sha"), "base_sha": base_sha})
        ctx.say(f"{project}#{n}: failing CI check now passes on {base} — re-queued once")
        changed += 1
    return changed


def hold_repo_wide(ctx, project, n, pr, key, reason):
    """Wait out repo-wide red CI with no charge: restore the item's attempt and
    escalation counters from the cycle's ``:before`` snapshot, and forget the cycle
    so it is re-evaluated (and charged only if still red) once the hold clears."""
    led = ctx.led
    before = _kv_json(led, f"{key}:before")
    if before:
        led.upsert_item(project, n, **{k: before[k] for k in ("attempts", "esc_tier", "esc_fails")
                                       if k in before})
    for suffix in ("", ":before", ":charged"):
        led.set_kv(f"{key}{suffix}", None)
    waits.hold(led, project, n, "ci_repo_wide", reason, resume="verifying", wake={"pr": pr})
    led.release(project, n, holder=CONDUCTOR)
    ctx.say(f"{project}#{n}: PR #{pr} — repo-wide red CI; waiting without charging an attempt")


def _record_fix_charge(led, project, n, cycle, before):
    """What launching this fix run charged, so a run that never got to work
    (a closed desktop gate, mahler#1172) can be refunded by finalize."""
    launched = led.last_run(project, n, roles=("fix",))
    if launched and before:
        led.set_kv(f"fix-charge:{launched['id']}", json.dumps({
            "cycle": cycle, "before": before,
            "after": {k: led.item(project, n)[k] for k in ("attempts", "esc_tier", "esc_fails")}}))


def _post_fix_push_comment(ctx, project, n, pr, repo_path, gh, run, old_head, new_head):
    """Post an explanation on the PR after pushing fix commits (DESIGN D18)."""
    led = ctx.led
    dedupe_key = f"fix-comment:{project}#{pr}:{old_head}:{new_head}"
    if led.get_kv(dedupe_key):
        return
    try:
        platform = row_get(run, "platform", "agent")
        run_id = row_get(run, "id")
        trigger = led.get_kv(f"fix-trigger:{run_id}")
        if not trigger:
            if led.get_kv(f"ci-fix:{run_id}"):
                trigger = "CI failure"
            elif led.get_kv(f"review:{project}#{n}"):
                trigger = "review findings"
            else:
                trigger = "CI or review failure"
        outcome = row_get(run, "outcome", "")
        if outcome.startswith("DONE "):
            summary = outcome[5:].strip()
        elif outcome == "DONE":
            summary = "completed fix"
        else:
            summary = outcome or "completed fix"

        files = []
        if hasattr(gh, "diff_files"):
            files = gh.diff_files(repo_path, old_head, new_head)
        if files:
            if len(files) <= 5:
                files_desc = ", ".join(f"`{f}`" for f in files)
            else:
                files_desc = f"{len(files)} files: {', '.join(f'`{f}`' for f in files[:5])}, ..."
        else:
            files_desc = "none"

        revert_cmd = f"git revert --no-edit {old_head}..{new_head}"
        body = (
            f"**Fix run** by **{platform}** (triggered by {trigger}):\n"
            f"- **Summary:** {summary}\n"
            f"- **Pushed commits:** `{old_head}..{new_head}` ({files_desc})\n"
            f"- **To undo:** `{revert_cmd}`\n"
            "- To stop further runs: comment `/mahler park` or `/mahler stop` on this PR."
        )
        body = redact.redact(body)
        gh.comment(pr, body)
        led.set_kv(dedupe_key, "1")
    except Exception as e:
        ctx.say(f"{project}#{n}: couldn't post fix-push comment on PR #{pr} — {e}")


def _open_pr(ctx, project, item, gh, pol, unconfirmed=False):
    led, n = ctx.led, item["number"]
    ref = item["branch"]
    if not ref:
        retry_or_fail(ctx, project, n, led.item(project, n), None, "nothing to ship")
        led.release(project, n, holder=CONDUCTOR)
        return
    base = pol.get("base", "main")
    branch = None
    existing_view = None
    if item["pr"]:
        try:
            existing_view = gh.pr_view(item["pr"])
            if existing_view["state"] == "MERGED":
                _shipped(ctx, project, n, item["pr"], item, existing_view, merged=False)
                return
            if existing_view.get("headRefName"):
                branch = existing_view["headRefName"]
        except (GHError, ValueError) as e:
            ctx.say(f"{project}#{n}: existing PR #{item['pr']} lookup failed — {e}")
            led.release(project, n, holder=CONDUCTOR)
            return

    if not branch:
        branch = f"mahler/{n}-{runner.slug(item['title'])}"

    try:
        old_head = existing_view.get("headRefOid") if existing_view else None
        sha = gh.push_branch(pol["path"], branch, ref)   # the branch, pushed if needed
        pr = gh.pr_for_head(branch)
        body_key = f"pr-body:{project}#{n}"
        body_section = led.get_kv(body_key) or ""
        manual = row_get(item, "manual_steps")
        if manual is not None:
            body_section = gh_module.merge_pr_body(
                body_section, "## Manual steps for the owner\n" + manual)
        created = False
        if pr is None:
            needs = needs_human_of(gh.issue_body(n))
            body = pr_body(n, item["summary"], needs, unconfirmed=unconfirmed)
            body = gh_module.merge_pr_body(body, body_section)
            pr = gh.pr_create(branch, base, item["title"],
                              body)
            created = True
            if body_section:
                led.set_kv(body_key, None)
        else:
            if body_section:
                current_body = (existing_view or gh.pr_view(pr)).get("body") or ""
                updated_body = gh_module.merge_pr_body(current_body, body_section)
                if updated_body != current_body:
                    gh.pr_edit_body(pr, updated_body)
                led.set_kv(body_key, None)
            if existing_view and old_head and sha and sha != old_head:
                last_run = led.last_run(project, n, roles=("build", "fix"))
                if (last_run and row_get(last_run, "role") == "fix"
                        and row_get(last_run, "outcome", "").startswith("DONE")):
                    _post_fix_push_comment(ctx, project, n, pr, pol["path"], gh, last_run, old_head, sha)
    except (GHError, ValueError) as e:
        if isinstance(e, GHError) and _missing_remote_ref(e, ref):
            led.set_kv(f"ship_snapshot:{project}#{n}", None)
            if (item["pr"] and existing_view and existing_view.get("state") == "OPEN"
                    and existing_view.get("headRefName")):
                led.upsert_item(project, n, branch=existing_view["headRefName"])
                led.event("snapshot_missing", project, n, {
                    "ref": ref, "pr": item["pr"], "recovery": "watch_open_pr"})
                ctx.say(f"{project}#{n}: saved ref `{ref}` is missing; continuing to watch "
                        f"open PR #{item['pr']}")
            else:
                reason = f"saved ref `{ref}` is missing — rebuilding from current base"
                led.set_state(project, n, "ready", reason, pr=None, branch=None)
                led.event("snapshot_missing", project, n, {
                    "ref": ref, "recovery": "rebuild_from_base"})
                ctx.ping(f"Rebuilding — {project} #{n}",
                         f"The saved branch `{ref}` is missing; a clean rebuild from current "
                         "base is queued.",
                         project, n, priority="low")
            led.release(project, n, holder=CONDUCTOR)
            return
        ctx.say(f"{project}#{n}: opening PR failed — {e}")
        led.release(project, n, holder=CONDUCTOR)
        return
    # Keep the durable rebuild fallback separately from the branch watched for
    # CI: a closed PR's head may be deleted before runner.prepare fetches/prunes.
    # Save it first so a crash cannot leave only the disposable PR head recorded.
    if ref.startswith("mahler/snapshot/"):
        led.set_kv(f"ship_snapshot:{project}#{n}", ref)
    led.upsert_item(project, n, pr=pr, branch=branch,
                    **({"attempts": 0, "esc_fails": 0} if item["pr"] != pr else {}))
    led.event("pr_opened", project, n, {"pr": pr, "branch": branch, "sha": sha})
    action = f"opened PR #{pr}" if created else f"adopted PR #{pr}"
    ctx.say(f"{project}#{n}: {action} from `{branch}` (base {base}) — verifying")


def pr_merged(view):
    """True only with proof the PR merged: a closed-unmerged PR also leaves
    'not OPEN' behind, and must not become UAT, release-note or scorecard
    evidence of a shipped change."""
    return view.get("state") == "MERGED" or bool(view.get("mergedAt"))


def record_uat_if_needed(ctx, project, n, pr, item, view):
    """Register every confirmed merge, preserving custom checks when supplied.

    Used by the conductor and by sync's recovery of externally merged PRs.
    A temporary write failure is retried by the closed-shipment evidence poll.
    """
    needs = needs_human_of(view.get("body"))
    if not pr_merged(view):
        return needs
    needs = needs or "- Verify the shipped change and record passing evidence."
    sha = (view.get("mergeCommit") or {}).get("oid") or ""
    try:
        ctx.led.add_uat(project, n, pr, sha, row_get(item, "title", ""), needs,
                        shipped_at=view.get("mergedAt"))
    except Exception as e:                  # noqa: BLE001 — a ship must not break
        ctx.say(f"{project}#{n}: couldn't record the UAT item — {e}")
    return needs


def record_release_item_if_needed(ctx, project, n, pr, item, view):
    """Snapshot shipped issue into the project's unreleased draft (DESIGN D31).
    Bookkeeping — a failure here never stops the ship."""
    if not pr_merged(view):
        return
    sha = (view.get("mergeCommit") or {}).get("oid") or view.get("headRefOid") or ""
    summary = row_get(item, "summary", "") or pr_summary_of(view.get("body")) or ""
    labels = row_get(item, "labels", "[]")
    title = row_get(item, "title", "")
    try:
        ctx.led.snapshot_release_item(
            project, n, pr=pr, title=title, summary=summary,
            merge_sha=sha, labels=labels, shipped_at=view.get("mergedAt") or iso(ctx.led.now()))
    except Exception as e:                  # noqa: BLE001 — a ship must not break
        ctx.say(f"{project}#{n}: couldn't snapshot release item — {e}")


def _cleanup_interactive_worktree(ctx, project, n, view):
    key = f"ship_worktree:{project}#{n}"
    branch_key = f"ship_worktree_branch:{project}#{n}"
    wt = ctx.led.get_kv(key)
    if wt:
        notice = runner.cleanup_interactive_worktree(
            ctx.policy(project)["path"], wt, ctx.led.get_kv(branch_key),
            view.get("headRefOid"))
        ctx.say(f"{project}#{n}: {notice}")
    ctx.led.set_kv(key, None)
    ctx.led.set_kv(branch_key, None)


def _shipped(ctx, project, n, pr, item, view, merged=True):
    """Close the loop: comment the summary plus the issue's 'Needs a human to
    check' list, ping, and mark the item shipped."""
    if not pr_merged(view):
        raise ValueError(f"PR #{pr} has not been confirmed merged")
    led = ctx.led
    _cleanup_interactive_worktree(ctx, project, n, view)
    how = "squash-merged" if merged else "merged"
    lines = [f"**Shipped** — PR #{pr} {how}.", "",
             item["summary"] or pr_summary_of(view.get("body")) or ""]
    screenshot_delivery.record_merge(ctx, project, n, pr, view)
    needs = record_uat_if_needed(ctx, project, n, pr, item, view)
    record_release_item_if_needed(ctx, project, n, pr, item, view)
    if needs:
        lines += ["", "## Needs a human to check", needs]
    try:
        ctx.gh(project).comment(n, "\n".join(lines))
    except GHError as e:
        ctx.say(f"{project}#{n}: couldn't post the shipped comment — {e}")
    ctx.ping(f"Shipped — {project} #{n}", item["title"], project, n, tags="rocket")
    parent = led.get_kv(f"parent-ship:{project}#{n}") == str(pr)
    led.set_state(project, n, "parent" if parent else "shipped", f"shipped via PR #{pr}")
    led.set_kv(f"rebuild-context:{project}#{n}", "")
    ci_blockers.active(led, project)
    maintenance = config.maintenance_policy(ctx.cfg, project)
    passes = maintenance["passes"] if maintenance["enabled"] else ()
    led.event("shipped", project, n, {"pr": pr, "merged": pr_merged(view)}, passes=passes)
    # Platform-audit pass (mahler#206) is not one of the eight D20 passes and
    # isn't per-project opt-in, so it isn't in `passes` above — it anchors on
    # its own configured project's throughput instead.
    audit_pol = config.platform_audit_policy(ctx.cfg)
    if audit_pol["enabled"] and project == audit_pol["project"]:
        led.increment_maintenance_merged(project, config.PLATFORM_AUDIT_PASS)
    practices_pol = config.practices_audit_policy(ctx.cfg)
    if practices_pol["enabled"] and project == practices_pol["project"]:
        led.increment_maintenance_merged(project, config.PRACTICES_AUDIT_PASS)
    led.release(project, n, holder=CONDUCTOR)
    from . import post_merge
    post_merge.register(ctx, project, n, view)
    if not parent:
        mirror_shipped(ctx, project, led.item(project, n))


def mirror_shipped(ctx, project, item):
    """Close and label a shipment, retryable even after it leaves the open poll."""
    n = item["number"]
    try:
        gh = ctx.gh(project)
        if gh.issue_state(n) != "CLOSED":
            gh.close_issue(n)
        # Closure is confirmed independently of the label write, so a later
        # owner reopen is still adverse evidence if the label write fails.
        ctx.led.set_kv(f"shipped_closed:{project}:{n}", "1")
        current = gh.issue_labels(n)
        gh.set_state_label(n, "shipped", current)
        ctx.led.upsert_item(project, n, mirror="mahler:shipped")
        ctx._labels.pop((project, n), None)
    except GHError as e:
        ctx.say(f"{project}#{n}: shipped label update failed — {e}")
