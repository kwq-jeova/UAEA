import unittest
from learn import *
class TestStudy(unittest.TestCase):
    def test_both_tie(self):
        c=prior()
        for v in (0,1):
            self.assertEqual(risk(c,v,1),risk(c,v,2))
            self.assertEqual(choose(c,v),1)
    def test_both_directions(self):
        for k in (1,2):
            c=prior()
            c.update([e for e in list(c) if e[3]==e[k]]*30)
            for v in (0,1):
                self.assertEqual(choose(c,v),k)
                self.assertLess(predict(c,v,k,0),predict(c,v,k,1))
    def test_enumerate(self):
        c=prior()
        for j in (0,1):
            for k in (1,2):
                pool=[e for e in c.elements() if e[0]==j]
                losses=[(predict(c,j,k,e[k])-e[-1])**2 for e in pool]
                self.assertEqual(sum(losses)/len(pool),risk(c,j,k))
if __name__=='__main__':unittest.main()
