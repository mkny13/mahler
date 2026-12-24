import json
import unittest
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from unittest import mock

import tests
from mahler import dependency_vetting as vetting


NOW = datetime(2026, 10, 20, 12, tzinfo=timezone.utc)


def npm_files(declaration="^1.2.0", version="1.2.3"):
    return {
        "package.json": json.dumps({"dependencies": {"safe-package": declaration}}),
        "package-lock.json": json.dumps({
            "lockfileVersion": 3,
            "packages": {"": {"dependencies": {"safe-package": declaration}},
                         "node_modules/safe-package": {"version": version}},
        }),
    }


def python_files(declaration="requests>=2.30", version="2.31.0"):
    return {
        "pyproject.toml": "[project]\ndependencies = [\"" + declaration + "\"]\n",
        "uv.lock": 'version = 1\n\n[[package]]\nname = "requests"\nversion = "' + version + '"\n',
    }


class Response:
    def __init__(self, body, raw=False):
        self.body = body.encode() if raw else json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.body


class TransitiveAgePinTests(unittest.TestCase):
    def files(self, lock, *, child=True, direct=False):
        manifest = {"parent": "1.0.0"}
        if direct:
            manifest["child"] = "1.2.5"
        files = {"package.json": json.dumps({"dependencies": manifest})}
        if lock == "pnpm-lock.yaml":
            files[lock] = (
                "lockfileVersion: '9.0'\nimporters:\n  .:\n    dependencies:\n"
                "      parent:\n        specifier: 1.0.0\n        version: 1.0.0\n"
                + ("      child:\n        specifier: 1.2.5\n        version: 1.2.5\n" if direct else "")
                + "packages:\n  parent@1.0.0:\n    resolution: {integrity: sha512-test}\n"
                + ("  child@1.2.5:\n    resolution: {integrity: sha512-test}\n" if child else "")
                + "snapshots:\n  parent@1.0.0:\n"
                + ("    dependencies:\n      child: 1.2.5\n" if child else "    optional: true\n")
                + ("  child@1.2.5: {}\n" if child else ""))
        else:
            packages = {"": {"dependencies": manifest},
                        "node_modules/parent": {"version": "1.0.0"}}
            if child:
                packages["node_modules/parent"]["dependencies"] = {"child": "^1.2.0"}
                packages["node_modules/child"] = {"version": "1.2.5"}
            files[lock] = json.dumps({"lockfileVersion": 3, "packages": packages})
        return files

    def opener(self, *, candidate_age=30, candidate_version="1.2.4", severity=None):
        def request(req, timeout):
            if "api.osv.dev" in req.full_url:
                version = json.loads(req.data)["version"]
                vulns = ([{"id": "GHSA-old", "database_specific": {"severity": severity}}]
                         if version == candidate_version and severity else [])
                return Response({"vulns": vulns})
            if req.full_url.endswith("/parent"):
                return Response({"versions": {"1.0.0": {"dependencies": {"child": "^1.2.0"}}},
                                 "time": {"1.0.0": (NOW - timedelta(days=100)).isoformat()}})
            return Response({"versions": {"1.2.5": {}, candidate_version: {}},
                             "time": {"1.2.5": (NOW - timedelta(days=2)).isoformat(),
                                      candidate_version: (NOW - timedelta(days=candidate_age)).isoformat()}})
        return request

    def test_new_transitive_age_block_recommends_eligible_pin_for_npm_locks(self):
        for lock in ("package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml"):
            with self.subTest(lock=lock):
                result = vetting.vet(self.files(lock, child=False), self.files(lock),
                                     now=NOW, opener=self.opener())
                self.assertEqual(result.fix_pins, {"child": "1.2.4"})
                self.assertIsNotNone(result.eligible_at)
                self.assertEqual(len(result), 2)

    def test_bumped_existing_transitive_dependency_gets_eligible_pin(self):
        for lock in ("package-lock.json", "pnpm-lock.yaml"):
            with self.subTest(lock=lock):
                after = self.files(lock)
                before = dict(after)
                before[lock] = after[lock].replace("1.2.5", "1.2.3")
                if lock == "package-lock.json":
                    before[lock] = after[lock].replace('"1.2.5"', '"1.2.3"')
                self.assertNotEqual(before[lock], after[lock])
                result = vetting.vet(before, after, now=NOW, opener=self.opener())
                self.assertEqual(result.fix_pins, {"child": "1.2.4"})

    def test_pnpm_v6_transitive_edge_uses_parent_declared_range(self):
        def files(child):
            text = ("lockfileVersion: '6.0'\ndependencies:\n"
                    "  parent:\n    specifier: 1.0.0\n    version: 1.0.0\n"
                    "packages:\n  /parent@1.0.0:\n    resolution: {integrity: sha512-test}\n")
            if child:
                text += ("    dependencies:\n      child: 1.2.5\n"
                         "  /child@1.2.5:\n    resolution: {integrity: sha512-test}\n")
            return {"package.json": '{"dependencies":{"parent":"1.0.0"}}',
                    "pnpm-lock.yaml": text}
        result = vetting.vet(files(False), files(True), now=NOW, opener=self.opener())
        self.assertEqual(result.fix_pins, {"child": "1.2.4"})

    def test_unavailable_incompatible_or_advisory_candidate_keeps_wait(self):
        for kwargs in ({"candidate_age": 2}, {"candidate_version": "1.1.9"},
                       {"severity": "HIGH"}, {"severity": "UNKNOWN"}):
            with self.subTest(kwargs=kwargs):
                result = vetting.vet(self.files("package-lock.json", child=False),
                                     self.files("package-lock.json"), now=NOW,
                                     opener=self.opener(**kwargs))
                self.assertFalse(result.fix_pins)
                self.assertIsNotNone(result.eligible_at)

    def test_direct_new_dependency_does_not_get_pin(self):
        result = vetting.vet(self.files("package-lock.json", child=False),
                             self.files("package-lock.json", direct=True),
                             now=NOW, opener=self.opener())
        self.assertFalse(result.fix_pins)
        self.assertIsNotNone(result.eligible_at)

    def test_direct_version_bump_does_not_get_pin(self):
        before = npm_files("1.2.4", "1.2.4")
        after = npm_files("1.2.5", "1.2.5")
        before = {path: text.replace("safe-package", "child") for path, text in before.items()}
        after = {path: text.replace("safe-package", "child") for path, text in after.items()}
        result = vetting.vet(before, after, now=NOW, opener=self.opener())
        self.assertFalse(result.fix_pins)
        self.assertIsNotNone(result.eligible_at)

    def test_newest_safe_version_satisfies_all_parent_ranges(self):
        before = self.files("package-lock.json", child=False)
        after = self.files("package-lock.json")
        lock = json.loads(after["package-lock.json"])
        lock["packages"]["node_modules/other"] = {
            "version": "1.0.0", "dependencies": {"child": "<1.2.4"}}
        before_lock = json.loads(before["package-lock.json"])
        before_lock["packages"]["node_modules/other"] = {"version": "1.0.0"}
        after["package-lock.json"] = json.dumps(lock)
        before["package-lock.json"] = json.dumps(before_lock)
        def opener(request, timeout):
            if request.full_url.endswith("/child"):
                return Response({"versions": {"1.2.5": {}, "1.2.4": {}, "1.2.3": {}, "1.2.2": {}},
                                 "time": {"1.2.5": (NOW - timedelta(days=2)).isoformat(),
                                          "1.2.4": (NOW - timedelta(days=30)).isoformat(),
                                          "1.2.3": (NOW - timedelta(days=14)).isoformat(),
                                          "1.2.2": (NOW - timedelta(days=30)).isoformat()}})
            return self.opener()(request, timeout)
        result = vetting.vet(before, after, now=NOW, opener=opener)
        self.assertEqual(result.fix_pins, {"child": "1.2.3"})

    def test_v1_npm_lock_requires_edges(self):
        def files(child):
            dependencies = {"parent": {"version": "1.0.0"}}
            if child:
                dependencies["parent"]["requires"] = {"child": "^1.2.0"}
                dependencies["child"] = {"version": "1.2.5"}
            return {"package.json": '{"dependencies":{"parent":"1.0.0"}}',
                    "package-lock.json": json.dumps({"lockfileVersion": 1,
                                                     "dependencies": dependencies})}
        result = vetting.vet(files(False), files(True), now=NOW, opener=self.opener())
        self.assertEqual(result.fix_pins, {"child": "1.2.4"})


class AdvisoryFixWindowTests(unittest.TestCase):
    def fixture(self, *, age=4, severity="CRITICAL", publisher="Publisher",
                source="https://example.test/source", failure=None, new_severity=None):
        def files(version):
            return {p: t.replace("safe-package", "cross-spawn")
                    for p, t in npm_files(version, version).items()}
        published = NOW - timedelta(days=age)
        def opener(request, timeout):
            if "api.osv.dev" in request.full_url:
                base = json.loads(request.data)["version"] == "7.0.6"
                if base and failure == "advisory":
                    raise URLError("base lookup unavailable")
                level = severity if base else new_severity
                return Response({"vulns": ([{"id": "GHSA-fixed", "database_specific":
                                             {"severity": level}}] if level else [])})
            versions = {
                "7.0.6": {"_npmUser": {"name": "Publisher"},
                          "repository": {"url": "https://example.test/source"}},
                "7.1.2": {"_npmUser": {"name": publisher}, "repository": {"url": source}},
            }
            if failure == "metadata":
                del versions["7.0.6"]
            return Response({"versions": versions, "time": {
                "7.0.6": "2020-01-01T00:00:00Z", "7.1.2": published.isoformat()}})
        return files("7.0.6"), files("7.1.2"), opener, published

    def test_advisory_fix_window_and_boundary(self):
        for age in (2, 3, 4):
            with self.subTest(age=age):
                before, after, opener, published = self.fixture(age=age)
                result = vetting.vet(before, after, now=NOW, opener=opener)
                finding = result.findings[0]
                self.assertEqual(finding.blocked, age < 3)
                self.assertIn("advisory-fix window", finding.report())
                self.assertIn("GHSA-fixed", finding.note)
                expected = (published + timedelta(days=3)).isoformat() if age < 3 else None
                self.assertEqual(result.eligible_at, expected)
                self.assertEqual(finding.eligible_at, expected)
                if age < 3:
                    self.assertIn("published less than 3 days ago", result.reason)
                else:
                    self.assertIsNone(result.reason)

    def test_ineligible_bumps_keep_fourteen_days(self):
        for options in ({"new": True}, {"severity": None}, {"severity": "MODERATE"},
                        {"severity": "UNKNOWN"}, {"publisher": "Changed"},
                        {"source": "https://other.test/source"}, {"failure": "metadata"},
                        {"failure": "advisory"}, {"new_severity": "HIGH"},
                        {"other_directory": True}, {"different_name": True}):
            with self.subTest(options=options):
                args = {k: v for k, v in options.items() if k not in {"new", "other_directory", "different_name"}}
                before, after, opener, published = self.fixture(**args)
                if options.get("different_name"):
                    before = {p: t.replace("cross-spawn", "cross_spawn")
                              for p, t in before.items()}
                if options.get("new"):
                    before = {}
                if options.get("other_directory"):
                    before = {"other/" + p: t for p, t in before.items()}
                result = vetting.vet(before, after, now=NOW, opener=opener)
                self.assertIn("published less than 14 days ago", result.reason)
                self.assertNotIn("advisory-fix window", result.findings[0].note)
                expected = None if options.get("new_severity") else (
                    published + timedelta(days=14)).isoformat()
                self.assertEqual(result.eligible_at, expected)


