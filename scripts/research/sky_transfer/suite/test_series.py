import unittest
from hashlib import sha256
from unittest.mock import patch
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from series import *
from selective import run_all
from bench import trial
from sealed_cases import cases
import rtx


class TestSeries(unittest.TestCase):
    def test_anchors(self):
        a = []
        fingerprints = []
        for n,(msg,ctx) in enumerate(extra(a)):
            fingerprints.append(sha256((msg+'\0'+ctx).encode()).hexdigest())
            a.append(reference()[n])
        self.assertEqual(fingerprints,read(ROOT/'anchors.json'))
        g = grades(a)
        self.assertEqual(sum(d.get('original',False) for d in g),8)
        self.assertEqual(sum(d.get('after',False) for d in g),8)
        self.assertEqual(sum(d.get('fixes')==0 for d in g if d['block']=='preview' and d['mode']=='manual'),1)

    def test_generated_history(self):
        a = []
        contexts = []
        for n,(msg,ctx) in enumerate(extra(a)):
            contexts.append(ctx)
            a.append('MY_NOTE' if n==2 else '灯=1 音=2 星=3')
        self.assertIn('MY_NOTE',contexts[11])
        self.assertIn('灯=1 音=2 星=3',contexts[12])
        self.assertNotIn('MY_NOTE',contexts[13])
        self.assertIn('MY_NOTE',contexts[18])
        self.assertNotIn('MY_NOTE',contexts[19])

    def test_driver(self):
        capture = type('Capture',(),{'synchronized_projection':lambda *a,**k:({'input':[]},None)})
        def call(argv,managed_rtx):
            request,_ = capture().synchronized_projection({})
            self.assertTrue(request['input'][-1]['content'][0]['text'])
            return 0
        pilot = SimpleNamespace(study=SimpleNamespace(Capture=capture),main=call)
        batch = Series(True)
        answers = ['sample']*12+reference()
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            for n in range(TOTAL):
                (out/'rehearsal-profiles'/f'r{n:02}'/'runs'/'turn-1').mkdir(parents=True)
            with patch('series.verify',side_effect=[
                    dict(thread=str(n),wire_sha=str(n),answer=answer,model='gpt-oss-20b',
                         params_sha='a',tools_sha='b',position=1) for n,answer in enumerate(answers)]):
                rtx.play(pilot,SimpleNamespace(poll=lambda:None),out,batch.cases(),batch.record)
            self.assertEqual(len(batch.threads),51)
            self.assertEqual(batch.answers,reference())

    def test_holdout(self):
        self.assertEqual(run_all(),read(ROOT/'selective.json'))
        rows = [trial(c) for c in cases()]
        self.assertEqual(len(rows),120)
        self.assertEqual(sum(t['after']['wrong'] for t in rows),10)
        self.assertEqual(sum(t['after_probe']['valid'] for t in rows),110)
