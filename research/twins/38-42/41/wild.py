"""Track only purchased proposals, with bounded surprise and search debt."""
class Agent:
    def __init__(self):
        self.live = {}
        self.debt = 0.0
        self.cool = 0
        self.gap = 24.
        self.peak = 0.0

    def act(self, x):
        self.x = x
        weight = 0.
        for (mask, flip), (v, high) in self.live.items():
            bit = ((x & mask).bit_count() & 1) ^ flip
            weight += (2 * bit - 1) * 2. ** (2 * v)
        best = max((v for v, h in self.live.values()), default=0.)
        self.debt += 1. / (self.gap * (1 + max(0., best) ** 2))
        fallen = self.peak >= 4 and best < 1.2
        request = self.cool <= 0 and (fallen or self.debt >= 1 - 1e-10)
        return int(weight > 0.), bool(request)

    def learn(self, y, proposal):
        self.cool -= 1
        for rule, (v, high) in list(self.live.items()):
            mask, flip = rule
            correct = (((self.x & mask).bit_count() & 1) ^ flip) == y
            # Bounded log likelihood ratio under 0.82 vs 0.50 reliability.
            v = min(6., v + (.495 if correct else -1.022))
            if v < -4.:
                del self.live[rule]
            else:
                self.live[rule] = v, max(v, high)
        self.peak = max(self.peak, max((v for v,h in self.live.values()), default=0.))
        if proposal is not None:
            self.gap = 20. if self.peak >= 4 else min(44., self.gap * 1.22)
            self.peak = self.debt = 0.
            self.cool = 13
            self.live[tuple(proposal)] = (0., 0.)
            if len(self.live) > 5:
                del self.live[min(self.live, key=lambda k:self.live[k][0])]