class DependencyVettingTests(unittest.TestCase):
    def opener(self, *, npm_date="2020-01-01T00:00:00Z", pypi_date="2020-01-01T00:00:00Z",
               vulns=()):
        calls = []

        def open_request(request, timeout):
            calls.append(request.full_url)
            if request.full_url.startswith("https://registry.npmjs.org/"):
                return Response({
                    "versions": {"1.2.3": {"version": "1.2.3"}},
                    "time": {"created": npm_date, "1.2.3": npm_date},
                    "maintainers": [{"name": "Publisher"}],
                    "repository": {"url": "https://example.test/source"},
                })
            if request.full_url.startswith("https://pypi.org/"):
                return Response({
                    "info": {"version": "2.31.0", "author": "Publisher",
                             "project_urls": {"Source": "https://example.test/source"}},
                    "urls": [{"upload_time_iso_8601": pypi_date}],
                })
            if request.full_url == "https://api.osv.dev/v1/query":
                return Response({"vulns": list(vulns)})
            raise AssertionError(request.full_url)

        return open_request, calls

    def test_transitive_lockfile_format_parity(self):
        # Every relevant format must have a fixture or a deliberate exemption.
        exemptions = {
            "package.json",  # Direct dependency manifest.
            "pyproject.toml",  # Direct dependency manifest.
            "requirements*.txt",  # Parsed as direct requirements, not a lock graph.
            "Package.swift",  # Swift source manifest, not resolved pins.
            "build.gradle",  # Gradle source manifest.
            "build.gradle.kts",  # Kotlin Gradle source manifest.
            "settings.gradle",  # Gradle settings manifest.
            "settings.gradle.kts",  # Kotlin Gradle settings manifest.
            "libs.versions.toml",  # Direct version catalog.
            "gradle.properties",  # Build properties, not resolved pins.
            "gradle-wrapper.properties",  # Wrapper distribution, not a package graph.
            "gradle-wrapper.jar",  # Wrapper binary, not a package graph.
            "pnpm-workspace.yaml",  # Workspace manifest and overrides, not resolved pins.
            "yarn.lock",  # Unsupported format: changes fail closed.
            "Pipfile",  # Unsupported manifest: changes fail closed.
            "Pipfile.lock",  # Unsupported format: changes fail closed.
            "setup.py",  # Executable manifest: changes fail closed.
            "setup.cfg",  # Unsupported manifest: changes fail closed.
            "requirements*.in",  # Input requirements: changes fail closed.
            "constraints*.txt",  # Constraints: changes fail closed.
        }
        npm = json.dumps({"lockfileVersion": 3, "packages": {
            "": {"dependencies": {}},
            "node_modules/child": {"version": "1.2.3"}}})
        python = '[[package]]\nname = "child"\nversion = "1.2.3"\n'
        pnpm = pnpm_transitive_files("1.2.3")
        # Keep importer and workspace manifest unchanged; only resolved pins bump.
        pnpm.pop("pnpm-workspace.yaml")
        fixtures = {
            "package-lock.json": ({"package-lock.json": npm}, "child"),
            "npm-shrinkwrap.json": ({"npm-shrinkwrap.json": npm}, "child"),
            "uv.lock": ({"uv.lock": python}, "child"),
            "poetry.lock": ({"poetry.lock": python}, "child"),
            "pnpm-lock.yaml": (pnpm, "cross-spawn"),
            "Package.resolved": (swift_files(), "https://github.com/example/demo"),
            "gradle.lockfile": (gradle_files(), "org.example:demo"),
            "gradle/dependency-locks/*.lockfile": (
                {"gradle/dependency-locks/runtime.lockfile":
                 "org.example:demo:1.2.3=runtimeClasspath\n"}, "org.example:demo"),
        }
        registry = set(vetting.RELEVANT_FORMATS)
        self.assertLessEqual(exemptions, registry, "stale format exemptions")
        self.assertLessEqual(fixtures.keys(), registry, "unregistered fixtures")
        self.assertFalse(exemptions & fixtures.keys(), "fixture format exempted")
        for basename in sorted(registry - exemptions):
            with self.subTest(basename=basename):
                self.assertIn(basename, fixtures,
                              f"{basename}: missing transitive-bump fixture")
                after, name = fixtures[basename]
                # The pnpm fixture also contains an unchanged scoped child pin.
                before = {path: text.replace(
                    "cross-spawn@1.2.3" if basename == "pnpm-lock.yaml" else "1.2.3",
                    "cross-spawn@1.2.2" if basename == "pnpm-lock.yaml" else "1.2.2")
                    for path, text in after.items()}
                self.assertNotEqual(before, after)
                for path in after:
                    self.assertTrue(vetting.relevant_path(path), f"unrecognized fixture path: {path}")
                changed = vetting.changed_dependencies(before, after)
                self.assertEqual([(dep.name, dep.version) for dep in changed],
                                 [(name, "1.2.3")])

    def test_transitive_lockfile_prerelease_parity(self):
        # mahler#1922: semver prerelease and build metadata (gensync@1.0.0-beta.2,
        # groundwork#534) are ordinary registry versions in every JS lock format.
        js_formats = {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml"}
        self.assertLessEqual(js_formats | {"yarn.lock"}, set(vetting.RELEVANT_FORMATS))
        with self.assertRaisesRegex(vetting.VettingError, "unsupported dependency lockfile"):
            vetting.changed_dependencies({}, {"yarn.lock": "gensync@1.0.0-beta.2"})
        cases = (("1.0.0-beta.2", ""), ("2.0.0-rc.1", "(peer@1.2.3)"),
                 ("1.2.3+build.1", ""), ("1.2.3-alpha.1+build.5", "(peer@1.2.3)"))
        for basename in sorted(js_formats):
            for schema in (("6.0", "9.0") if basename == "pnpm-lock.yaml" else (None,)):
                for version, suffix in cases:
                    with self.subTest(basename=basename, schema=schema, version=version):
                        if basename == "pnpm-lock.yaml":
                            before = pnpm_transitive_files("7.0.6", schema=schema)
                            after = pnpm_transitive_files(version, schema=schema, suffix=suffix)
                            before.pop("pnpm-workspace.yaml"), after.pop("pnpm-workspace.yaml")
                            name = "cross-spawn"
                        else:
                            def lock(pin):
                                return {basename: json.dumps({"lockfileVersion": 3, "packages": {
                                    "": {"dependencies": {}},
                                    "node_modules/gensync": {"version": pin}}})}
                            before, after, name = lock("1.0.0"), lock(version), "gensync"
                        changed = vetting.changed_dependencies(before, after)
                        self.assertEqual([(dep.name, dep.version) for dep in changed],
                                         [(name, version)])

    def test_transitive_npm_lock_changes_are_vetted(self):
        for lockname in ("package-lock.json", "npm-shrinkwrap.json"):
            for location in ("node_modules/safe-package",
                             "node_modules/parent/node_modules/safe-package"):
                for old_version in (None, "1.2.2"):
                    with self.subTest(lock=lockname, location=location, old=old_version):
                        def files(version):
                            packages = {location: {"version": version}} if version else {}
                            return {"sync/package.json": '{"dependencies": {}}',
                                    "sync/" + lockname: json.dumps({"packages": packages})}
                        opener, calls = self.opener()
                        findings, blocked = vetting.vet(
                            files(old_version), files("1.2.3"), now=NOW, opener=opener)
                        self.assertIsNone(blocked)
                        self.assertEqual(len(findings), 1)
                        self.assertIn("Publisher", findings[0].report())
                        self.assertEqual(len(calls), 2)

    def test_transitive_npm_metadata_drops_are_ignored(self):
        before = {"package-lock.json": json.dumps({"packages": {
            "node_modules/undici": {"version": "7.30.2", "libc": ["glibc"],
                                    "cpu": ["x64"], "os": ["linux"], "integrity": "old"}}})}
        after = {"package-lock.json": json.dumps({"packages": {
            "node_modules/undici": {"version": "7.30.2"}}})}
        self.assertEqual(vetting.changed_dependencies(before, after), [])

    def test_transitive_python_lock_changes_are_vetted(self):
        for lockname in ("uv.lock", "poetry.lock"):
            with self.subTest(lock=lockname):
                after = {lockname: '[[package]]\nname = "requests"\nversion = "2.31.0"\n'}
                before = {lockname: after[lockname].replace("2.31.0", "2.30.0")}
                opener, calls = self.opener()
                findings, blocked = vetting.vet(before, after, now=NOW, opener=opener)
                self.assertIsNone(blocked)
                self.assertEqual(len(findings), 1)
                self.assertIn("Publisher", findings[0].report())
                self.assertEqual(len(calls), 2)

    def test_transitive_custom_registry_is_refused(self):
        for files in (
            {"package-lock.json": json.dumps({"packages": {"node_modules/pkg": {
                "version": "1.2.3", "resolved": "https://other.test/pkg.tgz"}}})},
            {"uv.lock": '[[package]]\nname = "pkg"\nversion = "1.2.3"\n'
                        'source = { registry = "https://other.test/simple" }\n'},
        ):
            opener = mock.Mock()
            with self.assertRaises(vetting.VettingError):
                vetting.vet({}, files, opener=opener)
            opener.assert_not_called()

    def test_npm_addition_uses_exact_lock_resolution_and_reports_metadata(self):
        opener, calls = self.opener()
        findings, blocked = vetting.vet({}, npm_files(), now=NOW, opener=opener)
        self.assertIsNone(blocked)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].dependency.version, "1.2.3")
        report = findings[0].report()
        self.assertIn("Publisher", report)
        self.assertIn("https://example.test/source", report)
        self.assertIn("2020-01-01", report)
        self.assertIn("advisories none", report)
        self.assertEqual(len(calls), 2)

    def test_pypi_version_change_is_resolved_from_lock_and_vetted(self):
        before = python_files(version="2.30.0")
        after = python_files(version="2.31.0")
        before["uv.lock"] = before["uv.lock"].replace("2.31.0", "2.30.0")
        opener, _ = self.opener()
        findings, blocked = vetting.vet(before, after, now=NOW, opener=opener)
        self.assertIsNone(blocked)
        self.assertEqual(findings[0].dependency.ecosystem, "pypi")
        self.assertEqual(findings[0].dependency.version, "2.31.0")

    def test_pypi_addition_uses_lock_resolution(self):
        before = {}
        after = {
            "pyproject.toml": "[project]\ndependencies = [\"requests>=2.30\"]\n",
            "poetry.lock": '[[package]]\nname = "requests"\nversion = "2.31.0"\n',
        }
        opener, _ = self.opener()
        findings, blocked = vetting.vet(before, after, now=NOW, opener=opener)
        self.assertIsNone(blocked)
        self.assertEqual(findings[0].dependency.version, "2.31.0")

    def test_pypi_uses_pinned_version_metadata_and_publication_date(self):
        files = {
            "pyproject.toml": '[project]\ndependencies = ["pkg-alpha==2.23"]\n',
            "uv.lock": 'version = 1\n\n[[package]]\nname = "pkg-alpha"\nversion = "2.23"\n',
        }
        calls = []

        def opener(request, timeout):
            url = request.full_url
            calls.append(url)
            if url == "https://pypi.org/pypi/pkg-alpha/json":
                return Response({
                    "info": {
                        "version": "3.0",
                        "author": "Latest Publisher",
                        "project_urls": {"Source": "https://example.test/latest"},
                    },
                    "releases": {
                        "2.23": [{"upload_time_iso_8601": "2000-01-01T00:00:00Z"}],
                        "3.0": [{"upload_time_iso_8601": "2026-10-19T00:00:00Z"}],
                    },
                })
            if url == "https://pypi.org/pypi/pkg-alpha/2.23/json":
                return Response({
                    "info": {
                        "version": "2.23",
                        "author_email": "Pinned Publisher <pinned@example.test>",
                        "project_urls": {"Repository": "https://example.test/pinned"},
                    },
                    "urls": [{"upload_time_iso_8601": "2026-10-19T00:00:00Z"}],
                })
            if url == "https://api.osv.dev/v1/query":
                return Response({"vulns": []})
            raise AssertionError(url)

        findings, blocked = vetting.vet({}, files, now=NOW, opener=opener)
        self.assertEqual(calls, [
            "https://pypi.org/pypi/pkg-alpha/2.23/json",
            "https://api.osv.dev/v1/query",
        ])
        self.assertEqual(len(findings), 1)
        finding = findings[0]
        self.assertEqual(finding.publisher, "Pinned Publisher <pinned@example.test>")
        self.assertEqual(finding.source, "https://example.test/pinned")
        self.assertEqual(finding.first_published, "2026-10-19T00:00:00+00:00")
        self.assertTrue(finding.recent)
        self.assertTrue(finding.blocked)
        self.assertIn("published less than 14 days ago: pkg-alpha", blocked)

    def test_pypi_build_system_addition_is_vetted(self):
        after = python_files()
        after["pyproject.toml"] = (
            '[build-system]\nrequires = ["requests>=2.30"]\n'
            'build-backend = "requests.build"\n'
        )
        opener, calls = self.opener()
        findings, blocked = vetting.vet({}, after, now=NOW, opener=opener)
        self.assertIsNone(blocked)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].dependency.name, "requests")
        self.assertEqual(findings[0].dependency.version, "2.31.0")
        self.assertEqual(calls, [
            "https://pypi.org/pypi/requests/2.31.0/json",
            "https://api.osv.dev/v1/query",
        ])

    def test_malformed_build_system_requires_fails_closed(self):
        after = {"pyproject.toml": '[build-system]\nrequires = "requests==2.31.0"\n'}
        with self.assertRaisesRegex(vetting.VettingError,
                                    "ambiguous build-system requires"):
            vetting.changed_dependencies({}, after)

    def test_npm_version_change_uses_new_lock_resolution(self):
        before = npm_files(version="1.2.2")
        after = npm_files(version="1.2.3")
        opener, _ = self.opener()
        findings, blocked = vetting.vet(before, after, now=NOW, opener=opener)
        self.assertIsNone(blocked)
        self.assertEqual(findings[0].dependency.version, "1.2.3")

    def test_new_version_published_under_fourteen_days_blocks(self):
        opener, _ = self.opener(npm_date="2026-10-15T00:00:00Z")
        findings, blocked = vetting.vet({}, npm_files(), now=NOW, opener=opener)
        self.assertTrue(findings[0].blocked)
        self.assertIn("less than 14 days", blocked)

    def test_high_and_critical_advisories_block_but_low_does_not(self):
        for severity, expected_block in (("HIGH", True), ("CRITICAL", True), ("LOW", False)):
            with self.subTest(severity=severity):
                advisory = {"id": "OSV-1", "database_specific": {"severity": severity}}
                opener, _ = self.opener(vulns=[advisory])
                findings, blocked = vetting.vet({}, npm_files(), now=NOW, opener=opener)
                self.assertEqual(bool(blocked), expected_block)
                self.assertEqual(findings[0].blocked, expected_block)
                self.assertIn(f"OSV-1 ({severity.lower()})", findings[0].report())

    def test_nonexistent_package_fails_closed(self):
        def missing(request, timeout):
            raise HTTPError(request.full_url, 404, "not found", None, None)

        with self.assertRaisesRegex(vetting.VettingError, "does not exist"):
            vetting.vet({}, npm_files(), now=NOW, opener=missing)

    def test_missing_lock_resolution_fails_closed_without_registry_calls(self):
        files = {"package.json": json.dumps({"dependencies": {"safe-package": "^1.2.0"}})}
        opener = mock.Mock()
        with self.assertRaisesRegex(vetting.VettingError, "unresolved exact version"):
            vetting.vet({}, files, now=NOW, opener=opener)
        opener.assert_not_called()

    def test_stale_python_lock_version_fails_before_registry_calls(self):
        before = {
            "pyproject.toml": '[project]\ndependencies = ["demo==1.0"]\n',
            "uv.lock": 'version = 1\n\n[[package]]\nname = "demo"\nversion = "1.0"\n',
        }
        after = {
            "pyproject.toml": '[project]\ndependencies = ["demo==2.0"]\n',
            "uv.lock": 'version = 1\n\n[[package]]\nname = "demo"\nversion = "1.0"\n',
        }
        opener = mock.Mock()
        with self.assertRaisesRegex(
                vetting.VettingError, r"lockfile version 1\.0 does not satisfy pypi dependency demo"):
            vetting.vet(before, after, now=NOW, opener=opener)
        opener.assert_not_called()

    def test_stale_npm_lock_version_fails_before_registry_calls(self):
        after = npm_files(declaration="^2.0.0", version="1.9.0")
        opener = mock.Mock()
        with self.assertRaisesRegex(
                vetting.VettingError, r"lockfile version 1\.9\.0 does not satisfy npm dependency"):
            vetting.vet({}, after, now=NOW, opener=opener)
        opener.assert_not_called()

    def test_conflicting_direct_declarations_fail_closed(self):
        after = {
            "pyproject.toml": "[project]\ndependencies = [\"safe_package>=1.0\"]\n",
            "requirements-dev.txt": "safe-package==1.2.3\n",
            "package-lock.json": json.dumps({
                "packages": {"node_modules/safe-package": {"version": "1.2.3"}}}),
        }
        with self.assertRaisesRegex(vetting.VettingError, "ambiguous direct dependency"):
            vetting.changed_dependencies({}, after)

    def test_registry_failure_fails_closed(self):
        def unavailable(request, timeout):
            raise URLError("offline")

        with self.assertRaisesRegex(vetting.VettingError, "lookup failed"):
            vetting.vet({}, npm_files(), now=NOW, opener=unavailable)

    def test_malformed_registry_json_is_not_classified_as_transient(self):
        def malformed(request, timeout):
            return Response("{", raw=True)

        with self.assertRaises(vetting.VettingError) as caught:
            vetting.vet({}, npm_files(), now=NOW, opener=malformed)

        self.assertFalse(vetting.is_transient_error(caught.exception))
        self.assertFalse(vetting.is_transient_error(str(caught.exception)))

    def test_osv_failure_fails_closed(self):
        def unavailable(request, timeout):
            if request.full_url == "https://api.osv.dev/v1/query":
                raise URLError("OSV offline")
            return Response({
                "versions": {"1.2.3": {"version": "1.2.3"}},
                "time": {"created": "2020-01-01T00:00:00Z"},
                "maintainers": [], "repository": {},
            })

        with self.assertRaisesRegex(vetting.VettingError, "OSV offline"):
            vetting.vet({}, npm_files(), now=NOW, opener=unavailable)

    def test_unchanged_dependency_set_makes_no_registry_calls(self):
        opener = mock.Mock()
        findings, blocked = vetting.vet(npm_files(), npm_files(), now=NOW, opener=opener)
        self.assertEqual(findings, ())
        self.assertIsNone(blocked)
        opener.assert_not_called()

    def test_osv_empty_object_is_clean(self):
        registry, _ = self.opener()
        def opener(request, timeout):
            if request.full_url == "https://api.osv.dev/v1/query":
                return Response({})
            return registry(request, timeout)
        self.assertIsNone(vetting.vet({}, npm_files(), now=NOW, opener=opener)[1])

    def test_incomplete_osv_page_fails_closed(self):
        registry, _ = self.opener()
        def opener(request, timeout):
            if request.full_url == "https://api.osv.dev/v1/query":
                return Response({"vulns": [], "next_page_token": "more"})
            return registry(request, timeout)
        with self.assertRaises(vetting.VettingError):
            vetting.vet({}, npm_files(), now=NOW, opener=opener)

    def test_exact_python_build_requirement_without_lock(self):
        files = {"pyproject.toml": '[build-system]\nrequires = ["requests==2.31.0"]\n'}
        opener, _ = self.opener()
        self.assertIsNone(vetting.vet({}, files, now=NOW, opener=opener)[1])

    def test_dependency_groups_are_direct_dependencies(self):
        files = python_files()
        files["pyproject.toml"] = '[dependency-groups]\ntest = ["requests>=2.30"]\n'
        deps = vetting.changed_dependencies({}, files)
        self.assertEqual([d.name for d in deps], ["requests"])

    def test_dynamic_dependencies_are_ambiguous(self):
        with self.assertRaises(vetting.VettingError):
            vetting.changed_dependencies({}, {
                "pyproject.toml": '[project]\ndynamic = ["dependencies"]\n'})

    def test_python_ambiguous_lock_does_not_recover_on_third_entry(self):
        files = python_files()
        files["uv.lock"] += ('\n[[package]]\nname = "requests"\nversion = "2.32.0"\n'
                             '\n[[package]]\nname = "requests"\nversion = "2.31.0"\n')
        with self.assertRaises(vetting.VettingError):
            vetting.vet({}, files, now=NOW, opener=mock.Mock())

    def test_unrelated_project_lock_cannot_resolve_dependency(self):
        files = npm_files()
        files["other/package-lock.json"] = files.pop("package-lock.json")
        with self.assertRaises(vetting.VettingError):
            vetting.vet({}, files, now=NOW, opener=mock.Mock())

    def test_npm_names_do_not_use_python_normalization(self):
        files = npm_files()
        manifest = json.loads(files["package.json"])
        manifest["dependencies"]["safe_package"] = "^1.2.0"
        files["package.json"] = json.dumps(manifest)
        with self.assertRaises(vetting.VettingError):
            vetting.vet({}, files, now=NOW, opener=mock.Mock())

    def test_non_registry_lock_sources_are_ambiguous(self):
        for source in ({"link": True}, {"resolved": "https://evil.test/package.tgz"}):
            with self.subTest(source=source):
                files = npm_files()
                lock = json.loads(files["package-lock.json"])
                lock["packages"]["node_modules/safe-package"].update(source)
                files["package-lock.json"] = json.dumps(lock)
                with self.assertRaises(vetting.VettingError):
                    vetting.vet({}, files, now=NOW, opener=mock.Mock())

    def test_unchanged_unsupported_files_do_not_block_unrelated_edit(self):
        before = {"setup.py": "some dynamic code", **npm_files()}
        after = dict(before)
        after["package.json"] = after["package.json"].replace('{', '{ ', 1)
        opener = mock.Mock()
        self.assertEqual(vetting.vet(before, after, opener=opener), ((), None))
        opener.assert_not_called()

    def test_cvss_vectors_classify_low_medium_and_high(self):
        prefix = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/"
        for impact, expected in (("C:L/I:N/A:N", "MODERATE"),
                                 ("C:H/I:H/A:H", "CRITICAL")):
            with self.subTest(impact=impact):
                advisory = {"severity": [{"type": "CVSS_V3", "score": prefix + impact}]}
                self.assertEqual(vetting._severity(advisory), expected)

    def test_workspace_lock_changes_are_not_silently_ignored(self):
        before = {"package.json": '{"workspaces": ["packages/*"]}',
                  "package-lock.json": '{"packages": {}}',
                  "packages/app/package.json": '{"dependencies": {"foo": "*"}}'}
        after = dict(before)
        after["package-lock.json"] = '{"packages": {"node_modules/foo": {"version": "2.0.0"}}}'
        with self.assertRaises(vetting.VettingError):
            vetting.changed_dependencies(before, after)

    def test_pypi_empty_release_is_not_an_existing_version(self):
        def opener(request, timeout):
            return Response({"info": {}, "releases": {"2.31.0": [],
                "1.0": [{"upload_time_iso_8601": "2020-01-01T00:00:00Z"}]}})
        with self.assertRaises(vetting.VettingError):
            vetting.vet({}, python_files(), now=NOW, opener=opener)

    def test_npm_version_publisher_and_repository_are_reported(self):
        def opener(request, timeout):
            if request.full_url == "https://api.osv.dev/v1/query":
                return Response({})
            return Response({"versions": {"1.2.3": {
                "_npmUser": {"name": "release-publisher"},
                "repository": {"url": "https://example.test/version-source"}}},
                "time": {"created": "2020-01-01T00:00:00Z"}})
        report = vetting.vet({}, npm_files(), now=NOW, opener=opener)[0][0].report()
        self.assertIn("release-publisher", report)
        self.assertIn("https://example.test/version-source", report)

    def test_unsupported_lockfile_change_is_ambiguous(self):
        with self.assertRaisesRegex(vetting.VettingError, "unsupported dependency lockfile"):
            vetting.changed_dependencies({}, {"yarn.lock": "# yarn lockfile v1"})

    def test_npm_prerelease_ranges_follow_npm_semantics(self):
        matches = vetting._npm_range_matches
        for spec, version in (("1.0.0-beta.2", "1.0.0-beta.2"), ("^1.0.0-beta.1", "1.0.0-beta.2"),
                              ("^2.0.0-rc.1", "2.0.0-rc.1"), ("~1.0.0-beta.2", "1.0.0-beta.10"),
                              (">=1.0.0-alpha <2", "1.0.0-beta"), ("^1.2.3", "1.2.3+build.1"),
                              ("1.2.3+build.1", "1.2.3"), ("^1.0.0-beta.1", "1.4.0")):
            with self.subTest(spec=spec, version=version):
                self.assertTrue(matches(spec, version))
        for spec, version in (("^1.0.0", "1.1.0-beta.1"), ("*", "1.0.0-beta.2"),
                              ("^1.0.0-beta.1", "1.0.1-beta.1"), ("1.0.0-beta.2", "1.0.0-beta.3"),
                              ("^1.0.0-beta.2", "1.0.0-beta.1"), ("^1.0.0-beta.2", "1.0.0-alpha"),
                              (">=1.0.0", "1.0.0-rc.1"), ("^1.0.0-rc.1", "2.0.0-rc.1")):
            with self.subTest(spec=spec, version=version):
                self.assertFalse(matches(spec, version))
        for spec, version in (("^1.0.0", "1.0.0-"), ("^1.0.0", "1.0.0-beta..2"),
                              ("^1.0.0-", "1.0.0"), ("^1.0.0+", "1.0.0")):
            with self.subTest(spec=spec, version=version):
                with self.assertRaises(vetting.VettingError):
                    matches(spec, version)

    def test_direct_prerelease_versions_reach_registry_and_osv_whole(self):
        for version, declaration in (("1.0.0-beta.2", "^1.0.0-beta.2"),
                                     ("2.0.0-rc.1", "2.0.0-rc.1"),
                                     ("1.2.3+build.1", "^1.2.3")):
            for layout in ("package-lock.json", "npm-shrinkwrap.json", "pnpm-6.0", "pnpm-9.0"):
                with self.subTest(version=version, layout=layout):
                    queried = []

                    def opener(request, timeout):
                        if request.full_url == "https://api.osv.dev/v1/query":
                            queried.append(json.loads(request.data)["version"])
                            return Response({})
                        return Response({"versions": {version: {"_npmUser": {"name": "Publisher"}}},
                                         "time": {"created": "2026-10-19T00:00:00Z",
                                                  version: "2020-01-01T00:00:00Z"}})
                    if layout.startswith("pnpm"):
                        files = pnpm_files(version, schema=layout[5:], suffix=(
                            "(peer@1.2.3)" if version == "2.0.0-rc.1" else ""))
                        files = {path: text.replace("^" + version, declaration)
                                 for path, text in files.items()}
                        name = "web-push"
                    else:
                        files = {p: t.replace("package-lock.json", layout)
                                 for p, t in npm_files(declaration, version).items()}
                        files[layout] = files.pop("package-lock.json")
                        name = "safe-package"
                    result = vetting.vet({}, files, now=NOW, opener=opener)
                    self.assertEqual([(f.dependency.name, f.dependency.version)
                                      for f in result.findings], [(name, version)])
                    self.assertEqual(queried, [version])
                    # The selected release's own timestamp drives the age rule.
                    self.assertIsNone(result.reason)




