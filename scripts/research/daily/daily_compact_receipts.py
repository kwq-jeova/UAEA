"""Bounded prior-turn evidence for the immediate handoff after a Native compaction."""
import hashlib
import json
from itertools import combinations
from copy import deepcopy

from daily_web_basis import _HISTORY

MAX_BYTES = 4096
PREFIX = '<external_uaea.compacted_receipts>\n'
END = '\n</external_uaea.compacted_receipts>'


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def _loads(value):
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return None


def _web(params, reply):
    tool = params['tool']
    identity = reply.get('identity') or {}
    if reply.get('tool') != tool or any(identity.get(k) != params[v] for k, v in (
            ('thread_id','threadId'), ('turn_id','turnId'), ('call_id','callId'))):
        return None
    data = reply.get('data') or {}
    event = data.get('access_event_id')
    if not identity.get('observation_id'):
        return None
    if tool == 'web_fetch' and reply['ok'] is False:
        status = reply.get('status')
        if (not status or data.get('execution_succeeded') is not False or data.get('source_excerpt')
                or (data.get('http_attempted') is True and not event)):
            return None
        if data.get('execution_status', status) != status:
            return None
        # Only describe this bound attempt. A preflight denial can have no access event.
        failure = {'observation_id': identity['observation_id'], 'ok': False, 'status': status,
                   'page_excerpt_acquired_by_this_call': False}
        for key in ('reason', 'http_attempted', 'http_status', 'web_source_id'):
            if data.get(key) is not None:
                failure[key] = data[key]
        if event:
            failure['source_event_id'] = event
        url = params['arguments'].get('url')
        if isinstance(url, str) and data.get('http_attempted') is True:
            failure['requested_url'] = url
        return failure
    if reply['ok'] is not True or not event:
        return None
    record = {'observation_id': identity['observation_id'], 'source_event_id': event,
              'web_source_id': data.get('web_source_id'),
              'tool_output_truncated': data.get('_tool_output_truncated', 'UNKNOWN')}
    if tool == 'web_search':
        entries = data.get('citable_results')
        if not isinstance(entries, list) or not entries:
            return None
        if not all(isinstance(r, dict) and r.get('source_event_id') == event
                   and r.get('citation_scope') == 'search_result_only'
                   and r.get('source_id') and isinstance(r.get('snippet'), str) for r in entries):
            return None
        record['citation_scope'] = 'search_result_only'
        record['results'] = [{k: r[k] for k in ('source_id','title','snippet','snippet_truncated',
                              'source_date_text','source_date_kind','source_date_anchor') if k in r}
                             for r in entries]
        record['host_omitted_eligible_results'] = data.get('omitted_eligible_result_count', 'UNKNOWN')
        record['projection_omitted_results'] = 0
    else:
        body = data.get('source_excerpt') or {}
        text = body.get('text')
        if (not isinstance(text, str) or not text or body.get('source_event_id') != event
                or body.get('scope') != 'extracted_snapshot_segment_not_full_page'
                or hashlib.sha256(text.encode()).hexdigest() != body.get('text_sha256')):
            return None
        record['excerpt'] = {k: body[k] for k in ('scope','text','text_sha256','start_char','end_char',
                             'extracted_text_chars','has_more','snapshot_truncated') if k in body}
    return record


def _goal(params, reply, journal):
    # The continuity store validates sequence and hash chain before exposing entries.
    events = [r['payload'].get('event', {}) for r in journal if r.get('kind') == 'EVENT'
              and r['payload'].get('call') == params]
    if len(events) != 1 or reply.get('kind') != 'goal_hypothesis_receipt' or reply.get('authorizes_action') is not False:
        return None
    e = events[0]
    d = e.get('payload') or {}
    if (e.get('thread_id'), d.get('turn_id'), d.get('call_id')) != (
            params['threadId'], params['turnId'], params['callId']):
        return None
    if reply.get('committed') is False:
        if (e.get('event') != 'RESEARCH_GOAL_REJECTED' or reply['ok'] is not False
                or not d.get('reason') or reply.get('error') != d['reason']):
            return None
    elif reply.get('committed') is True:
        if e.get('event') != 'RESEARCH_GOAL_VERSION' or d.get('receipt') != reply or reply['ok'] is not True:
            return None
    else:
        return None
    return {'arguments': params['arguments'], 'host_result': reply}


