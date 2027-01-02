import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import tests
from tests.skill_archive import install_skill

SCRIPT = (Path(__file__).resolve().parent.parent / ".claude" / "skills"
          / "file-mahler-issue" / "scripts" / "file_mahler_issue.py")
spec = importlib.util.spec_from_file_location("file_mahler_issue", SCRIPT)
fmi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fmi)

STUB = '''#!/usr/bin/env python3
import json, os, sys
d = os.environ["STUB_DIR"]
cfg = json.load(open(d + "/stub.json"))
args = sys.argv[1:]
with open(d + "/calls.jsonl", "a") as f:
    f.write(json.dumps({"tool": os.path.basename(sys.argv[0]), "args": args,
        "env": {k: os.environ.get(k) for k in ("GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN")}}) + "\\n")
if os.path.basename(sys.argv[0]) == "mahler":
    print("https://github.com/o/r/issues/77"); sys.exit(0)
if args[:2] == ["repo", "view"]:
    if cfg.get("no_access") or (cfg.get("remote_only") and not os.environ["HOME"].endswith("/remote")):
        print("not found", file=sys.stderr); sys.exit(1)
    print(json.dumps({"nameWithOwner": args[2], "isPrivate": cfg.get("private", True),
                      "viewerPermission": "WRITE"}))
elif args[:2] == ["label", "list"]:
    print(json.dumps([{"name": n} for n in cfg["labels"]]))
elif args[:2] == ["issue", "list"]:
    print(json.dumps(cfg.get("issues", [])))
elif args[:2] == ["issue", "create"]:
    if cfg.get("create_lands_but_fails"):
        cfg["issues"] = cfg.get("issues", []) + [{"number": 5, "title": args[args.index("--title") + 1],
            "state": "OPEN", "url": "https://github.com/o/r/issues/5", "closedAt": None}]
        cfg["create_lands_but_fails"] = False
        json.dump(cfg, open(d + "/stub.json", "w"))
        print("network error", file=sys.stderr); sys.exit(1)
    print("https://github.com/o/r/issues/9")
'''

BODY = "## Problem\nIt breaks.\n\n## Done when\n- [ ] it works\n\n## What is already known\nNothing.\n"

CONFIG = """
[accounts.work.env]
GH_CONFIG_DIR = "/tmp/work-gh"
[projects.workproj]
repo = "org/work"
account = "work"
scope = "label"
scope_label = "area:work"
[projects.persproj]
repo = "me/pers"
[projects.noscope]
repo = "me/noscope"
gh_account = "work"
"""


class FileIssueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.tmp / "config.toml").write_text(CONFIG)
        (self.tmp / "body.md").write_text(BODY)
        self.set_stub()
        self.env = {"PATH": f"{self.bin}:/usr/bin:/bin", "STUB_DIR": str(self.tmp),
                    "GH_TOKEN": "personal-token", "HOME": str(self.tmp)}
        p = mock.patch.dict(os.environ, self.env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.install("gh")

    def install(self, name):
        f = self.bin / name
        f.write_text(STUB)
        f.chmod(f.stat().st_mode | stat.S_IEXEC)

    def set_stub(self, **kw):
        kw.setdefault("labels", ["area:work", "type:goal", "size:m", "mahler"])
        (self.tmp / "stub.json").write_text(json.dumps(kw))

    def calls(self):
        p = self.tmp / "calls.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def file(self, project="workproj", title="Fix the widget", *extra):
        argv = ["--project", project, "--title", title, "--body-file", str(self.tmp / "body.md"),
                "--config", str(self.tmp / "config.toml"),
                "--state-file", str(self.tmp / "state.json"), *extra]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = fmi.main(argv)
        return code, out.getvalue(), err.getvalue()

    def creates(self, tool="gh"):
        return [c for c in self.calls() if c["tool"] == tool
                and (c["args"][:2] == ["issue", "create"] or c["args"][:1] == ["add"])]

    def test_work_project_uses_work_identity(self):
        code, out, _ = self.file()
        self.assertEqual(code, 0)
        self.assertIn("issues/9", out)
        for c in self.calls():
            self.assertEqual(c["env"]["GH_CONFIG_DIR"], "/tmp/work-gh")
            self.assertIsNone(c["env"]["GH_TOKEN"])  # personal token not leaked
        create = self.creates()[0]["args"]
        self.assertIn("area:work", create)
        self.assertIn("org/work", create)

    def test_personal_project_drops_work_identity(self):
        os.environ["GH_CONFIG_DIR"] = "/tmp/other"
        code, out, _ = self.file("persproj")
        self.assertEqual(code, 0)
        for c in self.calls():
            self.assertIsNone(c["env"]["GH_CONFIG_DIR"])
            self.assertIsNone(c["env"]["GH_TOKEN"])
        self.assertNotIn("area:work", self.creates()[0]["args"])

    def test_gh_account_override_selects_work(self):
        self.file("noscope")
        self.assertEqual(self.calls()[0]["env"]["GH_CONFIG_DIR"], "/tmp/work-gh")

    def test_missing_label_fails_before_create(self):
        self.set_stub(labels=[])
        code, _, err = self.file()
        self.assertEqual(code, 1)
        self.assertIn("area:work", err)
        self.assertEqual(self.creates(), [])

    def test_reserved_and_size_type_labels_refused(self):
        for lab in ("mahler:ready", "size:s", "type:bug"):
            code, _, _ = self.file("workproj", "t", "--label", lab)
            self.assertEqual(code, 1, lab)
        self.assertEqual(self.creates(), [])
        code, _, _ = self.file("workproj", "Goal thing", "--label", "type:goal")
        self.assertEqual(code, 0)

    def test_duplicate_open_and_recent_closed(self):
        self.set_stub(labels=["area:work"], issues=[
            {"number": 1, "title": "Fix the widget", "state": "OPEN", "url": "u1", "closedAt": None},
            {"number": 2, "title": "Fix the widget bug", "state": "CLOSED", "url": "u2",
             "closedAt": "2999-01-01T00:00:00Z"},
            {"number": 3, "title": "Fix the widget", "state": "CLOSED", "url": "u3",
             "closedAt": "2001-01-01T00:00:00Z"}])
        code, _, err = self.file()
        self.assertEqual(code, 2)
        self.assertIn("#1", err)
        self.assertIn("#2", err)
        self.assertNotIn("#3", err)
        self.assertEqual(self.creates(), [])
        code, _, _ = self.file("workproj", "Fix the widget", "--allow-duplicate")
        self.assertEqual(code, 0)

    def test_unknown_project_files_nothing(self):
        code, _, err = self.file("nope")
        self.assertEqual(code, 1)
        self.assertIn("unknown project", err)
        self.assertEqual(self.calls(), [])

    def test_no_access_files_nothing(self):
        self.set_stub(no_access=True)
        code, _, err = self.file()
        self.assertEqual(code, 1)
        self.assertIn("cannot access", err)
        self.assertEqual(self.creates(), [])

    def test_bad_body_refused(self):
        (self.tmp / "body.md").write_text("just text")
        code, _, err = self.file()
        self.assertEqual(code, 1)
        self.assertIn("Done when", err)

    def test_public_repo_warns_and_blocks_private_details(self):
        self.set_stub(labels=["area:work"], private=False)
        (self.tmp / "body.md").write_text(BODY + "\nHost 192.168.1.20 and /Users/bob/x\n")
        code, _, err = self.file()
        self.assertEqual(code, 3)
        self.assertIn("PUBLIC", err)
        self.assertIn("192.168.1.20", err)
        self.assertEqual(self.creates(), [])
        code, _, _ = self.file("workproj", "Fix the widget", "--acknowledge-public")
        self.assertEqual(code, 0)

    def test_public_names_and_street_addresses_require_review(self):
        self.set_stub(private=False)
        for detail in ("Discussed this with Alice Smith.",
                       "Send it to 123 Main Street, Springfield, IL 62704."):
            with self.subTest(detail=detail):
                (self.tmp / "body.md").write_text(BODY + detail)
                code, _, _ = self.file()
                self.assertEqual(code, 3)
                self.assertEqual(self.creates(), [])

    def remote_setup(self, *, no_access=False):
        (self.bin / "python3").symlink_to(sys.executable)
        remote = self.tmp / "remote"
        (remote / ".mahler").mkdir(parents=True)
        (remote / ".mahler/config.toml").write_text(
            CONFIG.replace("/tmp/work-gh", "~/.config/gh-work"))
        (self.tmp / "config.toml").unlink()
        self.install("mahler")
        # SSH executes in a different home, with only the remote work login.
        ssh = self.bin / "ssh"
        ssh.write_text("#!/usr/bin/env python3\n"
                       "import os, subprocess, sys\n"
                       "env = dict(os.environ)\n"
                       "env['HOME'] = env['STUB_DIR'] + '/remote'\n"
                       "sys.exit(subprocess.run(sys.argv[2], shell=True, env=env).returncode)\n")
        ssh.chmod(0o755)
        self.set_stub(remote_only=True, no_access=no_access)
        return remote

    def test_ssh_config_uses_remote_work_identity_for_checks_and_filing(self):
        remote = self.remote_setup()
        code, out, err = self.file("workproj", "Fix the widget", "--ssh-host", "test-host")
        self.assertEqual(code, 0, err)
        self.assertIn("issues/77", out)
        self.assertEqual(len(self.creates("mahler")), 1)
        self.assertEqual(self.creates(), [])
        for call in self.calls():
            self.assertEqual(call["env"]["GH_CONFIG_DIR"], str(remote / ".config/gh-work"))
            self.assertIsNone(call["env"]["GH_TOKEN"])

    def test_ssh_without_mahler_uses_remote_gh_and_retry_state(self):
        self.remote_setup()
        (self.bin / "mahler").unlink()
        self.set_stub(remote_only=True, create_lands_but_fails=True)
        code, _, _ = self.file("workproj", "Fix the widget", "--ssh-host", "test-host")
        self.assertEqual(code, 1)
        code, out, err = self.file("workproj", "Fix the widget", "--ssh-host", "test-host")
        self.assertEqual(code, 0, err)
        self.assertIn("issues/5", out)
        self.assertEqual(len(self.creates()), 1)

    def test_ssh_denied_identity_never_falls_back_to_local_account(self):
        self.remote_setup(no_access=True)
        code, _, err = self.file("workproj", "Fix the widget", "--ssh-host", "test-host")
        self.assertEqual(code, 1)
        self.assertIn("cannot access", err)
        self.assertEqual(self.creates(), [])
        self.assertEqual(self.creates("mahler"), [])
        self.assertTrue(self.calls())
        for call in self.calls():
            self.assertEqual(call["env"]["GH_CONFIG_DIR"],
                             str(self.tmp / "remote/.config/gh-work"))

    def test_public_repo_clean_text_files(self):
        self.set_stub(labels=["area:work"], private=False)
        code, _, err = self.file()
        self.assertEqual(code, 0)
        self.assertIn("PUBLIC", err)

    def test_public_scan_detects_credentials_and_hosts(self):
        kinds = {k for k, _ in fmi.scan_public(
            "ghp_" + "a" * 30 + " box.local 100.101.2.3 me@example.com")}
        self.assertTrue({"credential", "private host", "private address",
                         "personal contact"} <= kinds)

    def test_uses_mahler_cli_when_available(self):
        self.install("mahler")
        code, out, _ = self.file("workproj", "Fix", "--label", "type:goal")
        self.assertEqual(code, 0)
        self.assertIn("issues/77", out)
        add = self.creates("mahler")[0]["args"]
        self.assertEqual(add[:3], ["add", "workproj", "Fix"])
        self.assertEqual(self.creates("gh"), [])

    def install_config_reading_mahler(self):
        self.install("mahler")
        script = self.bin / "mahler"
        script.write_text("""#!""" + sys.executable + """
import json, os, sys, tomllib
from pathlib import Path
home = Path(os.environ.get("MAHLER_HOME", Path.home() / ".mahler"))
with (home / "config.toml").open("rb") as stream:
    cfg = tomllib.load(stream)
pol = cfg["projects"][sys.argv[2]]
account = pol.get("account", "personal")
record = {"repo": pol["repo"], "account": account,
          "scope_label": pol.get("scope_label"),
          "identity": cfg.get("accounts", {}).get(account, {}).get("env", {})}
Path(os.environ["STUB_DIR"], "filed.json").write_text(json.dumps(record))
print("https://github.com/" + pol["repo"] + "/issues/77")
""")

    def test_local_mahler_uses_selected_config_not_default_identity(self):
        self.install_config_reading_mahler()
        default = self.tmp / ".mahler"
        default.mkdir()
        conflicting = CONFIG.replace('org/work', 'me/other').replace(
            'account = "work"', 'account = "personal"').replace(
            'area:work', 'area:other')
        (default / "config.toml").write_text(conflicting)
        # The selected filename need not be config.toml.
        selected = self.tmp / "selected.toml"
        selected.write_text(CONFIG)
        code, out, err = self.file("workproj", "Fix", "--config", str(selected))
        self.assertEqual(code, 0, err)
        filed = json.loads((self.tmp / "filed.json").read_text())
        self.assertEqual(filed["repo"], "org/work")
        self.assertEqual(filed["account"], "work")
        self.assertEqual(filed["scope_label"], "area:work")
        self.assertEqual(filed["identity"], {"GH_CONFIG_DIR": "/tmp/work-gh"})
        self.assertIn("https://github.com/org/work/issues/77", out)
        self.assertEqual((default / "config.toml").read_text(), conflicting)

    def test_selected_identity_denied_does_not_use_accessible_default(self):
        self.install_config_reading_mahler()
        default = self.tmp / ".mahler"
        default.mkdir()
        (default / "config.toml").write_text(CONFIG.replace(
            'account = "work"', 'account = "personal"'))
        self.set_stub(no_access=True)
        code, _, _ = self.file()
        self.assertEqual(code, 1)
        self.assertFalse((self.tmp / "filed.json").exists())
        self.assertEqual(self.creates(), [])
        self.assertEqual(self.calls()[0]["env"]["GH_CONFIG_DIR"], "/tmp/work-gh")

    def test_retry_after_partial_failure_creates_no_second_issue(self):
        self.set_stub(labels=["area:work"], create_lands_but_fails=True)
        code, _, err = self.file()
        self.assertEqual(code, 1)
        self.assertIn("will not create a second", err)
        code, out, _ = self.file()
        self.assertEqual(code, 0)
        self.assertIn("issues/5", out)
        self.assertEqual(len(self.creates()), 1)

    def test_retry_after_success_returns_same_url(self):
        self.file()
        code, out, _ = self.file()
        self.assertEqual(code, 0)
        self.assertIn("issues/9", out)
        self.assertEqual(len(self.creates()), 1)


class InstalledFileIssueSkillTest(unittest.TestCase):
    def test_readme_install_command_installs_and_runs_script(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)

        skill_dir = install_skill("file-mahler-issue", home)

        installed_files = {
            path.relative_to(skill_dir).as_posix()
            for path in skill_dir.rglob("*") if path.is_file()
        }
        self.assertEqual(installed_files, {
            "SKILL.md",
            "scripts/file_mahler_issue.py",
        })

        script = skill_dir / "scripts" / "file_mahler_issue.py"
        result = subprocess.run(
            [sys.executable, str(script), "--help"],
            cwd=home,
            env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--check-only", result.stdout)


if __name__ == "__main__":
    unittest.main()