def pnpm_files(version="4.0.0", *, schema="9.0", group="dependencies",
               suffix="", resolution="{integrity: sha512-test}"):
    """Reduced pnpm diff modeled on the admitted groundwork#413 bump."""
    key = ("/" if schema == "6.0" else "") + "web-push@" + version
    return {
        "package.json": json.dumps({group: {"web-push": "^" + version}}),
        "pnpm-lock.yaml": (
            f"lockfileVersion: '{schema}'\n\nsettings:\n  autoInstallPeers: true\n"
            f"\nimporters:\n  .:\n    {group}:\n      web-push:\n"
            f"        specifier: ^{version}\n        version: {version}{suffix}\n"
            f"\npackages:\n  {key}{suffix if schema == '6.0' else ''}:\n"
            f"    resolution: {resolution}\n    engines: {{node: '>= 16'}}\n"
            "\nsnapshots: {}\n"),
    }


def pnpm_transitive_files(version="7.1.2", *, schema="9.0", suffix=""):
    """groundwork#533: unchanged importer, transitive override and resolved pin."""
    files = pnpm_files(schema=schema)
    prefix = "/" if schema == "6.0" else ""
    packages = "".join(
        f"  {prefix}{name}@{pin}{suffix if schema == '6.0' else ''}:\n"
        "    resolution: {integrity: sha512-test}\n"
        "    engines: {node: '>= 16'}\n"
        for name, pin in (("cross-spawn", "6.0.0"), ("cross-spawn", version),
                          ("@scope/child", "1.2.3"), ("web-push", "2.0.0")))
    snapshots = ("snapshots:\n" + "".join(
        f"  {name}@{pin}{suffix}: {{}}\n"
        for name, pin in (("cross-spawn", "6.0.0"), ("cross-spawn", version),
                          ("@scope/child", "1.2.3"), ("web-push", "2.0.0")))
        if schema == "9.0" else "")
    files["pnpm-lock.yaml"] = files["pnpm-lock.yaml"].replace(
        "snapshots: {}\n", packages + "\n" + snapshots)
    files["pnpm-workspace.yaml"] = f"overrides:\n  cross-spawn: {version}\n"
    return files


