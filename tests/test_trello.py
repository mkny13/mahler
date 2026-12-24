"""Trello protocol tests: synthetic credentials and an isolated HTTP boundary."""
import io
import json
import traceback
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import tests
from mahler import redact, trello


def settings():
    return {"board_id": "board1", "key": "synthetic-key", "token": "synthetic-token",
            "lists": dict(zip(("In flight", "Stuck", "Your move", "Done"),
                              ("list1", "list2", "list3", "list4")))}


class TrelloTests(unittest.TestCase):
    def setUp(self):
        self.registry = patch.object(redact, "_REGISTERED", set())
        self.registry.start()
        self.addCleanup(self.registry.stop)
        self.open = Mock()
        self.client = trello.Client(settings(), opener=self.open)

    def reply(self, data):
        self.open.open.side_effect = lambda *a, **kw: io.BytesIO(json.dumps(data).encode())

    def card(self, board="board1"):
        self.reply({"id": "card1", "idBoard": board})

    def test_resolve_and_operations(self):
        self.open.open.side_effect = [io.BytesIO(json.dumps(x).encode()) for x in [
            {"id": "board1"}, *({"id": v, "idBoard": "board1", "name": k,
                                   "closed": False} for k, v in settings()["lists"].items())]]
        self.assertEqual(self.client.resolve()["lists"], settings()["lists"])
        self.assertEqual(self.open.open.call_count, 5)
        self.open.open.side_effect = None
        self.card()
        self.client.create_card("In flight", "Title", "Description")
        req = self.open.open.call_args.args[0]
        self.assertEqual(req.method, "POST")
        self.assertEqual(parse_qs(req.data.decode()),
                         {"idList": ["list1"], "name": ["Title"], "desc": ["Description"]})
        self.card()
        self.assertEqual(self.client.get_card("card1")["id"], "card1")
        for action, payload in [
            (lambda: self.client.update_card("card1", name="New", desc="Body"),
             {"name": ["New"], "desc": ["Body"]}),
            (lambda: self.client.move_card("card1", "Done"), {"idList": ["list4"]}),
            (lambda: self.client.archive_card("card1"), {"closed": ["true"]}),
            (lambda: self.client.create_checklist("card1", "Steps"), {"name": ["Steps"]}),
        ]:
            self.card()
            action()
            req = self.open.open.call_args.args[0]
            self.assertEqual(parse_qs(req.data.decode()), payload)
        self.reply({"idCard": "card1", "idBoard": "board1"})
        self.client.add_check_item("card1", "check1", "Do this", checked=True)
        req = self.open.open.call_args.args[0]
        self.assertTrue(req.full_url.endswith('/checklists/check1/checkItems'))
        self.assertEqual(parse_qs(req.data.decode()), {"name": ["Do this"], "checked": ["true"]})
        self.card()
        self.client.update_check_item("card1", "item1", complete=True)
        self.assertEqual(parse_qs(self.open.open.call_args.args[0].data.decode()),
                         {"state": ["complete"]})
        self.client.get_checklists("card1")
        for call in self.open.open.call_args_list:
            req = call.args[0]
            self.assertEqual(call.kwargs["timeout"], 15)
            for secret in (settings()["key"], settings()["token"]):
                self.assertNotIn(secret, req.full_url)
                self.assertIn(secret, req.get_header("Authorization"))

    def test_board_cards_and_labels(self):
        self.reply([{"id": "a"}])
        self.assertEqual(self.client.board_cards(), [{"id": "a"}])
        self.assertTrue(self.open.open.call_args.args[0].full_url.endswith(
            '/boards/board1/cards?filter=all'))
        self.reply([{"id": "lb1", "name": "Session · mini"}, {"id": "lb2", "name": "Other"}])
        self.assertEqual(self.client.label_id("Session · mini"), "lb1")
        with self.assertRaises(trello.TrelloError):
            self.client.label_id("Missing")
        self.open.open.side_effect = [io.BytesIO(json.dumps(x).encode()) for x in [
            [{"id": "lb1", "name": "Session · mini"}],
            {"id": "card1", "idBoard": "board1"}, {}]]
        self.client.add_label("card1", "Session · mini")
        req = self.open.open.call_args.args[0]
        self.assertTrue(req.full_url.endswith('/cards/card1/idLabels'))
        self.assertEqual(parse_qs(req.data.decode()), {"value": ["lb1"]})

    def test_foreign_board_and_checklist_refused_before_write(self):
        for action in (lambda: self.client.update_card("card1", name="x"),
                       lambda: self.client.archive_card("card1"),
                       lambda: self.client.create_checklist("card1", "Steps")):
            self.card("other-board")
            self.open.reset_mock()
            with self.assertRaises(trello.TrelloError):
                action()
            self.assertEqual(self.open.open.call_count, 1)
            self.assertEqual(self.open.open.call_args.args[0].method, "GET")
        self.reply({"idBoard": "board1", "idCard": "other-card"})
        with self.assertRaises(trello.TrelloError):
            self.client.add_check_item("card1", "check1", "x")

    def test_failures_never_echo_credentials_or_response(self):
        secret = settings()["token"]
        for error in (HTTPError('https://example/?token=' + secret, 401, secret, {}, io.BytesIO(secret.encode())),
                      HTTPError('https://example/', 429, secret, {}, io.BytesIO()),
                      URLError(secret), TimeoutError(secret)):
            self.open.open.side_effect = error
            with self.assertRaises(trello.TrelloError) as caught:
                self.client.get_card("card1")
            rendered = ''.join(traceback.format_exception(caught.exception))
            self.assertNotIn(secret, rendered)
            self.assertNotIn(settings()["key"], rendered)
        self.open.open.side_effect = None
        self.open.open.return_value = io.BytesIO(secret.encode())
        with self.assertRaisesRegex(trello.TrelloError, "response"):
            self.client.get_card("card1")

    def test_invalid_ids_and_timeouts_rejected(self):
        for value in (0, -1, float('inf'), float('nan'), True, 61):
            with self.assertRaises(ValueError):
                trello.Client(settings(), timeout=value)
        for card_id in ('../members/me', 'x?token=oops', 'https://evil.test'):
            with self.assertRaises(ValueError):
                self.client.get_card(card_id)
        self.open.open.assert_not_called()

    def test_redirects_refused(self):
        handler = trello._NoRedirect()
        self.assertIsNone(handler.redirect_request(Mock(), Mock(), 302, 'redirect', {},
                                                  'https://other.test/'))

    def test_board_actions_bounded_encoded_and_list_validated(self):
        self.reply([{"id": "a1"}])
        self.assertEqual(self.client.board_actions(since="2026-12-08T10:00:00+00:00",
                                                  before="a2", limit=42), [{"id": "a1"}])
        req = self.open.open.call_args.args[0]
        self.assertEqual(req.method, "GET")
        self.assertEqual(urlsplit(req.full_url).path, "/1/boards/board1/actions")
        self.assertEqual(parse_qs(urlsplit(req.full_url).query),
                         {"since": ["2026-12-08T10:00:00+00:00"], "before": ["a2"],
                          "limit": ["42"], "filter": ["all"]})
        self.reply({})
        with self.assertRaises(trello.TrelloError):
            self.client.board_actions()
        self.open.reset_mock()
        for limit in (0, 1001, True, 1.5):
            with self.assertRaises(ValueError):
                self.client.board_actions(limit=limit)
        self.open.open.assert_not_called()

    def test_mutations_record_before_http_success_and_failure_reads_do_not(self):
        recorded = []
        client = trello.Client(settings(), opener=self.open,
                               write_recorder=lambda kind, **kw: recorded.append((kind, kw)))
        operations = [
            (lambda: client.create_card("Done", "Title", "Body"), "createCard",
             {"card_id": None, "target_list": "list4", "payload": {"name": "Title"}}),
            (lambda: client.update_card("card1", name="New", desc="Body"), "updateCard",
             {"card_id": "card1", "target_list": None, "payload": {"name": "New", "desc": "Body"}}),
            (lambda: client.update_card("card1"), "updateCard",
             {"card_id": "card1", "target_list": None, "payload": {}}),
            (lambda: client.move_card("card1", "Done"), "updateCard",
             {"card_id": "card1", "target_list": "list4", "payload": {}}),
            (lambda: client.archive_card("card1"), "updateCard",
             {"card_id": "card1", "target_list": None, "payload": {"closed": True}}),
            (lambda: client.create_checklist("card1", "Steps"), "addChecklistToCard",
             {"card_id": "card1", "target_list": None, "payload": {"name": "Steps"}}),
            (lambda: client.add_check_item("card1", "k1", "Step"), "createCheckItem",
             {"card_id": "card1", "target_list": None,
              "payload": {"checklist_id": "k1", "name": "Step", "state": "incomplete"}}),
            (lambda: client.update_check_item("card1", "i1", complete=True), "updateCheckItemStateOnCard",
             {"card_id": "card1", "target_list": None, "payload": {"item_id": "i1", "state": "complete"}}),
            (lambda: client.delete_checklist("card1", "k1"), "removeChecklistFromCard",
             {"card_id": "card1", "target_list": None, "payload": {"checklist_id": "k1"}}),
            (lambda: client.add_label("card1", "Label"), "addLabelToCard",
             {"card_id": "card1", "target_list": None, "payload": {"label_id": "lb1"}}),
        ]
        for fail in (False, True):
            for operation, kind, expected in operations:
                with self.subTest(kind=kind, expected=expected, fail=fail):
                    recorded.clear()
                    def respond(req, **kw):
                        if req.method != "GET":
                            self.assertEqual(recorded, [(kind, expected)])
                            if fail:
                                raise URLError("synthetic transport failure")
                            return io.BytesIO(b'{}')
                        self.assertEqual(recorded, [])
                        data = ([{"id": "lb1", "name": "Label"}]
                                if "/labels" in req.full_url else
                                {"id": "card1", "idBoard": "board1", "idCard": "card1"})
                        return io.BytesIO(json.dumps(data).encode())
                    self.open.open.side_effect = respond
                    if fail:
                        with self.assertRaises(trello.TrelloError):
                            operation()
                    else:
                        operation()
                    self.assertEqual(recorded, [(kind, expected)])
        recorded.clear()
        self.reply([])
        client.board_actions()
        client.board_cards()
        client.list_cards("Done")
        self.card()
        client.get_card("card1")
        client.get_checklists("card1")
        self.assertEqual(recorded, [])
        self.card("foreign")
        with self.assertRaises(trello.TrelloError):
            client.archive_card("card1")
        self.assertEqual(recorded, [])

    def test_failed_recorder_prevents_mutating_http_call(self):
        recorder = Mock(side_effect=RuntimeError("storage unavailable"))
        client = trello.Client(settings(), opener=self.open, write_recorder=recorder)
        with self.assertRaisesRegex(RuntimeError, "storage unavailable"):
            client.create_card("Done", "Title")
        self.open.open.assert_not_called()


