"""Synthetic software checks only; no fixture is a GPU trial."""
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from trajectory import stream, schedule, fingerprint, PAIRS, TOTAL
from analyze_growth import reconstruct, metrics, select, LOCK
from adaptation import after_feedback


def fixture(rejected=()):
    rows, seen = [], {}
    seq = schedule()
    for i,(text,ctx) in enumerate(stream(rows)):
        w,n,a,g = seq[i]
        seen[w,n,a] = ctx
        # Always submit goals directly; receipts should be exactly the current lag off.
        ans = "?" if (w,n,a) in rejected else "灯=%d 音=%d 星=%d"%tuple(g)
        rows.append(dict(answer=ans,input_sha=fingerprint((text,ctx)),model="gpt-oss-20b",
                         position=1,tools_sha="x",params_sha="p",thread_sha=i,sse_sha=i,wire_sha=i))
    return dict(lock=dict(plan=LOCK),rows=rows),seen


class Checks(unittest.TestCase):
    def test_schedule(self):
        self.assertEqual(fingerprint([schedule(),PAIRS]),LOCK)
        self.assertEqual(len(schedule()),TOTAL)
        self.assertEqual(len({tuple(t[:3]) for t in schedule()}),TOTAL)
        for w,pair in enumerate(PAIRS):
            self.assertEqual([i for i in range(3) if pair[0][i]!=pair[1][i]],[w])
            self.assertEqual(abs(pair[0][w]-pair[1][w]),4)
            for n in range(1,33):
                self.assertEqual(len({tuple(g) for k,t,a,g in schedule() if k==w and t==n}),1)

    def test_visibility(self):
        _,seen=fixture()
        for (w,n,a),ctx in seen.items():
            self.assertEqual(ctx.count(" 实测["),0 if a=="blind" else min(n-1,24))
            self.assertNotIn(f"第{n}场",ctx)
            self.assertEqual(ctx.count(" 实测未提供"),n-1 if a=="blind" else max(0,n-25))

    def test_fork(self):
        _,ctx=fixture()
        for w in range(3):
            self.assertEqual(ctx[w,9,"stable"],ctx[w,9,"shift"])
            self.assertNotEqual(ctx[w,10,"stable"],ctx[w,10,"shift"])
            self.assertEqual(ctx[w,10,"stable"].splitlines()[:-1],ctx[w,9,"stable"].splitlines())

    def test_replay(self):
        card,_=fixture()
        data=reconstruct(card)
        self.assertEqual(len(data),264)
        self.assertEqual(len(select(data,"shared",1,8)),24)
        self.assertEqual(metrics(select(data,"shift",9,16,0))["focus"],5)
        for key in ("wire_sha","input_sha","params_sha"):
            with self.subTest(field=key),self.assertRaises(ValueError):
                reconstruct(dict(card,rows=[dict(card["rows"][0],**{key:1})]+card["rows"][1:]))

    def test_rejected(self):
        card,_=fixture([(0,9,"shift"),(0,11,"stable")])
        data=reconstruct(card)
        m=metrics(select(data,"shift",9,9,0))
        self.assertEqual(m["reject"],1)
        self.assertIsNone(m["mae"])
        stats=after_feedback(data,0,9)
        self.assertEqual(stats["first_receipt"],10)
        self.assertEqual(stats["aligned"],5)
        self.assertEqual(stats["reference"],stats["actual"])

    def test_future_delivery_not_visible(self):
        with self.assertRaises(ValueError):
            next(stream([{"answer":"future"}]))

    def test_checkpoint_history_cutoff(self):
        from checkpoints import probes
        card,_ = fixture()
        tasks = probes(card)
        self.assertEqual(len(tasks),48)
        for i,bound,aid,(msg,ctx) in tasks:
            _,n,_,_ = schedule()[i]
            self.assertIn(f"0至{bound}秒",msg)
            if aid:
                self.assertIn(f"第{min(n-1,24)}场实测减按键",ctx)
            else:
                self.assertNotIn("实测减按键",ctx)
            if bound==6 and not aid:
                self.assertEqual(fingerprint([msg,ctx]),card["rows"][i]["input_sha"])

    def test_checkpoint_skips_rejected_last(self):
        from checkpoints import probes
        card,_ = fixture([(1,24,"shift")])
        for i,_,aid,(_,ctx) in probes(card):
            if schedule()[i][:2]==(1,32) and aid:
                self.assertIn("第23场实测减按键",ctx)


if __name__=="__main__":
    unittest.main()
