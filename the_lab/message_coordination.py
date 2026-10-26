"""Request checklists and lean agent projections over durable message claims."""
from __future__ import annotations

from . import message_claims


def responder_identity(message, actor):
    targets = (message.get('request') or {}).get('responders', [])
    if actor in targets:
        return actor
    return 'user' if actor and actor.startswith('user:') and 'user' in targets else None


def claim_scope(message, actor):
    return responder_identity(message, actor) if (message.get('request') or {}).get('policy') == 'each' else None


def request_view(message, claims):
    spec = message.get('request')
    if not spec:
        return None
    policy = spec['policy']
    responses = []
    claim = claims.get(str(message['id'])) if policy == 'single' else None
    for identity in spec['responders']:
        record = claims.get(f"{message['id']}:{identity}") if policy == 'each' else claim if claim and responder_identity(message, claim['owner']) == identity else None
        item = {'identity': identity, 'status': 'pending'}
        if record:
            item['status'] = 'answered' if record['status'] == 'completed' else 'claimed'
            if record.get('result_message_id') is not None:
                item['answer_id'] = record['result_message_id']
        responses.append(item)
    answered = bool(claim and claim['status'] == 'completed') if policy == 'single' else bool(responses) and all(item['status'] == 'answered' for item in responses)
    status = 'withdrawn' if spec.get('withdrawn') else 'answered' if answered else 'open'
    return {'policy': policy, 'responders': spec['responders'], 'status': status, 'responses': responses,
            **({'owner': claim['owner']} if claim else {})}


def enrich(repo, messages, *, agent=False, claims=None):
    claims = message_claims.list_claims(repo) if claims is None else claims
    result = []
    for message in messages:
        item = dict(message)
        if str(item['id']) in claims:
            item['claim'] = claims[str(item['id'])]
        request = request_view(message, claims)
        if request:
            item['request'] = request
        item['ref'] = f"msg/{item['id']}"
        if agent:
            item = agent_message(item)
        result.append(item)
    return result


def agent_message(message):
    """Routing roles stay in history; recipient/read bookkeeping stays internal."""
    internal = {'from_role', 'read_by', 'delivered_by', 'notified_by'}
    optional = {'tldr', 'references', 'notify', 'hints', 'warnings', 'in_reply_to', 'thread_id', 'claim'}
    result = {key: value for key, value in message.items()
            if key not in internal and not (key in optional and value in (None, '', [], {}))}
    if 'id' in message:
        result['ref'] = f"msg/{message['id']}"
    return result