class TrelloHTTPTests(unittest.TestCase):
    def test_real_transport_success_redirect_failure_and_timeout(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        import time
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append((self.path, self.headers.get('Authorization')))
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                if self.server.mode == 'slow':
                    time.sleep(.1)
                if self.server.mode == 'redirect':
                    self.send_response(302)
                    self.send_header('Location', '/stolen')
                    self.end_headers()
                    return
                if self.server.mode == 'denied':
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(b'synthetic-token')
                    return
                self.send_response(200)
                self.end_headers()
                try:
                    if self.path.endswith('/cards'):
                        self.wfile.write(b'[{"id":"card1","idBoard":"board1"}]')
                    else:
                        self.wfile.write(b'{"id":"card1","idBoard":"board1","idCard":"card1"}')
                except (BrokenPipeError, ConnectionResetError):
                    pass
            do_POST = do_GET
            do_PUT = do_GET
            do_DELETE = do_GET

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = False
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with patch.object(redact, '_REGISTERED', set()):
                client = trello.Client(settings(), timeout=.03)
                # Only the fake transport's origin changes; production has no configurable origin.
                client._base_url = f'http://127.0.0.1:{server.server_port}/1'
                server.mode = 'ok'
                self.assertEqual(client.get_card('card1')['id'], 'card1')
                client.create_card('In flight', 'Title', 'Body')
                client.update_card('card1', name='Title', desc='Body')
                client.move_card('card1', 'Done')
                client.create_checklist('card1', 'Steps')
                client.get_checklists('card1')
                client.add_check_item('card1', 'check1', 'Step')
                client.update_check_item('card1', 'item1', complete=True)
                client.archive_card('card1')
                self.assertEqual(client.lists, settings()['lists'])
                self.assertEqual(client.list_cards('In flight')[0]['id'], 'card1')
                client.delete_checklist('card1', 'check1')
                for mode in ('redirect', 'denied', 'slow'):
                    server.mode = mode
                    with self.assertRaises(trello.TrelloError):
                        client.get_card('card1')
                self.assertEqual(len(requests), 24)
                for path, auth in requests:
                    self.assertNotIn('synthetic', path)
                    self.assertIn('oauth_token="synthetic-token"', auth)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


class BoardUrlTests(unittest.TestCase):
    NAMES = ("In flight", "Stuck", "Your move", "Done")

    def setUp(self):
        registry = patch.object(redact, "_REGISTERED", set())
        registry.start()
        self.addCleanup(registry.stop)
        self.open = Mock()
        self.client = trello.Client(
            {"board": "https://trello.com/b/8duQzPiI/builds", "key": "synthetic-key",
             "token": "synthetic-token"}, opener=self.open)

    def queue(self, *payloads):
        self.open.open.side_effect = [io.BytesIO(json.dumps(x).encode()) for x in payloads]

    def lists(self, **over):
        items = [{"id": "l" + str(i), "name": n, "closed": False}
                 for i, n in enumerate(self.NAMES)]
        return items + [{"id": "old", "name": "Done", "closed": True}] + over.get("extra", [])

    def test_resolve_by_name(self):
        self.queue({"id": "fullboardid"}, self.lists())
        self.assertEqual(self.client.resolve(), {"board_id": "fullboardid", "lists": {
            "In flight": "l0", "Stuck": "l1", "Your move": "l2", "Done": "l3"}})
        urls = [c.args[0].full_url for c in self.open.open.call_args_list]
        self.assertTrue(urls[0].endswith("/boards/8duQzPiI"))
        self.assertIn("/boards/fullboardid/lists", urls[1])

    def test_lazy_resolution_once(self):
        self.queue({"id": "fullboardid"}, self.lists(), {"id": "c1", "idBoard": "fullboardid"},
                   {"id": "c1"}, {"id": "c1", "idBoard": "fullboardid"}, {"id": "c1"})
        self.client.move_card("c1", "Done")
        self.assertEqual(self.open.open.call_count, 4)
        self.assertEqual(parse_qs(self.open.open.call_args.args[0].data.decode()),
                         {"idList": ["l3"]})
        self.assertEqual(self.client.lists["Stuck"], "l1")
        self.assertEqual(self.open.open.call_count, 4)

    def test_lazy_lists_property(self):
        self.queue({"id": "fullboardid"}, self.lists())
        self.assertEqual(self.client.lists["Your move"], "l2")

    def test_missing_closed_or_duplicate_lists_refused(self):
        items = self.lists()
        cases = {"missing": [i for i in items if i["name"] != "Stuck"],
                 "closed": [{**i, "closed": True} if i["name"] == "Stuck" else i for i in items],
                 "duplicate": self.lists(extra=[{"id": "dup", "name": "Stuck", "closed": False}])}
        for label, found in cases.items():
            with self.subTest(label):
                self.queue({"id": "fullboardid"}, found)
                with self.assertRaises(trello.TrelloError):
                    self.client.resolve()
