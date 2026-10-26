"""Versioned thread boards, with synchronous atomic writes and an audit trail."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from pathlib import Path
import threading
import uuid
from . import jsonio

_lock = threading.Lock()


class Conflict(ValueError):
    def __init__(self, state):
        self.state = state
        super().__init__("Thread state changed; refresh before saving")


@contextmanager
def _locked(repo):
    root = Path(repo) / '.the_lab'
    root.mkdir(parents=True, exist_ok=True)
    with _lock, (root / 'thread_state.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            path = root / 'thread_state.json'
            yield path, jsonio.read_json(path)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read(repo, thread_id, *, history=False):
    with _locked(repo) as (_, data):
        board = data.get(str(thread_id), {'version': 0, 'entries': [], 'history': []})
        return {key: value[-100:] if key == 'history' else value for key, value in board.items() if key != 'history' or history}


def update(repo, thread_id, *, expected_version, actor, category, text, entry_id=None,
           owner=None, status='open', source_message_id=None, ref=None):
    with _locked(repo) as (path, data):
        board = data.setdefault(str(thread_id), {'version': 0, 'entries': [], 'history': []})
        if board['version'] != expected_version:
            raise Conflict({key: value for key, value in board.items() if key != 'history'})
        previous = next((entry for entry in board['entries'] if entry['id'] == entry_id), None)
        if entry_id and previous is None:
            raise KeyError('Thread state entry not found')
        if previous is None and len(board['entries']) >= 100:
            raise ValueError('A thread board supports at most 100 entries; reuse completed entries')
        stamp = datetime.now(timezone.utc).isoformat()
        entry = {'id': entry_id or uuid.uuid4().hex[:12], 'category': category, 'text': text,
                 'status': status, 'updated_at': stamp, 'updated_by': actor}
        entry.update({key: value for key, value in {'owner': owner, 'source_message_id': source_message_id, 'ref': ref}.items() if value is not None})
        board['entries'] = [entry if value['id'] == entry['id'] else value for value in board['entries']]
        if previous is None:
            board['entries'].append(entry)
        board['version'] += 1
        board['history'].append({'version': board['version'], 'entry': entry, 'previous': previous})
        jsonio.write_json(path, data)
        return {key: value for key, value in board.items() if key != 'history'}
