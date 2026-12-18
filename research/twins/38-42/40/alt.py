"""Predictive resonance. Every stimulus competes with its own past transforms."""
from math import sqrt


class Agent:
    def __init__(self):
        self.n = [0] * 16
        self.trace = [0] * 16
        self.maps = [{} for _ in self.n]
        self.stats = [[0., 0., 0., 0.] for _ in self.n]
        self.market = [0., 0.]
        self.t = 0
        self.prior = (.20, .22, .13, .08, .06, .06, .06, .04, .04, .04, .04, .03)
        self.mass = [list(self.prior) for _ in self.n]

    def act(self, x, cost):
        h, n = self.trace[x], self.n[x]
        a, b, s, z = self.stats[x]
        p = [(a+.35)/(b+.7), (s+.25)/(z+.5)]
        for mask in (1, 7, 31):
            u, v = self.maps[x].get((mask, h & mask), (0., 0.))
            p.append((u+.4)/(v+.8))
        for k in (1, 2, 3, 4, 5, 6, 8):
            p.append((.965 if (h >> (k-1)) & 1 else .035) if n >= k else .5)
        self.p = p
        q = sum(r*w for r,w in zip(p, self.mass[x]))
        own = max(q, 1-q)
        successes, count = self.market
        base = (successes + 3.55)/(count + 4)
        wins, total, then = self.maps[x].get(None, (0., 0., self.t))
        d = .998**(self.t-then)
        wins, total = wins*d, total*d
        self.last = wins, total
        value = (wins+4*base)/(total+4)
        spread = sqrt(value*(1-value)/(total+5))
        if min(.995, value + .78*spread) > own + cost:
            return 2
        return int(q >= .5)

    def learn(self, x, cost, y, advice):
        p, m = self.p, self.mass[x]
        likelihood = [w*(r if y else 1-r) for w,r in zip(m,p)]
        norm = sum(likelihood)
        self.mass[x] = [.975*w/norm+.025*u for w,u in zip(likelihood,self.prior)]
        a,b,s,z = self.stats[x]
        self.stats[x] = [.978*a+y, .978*b+1, .54*s+y, .54*z+1]
        h = self.trace[x]
        for mask in (1,7,31):
            key = (mask, h & mask)
            u,v = self.maps[x].get(key,(0.,0.))
            self.maps[x][key] = (.86*u+y, .86*v+1)
        self.trace[x] = (h*2+y)&255
        self.n[x] += 1
        self.t += 1
        if advice is not None:
            w,n = self.last
            good = int(y==advice)
            self.maps[x][None] = (.94*w+good,.94*n+1,self.t)
            a,b = self.market
            self.market = [.966*a+good, .966*b+1]