def collect(thread, native, hosts, cache, journal):
    """Select only completed events at a proven compaction boundary, in Native order.

    cache is build_call_cache() from the same archive. It checks all duplicate
    Native and Host identities. A Host-only result never proves Native completion.
    """
    host_ids = {r.get('call_id') for r in hosts if r.get('host_result_recorded') is True}
    active_turn = None
    completed = {}
    sealed = {}
    for row in native:
        msg = row.get('message', {})
        p = msg.get('params') or {}
        if p.get('threadId') != thread or msg.get('method') != 'item/completed':
            continue
        item = p.get('item') or {}
        kind = item.get('type')
        turn = p.get('turnId')
        if kind == 'userMessage' and turn and turn != active_turn:
            active_turn, completed, sealed = turn, {}, {}
        elif kind == 'contextCompaction' and item.get('id') and turn:
            sealed = completed.copy()
        elif kind == 'dynamicToolCall' and active_turn and turn == active_turn:
            cid = item.get('id')
            tool = item.get('tool')
            if tool in ('goal_hypothesis', 'web_search', 'web_fetch'):
                # Repeated Native completion notices refer to the same call.
                # build_call_cache rejects conflicting duplicates before selection.
                completed.setdefault(cid, tool)
    # Choose from verified receipts. A failed fetch carries an outcome, never page evidence.
    latest = {}
    last_search = None
    result_urls = {}
    for position, (cid, tool) in enumerate(sealed.items()):
        if tool == 'goal_hypothesis':
            latest.pop('goal', None)
        if cid not in host_ids:
            continue
        entry = cache[cid]
        params = entry['params']
        if params.get('threadId') != thread or params.get('turnId') != active_turn or params.get('callId') != cid:
            raise ValueError('COMPACT_RECEIPT_IDENTITY_CONFLICT')
        host = entry['result']
        parts = host.get('contentItems') or []
        if len(parts) != 1 or parts[0].get('type') != 'inputText':
            continue
        reply = _loads(parts[0].get('text'))
        if not isinstance(reply, dict) or type(host.get('success')) is not bool or host['success'] is not reply.get('ok'):
            continue
        tool = params['tool']
        fields = _goal(params, reply, journal) if tool == 'goal_hypothesis' else _web(params, reply)
        if not fields:
            continue
        fact = dict(thread_id=thread, turn_id=active_turn, call_id=cid, tool=tool, **fields)
        record = (position, (fact, _digest(reply), _digest(params['arguments'])))
        if tool == 'goal_hypothesis':
            latest['goal'] = record
        elif reply['ok'] is True:
            latest['evidence'] = record
            latest.pop('fetch_failure', None)
            latest.pop('prior_search', None)
            if tool == 'web_search':
                last_search = record
                result_urls = {r['source_id']: r.get('url') for r in reply['data']['citable_results']}
        else:
            latest['fetch_failure'] = record
            if last_search:
                if latest['evidence'] is not last_search:
                    latest['prior_search'] = last_search
                url = fields.get('requested_url')
                if url:
                    fact['matching_prior_search_source_ids'] = [
                        sid for sid, result_url in result_urls.items() if result_url == url]
    return [record for _, record in sorted(latest.values(), key=lambda entry: entry[0])]


def _visible(items, fact, receipt_hash, args_hash):
    cid = fact['call_id']
    called = returned = False
    for item in items:
        if item.get('call_id') == cid and item.get('type') in ('function_call','function_call_output'):
            if item['type'] == 'function_call':
                if item.get('name') != fact['tool'] or _digest(_loads(item.get('arguments'))) != args_hash:
                    raise ValueError('COMPACT_VISIBLE_CALL_CONFLICT')
                called = True
            else:
                if _digest(_loads(item.get('output'))) != receipt_hash:
                    raise ValueError('COMPACT_VISIBLE_RECEIPT_CONFLICT')
                returned = True
        if fact['tool'] != 'goal_hypothesis' or item.get('role') != 'user':
            continue
        for part in item.get('content', []):
            text = part.get('text', '') if isinstance(part,dict) else ''
            if not text.startswith(_HISTORY):
                continue
            for line in text[len(_HISTORY):].splitlines():
                old = _loads(line)
                if not isinstance(old, dict) or old.get('schema') != 'uaea.terminal_attempt_fact.v1' or old.get('call_id') != cid:
                    continue
                attempt = old.get('goal_attempt') or {}
                result = attempt.get('host_result') or {}
                if (attempt.get('submitted_arguments') == fact['arguments'] and result.get('error') == fact['host_result'].get('error')
                        and result.get('committed') is fact['host_result'].get('committed')):
                    called = returned = True
    return called and returned


def _item(facts):
    payload = {'schema': 'uaea.compacted_receipts.v1', 'scope': 'historical_evidence_only',
               'replayable': False, 'authorizes_action': False, 'records': facts}
    text = PREFIX + json.dumps(payload, ensure_ascii=False, separators=(',', ':')) + END
    return {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}


def _wire_size(item):
    # Include the comma and space for a new element in the surrounding list.
    return len(json.dumps(item, ensure_ascii=False).encode()) + 2


def _forms(fact, preferred_sources=()):
    yield fact
    short = deepcopy(fact)
    if 'results' in short:
        while short['results']:
            # Keep any excerpt from the failed fetch's exact URL as long as it fits.
            idx = next((i for i in reversed(range(len(short['results'])))
                        if short['results'][i]['source_id'] not in preferred_sources), -1)
            short['results'].pop(idx)
            short['projection_omitted_results'] += 1
            yield short
    elif 'excerpt' in short:
        body = short['excerpt']
        text = body.pop('text')
        body.update(text_omitted=True, original_excerpt_chars=len(text))
        yield short
    elif fact.get('ok') is False and fact['tool'] == 'web_fetch':
        url = short.pop('requested_url', None)
        if url:
            short.update(requested_url_omitted=True, requested_url_sha256=_digest(url))
            yield short
    else:
        args = short.pop('arguments')
        short.update(arguments_omitted=True, arguments_sha256=_digest(args))
        short['operation'] = args.get('operation', 'UNKNOWN')
        short['target_candidate_id'] = args.get('candidate_id', 'UNKNOWN')
        yield short


