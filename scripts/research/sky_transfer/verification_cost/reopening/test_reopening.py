from unittest import TestCase
import json
from pathlib import Path

from planner import choose, costs, CAP, PAUSE, PRICE, ERROR
from replay_loop import opening, stream, run, MODES
from crosscheck import fixed, first_check


class Reopening(TestCase):
    def test_horizon(self):
        b = (1/3,)*3
        self.assertEqual(costs(b,CAP,1),dict(pause=PAUSE,check=PRICE))
        self.assertEqual(choose('look',b,1,CAP,7)[0],'check')
        self.assertEqual(choose('look',b,1,0,7)[0],'pause')

    def test_no_authority_or_leak(self):
        for m in MODES:
            for w in ('normal','slow','switch','unstable'):
                rows = stream(52016,w)[1]
                self.assertEqual(run(m,rows,'denied'),([768,0,96,0,0],'-'*96))

    def test_only_observed_feedback(self):
        rows = stream(52016,'normal')[1]
        altered = [(1-x if j<36 else x,1-y) for j,(x,y) in enumerate(rows)]
        a,b = [],[]
        run('look',rows,'silent',a)
        run('look',altered,'silent',b)
        self.assertEqual(a,b)
        self.assertEqual(a[36]['action'],'check')
        self.assertTrue(all(not r['feedback'] for r in a[:36]))
        self.assertEqual(first_check(),38)

    def test_check_is_not_direct_delivery(self):
        rows = stream(52016,'unstable')[1]
        totals,actions = run('first',rows,'silent')
        self.assertEqual(actions,'C'*16+'-'*80)
        self.assertEqual(totals,[784,0,80,16,0])

    def test_different_next_action(self):
        a = run('look',[(0,0)]*96,'silent')[1]
        b = run('look',[(i%2,0) for i in range(96)],'silent')[1]
        self.assertEqual(a[:37],b[:37])
        self.assertNotEqual(a[37:],b[37:])
        self.assertIn('DDDDD',a)

    def test_aggregate(self):
        for name in ('results.json','control.json'):
            data = json.loads(Path(__file__).with_name(name).read_text())
            for k,d in data.items():
                if k=='unrounded':
                    continue
                if name=='control.json':
                    self.assertEqual(d['matched'][3],d['look'][3])
                for m,t in d.items():
                    if m=='look_minus_periodic':
                        continue
                    cost,wrong,paused,checked,direct = t if isinstance(t,list) else t['totals']
                    self.assertEqual(cost,ERROR*wrong+PAUSE*paused+PRICE*checked)
                    self.assertEqual(wrong+paused+checked+direct,19200)
                    self.assertLessEqual(checked,200*CAP)

    def test_crosscheck_replay(self):
        for seed in range(52016,52026):
            for w in ('slow','unstable','switch'):
                rows = stream(seed,w)[1]
                totals,actions = run('look',rows,'silent')
                self.assertEqual(fixed(rows,actions),totals)
                self.assertLessEqual(actions.count('C'),CAP)
