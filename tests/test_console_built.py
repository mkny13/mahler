"""Built history: day groups, hidden small fixes, Something's wrong (mahler#2051)."""
import os
import re
import time
import unittest
from unittest import mock

import tests
from mahler.console import actions, page, state
from test_console import make_cfg, make_led

SIX = ("running", "needs", "capacity", "bottlenecks", "backlog", "built")


class BuiltHistoryTests(unittest.TestCase):
    def setUp(self):
        old = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"
        time.tzset()
        self.addCleanup(lambda: (os.environ.__setitem__("TZ", old) if old else os.environ.pop("TZ", None), time.tzset()))
        self.led = make_led()
        self.addCleanup(self.led.close)
        self.cfg = make_cfg()
        rows = [(1, "Oldest change", "2026-09-10T09:00:00Z"),
                (2, "Middle early", "2026-09-11T09:00:00Z"),
                (3, "Middle late", "2026-09-11T15:00:00Z"),
                (4, "Review follow-up: mahler/x.py:3 — leak", "2026-09-12T10:00:00Z"),
                (5, "Verify remaining completion criteria for #3", "2026-09-12T11:00:00Z"),
                (6, "Newest change", "2026-09-12T12:00:00Z")]
        for n, title, at in rows:
            self.led.upsert_item("mahler", n, state="shipped")
            self.led.add_uat("mahler", n, n + 100, "abc123", title, "Look at it", shipped_at=at)

    def snap(self):
        return state.build(self.cfg, self.led)

    def test_days_newest_first_with_titles_and_small_fixes_apart(self):
        b = self.snap()["built"]
        self.assertEqual([d["day"] for d in b["days"]], ["2026-09-12", "2026-09-11", "2026-09-10"])
        self.assertEqual([[r["title"] for r in d["rows"]] for d in b["days"]],
                         [["Newest change"], ["Middle late", "Middle early"], ["Oldest change"]])
        self.assertEqual(b["small_count"], 2)

    def test_default_markup_hides_small_fixes_and_toggle_has_exact_count(self):
        s = self.snap()
        for html in (page._d_built(s), page._p_built(s)):
            self.assertEqual(html.count("Show 2 small fixes from code review"), 1)
            before, hidden = html.split("data-small-list", 1)
            self.assertNotIn("Review follow-up", before)
            self.assertNotIn("Verify remaining", before)
            self.assertEqual(hidden.count('class="built-row'), 2)
            self.assertLess(html.index("Newest change"), html.index("Middle late"))
            self.assertLess(html.index("Middle early"), html.index("Oldest change"))
            self.assertNotIn(">Fail</button>", html)
            self.assertEqual(html.count("Something's wrong</button>"), 6)
            self.assertEqual(html.count("<input type=\"text\" class=\"wrong-in\""), 6)

    def test_primary_copy_has_no_internal_terms_outside_details(self):
        html = page._d_built(self.snap())
        primary = re.sub(r"<details.*?</details>", "", html, flags=re.S)
        text = re.sub(r"<[^>]*>", " ", primary)
        for term in ("PR #", "sha ", "mahler#", "quota", "verify_failed"):
            self.assertNotIn(term, text)
        self.assertIn("PR #", html)  # still available under Details

    def test_something_wrong_files_through_uat_fail_once(self):
        actions.run(self.cfg, self.led, "uat_fail", dict(project="mahler", number=6, note="broken"))
        self.assertEqual(len(self.led.pending_actions("uat_fail")), 1)
        html = page._d_built(self.snap())
        self.assertIn("Failure report queued", html)
        with self.assertRaises(actions.ActionError):
            actions.run(self.cfg, self.led, "uat_fail", dict(project="mahler", number=6, note="again"))

    def test_js_sends_wrong_field_value_and_toggles_client_only(self):
        self.assertIn("data-small-toggle", page.JS)
        self.assertIn('closest("[data-wrong-field]")', page.JS)

    def test_navigation_labels_and_warm_renders_without_network(self):
        self.assertEqual([l for _, l in page.PRIMARY],
                         ["Running", "Needs you", "Capacity", "Bottlenecks", "Backlog", "Built", "More"])
        boom = AssertionError("network or model call during render")
        with mock.patch("urllib.request.urlopen", side_effect=boom), \
             mock.patch("socket.create_connection", side_effect=boom):
            s = self.snap()
            for view in SIX:
                page.app(s, view=view)
                t = time.perf_counter()
                for _ in range(10):
                    page.app(state.build(self.cfg, self.led), view=view)
                self.assertLess(time.perf_counter() - t, 1.0, view)

    def test_needs_badge_matches_rendered_pending_cards(self):
        s = self.snap()
        html = page.app(s, view="needs")
        self.assertEqual(s["needs_count"], sum(n["pending"] is None for n in s["needs"]))
        self.assertEqual(html.count("data-need="), len(s["needs"]))


if __name__ == "__main__":
    unittest.main()
