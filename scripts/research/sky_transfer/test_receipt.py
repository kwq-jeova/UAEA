"""CPU-only synthetic Harmony proof and corruption checks."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from receipt import verify


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.stream = self.root/'streams'/'local'
        self.stream.mkdir(parents=True)
        self.task = 'test'
        self.context = 'reference'
        self.model = 'gpt-oss-20b'
        self.answer = '灯=1 音=2 星=3'
        def digest(b):
            return hashlib.sha256(b).hexdigest()
        current = dict(text=self.task, raw_text_sha256=digest(self.task.encode()))
        q = dict(model=self.model, tools=[], input=[
            dict(role='user', content=[dict(text=self.task)]),
            dict(role='user', content=[dict(text='<external_uaea.current_user_request>\n'+json.dumps(current))]),
            dict(role='developer', content=[dict(text=self.context)])])
        self.write('actual-projected-request-1.json', q)
        self.write('input.json', current)
        self.wire = digest(json.dumps(q, ensure_ascii=False).encode())
        start = dict(model=self.model, id='resp', status='in_progress')
        msg = dict(id='stream', status='completed', type='message', role='assistant',
                   content=[dict(type='output_text', text=self.answer)])
        final = dict(start, status='completed', usage=dict(input_tokens=10), output=[
            dict(type='reasoning', status=None, id='rs_foo'), dict(msg,id='terminal')])
        self.events = [
            dict(type='response.created', response=start),
            dict(type='response.output_item.added', output_index=1, item=dict(msg,status='in_progress',content=[])),
            dict(type='response.output_text.delta', output_index=1, item_id='stream', delta=self.answer),
            dict(type='response.output_item.done', output_index=1, item=msg),
            dict(type='response.completed', response=final)]
        proof = dict(response_id='resp', output_index=1, stream_item_id='stream',
                     terminal_item_id='terminal', body_sha256=digest(self.answer.encode()))
        self.d = dict(item_id='stream', answers=[self.answer], terminal_confirmed=True,
                      delivery_complete=True, upstream_status='completed', native_status='completed',
                      upstream_request_id='local', upstream_incomplete_reason=None, harmony_id_binding=proof)
        self.render()

    def write(self,name,obj):
        (self.root/name).write_text(json.dumps(obj),encoding='utf8')

    def render(self):
        data = b''.join(b'data: '+json.dumps(dict(e, sequence_number=n)).encode()+b'\n\n'
                        for n,e in enumerate(self.events))
        for where in ('upstream','downstream'):
            (self.stream/(where+'.sse')).write_bytes(data)
        request = dict(event='request_prepared', request_id='local', forwarded_bytes_sha256=self.wire)
        got = dict(event='transport_result', request_id='local', http_status=200, upstream_eof=True,
                   transport_error=None, bytes_received=len(data), bytes_forwarded=len(data),
                   response_complete=True, http_framing_complete=True)
        (self.root/'model-http-audit.jsonl').write_text(json.dumps(request)+'\n'+json.dumps(got))
        self.write('result.json', dict(terminal='completed', classification='completed', thread='x',
            seconds=1, new_calls=[], provider_requests=1, answers=[self.answer], delivery_validation=self.d))

    def read(self):
        return verify(self.root,self.task,self.context)

    def test_rebuilt(self):
        self.assertEqual(self.read()['answer'],self.answer)

    def test_original(self):
        self.events[-1]['response']['output'][-1]['id']='stream'
        del self.d['harmony_id_binding']
        self.render()
        self.assertEqual(self.read()['position'],2)

    def test_rebuilt_missing_proof(self):
        del self.d['harmony_id_binding']
        self.render()
        with self.assertRaises(ValueError):
            self.read()

    def test_rebuilt_wrong_proof(self):
        self.d['harmony_id_binding']['stream_item_id']='other'
        self.render()
        with self.assertRaises(ValueError):
            self.read()

    def test_truncated(self):
        self.events.pop()
        self.render()
        with self.assertRaises(ValueError):
            self.read()

    def test_delivery_mismatch(self):
        (self.stream/'downstream.sse').write_bytes(b'')
        with self.assertRaises(ValueError):
            self.read()

    def test_wrong_wire(self):
        self.wire='unrelated'
        self.render()
        with self.assertRaises(ValueError):
            self.read()

    def test_wrong_context(self):
        self.context+='extra'
        with self.assertRaises(ValueError):
            self.read()

    def test_wrong_delta(self):
        self.events[2]['delta']='other'
        self.render()
        with self.assertRaises(ValueError):
            self.read()


if __name__ == '__main__':
    unittest.main()
