"""The credits gateway outlives the tick that launches a run (mahler#951).

Trial 3 (run 11765): the gateway was a thread in the one-shot `mahler tick`
process, so it vanished seconds after the run started and every later request
got ECONNREFUSED. These tests use a temp MAHLER_HOME and never touch the real
keychain, network or ~/.mahler.
"""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

import tests  # noqa: F401 — points config at throwaway state before anything reads it
from mahler import api_credits, config, finalize, runner, scheduler
from mahler.ledger import Ledger, iso

from test_api_credits import BASE_TOML, Ctx, load
from test_verify_fallback import FakeGH

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TokenStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "mahler.db")
        self.a, self.b = Ledger(self.path), Ledger(self.path)   # two processes' connections
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)

    def test_a_token_registered_on_one_connection_is_honoured_on_another(self):
        token = api_credits._TokenStore(self.a, "g").register(7)
        other = api_credits._TokenStore(self.b, "g")
        self.assertEqual(other.lookup(token), 7)
        self.assertIsNone(other.lookup("not-a-token"))

    def test_revoke_forgets_every_token_of_the_run_and_only_that_run(self):
        store = api_credits._TokenStore(self.a, "g")
        first, second, other = store.register(7), store.register(7), store.register(8)
        store.revoke(7)
        reader = api_credits._TokenStore(self.b, "g")
        self.assertIsNone(reader.lookup(first))
        self.assertIsNone(reader.lookup(second))
        self.assertEqual(reader.lookup(other), 8)

    def test_only_a_hash_of_the_token_is_stored(self):
        token = api_credits._TokenStore(self.a, "g").register(7)
        rows = self.a.con.execute("SELECT key, value FROM kv").fetchall()
        self.assertFalse(any(token in f"{r['key']}{r['value']}" for r in rows))

    def test_tokens_are_namespaced_by_group(self):
        token = api_credits._TokenStore(self.a, "g1").register(7)
        self.assertIsNone(api_credits._TokenStore(self.b, "g2").lookup(token))


class EnsureGatewayProcessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(config, "STATE", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cfg = load()
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.name = "work-claude-api"
        self.pconf = self.cfg["platforms"][self.name]
        self.group = self.pconf["credit_pool"]["group"]
        self.state_path, _ = api_credits._gateway_files(self.group)

    def write_state(self, port=4321, started="s1"):
        with open(self.state_path, "w") as fh:
            json.dump({"pid": 1, "port": port, "started": started}, fh)

    def test_reuses_a_gateway_that_answers_for_this_group(self):
        self.write_state()
        spawned = []
        gw = api_credits.ensure_gateway_process(
            Ctx(self.cfg, self.led), self.name, self.pconf,
            spawn=lambda *a: spawned.append(a), healthy=lambda h, p, g: p == 4321)
        self.assertEqual(gw.port, 4321)
        self.assertEqual(spawned, [])

    def test_starts_a_new_gateway_when_the_recorded_one_is_dead(self):
        self.write_state(port=4321, started="old")
        up = {"on": False}

        def spawn(name, log):
            self.write_state(port=5555, started="new")
            up["on"] = True

        gw = api_credits.ensure_gateway_process(
            Ctx(self.cfg, self.led), self.name, self.pconf, spawn=spawn,
            healthy=lambda h, p, g: up["on"] and p == 5555, sleep=lambda s: None)
        self.assertEqual(gw.port, 5555)

    def test_a_gateway_that_never_comes_up_fails_the_launch(self):
        with self.assertRaisesRegex(RuntimeError, "did not start"):
            api_credits.ensure_gateway_process(
                Ctx(self.cfg, self.led), self.name, self.pconf, spawn=lambda *a: None,
                healthy=lambda *a: False, sleep=lambda s: None, timeout=0.01)

    def test_a_stale_state_file_is_not_trusted_without_a_health_answer(self):
        self.write_state(port=4321, started="old")
        with self.assertRaises(RuntimeError):
            api_credits.ensure_gateway_process(
                Ctx(self.cfg, self.led), self.name, self.pconf, spawn=lambda *a: None,
                healthy=lambda *a: False, sleep=lambda s: None, timeout=0.01)

    def test_a_launch_always_starts_the_process_whatever_the_ledger(self):
        on_disk = Ledger(os.path.join(self.tmp.name, "mahler.db"))
        self.addCleanup(on_disk.close)
        for led in (self.led, on_disk):
            with self.subTest(path=led.path):
                launched = []

                def spawn(name, _log):
                    launched.append(name)
                    self.write_state(port=5555, started=led.path)

                with mock.patch.object(api_credits, "_spawn_gateway", spawn), \
                        mock.patch.object(api_credits, "gateway_healthy",
                                          lambda h, p, g: bool(launched) and p == 5555):
                    gw = api_credits.gateway_for_run(Ctx(self.cfg, led), self.name, self.pconf)
                self.assertEqual(launched, [self.name])
                self.assertIsInstance(gw, api_credits.RemoteGateway)
                self.assertEqual(gw.port, 5555)
                token = gw.register(41)
                self.assertEqual(api_credits._TokenStore(led, self.group).lookup(token), 41)


class GatewayOutlivesLauncherTest(unittest.TestCase):
    """The regression itself: a real separate process, a launcher that exits.

    The scripts share the MAHLER_HOME they are given, so they must not import a test
    module: that would move each one to its own throwaway state (mahler#2343)."""

    DRIVER = textwrap.dedent('''
        import json, os, subprocess, sys
        from types import SimpleNamespace
        sys.path.insert(0, {repo!r})
        from mahler import api_credits, config
        from mahler.ledger import Ledger

        def spawn(name, log):
            # the same detachment _spawn_gateway uses, minus the keychain read
            subprocess.Popen([sys.executable, {serve!r}], stdin=subprocess.DEVNULL,
                             stdout=open(log, "ab"), stderr=subprocess.STDOUT,
                             start_new_session=True, close_fds=True)

        cfg = config.load(config.CONFIG_PATH)
        led = Ledger(config.DB_PATH)
        name = "work-claude-api"
        gw = api_credits.ensure_gateway_process(SimpleNamespace(cfg=cfg, led=led), name,
                                                cfg["platforms"][name], spawn=spawn)
        state_path, _ = api_credits._gateway_files(cfg["platforms"][name]["credit_pool"]["group"])
        # Checked here, while the health check has only just reset the idle clock.
        print(json.dumps({{"port": gw.port, "token": gw.register(41),
                          "state_written": os.path.exists(state_path)}}))
        led.close()
    ''')

    SERVE = textwrap.dedent('''
        import functools, socketserver, sys
        sys.path.insert(0, {repo!r})
        from unittest import mock
        # Server shutdown otherwise waits out serve_forever's 0.5 s poll before the
        # state file is removed.
        socketserver.BaseServer.serve_forever = functools.partialmethod(
            socketserver.BaseServer.serve_forever, poll_interval=0.05)
        from mahler import api_credits, config
        cfg = config.load(config.CONFIG_PATH)
        with mock.patch.object(api_credits, "api_key_for_run", return_value="not-a-real-key"):
            api_credits.run_gateway_process(cfg, "work-claude-api", idle_seconds={idle}, poll={poll})
    ''')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = dict(os.environ, MAHLER_HOME=self.tmp.name)
        self.serve = os.path.join(self.tmp.name, "serve.py")
        self.driver = os.path.join(self.tmp.name, "driver.py")
        with open(os.path.join(self.tmp.name, "config.toml"), "w") as fh:
            fh.write(BASE_TOML)
        self.write_serve(idle=3)
        with open(self.driver, "w") as fh:
            fh.write(self.DRIVER.format(repo=REPO, serve=self.serve))
        self.group = load()["platforms"]["work-claude-api"]["credit_pool"]["group"]
        with mock.patch.object(config, "STATE", self.tmp.name):
            self.state_path, _ = api_credits._gateway_files(self.group)
        self.addCleanup(self.stop_gateway)

    def write_serve(self, idle, poll=0.2):
        with open(self.serve, "w") as fh:
            fh.write(self.SERVE.format(repo=REPO, idle=idle, poll=poll))

    def launch(self):
        out = subprocess.run([sys.executable, self.driver], env=self.env, capture_output=True,
                             text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])   # the launcher has now exited

    def stop_gateway(self):
        try:
            with open(self.state_path) as fh:
                os.kill(json.load(fh)["pid"], 15)
        except (OSError, ValueError, KeyError):
            pass

    def wait_until(self, check, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.1)
        return False

    def post(self, port, token):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            body = json.dumps({"model": "not-an-approved-model", "max_tokens": 10,
                               "messages": [{"role": "user", "content": "hi"}]})
            conn.request("POST", "/v1/messages", body=body,
                         headers={"x-api-key": token, "content-type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            return resp.status
        finally:
            conn.close()

    def test_the_gateway_keeps_serving_after_the_launching_process_exits(self):
        info = self.launch()
        self.assertTrue(api_credits.gateway_healthy("127.0.0.1", info["port"], self.group))
        # The registered token is honoured (400: well-formed but model not approved), a
        # forged one is not (401). Neither reaches Anthropic.
        self.assertEqual(self.post(info["port"], info["token"]), 400)
        self.assertEqual(self.post(info["port"], "forged"), 401)

    def test_an_idle_gateway_with_no_active_run_exits_and_removes_its_state(self):
        self.write_serve(idle=0.5, poll=0.05)
        self.assertTrue(self.launch()["state_written"])
        self.assertTrue(self.wait_until(lambda: not os.path.exists(self.state_path)),
                        "the idle gateway should have exited")


class GatewayFailureEndingTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load()
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.pconf = self.cfg["platforms"]["work-claude-api"]
        self.ctx = Ctx(self.cfg, self.led)

    def run_row(self):
        rid = self.led.create_run(project="work-only", number=1, role="build",
                                  platform="work-claude-api", status="ended", epoch=0)
        return {"id": rid, "platform": "work-claude-api", "log_path": None}

    def test_a_refused_connection_is_flagged_and_pinged_once(self):
        log = {"last_text": "API Error: Connection refused — a firewall (ECONNREFUSED)"}
        api_credits.after_run(self.ctx, self.run_row(), self.pconf, log)
        self.assertTrue(log.get("gateway_failed"))
        self.assertEqual(len(self.ctx.pings), 1)
        self.assertIn("gateway unreachable", self.ctx.pings[0][0])

    def test_an_ordinary_ending_is_not_flagged(self):
        log = {"last_text": "STATUS: DONE added the docs"}
        api_credits.after_run(self.ctx, self.run_row(), self.pconf, log)
        self.assertFalse(log.get("gateway_failed"))
        self.assertEqual(self.ctx.pings, [])


class GatewayFailureFinalizeTest(unittest.TestCase):
    """A build run that ends in an error with no STATUS line normally gets the
    verify-green fallback (D18). One that lost its gateway must not: its
    half-done work can pass verify without being finished (mahler#951)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = load()
        self.cfg["projects"]["work-only"].update(path=self.tmp, repo="x/y", verify="true")
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)

    def finalize_run(self, error):
        """Finalize a build run that died on `error`, with one saved commit and a
        green verify on offer. -> the mocks for _try_verify_fallback and ping."""
        self.led.upsert_item("work-only", 1, state="working", sorted_at=iso(self.led.now()))
        run_id = self.led.create_run(project="work-only", number=1, role="build",
                                     platform="work-claude-api", status="running", epoch=1)
        lease, _ = self.led.claim("work-only", 1, f"run:{run_id}", "auto", 30, run_id=run_id)
        log, exit_path = os.path.join(self.tmp, "agent.log"), os.path.join(self.tmp, "exit")
        with open(log, "w") as fh:
            fh.write(json.dumps({"type": "result", "is_error": True, "errors": [error]}) + "\n")
        with open(exit_path, "w") as fh:
            fh.write("1\n")
        self.led.update_run(run_id, epoch=lease["epoch"], worktree=os.path.join(self.tmp, "wt"),
                            branch="mahler/1-x", log_path=log, status_path=exit_path)
        saved = {"ref": "mahler/snapshot/1-run", "sha": "abc", "ahead": 1, "stat": None}
        with mock.patch.object(self.ctx, "gh", return_value=FakeGH()), \
                mock.patch.object(self.ctx, "ping") as ping, \
                mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "commits_ahead", return_value=1), \
                mock.patch.object(runner, "reap_run_worktree"), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(finalize, "_try_verify_fallback", return_value=True) as fallback:
            finalize.finalize(self.ctx, self.led.run(run_id))
        self.assertEqual(self.led.run(run_id)["status"], "ended")
        return fallback, ping

    def test_a_gateway_failure_is_retried_without_the_verify_green_fallback(self):
        fallback, ping = self.finalize_run("API Error: Connection refused (ECONNREFUSED)")
        self.assertIn("gateway unreachable", ping.call_args_list[0].args[0])
        fallback.assert_not_called()
        item = self.led.item("work-only", 1)
        self.assertEqual((item["state"], item["attempts"]), ("ready", 1))

    def test_the_same_run_without_a_gateway_failure_gets_the_fallback(self):
        fallback, ping = self.finalize_run("the agent process crashed")
        self.assertNotIn("gateway unreachable", str(ping.call_args_list))
        fallback.assert_called_once()
        item = self.led.item("work-only", 1)
        self.assertEqual((item["state"], item["attempts"]), ("verifying", 0))


if __name__ == "__main__":
    unittest.main()
