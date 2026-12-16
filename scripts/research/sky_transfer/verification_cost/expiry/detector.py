"""One detector per signal. No access to simulated rates, clock or future."""
from fractions import Fraction
from math import comb
from functools import lru_cache


@lru_cache(maxsize=16384)
def inverse(n, k):
    # Inverse probability of this particular sequence under Beta(1,1).
    return (n + 1) * comb(n, k)


class Detector:
    def __init__(self, confirmations=2, window=None):
        self.confirmations = confirmations
        self.window = window
        self.history = []
        self.start = 0
        self.streak = 0
        self.score = Fraction()
        self.split = None

    def estimate(self):
        active = self.history[self.start:]
        return Fraction(1 + sum(active), 2 + len(active))

    def observe(self, results):
        if any(type(x) is not int or x not in (0, 1) for x in results):
            raise ValueError('expected binary feedback')
        self.history.extend(results)
        self.score, self.split = Fraction(), None
        if not self.confirmations:
            if self.window:
                self.start = max(0, len(self.history) - self.window)
            return False
        active = self.history[self.start:]
        n, k = len(active), sum(active)
        ratios = []
        if results:
            for width in (4, 8, 16, 32):
                if n-width < 16:
                    continue
                tail = sum(active[-width:])
                ratios.append((Fraction(inverse(n,k),
                                        inverse(width,tail)*inverse(n-width,k-tail)),width))
        if ratios:
            self.score = sum(r for r,_ in ratios)/len(ratios)
            self.split = max(ratios)[1]
        self.streak = self.streak + 1 if self.score > 20 else 0
        if self.streak < self.confirmations:
            return False
        self.start = len(self.history) - self.split
        self.streak = 0
        return True
