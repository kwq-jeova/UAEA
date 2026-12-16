import unittest
from experiment_peers import *
from borrowing import PRIOR,update


class TestPeers(unittest.TestCase):
    def test_twins(self):
        for seed in range(72016,72216):
            h,rows,_,old,_ = generate(seed,'twins')
            twin = nextslot(seed)
            self.assertTrue(all(b[old]==b[twin] for b,_ in h))
            i = next(j for j,(b,_) in enumerate(rows) if b[old]!=b[twin])
            self.assertEqual(play('paced',h,rows[:i+1],0)['actions'][i],'-')

    def test_no_oracle(self):
        h,rows,*_ = generate(72017,'none')
        for mode in MODES:
            d = play(mode,h,rows)
            other = [(bits,1-x if a=='-' else x) for (bits,x),a in zip(rows,d['actions'])]
            self.assertEqual(d,play(mode,h,other))
        p = Borrow('passive',[],0)
        p.choose([0]*4)
        with self.assertRaises(ValueError):
            p.finish(0)

    def test_no_double_count(self):
        posterior = update(PRIOR,[1]*4,1)
        self.assertAlmostEqual(posterior[0],.25/(.25+.49))
        self.assertEqual(len(set(posterior[1:])),1)
        p = Borrow('paced',[],16)
        p.choose([1,0,0,0])
        with self.assertRaises(RuntimeError):
            p.choose([1,0,0,0])
        p.finish(1)
        with self.assertRaises(RuntimeError):
            p.finish(1)

    def test_quota(self):
        for w in WORLDS:
            h,rows,*_ = generate(72016,w)
            for mode in MODES:
                for cap in (0,3,16):
                    d = play(mode,h,rows,cap)
                    value,x,p,c,s = d['totals']
                    self.assertLessEqual(c,cap)
                    self.assertEqual(value,60*x+8*p+9*c)
                    self.assertEqual(x+p+c+s,96)
                    if mode=='paced':
                        for i in range(1,97):
                            self.assertLessEqual(d['actions'][:i].count('C'),(i+5)//6)

    def test_permutation(self):
        h,rows,*_ = generate(72017,'swap')
        flip = lambda seq:[(b[::-1],x) for b,x in seq]
        for mode in MODES:
            self.assertEqual(play(mode,h,rows)['actions'],play(mode,flip(h),flip(rows))['actions'])

    def test_echo(self):
        from echo import sample,follow
        for w in ('echo','reliable_twins','twins'):
            h,rows = sample(82016,w)
            for rule in ('all','duplicate'):
                d = follow(h,rows,rule)
                for i in range(1,97):
                    self.assertLessEqual(d['actions'][:i].count('C'),(i+5)//6)
                changed = [(b,1-x if a=='-' else x) for (b,x),a in zip(rows,d['actions'])]
                self.assertEqual(d,follow(h,changed,rule))
