"""Headless Chrome journey for backlog attachment selection, paste and drop."""

import http.server
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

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
  document.body.dataset.journey = "PASS";
  const meta = document.createElement("meta");
  meta.httpEquiv = "refresh";
  meta.content = "0; url=/done";
  document.head.appendChild(meta);
})().catch(err => {
  document.body.dataset.journey = "FAIL: " + err.message;
  const base = "http://127.0.0.1:" + window.__PORT__;
  const meta = document.createElement("meta");
  meta.httpEquiv = "refresh";
  meta.content = "0; url=/fail?msg=" + encodeURIComponent(err.message);
  document.head.appendChild(meta);
});
"""


class _JourneyResult:
    def __init__(self):
        self.done = False
        self.fail_msg = None
        self.event = threading.Event()


class _JourneyHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/done":
            self.server.result.done = True
        elif self.path.startswith("/fail"):
            self.server.result.fail_msg = self.path
        if self.path == "/done" or self.path.startswith("/fail"):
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


class ConsoleBacklogBrowserJourneyTest(unittest.TestCase):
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
                            stderr=subprocess.DEVNULL)
                        try:
                            if not cap.result.event.wait(timeout=30):
                                raise AssertionError(f"{layout} journey failed: no completion signal from Chrome")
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
                finally:
                    cap.close()
        finally:
            led.close()


if __name__ == "__main__":
    unittest.main()