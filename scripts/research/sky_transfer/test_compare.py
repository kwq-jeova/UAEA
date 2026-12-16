import tempfile
import unittest
import json
from unittest.mock import patch
from pathlib import Path
import compare
from experiment import ORDER,score

class Compare(unittest.TestCase):
    def setUp(self):
        self.rows=[]
        for n in range(len(ORDER)):
            text='灯=64 音=61 星=66'
            self.rows.append(dict(answer=text,**score(n,text),input_tokens=100,thread=str(n),model='nemotron-bolt-n1x',tools_sha='t',params_sha='p',position=18,wire_sha=str(n)))

    def test_two_sides(self):
        base=compare.export(self.rows)
        other=[dict(r,model='gpt-oss-20b') for r in self.rows]
        with tempfile.TemporaryDirectory() as td, patch.object(compare,'read',return_value=base),patch.object(compare,'collect',return_value=other):
            out=Path(td)
            compare.save(out)
            self.assertEqual((out/'comparison.md').read_text().count('✓'),13)
            self.assertEqual(json.loads((out/'gpt-oss.json').read_text())['groups']['raw']['manual'],0)
            with self.assertRaises(FileExistsError):
                compare.save(out)

    def test_changed_protocol(self):
        with self.assertRaises(ValueError):
            list(compare.replay(dict(compare.export(self.rows),plan='different')))

    def test_no_empty_misses(self):
        text='not parsed'
        self.rows[0].update(score(0,text),answer=text)
        self.assertEqual(compare.export(self.rows)['groups']['raw']['rejected'],1)
