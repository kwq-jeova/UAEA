"""Read-only checks for one Daily rehearsal. Both models keep the original SSE."""
from pathlib import Path
import hashlib
import json


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(obj):
    return digest(json.dumps(obj, sort_keys=True).encode())


def require(ok, label):
    if not ok:
        raise ValueError(label)


def verify_stream(data, model, delivery):
    lines = [line[5:].strip() for line in data.splitlines() if line.startswith(b'data:')]
    if lines and lines[-1] == b'[DONE]':
        lines.pop()
    events = [json.loads(line) for line in lines]
    require(events and events[0]['type'] == 'response.created' and
            events[-1]['type'] == 'response.completed', 'SSE bounds')
    for n, ev in enumerate(events):
        require(ev['sequence_number'] == n and ev['type'] not in
                ('error', 'response.failed', 'response.incomplete'), 'broken SSE')
    start, = [e['response'] for e in events if e['type'] == 'response.created']
    end, = [e['response'] for e in events if e['type'] == 'response.completed']
    require(start['id'] and start['id'] == end['id'] and start['model'] == end['model'] == model
            and start['status'] == 'in_progress' and end['status'] == 'completed'
            and not end.get('error') and not end.get('incomplete_details'), 'response binding')
    added, done = [e for e in events if e['type'] in ('response.output_item.added', 'response.output_item.done')
                   and e['item']['type'] != 'reasoning']
    output = end['output']
    pos = len(output) - 1
    final = output[pos]
    native = delivery['item_id']
    require(native and final['id'] and added['type'] == 'response.output_item.added'
            and done['type'] == 'response.output_item.done'
            and added['output_index'] == done['output_index'] == pos
            and added['item']['id'] == done['item']['id'] == native
            and added['item']['type'] == final['type'] == 'message'
            and added['item']['role'] == final['role'] == 'assistant'
            and added['item']['status'] == 'in_progress' and final['status'] == 'completed'
            and dict(final, id=native) == done['item']
            and all(o['type'] == 'reasoning' and o['id'] not in (native, final['id'])
                    for o in output[:pos]), 'assistant binding')
    part, = final['content']
    answer = part['text']
    deltas = [e for e in events if e['type'] == 'response.output_text.delta']
    require(part['type'] == 'output_text' and answer.strip()
            and all(e['item_id'] == native and e['output_index'] == pos
                    and added['sequence_number'] < e['sequence_number'] < done['sequence_number']
                    for e in deltas)
            and ''.join(e['delta'] for e in deltas) == answer, 'answer deltas')
    # Daily upstream_delivery._harmony_binding permits only a rebuilt final ID,
    # backed by a specific Host receipt. Never normalize or rewrite the SSE.
    if native != final['id']:
        require(model == 'gpt-oss-20b' and delivery.get('harmony_id_binding') ==
                dict(response_id=start['id'], output_index=pos, stream_item_id=native,
                     terminal_item_id=final['id'], body_sha256=digest(answer.encode())), 'Harmony proof')
    require([answer] == delivery['answers'], 'Host answer')
    return answer, end['usage']['input_tokens']


def verify(turn: Path, message: str, context: str) -> dict:
    def read(name):
        return json.loads((turn / name).read_bytes())

    q = read('actual-projected-request-1.json')
    model = q['model']
    require(model in ('nemotron-bolt-n1x', 'gpt-oss-20b'), 'unknown model')
    if model == 'nemotron-bolt-n1x':
        require(read('turn-guard-gate.json')['post_turn']['ok'], 'post guard')
    r = read('result.json')
    d = r['delivery_validation']
    require(r['classification'] == r['terminal'] == 'completed' and r['provider_requests'] == 1
            and not r['new_calls'] and d['delivery_complete'] and d['terminal_confirmed']
            and d['native_status'] == d['upstream_status'] == 'completed'
            and not d['upstream_incomplete_reason'] and d['answers'] == r['answers'], 'Host delivery')
    require(message == read('input.json')['text'], 'Host task')
    parts = [(i,m.get('role'),c['text']) for i,m in enumerate(q['input'])
             for c in m.get('content',[]) if isinstance(c,dict) and 'text' in c]
    user, = [i for i,role,value in parts if role == 'user' and value == message]
    current, = [json.loads(v.splitlines()[1]) for _,role,v in parts
                if role == 'user' and v.startswith('<external_uaea.current_user_request>')]
    require(current['text'] == message and current['raw_text_sha256'] == digest(message.encode()), 'CURRENT')
    position, = [i for i,role,v in parts if role == 'developer' and v == context]
    require(context and all(v == context for _,role,v in parts
                            if role == 'developer' and v.startswith('以往协作片段')), 'extra context')
    audit = [json.loads(line) for line in (turn/'model-http-audit.jsonl').read_bytes().splitlines()]
    sent, = [a for a in audit if a['event'] == 'request_prepared']
    got, = [a for a in audit if a['event'] == 'transport_result']
    rid = sent['request_id']
    wire = digest(json.dumps(q, ensure_ascii=False).encode())
    require(wire == sent['forwarded_bytes_sha256'] and rid == got['request_id'] == d['upstream_request_id']
            and got['http_status'] == 200 and got['upstream_eof'] and not got['transport_error']
            and got['response_complete'] and got['http_framing_complete'], 'HTTP')
    stream = turn/'streams'/rid
    data = (stream/'upstream.sse').read_bytes()
    require(got['bytes_received'] == got['bytes_forwarded'] == len(data)
            and data == (stream/'downstream.sse').read_bytes(), 'SSE transport')
    answer, tokens = verify_stream(data, model, d)
    params = {k:v for k,v in q.items() if k not in ('tools','input','client_metadata','prompt_cache_key')}
    return dict(answer=answer, model=model, input_tokens=tokens, wire_sha=wire,
                thread=r['thread'], seconds=r['seconds'], tools_sha=fingerprint(q['tools']),
                params_sha=fingerprint(params), position=position)