def project(request, thread, records, remaining_bytes, *, insert_at):
    """Use only unused bytes of the existing Host recovery budget."""
    limit = max(0, min(remaining_bytes, MAX_BYTES))
    supplied = []
    report = {'byte_limit': limit, 'added_bytes': 0, 'supplied': [], 'already_visible': [], 'omitted': [], 'shortened': []}
    if not records:
        return report
    pending = []
    for fact, receipt_hash, args_hash in records:
        cid = fact['call_id']
        if fact['thread_id'] != thread:
            raise ValueError('COMPACT_RECEIPT_OTHER_THREAD')
        if _visible(request['input'], fact, receipt_hash, args_hash):
            report['already_visible'].append(cid)
            continue
        pending.append(fact)
    failure = next((fact for fact in pending if fact['tool'] == 'web_fetch'
                    and fact.get('ok') is False), None)
    preferred = failure.get('matching_prior_search_source_ids', ()) if failure else ()
    failure_position = pending.index(failure) if failure else -1
    reserved_failure = []
    if failure:
        forms = (deepcopy(form) for form in _forms(failure))
        reserved_failure = [min(forms, key=lambda form: _wire_size(_item([form])))]
    for position, fact in enumerate(pending):
        cid = fact['call_id']
        # Reserve the outcome alongside the evidence; never fill the block with
        # snippets and then silently lose the fact that the page read failed.
        reserve = reserved_failure if position < failure_position else []
        for candidate in _forms(fact, preferred):
            item = _item(supplied + [candidate] + reserve)
            size = _wire_size(item)
            if size <= limit:
                supplied.append(candidate)
                report['supplied'].append(cid)
                if candidate != fact:
                    report['shortened'].append(cid)
                break
        else:
            report['omitted'].append(cid)
    if supplied:
        item = _item(supplied)
        if not 0 <= insert_at < len(request['input']):
            raise ValueError('COMPACT_RECOVERY_RENDERER_SLOT_INVALID')
        if item not in request['input']:
            request['input'].insert(insert_at, item)
            report['added_bytes'] = _wire_size(item)
    return report


# These are explanatory copies explicitly optional in the Host bridge's
# _bounded_blocks(). Keep source, clock, authority, privacy and web limitations.
OPTIONAL = ('uaea.runtime_facts.model', 'uaea.runtime_facts.interaction',
            'uaea.runtime_facts.capabilities', 'uaea.runtime_facts.execution')


def project_with_priority(request, thread, records, *, host_limit, host_bytes, current_index, optional_slots):
    """Within the same Host cap, replace optional copies only for a full receipt."""
    available = host_limit - host_bytes
    if available < 0:
        raise ValueError('COMPACT_HOST_BUDGET_INVALID')
    original = request['input']
    initial = {'input': list(original)}
    report = project(initial, thread, records, available, insert_at=current_index)
    report.update(omitted_explanations=[], reclaimed_bytes=0, prior_host_bytes=host_bytes)
    if report['shortened'] or report['omitted']:
        full = {'input': list(original)}
        full_report = project(full, thread, records, MAX_BYTES, insert_at=current_index)
        if not full_report['omitted'] and not full_report['shortened']:
            required = full_report['added_bytes'] - available
            options = []
            for key in OPTIONAL:
                if key not in optional_slots:
                    continue
                pos, rendered = optional_slots[key]
                if (not 0 <= pos < len(original) or rendered.get('role') != 'developer'
                        or original[pos] != rendered):
                    raise ValueError('COMPACT_RECOVERY_OPTIONAL_SLOT_CONFLICT')
                options.append((pos, key, len(json.dumps(rendered, ensure_ascii=False).encode()) + 2))
            # Minimize removed messages. For ties keep the Host bridge's omission order.
            selection = next((group for size in range(1, len(options)+1)
                              for group in combinations(options, size)
                              if sum(entry[2] for entry in group) >= required), ())
            if selection:
                # 'full' already contains the added item at current_index.
                for pos, _, _ in sorted(selection, reverse=True):
                    del full['input'][pos + (pos >= current_index)]
                freed = sum(entry[2] for entry in selection)
                report = full_report
                report.update(omitted_explanations=[entry[1] for entry in selection], reclaimed_bytes=freed,
                              prior_host_bytes=host_bytes, byte_limit=min(MAX_BYTES, available+freed))
                initial = full
    report['final_recovery_bytes'] = host_bytes - report['reclaimed_bytes'] + report['added_bytes']
    if report['final_recovery_bytes'] > host_limit:
        raise ValueError('COMPACT_RECOVERY_BYTE_LIMIT_EXCEEDED')
    request['input'] = initial['input']
    return report
