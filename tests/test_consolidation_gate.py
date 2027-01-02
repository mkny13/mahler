import os
import re
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SK = ".agents/skills"
SNAP = ".agents/skills-archive/_snapshots"
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "ci.yml")
PROJECT = os.path.join(ROOT, ".mahler", "project.toml")


def git(repo, *a):
    subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True)


def put(repo, rel, data):
    p = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write(data)


def gate(repo, base, head):
    return subprocess.run([sys.executable, "-m", "mahler.consolidation_gate", "--repo", repo,
                           "--base", base, "--head", head], cwd=ROOT,
                          capture_output=True, text=True)


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.r = self.tmp.name
        git(self.r, "init", "-q")
        git(self.r, "config", "user.email", "t@t")
        git(self.r, "config", "user.name", "t")
        put(self.r, f"{SK}/lesson-a/SKILL.md", "old\n")
        self.commit("base")
        self.base = self.rev()

    def commit(self, m):
        git(self.r, "add", "-A")
        git(self.r, "commit", "-q", "-m", m)

    def add_lesson(self, name, content):
        put(self.r, f"{SK}/{name}/SKILL.md", content)
        self.commit(f"add {name}")
        self.base = self.rev()

    def rev(self):
        return subprocess.run(["git", "-C", self.r, "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()

    def test_rewrite_without_snapshot_fails(self):
        put(self.r, f"{SK}/lesson-a/SKILL.md", "new\n")
        self.commit("edit")
        result = gate(self.r, self.base, self.rev())
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_rewrite_with_snapshot_passes(self):
        put(self.r, f"{SK}/lesson-a/SKILL.md", "new\n")
        put(self.r, f"{SNAP}/t1/lesson-a/SKILL.md", "old\n")
        self.commit("edit")
        result = gate(self.r, self.base, self.rev())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_snapshot_missing_affected_lesson_fails(self):
        self.add_lesson("lesson-b", "old-b\n")
        put(self.r, f"{SK}/lesson-a/SKILL.md", "new-a\n")
        put(self.r, f"{SK}/lesson-b/SKILL.md", "new-b\n")
        put(self.r, f"{SNAP}/t1/lesson-a/SKILL.md", "old\n")
        self.commit("edit both with partial snapshot")
        result = gate(self.r, self.base, self.rev())
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_non_verbatim_snapshot_fails(self):
        put(self.r, f"{SK}/lesson-a/SKILL.md", "new\n")
        put(self.r, f"{SNAP}/t1/lesson-a/SKILL.md", "not old\n")
        self.commit("edit with incorrect snapshot")
        result = gate(self.r, self.base, self.rev())
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_affected_lessons_split_across_timestamps_fail(self):
        self.add_lesson("lesson-b", "old-b\n")
        put(self.r, f"{SK}/lesson-a/SKILL.md", "new-a\n")
        put(self.r, f"{SK}/lesson-b/SKILL.md", "new-b\n")
        put(self.r, f"{SNAP}/t1/lesson-a/SKILL.md", "old\n")
        put(self.r, f"{SNAP}/t2/lesson-b/SKILL.md", "old-b\n")
        self.commit("split snapshots")
        result = gate(self.r, self.base, self.rev())
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_unchanged_historical_snapshot_does_not_pass(self):
        put(self.r, f"{SNAP}/old/lesson-a/SKILL.md", "old\n")
        self.commit("add historical snapshot")
        self.base = self.rev()
        put(self.r, f"{SK}/lesson-a/SKILL.md", "new\n")
        self.commit("edit without new snapshot")
        result = gate(self.r, self.base, self.rev())
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_delete_without_snapshot_fails(self):
        git(self.r, "rm", "-rq", f"{SK}/lesson-a")
        self.commit("rm")
        result = gate(self.r, self.base, self.rev())
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_intact_archive_passes(self):
        git(self.r, "mv", f"{SK}/lesson-a", ".agents/lesson-a-tmp")
        os.makedirs(os.path.join(self.r, ".agents/skills-archive"))
        git(self.r, "mv", ".agents/lesson-a-tmp", ".agents/skills-archive/lesson-a")
        self.commit("archive")
        result = gate(self.r, self.base, self.rev())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_change_passes(self):
        result = gate(self.r, self.base, self.base)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_new_lesson_passes(self):
        put(self.r, f"{SK}/lesson-b/SKILL.md", "new lesson\n")
        self.commit("add lesson")
        result = gate(self.r, self.base, self.rev())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_changed_archive_requires_snapshot(self):
        archive = ".agents/skills-archive/lesson-a/SKILL.md"
        git(self.r, "rm", "-rq", f"{SK}/lesson-a")
        put(self.r, archive, "altered archive\n")
        self.commit("archive with changed bytes")
        result = gate(self.r, self.base, self.rev())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("snapshot", result.stderr)

    def test_untracked_snapshot_cannot_supply_evidence(self):
        put(self.r, f"{SK}/lesson-a/SKILL.md", "new\n")
        self.commit("rewrite without snapshot")
        head = self.rev()
        put(self.r, f"{SNAP}/t1/lesson-a/SKILL.md", "old\n")
        result = gate(self.r, self.base, head)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("snapshot", result.stderr)

    def test_dirty_snapshot_cannot_supply_evidence(self):
        snapshot = f"{SNAP}/t1/lesson-a/SKILL.md"
        put(self.r, f"{SK}/lesson-a/SKILL.md", "new\n")
        put(self.r, snapshot, "incorrect committed bytes\n")
        self.commit("rewrite with invalid snapshot")
        head = self.rev()
        put(self.r, snapshot, "old\n")
        result = gate(self.r, self.base, head)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("snapshot", result.stderr)

    def test_committed_symlink_snapshot_cannot_supply_evidence(self):
        put(self.r, f"{SK}/lesson-a/SKILL.md", "new\n")
        put(self.r, "evidence/SKILL.md", "old\n")
        snapshot = os.path.join(self.r, SNAP, "t1/lesson-a/SKILL.md")
        os.makedirs(os.path.dirname(snapshot))
        target = os.path.relpath(os.path.join(self.r, "evidence/SKILL.md"),
                                 os.path.dirname(snapshot))
        os.symlink(target, snapshot)
        self.commit("rewrite with linked snapshot")
        mode = subprocess.run(
            ["git", "-C", self.r, "ls-tree", "HEAD", "--", snapshot],
            capture_output=True, text=True, check=True,
        ).stdout.split()[0]
        self.assertEqual(mode, "120000")
        result = gate(self.r, self.base, self.rev())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("snapshot", result.stderr)

    def test_bad_ref_fails_closed(self):
        result = gate(self.r, "nonexistent", self.base)
        self.assertEqual(result.returncode, 2, result.stderr)

    def test_initial_push_empty_tree_baseline_runs_gate(self):
        empty_tree = subprocess.run(
            ["git", "-C", self.r, "hash-object", "-t", "tree", "/dev/null"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        result = gate(self.r, empty_tree, self.base)
        self.assertEqual(result.returncode, 0, result.stderr)


class WorkflowContractTest(unittest.TestCase):
    def test_parallel_jobs_and_required_result(self):
        with open(WORKFLOW, encoding="utf-8") as fh:
            workflow = fh.read()
        jobs = dict(re.findall(
            r"(?ms)^  ([A-Za-z0-9_-]+):\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)",
            workflow.split("jobs:\n", 1)[1],
        ))
        commands = {
            "checks": ("python -m mahler.repo_guard",
                       "/bin/sh scripts/verify_sdk_runner.sh",
                       "python scripts/bench_console.py --synthetic", "google-chrome --version"),
            "unittest": ("python -m unittest discover -s tests -v",),
            "self-update-gate": ('python3 -m unittest discover -s "$PWD/tests"',),
            "random": ("python tests/run_random.py",),
            "strict": ("python -X dev tests/run_strict.py",),
            "macos-launchers": ("python3 -m unittest discover -s tests -p 'test_launcher*.py' -v",),
        }
        for name, expected in commands.items():
            with self.subTest(job=name):
                self.assertIn(name, jobs)
                job = jobs[name]
                self.assertNotRegex(job, r"(?m)^    (needs|if):")
                runner = "macos-latest" if name == "macos-launchers" else "ubuntu-latest"
                self.assertIn(f"runs-on: {runner}", job)
                self.assertIn("uses: actions/checkout@v7", job)
                self.assertIn("fetch-depth: 0", job)
                self.assertIn("uses: actions/setup-python@v7", job)
                self.assertIn('python-version: "3.14"', job)
                for command in expected:
                    if name == "macos-launchers":
                        self.assertIn(command, job)
                    else:
                        self.assertIn("run: " + command, job)

        test = jobs["test"]
        needs = re.search(r"(?m)^    needs: \[([^]]+)\]$", test)
        self.assertIsNotNone(needs)
        self.assertEqual({name.strip() for name in needs.group(1).split(",")}, set(commands))
        self.assertRegex(test, r"(?m)^    if: always\(\)$")
        mappings = dict(re.findall(
            r"(?m)^          ([A-Z_]+): \$\{\{ needs\.([a-z-]+)\.result \}\}$", test,
        ))
        self.assertEqual(set(mappings.values()), set(commands))
        script = re.search(r"(?ms)^        run: \|\n((?:^          .*\n)+)", test)
        self.assertIsNotNone(script)
        script = textwrap.dedent(script.group(1))
        env = os.environ.copy()
        env.update({variable: "success" for variable in mappings})
        result = subprocess.run(["/bin/sh", "-e", "-c", script], env=env, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for variable in mappings:
            for value in ("failure", "cancelled", "skipped", ""):
                with self.subTest(job=mappings[variable], result=value):
                    failed_env = dict(env, **{variable: value})
                    result = subprocess.run(
                        ["/bin/sh", "-e", "-c", script], env=failed_env, capture_output=True,
                    )
                    self.assertNotEqual(result.returncode, 0)

    def test_synthetic_benchmark_cannot_be_skipped_or_suppressed(self):
        with open(WORKFLOW, encoding="utf-8") as fh:
            workflow = fh.read()
        job = re.search(r"(?ms)^  checks:\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)", workflow)
        self.assertIsNotNone(job)
        self.assertNotIn("continue-on-error", job.group(1))
        steps = re.split(r"(?m)^(?=      - )", re.sub(r"(?m)^ *#.*\n", "", job.group(1)))
        bench = [step for step in steps if "bench_console.py" in step]
        self.assertEqual(
            [step.strip() for step in bench],
            ["- run: python scripts/bench_console.py --synthetic"],
        )

    def test_full_verify_command_chains_synthetic_benchmark(self):
        with open(PROJECT, "rb") as fh:
            full = tomllib.load(fh)["verify"]["full"]
        self.assertNotRegex(full, r"\|\||;")
        self.assertIn("python3 scripts/bench_console.py --synthetic",
                      [command.strip() for command in full.split("&&")])

    def test_macos_launcher_step_rejects_skips_and_test_failures(self):
        with open(WORKFLOW, encoding="utf-8") as fh:
            workflow = fh.read()
        job = re.search(r"(?ms)^  macos-launchers:\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)", workflow)
        self.assertIsNotNone(job)
        step = re.search(
            r"(?ms)^        shell: bash\n        run: \|\n((?:^          .*\n)+)",
            job.group(1),
        )
        self.assertIsNotNone(step)
        script = textwrap.dedent(step.group(1))
        with tempfile.TemporaryDirectory() as tmp:
            python = os.path.join(tmp, "python3")
            with open(python, "w", encoding="utf-8") as fh:
                fh.write('#!/bin/sh\nprintf "%s\\n" "$TEST_OUTPUT"\nexit "$TEST_EXIT"\n')
            os.chmod(python, 0o755)
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], RUNNER_TEMP=tmp)
            for output, exit_code, succeeds in (
                ("test_launcher ... ok\nOK", "0", True),
                ("test_launcher ... skipped 'missing tool'\nOK (skipped=1)", "0", False),
                ("test_launcher ... skipped 'missing tool'", "0", False),
                ("OK (skipped=1)", "0", False),
                ("test_launcher ... FAIL", "1", False),
            ):
                with self.subTest(output=output):
                    result = subprocess.run(
                        ["/bin/bash", "-eo", "pipefail", "-c", script],
                        env=dict(env, TEST_OUTPUT=output, TEST_EXIT=exit_code),
                        capture_output=True,
                    )
                    self.assertEqual(result.returncode == 0, succeeds, result.stderr)

    def test_gate_is_in_checks_job_with_explicit_event_refs(self):
        with open(WORKFLOW, encoding="utf-8") as fh:
            workflow = fh.read()
        self.assertRegex(
            workflow,
            r"(?ms)^on:\n  pull_request:\n  merge_group:\n  push:\n    branches: \[main\]\n",
        )
        checks_job = re.search(r"(?ms)^  checks:\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)", workflow)
        self.assertIsNotNone(checks_job)
        job = checks_job.group(1)
        self.assertIn("fetch-depth: 0", job)
        gate_step = re.search(r"(?ms)^      - name: Lesson consolidation gate\n(.*?)(?=^      - |\Z)", job)
        self.assertIsNotNone(gate_step)
        gate = gate_step.group(1)
        self.assertRegex(
            gate,
            r"(?m)^        env:\n"
            r"          BASE_SHA: \$\{\{ github\.event\.pull_request\.base\.sha \|\| "
            r"github\.event\.merge_group\.base_sha \|\| github\.event\.before \}\}\n"
            r"          HEAD_SHA: \$\{\{ github\.event\.pull_request\.head\.sha \|\| "
            r"github\.event\.merge_group\.head_sha \|\| github\.event\.after \}\}$",
        )
        self.assertRegex(
            gate,
            r"(?ms)^        run: \|\n"
            r"          if echo \"\$BASE_SHA\" \| grep -qE '\^0\+\$'; then\n"
            r"            BASE_SHA=\"\$\(git hash-object -t tree /dev/null\)\"\n"
            r"          fi\n"
            r"          python -m mahler\.consolidation_gate --base \"\$BASE_SHA\" "
            r"--head \"\$HEAD_SHA\"$",
        )
        self.assertIn("python -m mahler.consolidation_gate --base \"$BASE_SHA\" --head \"$HEAD_SHA\"", gate)
        for event_ref in (
            "github.event.pull_request.base.sha",
            "github.event.merge_group.base_sha",
            "github.event.before",
            "github.event.pull_request.head.sha",
            "github.event.merge_group.head_sha",
            "github.event.after",
        ):
            self.assertIn(event_ref, gate)
        self.assertIn("python -m mahler.repo_guard", job)
        for command in (
            "python -m unittest discover -s tests -v",
            "python tests/run_random.py",
            "python -X dev tests/run_strict.py",
        ):
            self.assertIn(command, workflow)


if __name__ == "__main__":
    unittest.main()