class PnpmTests(unittest.TestCase):
    def test_transitive_addition_and_bump(self):
        for schema in ("6.0", "9.0"):
            with self.subTest(schema=schema):
                after = pnpm_transitive_files(schema=schema)
                for before in (pnpm_transitive_files("7.0.6", schema=schema),
                               pnpm_files(schema=schema)):
                    deps = vetting.changed_dependencies(before, after)
                    self.assertIn(vetting.Dependency("npm", "cross-spawn", "7.1.2", "7.1.2"), deps)
                self.assertEqual(vetting.changed_dependencies(
                    pnpm_transitive_files("7.0.6", schema=schema), after),
                    [vetting.Dependency("npm", "cross-spawn", "7.1.2", "7.1.2")])
                self.assertEqual(vetting._npm_versions(after, {("npm", "web-push"): ("web-push", "^4.0.0")}),
                                 {"web-push": "4.0.0"})

    def test_transitive_metadata_and_override_without_resolution_change(self):
        self.assertTrue(vetting.relevant_path("pnpm-workspace.yaml"))
        self.assertTrue(vetting.relevant_path("nested/pnpm-workspace.yaml"))
        for schema in ("6.0", "9.0"):
            with self.subTest(schema=schema):
                before = pnpm_transitive_files(schema=schema)
                after = pnpm_transitive_files(schema=schema, suffix="(peer@2.0.0)")
                after["pnpm-lock.yaml"] = after["pnpm-lock.yaml"].replace(
                    "sha512-test", "sha512-new").replace(">= 16", ">= 18")
                after["pnpm-workspace.yaml"] = "overrides:\n  cross-spawn: ^7.1.2\n"
                self.assertEqual(vetting.changed_dependencies(before, after), [])

    def test_groundwork_pnpm_override_bump_uses_three_day_window(self):
        # groundwork#532 shape: base lock carries cross-spawn 6.0.0 (transitive)
        # and 7.0.6 (override); the bump to a clean 7.1.2 published four days ago
        # fixes 7.0.6's critical advisory and must not be held for fourteen days.
        published = datetime(2026, 11, 29, tzinfo=timezone.utc)
        now = datetime(2026, 12, 3, tzinfo=timezone.utc)

        def opener(request, timeout):
            if request.full_url == "https://registry.npmjs.org/cross-spawn":
                return Response({
                    "versions": {"7.1.2": {"_npmUser": {"name": "Publisher"},
                                           "repository": {"url": "https://example.test/source"}},
                                 "7.0.6": {"_npmUser": {"name": "Publisher"},
                                           "repository": {"url": "https://example.test/source"}}},
                    "time": {"created": "2014-01-01T00:00:00Z",
                             "7.1.2": published.isoformat(),
                             "7.0.6": "2020-01-01T00:00:00Z"}})
            self.assertEqual(request.full_url, "https://api.osv.dev/v1/query")
            if json.loads(request.data)["version"] == "7.0.6":
                return Response({"vulns": [{"id": "GHSA-critical",
                                            "database_specific": {"severity": "CRITICAL"}}]})
            return Response({})

        result = vetting.vet(pnpm_transitive_files("7.0.6"), pnpm_transitive_files(),
                             now=now, opener=opener)
        finding = result.findings[0]
        self.assertFalse(finding.blocked)
        self.assertFalse(finding.recent)
        self.assertIn("advisory-fix window", finding.note)
        self.assertIn("GHSA-critical", finding.note)
        self.assertIsNone(result.reason)
        self.assertIsNone(result.eligible_at)

    def test_retained_or_ambiguous_base_versions_cannot_supply_fix(self):
        published = datetime(2026, 11, 29, tzinfo=timezone.utc)
        now = datetime(2026, 12, 3, tzinfo=timezone.utc)

        def opener(request, timeout):
            if request.full_url == "https://registry.npmjs.org/cross-spawn":
                metadata = {"_npmUser": {"name": "Publisher"},
                            "repository": {"url": "https://example.test/source"}}
                return Response({
                    "versions": {v: metadata for v in ("6.0.0", "7.0.6", "7.1.2", "8.0.0")},
                    "time": {v: published.isoformat() for v in ("6.0.0", "7.0.6", "7.1.2", "8.0.0")},
                })
            self.assertEqual(request.full_url, "https://api.osv.dev/v1/query")
            version = json.loads(request.data)["version"]
            return Response({"vulns": ([{"id": "GHSA-unrelated-still-present",
                                        "database_specific": {"severity": "CRITICAL"}}]
                                       if (version == "6.0.0" or
                                           (case == "ambiguous_added" and version == "7.0.6"))
                                       else [])})

        for schema in ("6.0", "9.0"):
            for case in ("retained", "ambiguous_removed", "ambiguous_added", "addition"):
                with self.subTest(schema=schema, case=case):
                    before = pnpm_transitive_files("7.0.6", schema=schema)
                    after = pnpm_transitive_files("7.1.2", schema=schema)
                    if case == "ambiguous_removed":
                        after["pnpm-lock.yaml"] = after["pnpm-lock.yaml"].replace(
                            "cross-spawn@6.0.0", "cross-spawn@8.0.0")
                    if case in ("ambiguous_added", "addition"):
                        version = "8.0.0" if case == "ambiguous_added" else "7.0.6"
                        prefix = "/" if schema == "6.0" else ""
                        after["pnpm-lock.yaml"] = after["pnpm-lock.yaml"].replace(
                            "packages:\n", f"packages:\n  {prefix}cross-spawn@{version}:\n"
                            "    resolution: {integrity: sha512-test}\n", 1)
                        if schema == "9.0":
                            after["pnpm-lock.yaml"] = after["pnpm-lock.yaml"].replace(
                                "snapshots:\n", f"snapshots:\n  cross-spawn@{version}: {{}}\n", 1)
                    result = vetting.vet(before, after, now=now, opener=opener)
                    finding = next(f for f in result.findings if f.dependency.version == "7.1.2")
                    self.assertTrue(finding.blocked)
                    self.assertTrue(finding.recent)
                    self.assertNotIn("advisory-fix window", finding.note)
                    self.assertEqual(finding.eligible_at, (published + timedelta(days=14)).isoformat())
                    self.assertIn("published less than 14 days ago: cross-spawn", result.reason)

    def test_groundwork_534_gensync_prerelease_transitive(self):
        # groundwork#534 shape: @babel/core pulls in gensync@1.0.0-beta.2 with an
        # ordinary registry integrity resolution.
        published = datetime(2026, 11, 29, tzinfo=timezone.utc)
        now = datetime(2026, 12, 3, tzinfo=timezone.utc)
        for schema in ("6.0", "9.0"):
            for suffix in ("", "(supports-color@7.2.0)"):
                with self.subTest(schema=schema, suffix=suffix):
                    before = pnpm_transitive_files(schema=schema)
                    prefix = "/" if schema == "6.0" else ""
                    after = dict(before)
                    after["pnpm-lock.yaml"] = before["pnpm-lock.yaml"].replace(
                        "packages:\n", f"packages:\n  {prefix}gensync@1.0.0-beta.2"
                        f"{suffix if schema == '6.0' else ''}:\n"
                        "    resolution: {integrity: sha512-abc+/=}\n"
                        "    engines: {node: '>=6.9.0'}\n", 1)
                    if schema == "9.0":
                        after["pnpm-lock.yaml"] = after["pnpm-lock.yaml"].replace(
                            "snapshots:\n", f"snapshots:\n  gensync@1.0.0-beta.2{suffix}: {{}}\n", 1)
                    seen = []

                    def opener(request, timeout):
                        if request.full_url == "https://registry.npmjs.org/gensync":
                            return Response({"versions": {"1.0.0-beta.2": {"version": "1.0.0-beta.2"}},
                                             "time": {"created": "2014-01-01T00:00:00Z",
                                                      "1.0.0-beta.1": "2014-01-01T00:00:00Z",
                                                      "1.0.0-beta.2": published.isoformat()}})
                        self.assertEqual(request.full_url, "https://api.osv.dev/v1/query")
                        seen.append(json.loads(request.data)["version"])
                        return Response({})

                    result = vetting.vet(before, after, now=now, opener=opener)
                    self.assertEqual([(f.dependency.name, f.dependency.version)
                                      for f in result.findings], [("gensync", "1.0.0-beta.2")])
                    self.assertEqual(seen, ["1.0.0-beta.2"])
                    # Age comes from 1.0.0-beta.2's own timestamp, not beta.1 or 1.0.0.
                    self.assertTrue(result.findings[0].recent)
                    self.assertEqual(result.eligible_at, (published + timedelta(days=14)).isoformat())

    def test_malformed_prerelease_keys_still_fail_closed(self):
        for schema in ("6.0", "9.0"):
            for bad in ("1.0.0-", "1.0.0-beta..2", "1.0.0+", "1.0.0-beta_2", "1.0.0-beta.2 x"):
                with self.subTest(schema=schema, bad=bad):
                    files = pnpm_transitive_files(schema=schema)
                    files["pnpm-lock.yaml"] = files["pnpm-lock.yaml"].replace(
                        "cross-spawn@7.1.2", "cross-spawn@" + bad)
                    with self.assertRaises(vetting.VettingError):
                        vetting.changed_dependencies({}, files)

    def test_transitive_bump_has_bounded_age_wait(self):
        def opener(request, timeout):
            if request.full_url == "https://registry.npmjs.org/cross-spawn":
                return Response({"versions": {"7.1.2": {"version": "7.1.2"}},
                                 "time": {"created": "2014-01-01T00:00:00Z",
                                          "7.1.2": "2026-11-29T00:00:00Z"}})
            self.assertEqual(request.full_url, "https://api.osv.dev/v1/query")
            self.assertEqual(json.loads(request.data)["version"], "7.1.2")
            return Response({})
        result = vetting.vet(pnpm_transitive_files("7.0.6"), pnpm_transitive_files(),
                             now=datetime(2026, 12, 3, tzinfo=timezone.utc), opener=opener)
        self.assertEqual(len(result.findings), 1)
        self.assertTrue(result.findings[0].recent)
        self.assertEqual(result.eligible_at, "2026-12-13T00:00:00+00:00")
        self.assertEqual(result.findings[0].eligible_at, result.eligible_at)
        self.assertIn("published less than 14 days ago: cross-spawn", result.reason)

    def test_addition_bump_and_peer_suffix(self):
        for schema in ("6.0", "9.0"):
            for group in ("dependencies", "devDependencies", "optionalDependencies"):
                for suffix in ("", "(supports-color@7.2.0)"):
                    with self.subTest(schema=schema, group=group, suffix=suffix):
                        after = pnpm_files(schema=schema, group=group, suffix=suffix)
                        for before in ({}, pnpm_files("3.6.7", schema=schema, group=group)):
                            deps = vetting.changed_dependencies(before, after)
                            self.assertEqual([(d.name, d.version) for d in deps],
                                             [("web-push", "4.0.0")])
                        self.assertEqual(vetting.changed_dependencies(after, after), [])

    def test_v6_root_dependencies(self):
        files = pnpm_files(schema="6.0")
        text = files["pnpm-lock.yaml"].replace("importers:\n  .:\n", "")
        files["pnpm-lock.yaml"] = "\n".join(
            line[4:] if line.startswith("    ") and not line.startswith("    resolution:")
            and not line.startswith("    engines:") else line for line in text.splitlines())
        self.assertEqual(vetting.changed_dependencies({}, files)[0].version, "4.0.0")

    def test_registry_and_osv_pipeline(self):
        for recent, vulnerable in ((False, False), (True, False), (False, True)):
            calls = []
            def opener(request, timeout):
                calls.append(request.full_url)
                if request.full_url == "https://registry.npmjs.org/web-push":
                    date = "2026-10-19T00:00:00Z" if recent else "2020-01-01T00:00:00Z"
                    return Response({"versions": {"4.0.0": {"version": "4.0.0"}},
                                     "time": {"created": date, "4.0.0": date}})
                self.assertEqual(json.loads(request.data)["version"], "4.0.0")
                return Response({"vulns": [{"id": "OSV-test", "database_specific": {
                    "severity": "HIGH"}}]} if vulnerable else {})
            findings, reason = vetting.vet(pnpm_files("3.6.7"), pnpm_files(),
                                          now=NOW, opener=opener)
            self.assertEqual(bool(reason), recent or vulnerable)
            self.assertEqual(len(findings), 1)
            self.assertEqual(len(calls), 2)

    def test_sources_and_ambiguous_layouts_fail_before_network(self):
        cases = []
        for source in ("https://other.test/pkg.tgz", "git+https://github.com/a/b",
                       "link:../pkg", "file:../pkg", "workspace:*"):
            cases.append(pnpm_files(resolution="{tarball: " + source + "}"))
            files = pnpm_files()
            files["pnpm-lock.yaml"] = files["pnpm-lock.yaml"].replace(
                "version: 4.0.0", "version: " + source)
            cases.append(files)
        for old, new in (("  .:", "  .: {}\n  other:"),
                         ("{integrity: sha512-test}", "{}"),
                         ("lockfileVersion: '9.0'", "lockfileVersion: '5.4'"),
                         ("        version: 4.0.0", "        version: 4.0.0\n        version: 3.6.7")):
            files = pnpm_files()
            files["pnpm-lock.yaml"] = files["pnpm-lock.yaml"].replace(old, new)
            cases.append(files)
        for files in cases:
            with self.subTest(lock=files["pnpm-lock.yaml"]):
                opener = mock.Mock()
                with self.assertRaises(vetting.VettingError):
                    vetting.vet({}, files, opener=opener)
                opener.assert_not_called()

    def test_standard_tarball_and_lock_only_bump(self):
        after = pnpm_files(resolution="{tarball: https://registry.npmjs.org/web-push/-/web-push-4.0.0.tgz}")
        before = pnpm_files("3.6.7")
        del before["package.json"], after["package.json"]
        self.assertEqual(vetting.changed_dependencies(before, after)[0].version, "4.0.0")


