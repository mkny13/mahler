"""Headless Chrome journey for backlog attachment selection, paste and drop."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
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
    for (let i = 0; i < 1000; i++) {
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
  document.body.dataset.journey = "PASS";
})().catch(err => { document.body.dataset.journey = "FAIL: " + err.message; });
"""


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
                for layout in ("desktop", "phone"):
                    html = page.document(snapshot, layout=layout, view="backlog", tab="backlog")
                    html = html.replace("</head>", "<script>" + MOCK + "</script></head>")
                    html = html.replace("</body>", "<script>" + JOURNEY + "</script></body>")
                    path = Path(tmp, layout + ".html")
                    path.write_text(html, encoding="utf-8")
                    result = subprocess.run(
                        [chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
                         "--no-first-run", "--disable-background-networking",
                         "--user-data-dir=" + str(Path(tmp, "profile-" + layout)),
                         "--virtual-time-budget=15000", "--dump-dom", path.as_uri()],
                        capture_output=True, text=True, timeout=60, check=True)
                    if 'data-journey="PASS"' not in result.stdout:
                        status = re.search(r'data-journey="[^"]*"', result.stdout)
                        raise AssertionError(f"{layout} journey failed: {status} {result.stderr[-1000:]}")
                    print(layout + ": PASS")
        finally:
            led.close()


if __name__ == "__main__":
    unittest.main()