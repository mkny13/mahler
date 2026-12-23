"""Bounded, credential-safe Trello primitives; scheduling and ownership live in callers.

Only IDs from Mahler's durable card mapping should be passed to card operations.
The board boundary is additionally checked before reading or changing a card.
No automatic retries: a lost POST response is ambiguous and needs reconciliation.
"""
import http.client
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request

from .config import TRELLO_LISTS, trello_board_ref, trello_policy


class TrelloError(RuntimeError):
    """Safe to include in logs or notifications (no server text or credentials)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib otherwise forwards Authorization even to a different origin.
        return None


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise ValueError('trello: invalid resource ID')
    return value


class Client:
    _base_url = 'https://api.trello.com/1'
    _max_response = 2 * 1024 * 1024

    def __init__(self, settings, *, timeout=15, opener=None, write_recorder=None):
        self._settings = trello_policy({'trello': settings})
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 60):
            raise ValueError('trello.timeout must be finite and between 0 and 60 seconds')
        self._timeout = timeout
        self._resolved = 'board_id' in self._settings
        self._opener = opener or urllib.request.build_opener(_NoRedirect())
        self._write_recorder = write_recorder

    def _write(self, kind, method, path, data=None, *, card_id=None, target_list=None, payload=None):
        if self._write_recorder is not None:
            self._write_recorder(kind, card_id=card_id, target_list=target_list,
                                 payload=payload if payload is not None else {})
        return self._request(method, path, data)

    def _request(self, method, path, data=None):
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        auth = ('OAuth oauth_consumer_key="' + self._settings['key']
                + '", oauth_token="' + self._settings['token'] + '"')
        request = urllib.request.Request(self._base_url + path, data=body, method=method,
                                        headers={'Authorization': auth,
                                                 'Accept': 'application/json',
                                                 'Content-Type': 'application/x-www-form-urlencoded'})
        error = None
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read(self._max_response + 1)
            if len(raw) > self._max_response:
                error = 'Trello response exceeds size limit'
            else:
                result = json.loads(raw)
                if isinstance(result, (dict, list)):
                    return result
                error = 'Trello response is invalid'
        except urllib.error.HTTPError as exc:
            error = f'Trello HTTP {exc.code}'
            exc.close()
        except (OSError, urllib.error.URLError, http.client.HTTPException):
            error = 'Trello transport failed or timed out'
        except (ValueError, UnicodeError):
            error = 'Trello response is invalid'
        # Raise outside the handler so credential-bearing exceptions are not chained.
        raise TrelloError(error)

    def resolve(self):
        """Verify (board_id form) or look up by name (board URL form) the board and lists."""
        if 'board' in self._settings:
            return self._resolve_by_name()
        board = self._request('GET', '/boards/' + self._settings['board_id'])
        if not isinstance(board, dict) or board.get('id') != self._settings['board_id']:
            raise TrelloError('Trello board mismatch')
        for name, list_id in self._settings['lists'].items():
            item = self._request('GET', '/lists/' + list_id)
            if (not isinstance(item, dict) or item.get('id') != list_id
                    or item.get('idBoard') != board['id'] or item.get('name') != name
                    or item.get('closed')):
                raise TrelloError('Trello configured list mismatch')
        return {'board_id': board['id'], 'lists': dict(self._settings['lists'])}

    def _resolve_by_name(self):
        board = self._request('GET', '/boards/' + trello_board_ref(self._settings['board']))
        board_id = board.get('id') if isinstance(board, dict) else None
        if not isinstance(board_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', board_id):
            raise TrelloError('Trello board mismatch')
        found = self._request('GET', '/boards/' + board_id + '/lists?filter=all')
        if not isinstance(found, list):
            raise TrelloError('Trello response is invalid')
        lists = {}
        for name in TRELLO_LISTS:
            ids = [i.get('id') for i in found if isinstance(i, dict)
                   and i.get('name') == name and not i.get('closed')]
            if len(ids) != 1 or not isinstance(ids[0], str) or not re.fullmatch(r'[A-Za-z0-9_-]+', ids[0]):
                raise TrelloError('Trello configured list mismatch')
            lists[name] = ids[0]
        if len(set(lists.values())) != 4:
            raise TrelloError('Trello configured list mismatch')
        self._settings = {**self._settings, 'board_id': board_id, 'lists': lists}
        self._settings.pop('board')
        self._resolved = True
        return {'board_id': board_id, 'lists': dict(lists)}

    def _ensure(self):
        if not self._resolved:
            self.resolve()

    def _list(self, name):
        self._ensure()
        if name not in self._settings['lists']:
            raise ValueError('trello: unknown list name')
        return self._settings['lists'][name]

    @property
    def lists(self):
        """Configured list name -> ID (read-only copy)."""
        self._ensure()
        return dict(self._settings['lists'])

    def list_cards(self, list_name):
        """Open cards in one configured list, with only the fields Mahler reads.

        Your move cards also carry their checklists, so an unchanged board needs
        no per-card reads."""
        query = '?fields=name,desc,idList,idBoard,closed'
        if list_name == 'Your move':
            query += '&checklists=all'
        result = self._request('GET', '/lists/' + self._list(list_name) + '/cards' + query)
        if not isinstance(result, list):
            raise TrelloError('Trello response is invalid')
        return result

    def create_card(self, list_name, name, desc=''):
        target = self._list(list_name)
        # createCard actions expose the name and list, not the initial description.
        return self._write('createCard', 'POST', '/cards',
                           {'idList': target, 'name': name, 'desc': desc},
                           target_list=target, payload={'name': name})

    def get_card(self, card_id):
        self._ensure()
        card = self._request('GET', '/cards/' + _id(card_id))
        if not isinstance(card, dict) or card.get('idBoard') != self._settings['board_id']:
            raise TrelloError('Trello card outside configured board')
        return card

    def _card_request(self, method, card_id, suffix='', data=None, *, kind=None,
                      target_list=None, payload=None):
        self.get_card(card_id)
        if kind is not None:
            return self._write(kind, method, '/cards/' + _id(card_id) + suffix, data,
                               card_id=card_id, target_list=target_list, payload=payload)
        return self._request(method, '/cards/' + _id(card_id) + suffix, data)

    def update_card(self, card_id, *, name=None, desc=None):
        data = {k: v for k, v in (('name', name), ('desc', desc)) if v is not None}
        return self._card_request('PUT', card_id, data=data, kind='updateCard', payload=data)

    def move_card(self, card_id, list_name):
        target = self._list(list_name)
        return self._card_request('PUT', card_id, data={'idList': target},
                                  kind='updateCard', target_list=target)

    def archive_card(self, card_id):
        return self._card_request('PUT', card_id, data={'closed': 'true'},
                                  kind='updateCard', payload={'closed': True})

    def get_checklists(self, card_id):
        return self._card_request('GET', card_id, '/checklists')

    def create_checklist(self, card_id, name):
        return self._card_request('POST', card_id, '/checklists', {'name': name},
                                  kind='addChecklistToCard', payload={'name': name})

    def add_check_item(self, card_id, checklist_id, name, *, checked=False):
        self.get_card(card_id)
        path = '/checklists/' + _id(checklist_id)
        checklist = self._request('GET', path)
        if not isinstance(checklist, dict) or checklist.get('idCard') != card_id:
            raise TrelloError('Trello checklist outside requested card')
        return self._write('createCheckItem', 'POST', path + '/checkItems',
                           {'name': name, 'checked': 'true' if checked else 'false'},
                           card_id=card_id, payload={'checklist_id': checklist_id, 'name': name,
                                                    'state': 'complete' if checked else 'incomplete'})

    def update_check_item(self, card_id, item_id, *, complete):
        return self._card_request('PUT', card_id, '/checkItem/' + _id(item_id),
                                  {'state': 'complete' if complete else 'incomplete'},
                                  kind='updateCheckItemStateOnCard',
                                  payload={'item_id': item_id,
                                           'state': 'complete' if complete else 'incomplete'})

    def delete_checklist(self, card_id, checklist_id):
        self.get_card(card_id)
        path = '/checklists/' + _id(checklist_id)
        checklist = self._request('GET', path)
        if not isinstance(checklist, dict) or checklist.get('idCard') != card_id:
            raise TrelloError('Trello checklist outside requested card')
        return self._write('removeChecklistFromCard', 'DELETE', path, card_id=card_id,
                           payload={'checklist_id': checklist_id})

    def board_actions(self, *, since=None, before=None, limit=1000):
        """One bounded page; callers persist actions before advancing their cursor."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('trello action limit must be between 1 and 1000')
        self._ensure()
        query = {'filter': 'all', 'limit': limit}
        for key, value in (('since', since), ('before', before)):
            if value is not None:
                query[key] = value
        result = self._request('GET', '/boards/' + self._settings['board_id']
                               + '/actions?' + urllib.parse.urlencode(query))
        if not isinstance(result, list):
            raise TrelloError('Trello response is invalid')
        return result

    def board_cards(self):
        """Every card on the board, open and archived (read-only; used by `mahler board find`)."""
        self._ensure()
        result = self._request('GET', '/boards/' + self._settings['board_id'] + '/cards?filter=all')
        if not isinstance(result, list):
            raise TrelloError('Trello response is invalid')
        return result

    def label_id(self, name):
        """ID of the one board label with this exact name; never hard-coded."""
        self._ensure()
        found = self._request('GET', '/boards/' + self._settings['board_id'] + '/labels')
        if not isinstance(found, list):
            raise TrelloError('Trello response is invalid')
        ids = [i.get('id') for i in found if isinstance(i, dict) and i.get('name') == name]
        if len(ids) != 1:
            raise TrelloError('Trello label not found or ambiguous')
        return _id(ids[0])

    def add_label(self, card_id, label_name):
        label = self.label_id(label_name)
        return self._card_request('POST', card_id, '/idLabels', {'value': label},
                                  kind='addLabelToCard', payload={'label_id': label})
