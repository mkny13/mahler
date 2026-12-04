"""Trello protocol tests: synthetic credentials and an isolated HTTP boundary."""
import io
import json
import traceback
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs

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

    def test_list_cards_lists_and_delete_checklist(self):
        self.assertEqual(self.client.lists["Stuck"], "list2")
        self.reply([{"id": "card1"}])
        self.assertEqual(self.client.list_cards("Stuck"), [{"id": "card1"}])
        self.assertTrue(self.open.open.call_args.args[0].full_url.endswith("/lists/list2/cards"))
        self.open.open.side_effect = [io.BytesIO(json.dumps(x).encode()) for x in [
            {"id": "card1", "idBoard": "board1"}, {"idCard": "card1"}, {}]]
        self.client.delete_checklist("card1", "chk")
        self.assertEqual(self.open.open.call_args.args[0].method, "DELETE")
        self.open.open.side_effect = [io.BytesIO(json.dumps(x).encode()) for x in [
            {"id": "card1", "idBoard": "board1"}, {"idCard": "other"}]]
        with self.assertRaises(trello.TrelloError):
            self.client.delete_checklist("card1", "chk")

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
                    self.wfile.write(b'{"id":"card1","idBoard":"board1","idCard":"card1"}')
                except (BrokenPipeError, ConnectionResetError):
                    pass
            do_POST = do_GET
            do_PUT = do_GET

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
                for mode in ('redirect', 'denied', 'slow'):
                    server.mode = mode
                    with self.assertRaises(trello.TrelloError):
                        client.get_card('card1')
                self.assertEqual(len(requests), 20)
                for path, auth in requests:
                    self.assertNotIn('synthetic', path)
                    self.assertIn('oauth_token="synthetic-token"', auth)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
