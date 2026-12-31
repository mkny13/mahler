"""Headless Chrome journey for backlog attachment selection, paste and drop."""

import http.server
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from tests.test_console import make_cfg, make_led
from mahler.console import page, state

MOCK = r"""
window.requests = [];
window.fetch = async (url, options) => {
  const body = options && options.body ? JSON.parse(options.body) : {};
  if (String(url) === "/api/attach") {
    window.requests.push({url, body});
    return {json: async () => ({ok: true, id: "attachment-" + window.requests.length, name: body.name})};
  }
  if (String(url) === "/api/queue_move") {
    window.movePayload = body;
    return new Promise(() => {});
  }
  if (String(url) === "/api/capture") window.capturePayload = body;
  return {json: async () => ({ok: true}), text: async () => ""};
};
"""

JOURNEY = r"""
(async () => {
  const check = (v, m) => { if (!v) throw Error(m); };
  const wait = async (test) => {
    const deadline = Date.now() + 30000;
    while (Date.now() < deadline) {
      if (test()) return;
      await new Promise(resolve => setTimeout(resolve, 10));
    }
    throw Error("timed out waiting for upload");
  };
  const cap = document.querySelector("[data-backlog-add]");
  const filter = document.querySelector('[data-backlog-filter="mahler"]');
  filter.click();
  check(filter.getAttribute("aria-pressed") === "true", "project filter not selected");
  check([...document.querySelectorAll('[data-backlog-project="groundwork"]')].every(row => row.hidden),
        "project filter did not hide other project");
  filter.click();
  check(filter.getAttribute("aria-pressed") === "false", "project filter did not clear");
  const move = document.querySelector('[data-act="queue_move"][data-direction="down"]:not([disabled])');
  check(move, "no movable backlog item");
  move.click();
  check(window.movePayload && window.movePayload.direction === "down" &&
        Array.isArray(window.movePayload.order) && window.movePayload.order.length === 2,
        "move did not send the lane snapshot");
  const input = cap.querySelector(".attach-in"), id = cap.querySelector(".attach-id");
  const file = new File(["image"], "shot.png", {type: "image/png"});
  const transfer = () => { const data = new DataTransfer(); data.items.add(file); return data; };
  let picker = false;
  input.click = () => { picker = true; };
  cap.querySelector("[data-attach]").click();
  check(picker, "attach button did not open picker");
  input.files = transfer().files; input.dispatchEvent(new Event("change", {bubbles: true}));
  await wait(() => id.value === "attachment-1");
  const paste = new ClipboardEvent("paste", {bubbles: true, cancelable: true, clipboardData: transfer()});
  cap.querySelector("textarea").dispatchEvent(paste);
  check(paste.defaultPrevented, "paste not handled");
  await wait(() => id.value === "attachment-2");
  const drop = new DragEvent("drop", {bubbles: true, cancelable: true, dataTransfer: transfer()});
  cap.dispatchEvent(drop);
  check(drop.defaultPrevented, "drop not handled");
  await wait(() => id.value === "attachment-3");
  cap.querySelector("textarea").value = "Screenshot";
  const select = cap.querySelector("[data-capture-select]");
  select.value = "mahler"; select.dispatchEvent(new Event("change", {bubbles: true}));
  cap.querySelector("[data-capture-save]").click();
  await wait(() => window.capturePayload);
  check(window.capturePayload.attachment === "attachment-3", "capture lost attachment");
  const base = "http://127.0.0.1:" + window.__PORT__;
  const signal = (path) => { const xhr = new XMLHttpRequest(); xhr.open("GET", path, true); xhr.send(); };
  document.body.dataset.journey = "PASS";
  signal(base + "/done");
})().catch(err => {
  document.body.dataset.journey = "FAIL: " + err.message;
  const base = "http://127.0.0.1:" + window.__PORT__;
  const xhr = new XMLHttpRequest();
  xhr.open("GET", base + "/fail?msg=" + encodeURIComponent(err.message), true);
  xhr.send();
});
"""