def swift_files(version="1.2.3", schema=3):
    pin = {"identity": "demo", "kind": "remoteSourceControl",
           "location": "https://github.com/example/demo.git",
           "state": {"version": version, "revision": "a" * 40}}
    if schema == 1:
        pin = {"package": "Demo", "repositoryURL": pin["location"], "state": pin["state"]}
        data = {"version": 1, "object": {"pins": [pin]}}
    else:
        data = {"version": schema, "pins": [pin]}
    return {"Package.resolved": json.dumps(data)}


def gradle_files(version="1.2.3"):
    return {"gradle.lockfile": f"# Gradle lock\norg.example:demo:{version}=runtimeClasspath\nempty=compileClasspath\n"}


class SwiftGradleTests(unittest.TestCase):
    POM = ("<project xmlns='http://maven.apache.org/POM/4.0.0'><groupId>org.example</groupId>"
           "<artifactId>demo</artifactId><organization><name>Example Org</name></organization>"
           "<scm><url>https://github.com/example/demo</url></scm></project>")

    def opener(self, date="2020-01-01T00:00:00Z", vulns=(), broken=None, pom=POM,
               selected=None, history=True):
        """`date` is the first publication; `selected` the pinned version's (default: same)."""
        selected = selected or date
        def stamp_of(value):
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000 if value else None

        def open_request(request, timeout):
            url = request.full_url
            if url.endswith("maven-metadata.xml") or url.startswith("https://dl.google.com/"):
                raise HTTPError(url, 404, "not found", None, None)
            if broken and broken in url:
                raise URLError("offline")
            if url.endswith(".pom"):
                if pom is None:
                    raise HTTPError(url, 404, "not found", None, None)
                return Response(pom, raw=True)
            if url == "https://api.osv.dev/v1/query":
                payload = json.loads(request.data)
                self.assertIn(payload["package"]["ecosystem"], ("SwiftURL", "Maven"))
                self.assertEqual(payload["version"], "1.2.3")
                return Response({"vulns": list(vulns)})
            if "/commits/" in url:
                return Response({"sha": "a" * 40})
            if "/releases/tags/" in url:
                return Response({"tag_name": "1.2.3", "published_at": selected, "draft": False})
            if "/releases?" in url:
                if history is not True:
                    return Response(history)
                return Response([{"tag_name": "1.2.3", "published_at": selected, "draft": False},
                                 {"tag_name": "1.0.0", "published_at": date, "draft": False},
                                 {"tag_name": "2.0.0-rc", "published_at": None, "draft": True}])
            if url.startswith("https://api.github.com/repos/"):
                return Response({"full_name": "example/demo", "html_url": "https://github.com/example/demo",
                                 "owner": {"login": "example"}})
            if url.startswith("https://search.maven.org/solrsearch/select?"):
                if history is not True:
                    return Response(history)
                docs = [{"g": "org.example", "a": "demo", "v": "1.2.3", "timestamp": stamp_of(selected)}]
                if date != selected:
                    docs.append({"g": "org.example", "a": "demo", "v": "1.0.0", "timestamp": stamp_of(date)})
                return Response({"response": {"numFound": len(docs), "docs": docs}})
            raise AssertionError(url)
        return open_request

    def test_additions_versions_and_unchanged_entries(self):
        for files, ecosystem in ((swift_files, "swift"), (gradle_files, "gradle")):
            with self.subTest(ecosystem=ecosystem):
                for before in ({}, files("1.2.2")):
                    deps = vetting.changed_dependencies(before, files())
                    self.assertEqual([(d.ecosystem, d.version) for d in deps], [(ecosystem, "1.2.3")])
                after = {p: t + "\n" for p, t in files().items()}
                opener = mock.Mock()
                self.assertEqual(vetting.vet(files(), after, opener=opener), ((), None))
                opener.assert_not_called()

    def test_manifest_plus_lock_updates_pass_and_manifest_only_fails(self):
        # Swift bump with both Package.swift and Package.resolved
        swift_before = swift_files("1.2.2")
        swift_before["Package.swift"] = '.package(url: "https://github.com/example/demo", from: "1.2.2")'
        swift_after = swift_files("1.2.3")
        swift_after["Package.swift"] = '.package(url: "https://github.com/example/demo", from: "1.2.3")'
        deps = vetting.changed_dependencies(swift_before, swift_after)
        self.assertEqual([(d.ecosystem, d.version) for d in deps], [("swift", "1.2.3")])
        findings, reason = vetting.vet(swift_before, swift_after, now=NOW, opener=self.opener())
        self.assertIsNone(reason)
        self.assertEqual(len(findings), 1)

        # Gradle bump with both build.gradle and gradle.lockfile
        gradle_before = gradle_files("1.2.2")
        gradle_before["build.gradle"] = 'dependencies { implementation "org.example:demo:1.2.2" }'
        gradle_after = gradle_files("1.2.3")
        gradle_after["build.gradle"] = 'dependencies { implementation "org.example:demo:1.2.3" }'
        deps = vetting.changed_dependencies(gradle_before, gradle_after)
        self.assertEqual([(d.ecosystem, d.version) for d in deps], [("gradle", "1.2.3")])
        findings, reason = vetting.vet(gradle_before, gradle_after, now=NOW, opener=self.opener())
        self.assertIsNone(reason)
        self.assertEqual(len(findings), 1)

        # Gradle bump with both libs.versions.toml and gradle/dependency-locks
        gradle_lock_before = {"gradle/dependency-locks/runtime.lockfile": "org.example:demo:1.2.2\n",
                              "gradle/libs.versions.toml": '[versions]\ndemo = "1.2.2"\n'}
        gradle_lock_after = {"gradle/dependency-locks/runtime.lockfile": "org.example:demo:1.2.3\n",
                             "gradle/libs.versions.toml": '[versions]\ndemo = "1.2.3"\n'}
        deps = vetting.changed_dependencies(gradle_lock_before, gradle_lock_after)
        self.assertEqual([(d.ecosystem, d.version) for d in deps], [("gradle", "1.2.3")])

        # Swift and Gradle removals with both manifest and lockfile
        swift_removed = {"Package.swift": "// empty", "Package.resolved": '{"version": 2, "pins": []}'}
        self.assertEqual(vetting.changed_dependencies(swift_before, swift_removed), [])
        gradle_removed = {"build.gradle": "// empty", "gradle.lockfile": "# empty\n"}
        self.assertEqual(vetting.changed_dependencies(gradle_before, gradle_removed), [])

        # Manifest change with unchanged lockfile fails closed
        swift_stale = dict(swift_before)
        swift_stale["Package.swift"] = swift_after["Package.swift"]
        with self.assertRaises(vetting.VettingError):
            vetting.changed_dependencies(swift_before, swift_stale)

        gradle_stale = dict(gradle_before)
        gradle_stale["build.gradle"] = gradle_after["build.gradle"]
        with self.assertRaises(vetting.VettingError):
            vetting.changed_dependencies(gradle_before, gradle_stale)

    def test_gradle_compile_sdk_rewrite_with_catalog_bump_without_lock(self):
        before = GradleCatalogTests.files("22.3.1")
        after = GradleCatalogTests.files("23.0.0")
        declarations = ('plugins { alias(libs.plugins.android.application) }\n'
                        'dependencies { implementation(libs.cast) }\n')
        before["app/build.gradle.kts"] = declarations + "android { compileSdk = 37 }"
        after["app/build.gradle.kts"] = declarations + (
            "android { compileSdk { version = release(37) { minorApiLevel = 1 } } }")
        self.assertEqual([(d.name, d.version) for d in vetting.changed_dependencies(before, after)],
                         [("com.google.android.gms:play-services-cast-framework", "23.0.0")])

    def test_gradle_non_dependency_and_alias_edits_without_lock(self):
        for path in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"):
            for old, new in (
                ('dependencies { implementation("g:a:1") }',
                 '/* explanation */ dependencies { implementation ( "g:a:1" ) }\n'
                 'tasks.register("hello") { doLast { println("hello") } }'),
                ('dependencies { implementation(libs.old) }',
                 'dependencies { implementation(libs.new) }'),
                ('plugins { alias(libs.plugins.old) }',
                 'plugins { alias(libs.plugins.new) apply false }'),
                ('dependencies {}', 'dependencies { implementation(platform(libs.bom)) }'),
            ):
                with self.subTest(path=path, new=new):
                    self.assertEqual(vetting.changed_dependencies({path: old}, {path: new}), [])

    def test_gradle_changed_unresolved_declarations_still_require_lock(self):
        for path in ("build.gradle", "build.gradle.kts", "settings.gradle.kts"):
            for declaration in (
                'dependencies { implementation("g:a:v") }',
                "dependencies { implementation 'g:a:v' }",
                'dependencies { customConfiguration("g:a:v") }',
                'dependencies { implementation(libs.demo) { version { strictly("2") } } }',
                'dependencies { implementation(dynamicDependency) }',
                'plugins { id("org.example.plugin") version "2" }',
                "plugins { id 'org.example.plugin' version '2' }",
                'pluginManagement { plugins { id("org.example.plugin") version "2" } }',
            ):
                with self.subTest(path=path, declaration=declaration):
                    for old in ("", declaration.replace('"2"', '"1"').replace(':v', ':old')):
                        if old == declaration:
                            continue
                        with self.assertRaisesRegex(vetting.VettingError,
                                                   "unresolved Gradle dependency manifest change without lockfile"):
                            vetting.changed_dependencies({path: old}, {path: declaration})
        with self.assertRaises(vetting.VettingError):
            vetting.changed_dependencies({"gradle.properties": "depVersion=1"},
                                         {"gradle.properties": "depVersion=2"})

    def test_swift_schemas_and_gradle_legacy_lock(self):
        for schema in (1, 2, 3):
            self.assertEqual(len(vetting.changed_dependencies({}, swift_files(schema=schema))), 1)
        self.assertEqual(len(vetting.changed_dependencies({}, {
            "gradle/dependency-locks/runtimeClasspath.lockfile": "org.example:demo:1.2.3\n"})), 1)

    def test_paths_enter_shared_gate(self):
        for path in ("Package.swift", "app/Package.resolved", "build.gradle", "build.gradle.kts",
                     "gradle.lockfile", "gradle/dependency-locks/test.lockfile", "gradle/libs.versions.toml"):
            self.assertTrue(vetting.relevant_path(path), f"Expected dependency path: {path}")

    def test_clean_metadata_and_advisory_evidence(self):
        for files in (swift_files, gradle_files):
            findings, reason = vetting.vet({}, files(), now=NOW, opener=self.opener())
            self.assertIsNone(reason)
            self.assertEqual(len(findings), 1)
            report = findings[0].report()
            for value in ("1.2.3", "2020-01-01", "example", "advisories none"):
                self.assertIn(value, report)

    def test_recent_and_advisories_block(self):
        for files in (swift_files, gradle_files):
            for severity in ("HIGH", "CRITICAL", "LOW"):
                findings, reason = vetting.vet({}, files(), now=NOW, opener=self.opener(vulns=[
                    {"id": "OSV-test", "database_specific": {"severity": severity}}]))
                self.assertEqual(bool(reason), severity != "LOW")
                self.assertIn("OSV-test", findings[0].report())
            findings, reason = vetting.vet({}, files(), now=NOW,
                                          opener=self.opener(date="2026-10-19T00:00:00Z"))
            self.assertIn("less than 14 days", reason)
            self.assertTrue(findings[0].recent)

    def test_established_package_with_recent_version_passes_new_package_blocks(self):
        for files in (swift_files, gradle_files):
            with self.subTest(files=files.__name__):
                findings, reason = vetting.vet({}, files(), now=NOW, opener=self.opener(
                    date="2020-01-01T00:00:00Z", selected="2026-10-19T00:00:00Z"))
                self.assertIsNone(reason)
                self.assertFalse(findings[0].recent)
                self.assertIn("first published 2020-01-01", findings[0].report())
                findings, reason = vetting.vet({}, files(), now=NOW, opener=self.opener(
                    date="2026-10-18T00:00:00Z", selected="2026-10-19T00:00:00Z"))
                self.assertIn("less than 14 days", reason)
                self.assertTrue(findings[0].recent)

    def test_invalid_or_missing_release_history_fails_closed(self):
        bad = {
            swift_files: [None, [], {}, "x", [{"draft": False, "published_at": "nope"}],
                          [{"draft": False}], [{"published_at": "2020-01-01T00:00:00Z"}],
                          [{"draft": True, "published_at": None}] * 100],
            gradle_files: [None, {}, {"response": {"numFound": 0, "docs": []}},
                           {"response": {"numFound": 2, "docs": [
                               {"g": "org.example", "a": "demo", "v": "1.2.3", "timestamp": 1}]}},
                           {"response": {"numFound": 2, "docs": [
                               {"g": "org.example", "a": "demo", "v": "1.2.3", "timestamp": 1.6e12},
                               {"g": "org.example", "a": "demo", "v": "1.0.0", "timestamp": "x"}]}},
                           {"response": {"numFound": 1, "docs": [
                               {"g": "other", "a": "demo", "v": "1.2.3", "timestamp": 1.6e12}]}}],
        }
        for files, histories in bad.items():
            for history in histories:
                with self.subTest(files=files.__name__, history=history):
                    with self.assertRaises(vetting.VettingError):
                        vetting.vet({}, files(), now=NOW, opener=self.opener(history=history))

    def gradle_report(self, pom):
        findings, _ = vetting.vet({}, gradle_files(), now=NOW, opener=self.opener(pom=pom))
        return findings[0].report()

    def test_gradle_pom_publisher_and_source(self):
        report = self.gradle_report(self.POM)
        self.assertIn("publisher Example Org; source https://github.com/example/demo", report)
        devs = self.POM.replace("<organization><name>Example Org</name></organization>",
                                "<developers><developer><name>Ada</name></developer>"
                                "<developer><id>bob</id></developer></developers>")
        self.assertIn("publisher Ada, bob;", self.gradle_report(devs))

    def test_gradle_pom_fallback_when_unavailable_or_untrusted(self):
        pom_url = "https://repo1.maven.org/maven2/org/example/demo/1.2.3/demo-1.2.3.pom"
        wrong = self.POM.replace("<artifactId>demo", "<artifactId>other")
        other_group = self.POM.replace("<groupId>org.example", "<groupId>evil.example")
        for label, pom in (("missing", None), ("malformed", "<project>"),
                           ("entity", "<!DOCTYPE x [<!ENTITY a 'b'>]><project/>"),
                           ("empty", "<project><artifactId>demo</artifactId></project>"),
                           ("wrong artifact", wrong), ("wrong group", other_group)):
            with self.subTest(label):
                report = self.gradle_report(pom)
                self.assertIn("publisher Maven Central namespace org.example", report)
                self.assertIn("source " + pom_url, report)

    def test_gradle_pom_server_error_blocks(self):
        clean = self.opener()
        def opener(request, timeout):
            if request.full_url.endswith(".pom"):
                raise HTTPError(request.full_url, 500, "boom", None, None)
            return clean(request, timeout)
        with self.assertRaises(vetting.VettingError):
            vetting.vet({}, gradle_files(), now=NOW, opener=opener)

    def test_missing_metadata_and_endpoint_failures(self):
        for files, endpoint in ((swift_files, "api.github.com"), (gradle_files, "search.maven.org")):
            for opener in (self.opener(date=None), self.opener(broken=endpoint),
                           self.opener(broken="api.osv.dev"), lambda request, timeout: Response({}),
                           lambda request, timeout: Response(None)):
                with self.subTest(files=files.__name__, opener=opener):
                    with self.assertRaises(vetting.VettingError):
                        vetting.vet({}, files(), now=NOW, opener=opener)

    def test_malformed_unresolved_pins_and_manifest_only_changes(self):
        cases = [swift_files(None), swift_files("main"), gradle_files("1.+"),
                 {"Package.resolved": '{"version": 3, "pins": {}}'},
                 {"gradle.lockfile": "not-a-coordinate=runtimeClasspath"},
                 {"Package.swift": '.package(url: "https://github.com/example/demo", from: "1.0.0")'},
                 {"build.gradle": 'dependencies { implementation "org.example:demo:1.+" }'}]
        for files in cases:
            with self.subTest(files=files):
                opener = mock.Mock()
                with self.assertRaises(vetting.VettingError):
                    vetting.vet({}, files, opener=opener)
                opener.assert_not_called()

    def test_swift_revision_must_match_release(self):
        files = swift_files()
        files["Package.resolved"] = files["Package.resolved"].replace("a" * 40, "b" * 40)
        with self.assertRaises(vetting.VettingError):
            vetting.vet({}, files, opener=self.opener())

    def test_invalid_revision_and_version_types_fail_before_network(self):
        for version in (123, [], "1.2", "1.2.3/evil"):
            with self.subTest(version=version):
                opener = mock.Mock()
                with self.assertRaises(vetting.VettingError):
                    vetting.vet({}, swift_files(version), opener=opener)
                opener.assert_not_called()

    def test_wrong_artifact_or_source_metadata_blocks(self):
        for files in (swift_files, gradle_files):
            clean = self.opener()
            def opener(request, timeout):
                response = clean(request, timeout)
                data = json.loads(response.body)
                if "full_name" in data:
                    data["full_name"] = "other/repo"
                if "response" in data:
                    data["response"]["docs"][0]["v"] = "9.0.0"
                return Response(data)
            with self.assertRaises(vetting.VettingError):
                vetting.vet({}, files(), opener=opener)

    def test_missing_source_and_release_http_404_blocks(self):
        for target in ("/repos/example/demo", "/releases/tags/", "search.maven.org"):
            clean = self.opener()
            def opener(request, timeout):
                if target in request.full_url:
                    raise HTTPError(request.full_url, 404, "not found", None, None)
                return clean(request, timeout)
            files = gradle_files() if target == "search.maven.org" else swift_files()
            with self.assertRaises(vetting.VettingError):
                vetting.vet({}, files, opener=opener)


