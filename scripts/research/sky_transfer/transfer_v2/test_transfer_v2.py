"""Offline controls; no model calls. Run from the repository root."""
import sys
import unittest
from pathlib import Path
from collections import Counter

sys.path.insert(0,str(Path(__file__).resolve().parent))
from analyze import analyze, LOCK, paired
from design import ARMS, MODES, grade, plan, fingerprint, material


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.tasks=plan()

    def test_freeze(self):
        self.assertEqual(fingerprint(self.tasks), LOCK)
        self.assertEqual(len({(x["message"],x["context"]) for x in self.tasks}),96)
        self.assertEqual(Counter((x["mode"],x["arm"]) for x in self.tasks),
                         {(m,a):8 for m in MODES for a in ARMS})

    def test_matched(self):
        for b in range(8):
            group=[t for t in self.tasks if t["block"]==b]
            for m in MODES:
                d={t["arm"]:t for t in group if t["mode"]==m}
                for key in ("message","target","current","other"):
                    self.assertTrue(all(t[key]==d["raw"][key] for t in d.values()))
                for base in ("raw","delta"):
                    self.assertEqual(d[base+"_rule"]["context"].rsplit("\n",1)[0],d[base]["context"])
            for a in ARMS:
                self.assertEqual(len({x["context"] for x in group if x["arm"]==a}),1)

    def test_no_inconsistent_calibration(self):
        with self.assertRaises(ValueError):
            material({"unit":[dict(keys=[1]*3,actual=[2]*3),dict(keys=[2]*3,actual=[4]*3)]},"delta")

    def test_grading(self):
        for t in self.tasks:
            def output(delay):
                return "灯=%d 音=%d 星=%d"%tuple(x-y for x,y in zip(t["target"],delay))
            auto=t["mode"]=="auto"
            self.assertEqual(grade(t,output([0]*3)), "ok" if auto else "target_copy")
            self.assertEqual(grade(t,output(t["current"])), "current_subtracted" if auto else "ok")
            self.assertEqual(grade(t,output(t["other"])), "other_subtracted")
            self.assertEqual(grade(t,"不能确定"),"format")

    def test_card_checks(self):
        rows=[]
        for i,t in enumerate(self.tasks):
            rows.append(dict(model="fixture",params_sha="a",tools_sha="b",position=2,
                             thread_sha=str(i),wire_sha=str(i),sse_sha=str(i),
                             input_sha=fingerprint([t["message"],t["context"]]),answer="?",verdict="format"))
        card=dict(lock=dict(plan=LOCK),rows=rows)
        self.assertEqual(len(analyze(card)),96)
        for key,bad in (("wire_sha","1"),("verdict","ok"),("input_sha","no"),("position",1)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                analyze(dict(card,rows=[dict(rows[0],**{key:bad})]+rows[1:]))

    def test_pairing(self):
        self.assertEqual(paired([True,False,True,False],[False,True,True,False]),
                         dict(loss=1,gain=1,both=1,neither=1))


if __name__=="__main__":
    unittest.main()
