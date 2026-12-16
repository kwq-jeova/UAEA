import itertools
import unittest
from fractions import Fraction

from policy import Experience, prepare, plan, Show
from run import tasks, valid, batch
from scarcity import allocate


class TestCost(unittest.TestCase):
    def setUp(self):
        self.jobs = tasks()
        self.schedules = list(map(prepare,self.jobs))

    def test_dual(self):
        for job,s in zip(self.jobs,self.schedules):
            for state in (0,1):
                self.assertTrue(valid(job,s.options[state],state))
            self.assertEqual(bool(s.options[2]),bool(job['tol']))
            if s.options[2]:
                self.assertTrue(all(valid(job,s.options[2],k) for k in (0,1)))

    def test_source(self):
        job = self.jobs[0]
        job['records'][1]['version']='old'
        with self.assertRaises(ValueError):
            prepare(job)

    def test_budget_optimum(self):
        # Independent brute force over play, pause and probe, including all legal keys.
        shows = [Show(self.schedules[i],s,l,c) for i,s,l,c in
                 [(0,0,60,1),(1,0,60,1),(1,1,60,1),(1,1,12,3),(1,0,12,1)]]
        for a,b in itertools.product((0,1,4,5,8,10),repeat=2):
            p = [Fraction(a,10),Fraction(b,10)]
            actions = plan(shows,'recent',p)
            self.assertEqual([x[:2] for x in actions],allocate(shows,p,'net')[0])
            self.assertLessEqual(sum(x[0]=='check' for x in actions),2)
            def risk(s,action,keys):
                if action=='check':
                    return s.price
                if action=='pause':
                    return 8
                j = self.jobs[self.schedules.index(s.schedule)]
                return s.loss*sum(q for k,q in enumerate((1-p[s.signal],p[s.signal]))
                                  if not valid(j,keys,k))
            observed = sum(risk(s,*x[:2]) for s,x in zip(shows,actions))
            best = [min([8]+[risk(s,'play',k) for k in s.schedule.options if k])
                    for s in shows]
            self.assertEqual(observed,min(sum(s.price if i in checks else best[i]
                                 for i,s in enumerate(shows)) for n in range(3)
                                 for checks in itertools.combinations(range(len(shows)),n)))

    def test_stakes(self):
        s = self.schedules[1]
        def act(loss,price):
            return plan([Show(s,0,loss,price)],'recent',[Fraction(1,5)])[0][0]
        self.assertEqual([act(12,3),act(60,3),act(60,9)],['play','check','pause'])

    def test_recent(self):
        e = Experience()
        for state in [0]*32+[1]*32:
            e.learn(0,state)
        self.assertEqual(e.estimate(0),Fraction(33,34))
        self.assertEqual(e.estimate(1),Fraction(1,2))

    def test_same_prefix(self):
        r = [batch(w,12020,self.jobs,self.schedules,None) for w in ('stable','reverse')]
        for (b,m),row in r[0].items():
            if not b:
                self.assertEqual(row,r[1][b,m])
            self.assertEqual(row[1]+row[2]+row[4],240)
            if m!='all':
                self.assertLessEqual(row[3],60)