class GradleCatalogTests(unittest.TestCase):
    @staticmethod
    def files(version="23.0.0"):
        return {"gradle/libs.versions.toml": (
            '[versions]\ncast = "' + version + '"\n[libraries]\n'
            'cast = { module = "com.google.android.gms:play-services-cast-framework", version.ref = "cast" }\n')}

    def test_catalog_add_bump_unchanged_removal(self):
        for before in ({}, self.files("22.3.1")):
            deps = vetting.changed_dependencies(before, self.files())
            self.assertEqual([(d.name, d.version) for d in deps],
                             [("com.google.android.gms:play-services-cast-framework", "23.0.0")])
        self.assertEqual(vetting.changed_dependencies(self.files(), self.files()), [])
        self.assertEqual(vetting.changed_dependencies(self.files(), {}), [])
        formatted = {p: t + "\n# comment" for p, t in self.files().items()}
        self.assertEqual(vetting.changed_dependencies(self.files(), formatted), [])

    def test_catalog_bump_ignores_unchanged_bom_managed_aliases(self):
        def catalog(cast_version):
            return {"gradle/libs.versions.toml": (
                '[versions]\n'
                f'cast = "{cast_version}"\n'
                'compose-bom = "2026.10.00"\n'
                '[libraries]\n'
                'androidx-bom = { module = "androidx.compose:compose-bom", version.ref = "compose-bom" }\n'
                'androidx-ui = { group = "androidx.compose.ui", name = "ui" }\n'
                'cast = { module = "com.google.android.gms:play-services-cast-framework", version.ref = "cast" }\n')}

        deps = vetting.changed_dependencies(catalog("22.3.1"), catalog("23.0.0"))
        self.assertEqual([(dep.name, dep.version) for dep in deps],
                         [("com.google.android.gms:play-services-cast-framework", "23.0.0")])

    def test_catalog_bump_ignores_unchanged_exact_version_with_v_prefix(self):
        def catalog(cast_version):
            return {"gradle/libs.versions.toml": (
                '[versions]\n'
                f'cast = "{cast_version}"\n'
                'newpipe = "v0.26.5"\n'
                '[libraries]\n'
                'cast = { module = "com.google.android.gms:play-services-cast-framework", version.ref = "cast" }\n'
                'newpipe = { module = "com.github.TeamNewPipe:NewPipeExtractor", version.ref = "newpipe" }\n')}

        deps = vetting.changed_dependencies(catalog("22.3.1"), catalog("23.0.0"))
        self.assertEqual([(dep.name, dep.version) for dep in deps],
                         [("com.google.android.gms:play-services-cast-framework", "23.0.0")])

    def test_catalog_forms_and_ambiguous_versions(self):
        for entry in ('{ group="org.example", name="demo", version="1.2.3" }',
                      '"org.example:demo:1.2.3"'):
            deps = vetting.changed_dependencies({}, {"gradle/libs.versions.toml":
                                                     '[libraries]\ndemo = ' + entry})
            self.assertEqual(deps[0].version, "1.2.3")
        for version in ("1.+", "latest.release", "1.0-SNAPSHOT"):
            with self.assertRaises(vetting.VettingError):
                vetting.changed_dependencies({}, self.files(version))
        with self.assertRaises(vetting.VettingError):
            vetting.changed_dependencies({}, {"gradle/libs.versions.toml":
                '[libraries]\nx = { module="org.example:demo", version.ref="missing" }'})

    def google_opener(self, *, bad=None, vulnerable=False):
        def opener(request, timeout):
            url = request.full_url
            if url.startswith(("https://repo1.maven.org/", "https://plugins.gradle.org/")):
                raise HTTPError(url, 404, "not found", None, None)
            if "search.maven.org" in url:
                return Response({"response": {"numFound": 0, "docs": []}})
            if url.endswith("maven-metadata.xml"):
                return Response(bad or '<metadata><groupId>com.google.android.gms</groupId>'
                    '<artifactId>play-services-cast-framework</artifactId><versioning><versions>'
                    '<version>9.2.0</version><version>23.0.0</version></versions>'
                    '<lastUpdated>20261019000000</lastUpdated></versioning></metadata>', raw=True)
            if request.get_method() == "HEAD":
                response = Response("")
                response.headers = {"Last-Modified": "Wed, 01 Jan 2020 00:00:00 GMT"}
                return response
            if url.endswith(".pom"):
                return Response('<project><groupId>com.google.android.gms</groupId>'
                    '<artifactId>play-services-cast-framework</artifactId>'
                    '<organization><name>Google</name></organization>'
                    '<scm><url>https://example.test/cast</url></scm></project>', raw=True)
            if "api.osv.dev" in url:
                self.assertEqual(json.loads(request.data)["package"], {
                    "ecosystem": "Maven", "name": "com.google.android.gms:play-services-cast-framework"})
                return Response({"vulns": [{"id": "OSV-test", "database_specific": {
                    "severity": "HIGH"}}]} if vulnerable else {})
            raise AssertionError(url)
        return opener

    def test_google_maven_catalog_vetting(self):
        findings, reason = vetting.vet(self.files("22.3.1"), self.files(),
                                      now=NOW, opener=self.google_opener())
        self.assertIsNone(reason)
        self.assertIn("2020-01-01", findings[0].first_published)
        self.assertEqual(findings[0].publisher, "Google")
        self.assertEqual(findings[0].source, "https://example.test/cast")
        _, reason = vetting.vet({}, self.files(), now=NOW,
                               opener=self.google_opener(vulnerable=True))
        self.assertTrue(reason)

    def test_google_missing_or_mismatched_history_fails_closed(self):
        for bad in ("<metadata/>", "<broken", '<!DOCTYPE x><metadata/>'):
            with self.assertRaises(vetting.VettingError):
                vetting.vet({}, self.files(), now=NOW, opener=self.google_opener(bad=bad))


