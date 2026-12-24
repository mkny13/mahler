"""Current credential boundaries: synthetic fixtures and mocked external calls."""

import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import tests
from mahler import backup, config, github_app
from mahler.gh import GHError


class CredentialBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_restore_stderr_redacts_encoded_and_decoded_url_credentials(self):
        url = "postgresql://test%20user:test%40password@direct.invalid/db"
        env_file = self.root / "env"
        env_file.write_text(f"DATABASE_URL={url}\n")
        spec = {"name": "sample", "env_file": str(env_file)}

        def execute(argv, **kwargs):
            if argv[0] == "pg_dump":
                Path(argv[-1]).write_bytes(b"synthetic")
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(
                argv, 1, "", f"{url} test%20user test user test%40password test@password")

        with patch.dict(os.environ, {}, clear=True), \
                patch.object(backup, "tool", side_effect=lambda name, spec: name), \
                patch.object(backup.subprocess, "run", side_effect=execute):
            with self.assertRaises(backup.BackupError) as caught:
                backup.backup_postgres("project", spec, root=str(self.root / "backups"))
        message = str(caught.exception)
        for value in (url, "test%20user", "test user", "test%40password", "test@password"):
            self.assertNotIn(value, message)
        self.assertIn("dump unreadable", message)
        self.assertEqual(list((self.root / "backups" / "project").iterdir()), [])

    def test_read_scope_never_reuses_write_scope_after_exchange_failure(self):
        app = github_app.Installation(1, 2, "/synthetic/key", self.root / "cache")
        response = {"token": "synthetic-write-token", "expires_at": "2099-01-01T00:00:00Z"}
        read_scope = github_app.permissions_for_role("build")
        with patch.object(app, "_jwt", return_value="synthetic-jwt"), \
                patch.object(github_app.urllib.request, "urlopen",
                             return_value=io.BytesIO(json.dumps(response).encode())) as http:
            self.assertEqual(app.agent_token("project"), response["token"])
            http.side_effect = OSError("synthetic transport failure")
            with self.assertRaises(GHError) as caught:
                app.agent_token("project", permissions=read_scope)
            self.assertNotIn(response["token"], str(caught.exception))
            self.assertEqual(http.call_count, 2)
            payload = json.loads(http.call_args.args[0].data)
            self.assertEqual(payload["repositories"], ["project"])
            self.assertEqual(payload["permissions"]["issues"], "read")
            self.assertNotIn("write", payload["permissions"].values())

    def test_failed_private_replacement_preserves_old_file_and_cleans_temporary(self):
        old_umask = os.umask(0)
        self.addCleanup(os.umask, old_umask)
        path = self.root / "state" / "settings.toml"
        with patch.object(config, "STATE", str(self.root)):
            config._write_private(str(path), "old contents")
            with patch.object(config.os, "replace", side_effect=OSError("synthetic failure")):
                with self.assertRaises(OSError):
                    config._write_private(str(path), "new contents")
        self.assertEqual(path.read_text(), "old contents")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(list(path.parent.iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
