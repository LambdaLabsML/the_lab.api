"""Bounded presentation of explicit reply chains; no new conversation entities."""
from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from typing import Any

from .client_views import redact_text, redacted_excerpt

_Message = dict[str, Any]


def contexts(window: Sequence[_Message], all_messages: Sequence[_Message]) -> dict[str, _Message]:
    by_id = {message['id']: message for message in all_messages}
    result = {}
    for message in window:
        parent = by_id.get(message.get('in_reply_to') or message.get('answers'))
        if parent and str(parent['id']) not in result:
            text = ' '.join(redact_text(parent.get('tldr') or parent.get('text') or '').split())
            result[str(parent['id'])] = {'id': parent['id'], 'from_agent': parent.get('from_agent'),
                'preview': text[:180] + ('…' if len(text) > 180 else '')}
    return result


def page(
    all_messages: Sequence[_Message], selected: Sequence[_Message], *, limit: int,
    before_id: int | None = None, after_id: int | None = None, around_id: int | None = None,
    parent_id: int | None = None, read_ids: Collection[int] = (),
    addressed: Callable[[_Message], bool] = lambda message: False,
) -> dict[str, Any]:
    if sum(value is not None for value in (before_id, after_id, around_id)) > 1:
        raise ValueError('Choose one reply cursor')
    rows = sorted(all_messages, key=lambda message: message['id'])
    roots: dict[int, int] = {}
    for message in rows:
        ident: int = message['id']
        parent = message.get('in_reply_to') or message.get('answers')
        # Only earlier messages in this conversation can be a parent. Imported
        # dangling links, cross-thread references and cycles remain readable.
        roots[ident] = roots.get(parent, ident) if isinstance(parent, int) and parent < ident else ident
    eligible = {message['id'] for message in selected}
    selected_roots = {roots[ident] for ident in eligible}
    branch = None
    if parent_id is not None:
        if parent_id not in roots:
            raise ValueError('Reply parent is not in this thread')
        branch = roots[parent_id]
        candidates = [message for message in rows if roots[message['id']] == branch
                      and message['id'] != branch and message['id'] in eligible]
    else:
        candidates = [message for message in rows if message['id'] in selected_roots]
    anchor = around_id
    if anchor is not None:
        if anchor not in roots or (branch is not None and roots[anchor] != branch):
            raise ValueError('Reply anchor is not in this conversation branch')
        if branch is None:
            anchor = roots[anchor]
            if anchor not in selected_roots:
                raise ValueError('Reply anchor is outside the selected message filter')
        elif anchor != branch and anchor not in eligible:
            raise ValueError('Reply anchor is outside the selected message filter')
    total = len(candidates)
    if anchor is not None:
        position = next((index for index, message in enumerate(candidates) if message['id'] >= anchor), max(0, total - 1))
        start = max(0, position - limit // 2)
        end = min(total, start + limit)
    elif after_id is not None:
        start = next((index for index, message in enumerate(candidates) if message['id'] > after_id), total)
        end = min(total, start + limit)
    else:
        end = next((index for index, message in enumerate(candidates) if message['id'] >= before_id), total) if before_id is not None else total
        start = max(0, end - limit)
    window = candidates[start:end]
    summaries = {}
    latest_rows = []
    if branch is None:
        on_page: dict[int, list[_Message]] = {message['id']: [] for message in window}
        for message in selected:
            root_id = roots[message['id']]
            if root_id in on_page and message['id'] != root_id:
                on_page[root_id].append(message)
        for root in window:
            ident = root['id']
            replies = on_page[ident]
            unread = [message['id'] for message in replies if addressed(message) and message['id'] not in read_ids]
            latest = None
            if replies:
                last = replies[-1]
                text = last.get('text') or ''
                latest = {key: value for key, value in last.items() if key not in {'read_by', 'delivered_by', 'notified_by'}}
                latest.update(text=redacted_excerpt(text, 1200), body_truncated=len(text) > 1200, addressed_to_me=addressed(last))
                latest_rows.append(last)
            summaries[str(ident)] = {'total': len(replies), 'unread_ids': unread,
                'participants': sorted({message['from_agent'] for message in replies if message.get('from_agent')}),
                'latest_id': replies[-1]['id'] if replies else ident, 'latest': latest}
    return {'messages': [{**message, 'addressed_to_me': addressed(message)} for message in window],
        'total': total, 'limit': limit, 'offset': max(0, total - end), 'message_count': len(rows),
        'next_before_id': window[0]['id'] if start > 0 and window else None,
        'next_after_id': window[-1]['id'] if end < total and window else None,
        'reply_groups': summaries, 'reply_contexts': contexts([*window, *latest_rows], rows), 'parent_id': branch,
        'focus_parent_id': anchor if branch is None and anchor != around_id else None}