class MavenRepositoryTests(unittest.TestCase):
    def fixture(self, *, portal=False, missing=False, metadata=None, date="Wed, 01 Jan 2020 00:00:00 GMT",
                indexed_old=False, marker=False):
        group = "com.google.devtools.ksp" if marker else "org.example"
        artifact = "com.google.devtools.ksp.gradle.plugin" if marker else "demo"
        version = "2.3.14" if marker else "1.2.3"
        files = {"gradle.lockfile": f"{group}:{artifact}:{version}=runtimeClasspath\n"}
        base = "https://plugins.gradle.org/m2/" if portal else "https://repo1.maven.org/maven2/"
        calls = []
        def opener(request, timeout):
            url = request.full_url
            calls.append((url, request.get_method()))
            if "search.maven.org" in url:
                docs = ([{"g": group, "a": artifact, "v": "1.0.0", "timestamp": 1577836800000}]
                        if indexed_old else [])
                return Response({"response": {"numFound": len(docs), "docs": docs}})
            if "api.osv.dev" in url:
                return Response({})
            if missing or not url.startswith(base):
                raise HTTPError(url, 404, "not found", None, None)
            if url.endswith("maven-metadata.xml"):
                return Response(metadata if metadata is not None else
                    f"<metadata><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
                    f"<versioning><versions><version>{version}</version></versions>"
                    "</versioning></metadata>", raw=True)
            if request.get_method() == "HEAD":
                response = Response("")
                response.headers = {"Last-Modified": date}
                return response
            if url.endswith(".pom"):
                return Response(f"<project><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
                                f"<version>{version}</version></project>", raw=True)
            raise AssertionError(url)
        return files, opener, calls, base

    def test_unindexed_central_and_portal_versions(self):
        for options in ({}, {"indexed_old": True}, {"marker": True},
                        {"portal": True, "marker": True}):
            with self.subTest(options=options):
                files, opener, calls, base = self.fixture(**options)
                findings, reason = vetting.vet({}, files, now=NOW, opener=opener)
                self.assertIsNone(reason)
                self.assertIn("2020-01-01", findings[0].first_published)
                self.assertTrue(findings[0].source.startswith(base))
                repository = "Gradle Plugin Portal" if options.get("portal") else "Maven Central"
                self.assertIn(repository, findings[0].publisher)
                self.assertTrue(any(url.startswith(base) and method == "HEAD" for url, method in calls))

    def test_missing_or_invalid_repository_evidence_blocks(self):
        for options in ({"missing": True}, {"metadata": "<broken"},
                        {"metadata": "<metadata/>"}, {"date": ""},
                        {"metadata": '<!DOCTYPE x><metadata/>'},
                        {"metadata": "<metadata><groupId>other</groupId><artifactId>demo</artifactId>"
                         "<versioning><versions><version>1.2.3</version></versions></versioning></metadata>"},
                        {"metadata": "<metadata><groupId>org.example</groupId><artifactId>demo</artifactId>"
                         "<versioning><versions><version>1.2.2</version></versions></versioning></metadata>"}):
            with self.subTest(options=options):
                files, opener, _, _ = self.fixture(**options)
                with self.assertRaises(vetting.VettingError):
                    vetting.vet({}, files, now=NOW, opener=opener)

    def test_transport_retry_recovers_and_is_bounded_at_each_request_kind(self):
        for target in ("search.maven.org", "maven-metadata.xml", ".pom"):
            for recover in (True, False):
                with self.subTest(target=target, recover=recover):
                    files, clean, _, _ = self.fixture()
                    attempts = []
                    def opener(request, timeout):
                        if target in request.full_url and (target != ".pom" or request.get_method() == "HEAD"):
                            attempts.append(request.full_url)
                            if not recover or len(attempts) == 1:
                                raise TimeoutError("registry timed out")
                        return clean(request, timeout)
                    if recover:
                        _, reason = vetting.vet({}, files, now=NOW, opener=opener)
                        self.assertIsNone(reason)
                    else:
                        with self.assertRaises(vetting.VettingError):
                            vetting.vet({}, files, now=NOW, opener=opener)
                    self.assertEqual(len(attempts), 2)


ECOSYSTEM_FILES = {"npm": npm_files, "pypi": python_files,
                   "swift": swift_files, "gradle": gradle_files}
BLOCKERS = ("nonexistent", "recent", "high", "critical", "identity",
            "version", "registry", "osv")


def completion_fixture(ecosystem, scenario="clean", date="2020-01-01T00:00:00Z"):
    """Fresh manifest and HTTP fixtures shared by checker and real ship tests."""
    files = ECOSYSTEM_FILES[ecosystem]()
    if scenario == "identity":
        files = {
            "npm": {"package.json": '{"dependencies":{"demo":"github:example/demo"}}'},
            "pypi": {"requirements.txt": "https://example.test/unknown.whl"},
            "swift": {"Package.resolved": json.dumps({"version": 3, "pins": [{
                "kind": "remoteSourceControl", "state": {"version": "1.2.3"}}]})},
            "gradle": {"gradle.lockfile": "unknown=runtimeClasspath"},
        }[ecosystem]
    elif scenario == "version":
        if ecosystem == "npm":
            del files["package-lock.json"]
        elif ecosystem == "pypi":
            del files["uv.lock"]
        elif ecosystem == "swift":
            files = swift_files(None)
        else:
            files = gradle_files("1.+")
    if scenario == "recent":
        date = "2026-10-07T12:00:00Z"  # exactly 13 days before NOW
    vulns = ([{"id": "OSV-completion", "database_specific": {"severity": scenario.upper()}}]
             if scenario in ("high", "critical") else [])
    basic, _ = DependencyVettingTests().opener(npm_date=date, pypi_date=date, vulns=vulns)
    resolved = SwiftGradleTests().opener(date=date, vulns=vulns)

    def opener(request, timeout):
        osv = request.full_url == "https://api.osv.dev/v1/query"
        if scenario == "nonexistent" and not osv:
            raise HTTPError(request.full_url, 404, "not found", None, None)
        if (scenario == "registry" and not osv) or (scenario == "osv" and osv):
            raise URLError("fixture lookup unavailable")
        return (basic if ecosystem in ("npm", "pypi") else resolved)(request, timeout)

    return files, opener


