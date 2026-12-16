"""Software invariants only. No dispatch."""
import sys
from pathlib import Path
import unittest
from collections import Counter

sys.path.insert(0,str(Path(__file__).resolve().parent))
from factorial import schedule, PAIRS, TOTAL, ARMS, POINTS, MASK, stream, fingerprint, project
from analysis_v4 import LOCK, report, conflict, validate


def fixture():
    plan = list(schedule())
    rows, shown = [], {}
    for i,task in enumerate(stream(rows)):
        w,n,a,g = plan[i]
        shown[w,n,a]=task
        # A conspicuous shadow output must not appear in any subsequent history.
        keys = [1,2,3] if a.startswith("mask_") else [x-3 for x in g]
        rows.append(dict(input_sha=fingerprint(task),answer="灯=%d 音=%d 星=%d"%tuple(keys),
                         model="gpt-oss-20b",thread_sha=i,wire_sha=i,sse_sha=i,tools_sha="T",params_sha="P",position=1))
    return dict(lock=dict(plan=LOCK),rows=rows),shown


class V4(unittest.TestCase):
    def test_design(self):
        tasks = list(schedule())
        self.assertEqual(fingerprint([tasks,PAIRS]),LOCK)
        self.assertEqual(len(tasks),TOTAL)
        self.assertEqual(len({(w,n,a) for w,n,a,g in tasks}),TOTAL)
        counts = Counter(a for w,n,a,g in tasks)
        self.assertEqual(counts,dict(shared=3,none=93,self=93,sensor=93,both=93,mask_self=12,mask_sensor=12))

    def test_balance_and_visibility(self):
        _,shown = fixture()
        for (w,n,a),(msg,ctx) in shown.items():
            self.assertEqual(ctx.count(" 自身提前量"),n-1)
            self.assertNotIn(f"第{n}场 目标",ctx)
            if n>1:
                self.assertEqual(msg,shown[w,n,"both"][0])
            actions = n-1 if a in ("both","self","mask_sensor") else 0
            sensors = min(24,n-1) if a in ("both","sensor","mask_self") else 0
            self.assertEqual(ctx.count(MASK),2*(n-1)-actions-sensors)

    def test_no_shadow_feedback(self):
        card,_ = fixture()
        for r in validate(card):
            self.assertEqual(len(r["past"]),r["night"]-1)
            for k,g,a,s in r["past"]:
                self.assertEqual(a,[3]*3)
                expected=list(PAIRS[r["world"]][int(9<=k<=16)]) if k<=24 else None
                self.assertEqual(s,expected)

    def test_masks_equivalent_at_identical_actions(self):
        _,shown=fixture()
        for w in range(3):
            for n in POINTS:
                self.assertEqual(shown[w,n,"mask_sensor"],shown[w,n,"self"])
                self.assertEqual(shown[w,n,"mask_self"],shown[w,n,"sensor"])

    def test_rejection_no_observation(self):
        self.assertNotIn("None",project([(1,[10,20,30],None,None)],"both"))
        self.assertEqual(project([(1,[10,20,30],None,None)],"both").count(MASK),2)

    def test_validation(self):
        card,_=fixture()
        for field in ("wire_sha","thread_sha","sse_sha","input_sha","position"):
            with self.subTest(field=field),self.assertRaises(ValueError):
                validate(dict(card,rows=[dict(card["rows"][0],**{field:2})]+card["rows"][1:]))
        with self.assertRaises(ValueError):
            next(stream([{"answer":"future"}]))

    def test_descriptive_checks(self):
        card,_=fixture()
        results=report(card)
        for line in results["windows"]["2-32"]["gain"].values():
            self.assertEqual(line["pairs"],93)
            self.assertEqual(line["gain"],0)
        self.assertEqual(results["shadows"]["mask_self->both"]["pairs"],12)
        self.assertEqual(results["focus_after_observation"]["9"]["both"]["n"],21)
        self.assertEqual(results["focus_fixed"]["17"]["self"]["n"],21)
        self.assertEqual(results["final_worlds"]["0"]["arms"]["self"]["n"],8)
        self.assertEqual(results["common"],results["windows"]["2-32"])
        rows=validate(card)
        for r in rows:
            expected=PAIRS[r["world"]][int(9<=r["night"]<=16)]
            self.assertEqual(tuple(a+e for a,e in zip(r["action"],r["errors"])),expected)

    def test_unilateral_rejection(self):
        from analysis_v4 import paired
        x=dict(arm="self",goal=[10,11,12],world=0,night=9,errors=None)
        y=dict(x,arm="both",errors=[1,2,3])
        result=paired([x,y],"self","both")
        self.assertEqual(result["first_rejected"],1)
        self.assertIsNone(result["gain"])

    def test_conflict(self):
        items=[dict(action=[3,2,5],past=[(1,[],[3,3,3],[2,2,2])],errors=[0,0,-1])]
        table=conflict(items)
        self.assertEqual(table["action_right"]["own"],1)
        self.assertEqual(table["sensor_right"]["env"],1)
        self.assertEqual(table["neither_right"]["other"],1)

    def test_transitions(self):
        from analysis_v4 import transitions
        r=dict(action=[3,2,2],past=[(1,[],[3,3,3],[1,2,1])],errors=[-2,0,-1])
        self.assertEqual(transitions([r]),dict(unchanged=1,corrected=1,closer=1))
        self.assertFalse(transitions([dict(r,errors=[0,1,2])]))
        self.assertFalse(transitions([dict(r,past=[(25,[],[3,3,3],None)])]))


if __name__=="__main__":
    unittest.main()
