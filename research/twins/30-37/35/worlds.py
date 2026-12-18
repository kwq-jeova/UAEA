"""Exogenous blind streams. No feedback from the sampling policy."""
from random import Random
from hashlib import sha256

def worlds(seed, n=448):
    if type(n) is not int or n < 0:
        raise ValueError('n must be a nonnegative int')
    def stream(k):
        return Random(sha256(f't35/{seed}/{k}'.encode()).digest())
    def markov(r, p11):
        x = int(r.random() < .25)
        while True:
            yield x
            x = int(r.random() < (p11 if x else (1-p11)/3))
    def take(g, size):
        return [next(g) for _ in range(size)]
    out = {}
    r = stream(1)
    out['w1'] = [int(r.random()<.25) for _ in range(n)]
    out['w2'] = take(markov(stream(2), .84), n)
    # Alternating renewal. Mean ON duration 2, OFF duration 6.
    r = stream(3)
    z = []
    while len(z)<n+128:
        z.extend([1]*r.randint(1,3))
        z.extend([0]*r.randint(5,7))
    out['w3'] = z[128:128+n]
    # Random sparse template, no timing jitter.
    r = stream(4)
    p = 4*r.randint(3,10)
    ones = set(r.sample(range(p),p//4))
    out['w4'] = [int(i%p in ones) for i in range(n)]
    # Same stationary marginal, abrupt switch in correlation only.
    out['w5'] = take(markov(stream(5), .84), n//2)+take(markov(stream(6),0), n-n//2)
    # Fixed interleaving of random lag chains. Stationary marginal 1/4.
    r = stream(7)
    lag = r.randint(3,11)
    chains = [markov(stream(f'7/{i}'),.9) for i in range(lag)]
    out['w6'] = [next(chains[i%lag]) for i in range(n)]
    # Exact within-half exchangeability control for the switched series.
    r = stream(8)
    a,b = out['w5'][:n//2],out['w5'][n//2:]
    r.shuffle(a)
    r.shuffle(b)
    out['w7'] = a+b
    return out
