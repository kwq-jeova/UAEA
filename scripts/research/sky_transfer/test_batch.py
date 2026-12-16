"""Exercise the portable record -> raw re-read -> scoring chain without a GPU."""
import hashlib
from pathlib import Path
import tempfile
import unittest
import shutil
import json
import test_receipt
from experiment import trials,record,read
from evaluate import collect,summarize

class FixtureBatch(unittest.TestCase):
    def test_harmony_batch(self):
        with tempfile.TemporaryDirectory() as td:
            out=Path(td)
            for n,(msg,ctx) in enumerate(trials()):
                f=test_receipt.ReceiptTests('test_rebuilt')
                try:
                    f.setUp()
                    q=read(f.root/'actual-projected-request-1.json')
                    q['client_metadata']={'trial':str(n)}
                    q['input'][0]['content'][0]['text']=msg
                    q['input'][1]['content'][0]['text']='<external_uaea.current_user_request>\n'+json.dumps(dict(text=msg,raw_text_sha256=hashlib.sha256(msg.encode()).hexdigest()))
                    q['input'][2]['content'][0]['text']=ctx
                    f.write('actual-projected-request-1.json',q)
                    f.write('input.json',dict(text=msg))
                    f.wire=hashlib.sha256(json.dumps(q,ensure_ascii=False).encode()).hexdigest()
                    f.render()
                    f.write('result.json',dict(read(f.root/'result.json'),thread='t'+str(n)))
                    shutil.copytree(f.root,out/'rehearsal-profiles'/f'r{n:02}'/'runs'/'turn-test')
                    record(out,n)
                finally:
                    f.doCleanups()
            rows=collect(out)
            self.assertEqual(len(rows),12)
            self.assertFalse(any(g['both'] for g in summarize(rows).values()))
            (out/'trial-00.json').write_text('{}')
            with self.assertRaises(ValueError):
                collect(out)
