"""Dependency-vetting gate (split out of ship.py, mahler#1911).

Vets a PR's changed dependencies before merge, records the evidence, and holds
the PR in a bounded dependency_vetting wait when the gate blocks it.
ship.py re-exports these names, so callers and tests keep using ship.*.
"""

import json
import re

from . import dependency_vetting, waits, runner
from .gh import GHError
from .ledger import CONDUCTOR


def _ship():
    """ship.py, looked up at call time: no import cycle, and patch.object(ship, ...)
    in tests still reaches the helpers this module borrows from it."""
    from . import ship
    return ship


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
    detail, eligible_at = _unpack_vet_gate(_ship()._vet_gate(ctx, project, item, pr, gh, view))
    if detail is None:
        return True
    if is_fixable_block(detail, eligible_at):
        # Time cannot clear an advisory: only a code change can (mahler#1979).
        # Start a fix run under the normal attempt budget instead of waiting.
        waits.clear(ctx.led, project, item["number"])
        ctx.say(f"{project}#{item['number']}: PR #{pr} — {detail}; starting a fix run")
        hint = getattr(detail, "fix_hint", None)
        action = (f"{hint} Update the lockfile and verify the resulting dependency graph."
                  if hint else
                  "Bump the affected dependency to a patched version (or replace it) and update the lockfile; "
                  "resolve any merge conflicts with the base branch.")
        _ship()._review_triggered_fix(
            ctx, project, item, pr, view,
            f"Dependency vetting blocked this PR: {detail}. {action}")
        return False
    _hold_dependency_vetting(ctx, project, item, pr, gh, view, detail, eligible_at=eligible_at)
    return False


def is_fixable_block(detail, eligible_at=None):
    """A gate block only a code change clears: a high/critical advisory with no age
    clock. Age waits, unsupported lockfiles and transient lookup errors are excluded."""
    text = str(detail or "")
    return (bool(text) and ((eligible_at and getattr(detail, "fix_hint", None))
                            or (not eligible_at and "high/critical advisory" in text.lower()))
            and not _UNSUPPORTED_LOCKFILE.search(text)
            and not dependency_vetting.is_transient_error(detail))


def _vet_gate(ctx, project, item, pr, gh, view):
    """Run the dependency-vetting gate: (None, None) when it passes (evidence recorded),
    else (detail, eligible_at). Never parks or holds, so waits can re-run it."""
    n = item["number"]
    sha = view.get("headRefOid") or ""
    evidence_key = f"dependency-vetting-evidence:{project}#{n}:{pr}:{sha}"
    try:
        runner.clone_preflight(ctx, project)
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
        fix_pins = getattr(vet_result, "fix_pins", {})
    except (GHError, runner.ClonePreflightError, dependency_vetting.VettingError, KeyError, ValueError) as exc:
        ctx.say(f"{project}#{n}: PR #{pr} — dependency vetting failed; merge held: {exc}")
        return dependency_vetting.VettingDetail(
            str(exc), transient=dependency_vetting.is_transient_error(exc)), None
    for finding in findings:
        ctx.say(f"{project}#{n}: PR #{pr} — {finding.report()}")
    if blocked:
        ctx.say(f"{project}#{n}: PR #{pr} — dependency vetting blocked merge: {blocked}")
        hint = ("Pin " + ", ".join(f"{name}@{version}" for name, version in sorted(fix_pins.items()))
                + " using pnpm/npm overrides." if fix_pins else None)
        return dependency_vetting.VettingDetail(str(blocked), fix_hint=hint), eligible_at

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
        if kind == "gate" and not dependency_vetting.is_transient_error(detail):
            wake["fixable_checked_sha"] = sha
            wake["fixable_check_version"] = waits.FIXABLE_CHECK_VERSION
    if kind == "evidence":
        wake["evidence"] = waits.vetting_evidence(led, project, n, pr, sha)
    waits.hold(led, project, n, "dependency_vetting", reason, resume="verifying",
               wake=wake, since=since, checks=checks,
               transient=dependency_vetting.is_transient_error(detail))
    waits.save_vetting_carry(led, project, n, pr, kind, since, checks)
    led.release(project, n, holder=CONDUCTOR)