class _JourneyResult:
    def __init__(self):
        self.done = False
        self.fail_msg = None
        self.event = threading.Event()


class _JourneyHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self._handle_signal()

    def do_POST(self):
        self._handle_signal()

    def _handle_signal(self):
        path = urlsplit(self.path).path
        if path == "/done":
            self.server.result.done = True
        elif path == "/fail":
            self.server.result.fail_msg = parse_qs(urlsplit(self.path).query).get("msg", [self.path])[0]
        if path == "/done" or path == "/fail":
            self.server.result.event.set()
            self.send_response(204)
            self.end_headers()
            return
        body = self.server.pages.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _CaptureServer(http.server.ThreadingHTTPServer):
    def __init__(self, pages):
        self.result = _JourneyResult()
        self.pages = pages
        super().__init__(("127.0.0.1", 0), _JourneyHandler)
        self.port = self.server_address[1]
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self.shutdown()
        self.server_close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class ChromeJourneyLaunchTest(unittest.TestCase):
    def _fake_chrome(self, tmp, behavior):
        script = Path(tmp, "fake-chrome")
        launches = Path(tmp, "launches")
        script.write_text(
            f"#!{sys.executable}\n"
            "import pathlib, sys, time\n"
            "from urllib.request import urlopen\n"
            f"launches = pathlib.Path({str(launches)!r})\n"
            "count = int(launches.read_text()) + 1 if launches.exists() else 1\n"
            "launches.write_text(str(count))\n"
            "base = sys.argv[-1].rsplit('/', 1)[0]\n"
            + behavior
        )
        script.chmod(0o755)
        return str(script), launches

    def test_stalled_first_attempt_retries_and_completes(self):
        with tempfile.TemporaryDirectory() as tmp, _CaptureServer({}) as cap:
            chrome, launches = self._fake_chrome(tmp, (
                "if count == 1:\n"
                "    time.sleep(30)\n"
                "else:\n"
                "    urlopen(base + '/done', timeout=2).close()\n"
            ))
            _run_chrome_journey(chrome, tmp, "desktop", cap, timeout=0.3, poll_interval=0.01)
            self.assertTrue(cap.result.done)
            self.assertEqual(launches.read_text(), "2")

    def test_early_exit_reports_status_and_stderr(self):
        with tempfile.TemporaryDirectory() as tmp, _CaptureServer({}) as cap:
            chrome, launches = self._fake_chrome(tmp, (
                "sys.stderr.write('fatal browser startup error\\n')\n"
                "sys.exit(23)\n"
            ))
            with self.assertRaises(AssertionError) as raised:
                _run_chrome_journey(chrome, tmp, "desktop", cap, timeout=2, poll_interval=0.01)
            self.assertIn("23", str(raised.exception))
            self.assertIn("fatal browser startup error", str(raised.exception))
            self.assertEqual(launches.read_text(), "2")

    def test_timeout_reports_stderr(self):
        with tempfile.TemporaryDirectory() as tmp, _CaptureServer({}) as cap:
            chrome, launches = self._fake_chrome(tmp, (
                "sys.stderr.write('browser stuck during startup\\n')\n"
                "sys.stderr.flush()\n"
                "time.sleep(30)\n"
            ))
            with self.assertRaises(AssertionError) as raised:
                _run_chrome_journey(chrome, tmp, "phone", cap, timeout=0.3, poll_interval=0.01)
            self.assertIn("browser stuck during startup", str(raised.exception))
            self.assertEqual(launches.read_text(), "2")

    def test_page_failure_is_not_retried(self):
        with tempfile.TemporaryDirectory() as tmp, _CaptureServer({}) as cap:
            chrome, launches = self._fake_chrome(tmp, (
                "urlopen(base + '/fail?msg=journey-broke', timeout=2).close()\n"
            ))
            with self.assertRaises(AssertionError) as raised:
                _run_chrome_journey(chrome, tmp, "phone", cap, timeout=2, poll_interval=0.01)
            self.assertIn("journey-broke", str(raised.exception))
            self.assertEqual(launches.read_text(), "1")


