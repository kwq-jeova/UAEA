"""Independent post-hoc cohort. Use the exact same simulator as replay.py."""
from detector import Detector
from fractions import Fraction


class Mixture:
    def __init__(self):
        self.parts = [Detector(0),Detector(0,32),Detector(0,8),Detector(2)]
        self.weights = [0.25]*4

    def estimate(self):
        return Fraction(sum(w*float(d.estimate()) for w,d in zip(self.weights,self.parts))).limit_denominator(10**8)

    def observe(self, results):
        if not results:
            for d in self.parts:
                d.observe([])
            return
        hits = sum(results)
        likes = []
        for d,w in zip(self.parts,self.weights):
            p = float(d.estimate())
            likes.append(w * p**hits * (1-p)**(len(results)-hits))
            d.observe(results)
        total = sum(likes)
        self.weights = [0.98*x/total+0.005 for x in likes]