class CompletionEvidenceTests(unittest.TestCase):
    def test_report_fields_for_every_ecosystem(self):
        identities = {"npm": "safe-package@1.2.3", "pypi": "requests@2.31.0",
                      "swift": "https://github.com/example/demo@1.2.3",
                      "gradle": "org.example:demo@1.2.3"}
        metadata = {"npm": ("Publisher", "https://example.test/source"),
                    "pypi": ("Publisher", "https://example.test/source"),
                    "swift": ("example", "https://github.com/example/demo"),
                    "gradle": ("Example Org", "https://github.com/example/demo")}
        for ecosystem in ECOSYSTEM_FILES:
            for scenario in ("clean", "high", "critical"):
                with self.subTest(ecosystem=ecosystem, scenario=scenario):
                    files, opener = completion_fixture(ecosystem, scenario)
                    findings, reason = vetting.vet({}, files, now=NOW, opener=opener)
                    self.assertEqual(bool(reason), scenario != "clean")
                    report = findings[0].report()
                    for value in (ecosystem, identities[ecosystem], *metadata[ecosystem],
                                  "2020-01-01T00:00:00+00:00", "publisher", "source",
                                  "advisories none" if scenario == "clean"
                                  else f"OSV-completion ({scenario})"):
                        self.assertIn(value, report)

    def test_missing_optional_publisher_source_are_reported_as_unavailable(self):
        for ecosystem in ("npm", "pypi"):
            with self.subTest(ecosystem=ecosystem):
                files, clean = completion_fixture(ecosystem)
                def opener(request, timeout):
                    data = json.loads(clean(request, timeout).body)
                    for key in ("maintainers", "repository"):
                        data.pop(key, None)
                    if "info" in data:
                        data["info"] = {}
                    return Response(data)
                findings, reason = vetting.vet({}, files, now=NOW, opener=opener)
                self.assertIsNone(reason)  # legitimacy remains a review judgment
                self.assertIn("publisher unavailable; source unavailable", findings[0].report())

    def test_pypi_pep621_metadata_resolves_publisher_and_source(self):
        cases = ({"Code": "https://example.test/code"}, {"GitHub": "https://example.test/gh"},
                 {"GitLab": "https://example.test/gl"}, {"Bitbucket": "https://example.test/bb"},
                 {"Homepage": "https://example.test/home"})
        for urls in cases:
            with self.subTest(urls=urls):
                files, clean = completion_fixture("pypi")
                def opener(request, timeout, urls=urls):
                    data = json.loads(clean(request, timeout).body)
                    if "info" in data:
                        data["info"] = {"author": None, "maintainer": None, "home_page": None,
                                        "author_email": "Maintainer <m@example.com>",
                                        "project_urls": urls}
                    return Response(data)
                findings, reason = vetting.vet({}, files, now=NOW, opener=opener)
                self.assertIsNone(reason)
                report = findings[0].report()
                self.assertIn("publisher Maintainer <m@example.com>", report)
                self.assertIn(next(iter(urls.values())), report)
                self.assertNotIn("unavailable", report)

    def test_publication_age_and_eligible_time(self):
        # 6 days ago: recent, age-only block, eligible ~8 days from NOW
        six_days_ago = (NOW - timedelta(days=6)).isoformat()
        files, opener = completion_fixture("npm", date=six_days_ago)
        res = vetting.vet({}, files, now=NOW, opener=opener)
        findings, reason = res[0], res[1]
        self.assertEqual(len(findings), 1)
        self.assertTrue(findings[0].recent)
        self.assertTrue(findings[0].blocked)
        self.assertIn("published less than 14 days ago: safe-package", reason)
        self.assertNotIn("high/critical advisory", reason)
        expected_eligible = (NOW - timedelta(days=6) + vetting.MIN_AGE).isoformat()
        self.assertEqual(findings[0].eligible_at, expected_eligible)
        self.assertEqual(getattr(res, "eligible_at", None), expected_eligible)

        # 13 days ago: recent, age-only block, eligible ~1 day from NOW
        thirteen_days_ago = (NOW - timedelta(days=13)).isoformat()
        files13, opener13 = completion_fixture("npm", date=thirteen_days_ago)
        res13 = vetting.vet({}, files13, now=NOW, opener=opener13)
        self.assertTrue(res13[0][0].recent)
        expected_eligible13 = (NOW - timedelta(days=13) + vetting.MIN_AGE).isoformat()
        self.assertEqual(res13[0][0].eligible_at, expected_eligible13)

        # Exactly 14 days ago: not recent, not blocked by age
        fourteen_days_ago = (NOW - timedelta(days=14)).isoformat()
        files14, opener14 = completion_fixture("npm", date=fourteen_days_ago)
        res14 = vetting.vet({}, files14, now=NOW, opener=opener14)
        self.assertFalse(res14[0][0].recent)
        self.assertFalse(res14[0][0].blocked)
        self.assertIsNone(res14[1])
        self.assertIsNone(res14[0][0].eligible_at)
        self.assertIsNone(getattr(res14, "eligible_at", None))

        # 6 days ago with high advisory: recent and blocked, but eligible_at is None due to advisory
        files_vuln, opener_vuln = completion_fixture("npm", scenario="high", date=six_days_ago)
        res_vuln = vetting.vet({}, files_vuln, now=NOW, opener=opener_vuln)
        self.assertTrue(res_vuln[0][0].recent)
        self.assertTrue(res_vuln[0][0].blocked)
        self.assertIn("high/critical advisory", res_vuln[1])
        self.assertIn("published less than 14 days ago", res_vuln[1])
        self.assertIsNone(res_vuln[0][0].eligible_at)
        self.assertIsNone(getattr(res_vuln, "eligible_at", None))

    def test_transient_error_classification(self):
        files, _ = completion_fixture("npm")
        def timeout_opener(request, timeout):
            raise TimeoutError("connection timed out")

        with self.assertRaises(vetting.VettingError) as cm:
            vetting.vet({}, files, now=NOW, opener=timeout_opener)
        self.assertTrue(vetting.is_transient_error(cm.exception))
        self.assertTrue(getattr(cm.exception, "transient", False))



WRAPPER_SUM = "a" * 64
JAR_SUM = "b" * 64
WRAPPER_PATH = "gradle/wrapper/gradle-wrapper.properties"
JAR_PATH = "gradle/wrapper/gradle-wrapper.jar"


def wrapper_files(version="9.9.1", sum_=WRAPPER_SUM, url=None, jar=None):
    url = url or f"https\\://services.gradle.org/distributions/gradle-{version}-bin.zip"
    text = f"distributionBase=GRADLE_USER_HOME\ndistributionUrl={url}\n"
    if sum_:
        text += f"distributionSha256Sum={sum_}\n"
    files = {WRAPPER_PATH: text}
    if jar:
        files[JAR_PATH] = "sha256:" + jar
    return files


class GradleWrapperTests(unittest.TestCase):
    def opener(self, build_time="20260101120000+0000", delegate=None, **flags):
        calls = []

        def open_request(request, timeout):
            url = request.full_url
            calls.append(url)
            if url == "https://services.gradle.org/versions/all":
                entry = {"version": "9.9.1", "buildTime": build_time, "snapshot": False,
                         "nightly": False, "releaseNightly": False, "broken": False,
                         "activeRc": False, "rcFor": "", "milestoneFor": "",
                         "checksumUrl": "https://services.gradle.org/distributions/gradle-9.9.1-bin.zip.sha256",
                         "wrapperChecksumUrl": "https://services.gradle.org/distributions/gradle-9.9.1-wrapper.jar.sha256"}
                entry.update(flags)
                return Response([{"version": "9.10-rc-1", "rcFor": "9.10"}, entry])
            if url.endswith("-bin.zip.sha256") or url.endswith("-all.zip.sha256"):
                return Response(WRAPPER_SUM + "\n", raw=True)
            if url.endswith("-wrapper.jar.sha256"):
                return Response(JAR_SUM, raw=True)
            if url == "https://api.osv.dev/v1/query":
                payload = json.loads(request.data)
                if payload["package"]["name"] == "org.gradle:gradle-tooling-api":
                    self.assertEqual(payload["package"]["ecosystem"], "Maven")
                    self.assertEqual(payload["version"], "9.9.1")
                    return Response({"vulns": []})
            if delegate:
                return delegate(request, timeout)
            raise AssertionError(url)
        return open_request, calls

    def test_relevant_path_covers_wrapper_files(self):
        for path in ("gradle/wrapper/gradle-wrapper.properties",
                     "android/gradle/wrapper/gradle-wrapper.properties",
                     "gradle/wrapper/gradle-wrapper.jar"):
            self.assertTrue(vetting.relevant_path(path), "wrapper file must be vetted")

    def test_changed_dependencies_reports_wrapper_bump(self):
        deps = vetting.changed_dependencies(wrapper_files("9.8.2"), wrapper_files())
        self.assertEqual([(d.ecosystem, d.name, d.version) for d in deps],
                         [("gradle-wrapper", "gradle", "9.9.1")])

    def test_wrapper_only_bump_is_vetted_and_reported(self):
        opener, _ = self.opener()
        findings, reason = vetting.vet(wrapper_files("9.8.2"), wrapper_files(), now=NOW, opener=opener)
        self.assertIsNone(reason)
        report = findings[0].report()
        self.assertIn("gradle-wrapper gradle@9.9.1: first published 2026-01-01T12:00:00+00:00", report)
        self.assertIn("publisher Gradle Inc.", report)
        self.assertIn("source https://services.gradle.org/distributions/gradle-9.9.1-bin.zip", report)
        self.assertIn("advisories none", report)
        self.assertIn(f"distributionSha256Sum {WRAPPER_SUM} (verified)", report)

    def test_recent_wrapper_is_blocked_with_eligible_at(self):
        opener, _ = self.opener(build_time="20261020000000+0000")
        result = vetting.vet(wrapper_files("9.8.2"), wrapper_files(), now=NOW, opener=opener)
        self.assertIn("published less than 14 days ago", result.reason)
        self.assertEqual(result.eligible_at, "2026-11-03T00:00:00+00:00")

    def test_absent_checksum_is_recorded_not_blocking(self):
        opener, _ = self.opener()
        findings, reason = vetting.vet({}, wrapper_files(sum_=None), now=NOW, opener=opener)
        self.assertIsNone(reason)
        self.assertIn("distributionSha256Sum absent", findings[0].report())

    def test_checksum_mismatch_fails_closed(self):
        opener, _ = self.opener()
        with self.assertRaisesRegex(vetting.VettingError, "distributionSha256Sum does not match"):
            vetting.vet({}, wrapper_files(sum_="c" * 64), now=NOW, opener=opener)

    def test_unparseable_or_unofficial_url_fails_closed(self):
        for url in ("https\\://mirror.example.com/gradle-9.9.1-bin.zip",
                    "file\\:///tmp/gradle-9.9.1-bin.zip",
                    "https\\://services.gradle.org/distributions/gradle-latest-bin.zip", None):
            with self.subTest(url=url):
                files = {WRAPPER_PATH: "distributionBase=GRADLE_USER_HOME\n"
                         + (f"distributionUrl={url}\n" if url else "")}
                with self.assertRaisesRegex(
                        vetting.VettingError,
                        f"unparseable or non-official Gradle distributionUrl in {WRAPPER_PATH}"):
                    vetting.changed_dependencies({}, files)

    def test_not_final_or_missing_release_fails_closed(self):
        for flags in ({"snapshot": True}, {"rcFor": "9.9.1"}):
            opener, _ = self.opener(**flags)
            with self.assertRaisesRegex(vetting.VettingError, "not a final release"):
                vetting.vet({}, wrapper_files(), now=NOW, opener=opener)
        opener, _ = self.opener()
        with self.assertRaisesRegex(vetting.VettingError, "unresolved Gradle release"):
            vetting.vet({}, wrapper_files("9.9.2"), now=NOW, opener=opener)

    def test_jar_with_version_bump_is_checked(self):
        opener, _ = self.opener()
        before, after = wrapper_files("9.8.2", jar="d" * 64), wrapper_files(jar=JAR_SUM)
        findings, reason = vetting.vet(before, after, now=NOW, opener=opener)
        self.assertIsNone(reason)
        self.assertIn("wrapper jar sha256 verified", findings[0].report())
        with self.assertRaisesRegex(vetting.VettingError, "gradle-wrapper.jar sha256 does not match"):
            vetting.vet(before, wrapper_files(jar="e" * 64), now=NOW, opener=opener)

    def test_jar_without_version_bump_fails_closed(self):
        before, after = wrapper_files(jar="d" * 64), wrapper_files(jar=JAR_SUM)
        with self.assertRaisesRegex(vetting.VettingError, "changed without a Gradle wrapper version"):
            vetting.changed_dependencies(before, after)
        jar_only = {JAR_PATH: "sha256:" + JAR_SUM}
        with self.assertRaisesRegex(vetting.VettingError, "changed without a Gradle wrapper version"):
            vetting.changed_dependencies({}, jar_only)

    def test_wrapper_plus_library_bump_reports_both(self):
        library = SwiftGradleTests()
        opener, _ = self.opener(delegate=library.opener())
        before = {**wrapper_files("9.8.2"), **gradle_files("1.2.2")}
        after = {**wrapper_files(), **gradle_files("1.2.3")}
        # The library opener asserts OSV version 1.2.3 for non-wrapper packages.
        findings, reason = vetting.vet(before, after, now=NOW, opener=opener)
        self.assertIsNone(reason)
        reports = [f.report() for f in findings]
        self.assertTrue(any(r.startswith("gradle-wrapper gradle@9.9.1:") for r in reports))
        self.assertTrue(any(r.startswith("gradle org.example:demo@1.2.3:") for r in reports))


if __name__ == "__main__":
    unittest.main()