class ConsoleBacklogBrowserJourneyTest(unittest.TestCase):
    def test_journey_uses_direct_http_completion_signals(self):
        self.assertNotIn('http-equiv = "refresh"', JOURNEY)
        self.assertIn("new XMLHttpRequest()", JOURNEY)

    def test_journey_handler_accepts_post_completion_signals(self):
        with _CaptureServer({}) as cap:
            with urlopen(Request(f"http://127.0.0.1:{cap.port}/done", method="POST"), timeout=5) as response:
                self.assertEqual(response.status, 204)
            self.assertTrue(cap.result.done)

    @unittest.skipUnless(
        shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
        or os.path.isfile("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        "Headless Chrome is required for the attachment journey"
    )
    def test_attachment_journey(self):
        chrome = (shutil.which("chromium") or shutil.which("chromium-browser")
                  or shutil.which("google-chrome")
                  or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        self.assertTrue(os.path.isfile(chrome), "Headless Chrome is required for the attachment journey")
        led = make_led()
        try:
            led.upsert_item("mahler", 1, title="First", state="ready")
            led.upsert_item("groundwork", 2, title="Second", state="ready")
            snapshot = state.build(make_cfg(), led, section="backlog")
            with tempfile.TemporaryDirectory() as tmp:
                cap = _CaptureServer({})
                try:
                    for layout in ("desktop", "phone"):
                        cap.result.done = False
                        cap.result.fail_msg = None
                        cap.result.event.clear()
                        html = page.document(snapshot, layout=layout, view="backlog", tab="backlog")
                        html = html.replace("</head>", "<script>" + MOCK + "</script></head>")
                        html = html.replace(
                            "</body>",
                            "<script>window.__PORT__=" + str(cap.port) + ";</script><script>" + JOURNEY + "</script></body>")
                        cap.pages["/" + layout + ".html"] = html.encode("utf-8")
                        url = "http://127.0.0.1:" + str(cap.port) + "/" + layout + ".html"
                        proc = subprocess.Popen(
                            [chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
                             "--no-first-run", "--disable-background-networking",
                             "--user-data-dir=" + str(Path(tmp, "profile-" + layout)),
                             url],
                            stderr=(chrome_stderr := open(Path(tmp, "chrome-" + layout + ".stderr"), "w+b")))

                        def chrome_diagnostics():
                            chrome_stderr.flush()
                            chrome_stderr.seek(0)
                            output = chrome_stderr.read().decode("utf-8", "replace")
                            chrome_stderr.seek(0, 2)
                            return output[-12000:] or "(empty)"

                        try:
                            end = time.monotonic() + 45
                            while not cap.result.event.wait(timeout=0.1):
                                returncode = proc.poll()
                                if returncode is not None:
                                    raise AssertionError(
                                        f"{layout} journey failed: Chrome exited with status {returncode}; "
                                        f"stderr:\n{chrome_diagnostics()}"
                                    )
                                if time.monotonic() >= end:
                                    raise AssertionError(
                                        f"{layout} journey failed: no completion signal from Chrome; "
                                        f"stderr:\n{chrome_diagnostics()}"
                                    )
                            if cap.result.fail_msg is not None:
                                raise AssertionError(f"{layout} journey failed: {cap.result.fail_msg}")
                            if not cap.result.done:
                                raise AssertionError(f"{layout} journey failed: not done")
                            print(layout + ": PASS")
                        finally:
                            proc.terminate()
                            try:
                                proc.wait(timeout=10)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                            chrome_stderr.close()
                finally:
                    cap.close()
        finally:
            led.close()


if __name__ == "__main__":
    unittest.main()
