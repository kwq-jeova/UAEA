import unittest
from fractions import Fraction
from io import StringIO

from detector import Detector
from mixture import Mixture
import replay
import followup


class Expiry(unittest.TestCase):
    def test_ratio(self):
        d = Detector()
        d.observe([0]*16+[1]*4)
        self.assertEqual(d.score, Fraction(21*4845,17*5))
        self.assertEqual(d.split,4)
        self.assertEqual(d.start,0)

    def test_empty_breaks_confirmation(self):
        d = Detector()
        d.observe([0]*40)
        self.assertFalse(d.observe([1]*4))
        self.assertFalse(d.observe([]))
        self.assertFalse(d.observe([1]*4))
        self.assertTrue(d.observe([1]*4))
        self.assertEqual(len(d.history),52)
        self.assertEqual(d.start,52-d.split)

    def test_mixture(self):
        learner = Mixture()
        learner.observe([0]*40)
        learner.observe([1]*8)
        old = learner.weights.copy()
        learner.observe([])
        self.assertEqual(old,learner.weights)
        learner.observe([1]*4)
        self.assertGreater(learner.weights[2],learner.weights[0])
        self.assertAlmostEqual(sum(learner.weights),1)
        self.assertGreaterEqual(min(learner.weights),0.005)

    def test_environment(self):
        for n in range(1,33):
            self.assertEqual(replay.threshold('flip',n),replay.threshold('pulse',n))
        self.assertNotEqual(replay.threshold('flip',33),replay.threshold('pulse',33))
        self.assertEqual(replay.threshold('gradual',60),(330,30))

    def test_identical_feedback_prefix(self):
        jobs = replay.tasks()
        schedules = list(map(replay.prepare,jobs))
        def prefix(world):
            f = StringIO()
            followup.trial(42016,world,jobs,schedules,f)
            return f.getvalue().replace(world,'WORLD').splitlines()
        a,b = prefix('pulse'),prefix('flip')
        self.assertEqual(a[:32],b[:32])
        import json
        for field in ('p','weights','decisions'):
            self.assertEqual(json.loads(a[32])[field],json.loads(b[32])[field])

    def test_paired_control(self):
        jobs = replay.tasks()
        schedules = list(map(replay.prepare,jobs))
        for w in replay.WORLDS:
            base = replay.trial(42016,w,jobs,schedules)
            extra = followup.trial(42016,w,jobs,schedules)
            for m in ('full','recent','confirmed'):
                self.assertEqual(list(map(sum,zip(*base[m]['nights'][30:]))),extra[m])
            for cost,wrong,pause,check,ok in extra.values():
                self.assertEqual(wrong+pause+ok,480)
                self.assertLessEqual(check,120)
