from itertools import combinations
from math import comb, exp, log


class Agent:
    """Online mixture of the adviser and unordered literal conjunctions."""

    def __init__(self):
        self.rules = {}
        self.width = None
        self.prior = {}

    def _votes(self, features, model):
        n = len(features)
        assert n >= 2 and 0 <= model < n
        d = len(features[0])
        assert all(len(row) == d for row in features)
        if self.width is None:
            self.width = d
            # Half the initial mass on the adviser. Shorter rules cost less.
            self.rules[None] = log(.5)
            for k in range(1, min(3, d) + 1):
                prior = log(.5 * 2**(-k) / ((1 - 2**(-min(3, d))) * comb(d, k) * 2**k))
                for cols in combinations(range(d), k):
                    for signs in range(2**k):
                        self.rules[cols, signs] = prior
            self.prior = self.rules.copy()
        assert d == self.width
        for rule in self.rules:
            if rule is None:
                yield rule, (model,)
            else:
                cols, signs = rule
                matches = tuple(i for i, row in enumerate(features)
                                if all(bool(row[c]) == bool(signs & (1 << j))
                                       for j, c in enumerate(cols)))
                yield rule, matches or range(n)

    def choose(self, features, model):
        votes = list(self._votes(features, model))
        top = max(self.rules.values())
        scores = [0.] * len(features)
        for rule, subset in votes:
            share = exp(self.rules[rule] - top) / len(subset)
            for i in subset:
                scores[i] += share
        peak = max(scores)
        tied = [i for i, s in enumerate(scores) if peak - s < 1e-12]
        return model if model in tied else tied[0]

    def observe(self, features, model, truth):
        n = len(features)
        assert 0 <= truth < n
        for rule, subset in self._votes(features, model):
            # Uniform lapse keeps every hypothesis recoverable.
            likelihood = .1 / n + (.9 / len(subset) if truth in subset else 0.)
            self.rules[rule] = .97 * self.rules[rule] + .03 * self.prior[rule] + log(likelihood)
