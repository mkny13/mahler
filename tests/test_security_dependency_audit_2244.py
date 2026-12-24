"""Hermetic dependency-gate boundary evidence for the #2244 audit."""

import copy
import json
import tempfile
import unittest
from unittest import mock

import tests
from mahler import config, gh, runner, scheduler, ship
from mahler.ledger import Ledger
from tests.test_dependency_vetting import NOW, Response
from tests.test_ship import FakeGH


class DependencyGateAuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.object(config, "RUNS_DIR", tmp.name))
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"path": tmp.name, "repo": "x/y"}
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.led.upsert_item("x", 5, state="verifying", priority=2, pr=88)
        self.ctx = scheduler.Ctx(cfg, self.led, dry_run=False)
        self.gh = FakeGH()
        self.gh.head_sha = "a" * 40
        self.enterContext(mock.patch.object(runner, "clone_preflight"))

    def gate(self):
        return ship._vet_pr_dependencies(
            self.ctx, "x", self.led.item("x", 5), 88,
            self.gh, self.gh.pr_view(88))

    def evidence(self):
        return self.led.get_kv(
            f"dependency-vetting-evidence:x#5:88:{self.gh.head_sha}")

    def test_missing_head_evidence_holds_without_clean_record(self):
        self.gh.head_sha = ""
        adapter = gh.GH("x/y")
        with mock.patch.object(self.gh, "dependency_files", side_effect=adapter.dependency_files):
            self.assertFalse(self.gate())
        self.assertIsNone(self.evidence())
        self.assertEqual(self.led.item("x", 5)["state"], "waiting")

    def test_unsupported_manifest_holds_without_clean_record(self):
        with mock.patch.object(self.gh, "dependency_files",
                               return_value=({}, {"Pipfile": "[packages]\nfoo='*'\n"})):
            self.assertFalse(self.gate())
        self.assertIsNone(self.evidence())
        self.assertEqual(self.led.item("x", 5)["state"], "waiting")

    def test_malformed_advisory_response_holds_without_clean_record(self):
        after = {"pyproject.toml": '[project]\ndependencies=["example==1.0.0"]\n'}

        def opener(request, timeout):
            if request.full_url.startswith("https://pypi.org/"):
                return Response({"info": {"version": "1.0.0"},
                                 "urls": [{"upload_time_iso_8601": "2020-01-01T00:00:00Z"}]})
            return Response({"vulns": {"id": "not-a-list"}})

        with mock.patch.object(self.gh, "dependency_files", return_value=({}, after)), \
                mock.patch("mahler.dependency_vetting.urlopen", side_effect=opener):
            self.assertFalse(self.gate())
        self.assertIsNone(self.evidence())
        self.assertEqual(self.led.item("x", 5)["state"], "waiting")

    def test_unknown_advisory_severity_never_passes_gate(self):
        after = {"pyproject.toml": '[project]\ndependencies=["example==1.0.0"]\n'}

        def opener(request, timeout):
            if request.full_url.startswith("https://pypi.org/"):
                return Response({"info": {"version": "1.0.0"},
                                 "urls": [{"upload_time_iso_8601": "2020-01-01T00:00:00Z"}]})
            return Response({"vulns": [{"id": "GHSA-test-unknown"}]})

        with mock.patch.object(self.gh, "dependency_files", return_value=({}, after)), \
                mock.patch("mahler.dependency_vetting.urlopen", side_effect=opener), \
                mock.patch.object(ship, "_review_triggered_fix") as fix:
            self.assertFalse(self.gate())
        self.assertIsNone(self.evidence())
        fix.assert_called_once()

    def test_cargo_only_change_is_incorrectly_recorded_as_clean(self):
        adapter = gh.GH("x/y")

        def git(path, *args):
            if args[0] == "diff":
                return "Cargo.toml\0Cargo.lock\0"
            if args[0] == "rev-parse":
                return "b" * 40
            return ""

        with mock.patch.object(adapter, "_git", side_effect=git), \
                mock.patch.object(self.gh, "dependency_files", side_effect=adapter.dependency_files):
            self.assertTrue(self.gate())
        self.assertEqual(json.loads(self.evidence())["clean"], True)


if __name__ == "__main__":
    unittest.main()
