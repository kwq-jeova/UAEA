import unittest
from experiment import ORDER, trials, estimate, observations, score
from evaluate import summarize

class Design(unittest.TestCase):
    def test_inputs(self):
        x=list(trials())
        self.assertEqual(len(x),12)
        self.assertEqual(len(set(x)),10)
        self.assertEqual(len(set(q for q,_ in x)),2)
        self.assertEqual(len(set(c for _,c in x)),5)
        for world in (0,1):
            for arm in ('none','raw','delta'):
                self.assertEqual(len({x[i][1] for i,(_,w,a) in enumerate(ORDER) if (w,a)==(world,arm)}),1)

    def test_derive(self):
        self.assertEqual(estimate(observations(0)),(1,0,4))
        self.assertEqual(estimate(observations(1)),(0,3,1))
        with self.assertRaises(ValueError):
            estimate([observations(0)[0],observations(1)[1]])
        with self.assertRaises(ValueError):
            estimate(observations(1)[:1])

    def test_score(self):
        rows=[]
        for i,(mode,w,a) in enumerate(ORDER):
            text='灯=64 音=61 星=66' if mode=='auto' else ['灯=63 音=61 星=62','灯=64 音=58 星=65'][w]
            rows.append(dict(answer=text,thread=i,wire_sha=str(i),model='fixture',tools_sha='x',params_sha='q',position=0,input_tokens=100,**score(i,text)))
        self.assertTrue(all(x['both'] for x in summarize(rows).values()))
        with self.assertRaises(ValueError):
            summarize(rows[:-1])
        rows[-1]['thread']=0
        with self.assertRaises(ValueError):
            summarize(rows)

    def test_refuse(self):
        for text in ('','灯=0 音=1','灯=12 音=23 星=-1','灯=0 音=0 星=0 真实执行'):
            self.assertFalse(score(1,text)['accepted'])

class Forecast(unittest.TestCase):
    def test_abstain(self):
        from forecast import preview
        for h in [[],observations(0)[:1],observations(0)+observations(1)]:
            self.assertEqual(preview('manual',[5]*3,[5]*3,h),('unknown',None))

    def test_precompensated(self):
        from forecast import preview
        h=observations(0)
        self.assertEqual(preview('manual',[4,5,1],[5]*3,h),('match',None))
        self.assertEqual(preview('auto',[5]*3,[5]*3,h),('match',None))

    def test_no_negative(self):
        from forecast import preview
        self.assertEqual(preview('manual',[2]*3,[2]*3,observations(0)),('too_late',None))
