"""Finite-horizon decision on a virtual calibration. Never performs an action."""
from functools import lru_cache

RATES = (.03,.5,.97)
PAUSE, PRICE, ERROR = 8,9,60
CAP, HORIZON = 16,7


def observe(b, bit):
    if bit not in (0,1):
        raise ValueError('invalid observation')
    masses = [w*(p if bit else 1-p) for w,p in zip(b,RATES)]
    return tuple(m/sum(masses) for m in masses)


def predict(b):
    return tuple(.97*w+.01 for w in b)


def probability(b):
    return sum(w*p for w,p in zip(b,RATES))


def grid(b):
    # Round while preserving total mass, breaking ties by state order.
    raw = [100*w for w in b]
    counts = list(map(int,raw))
    for i in sorted(range(3),key=lambda j:counts[j]-raw[j])[:100-sum(counts)]:
        counts[i] += 1
    return tuple(counts)


@lru_cache(maxsize=100000)
def value(counts, remaining, depth):
    b = tuple(x/100 for x in counts)
    return min(costs(b,remaining,depth).values())


def costs(b, remaining, depth):
    p = probability(b)
    risk = ERROR * min(p,1-p)

    def future(next_b, allowance):
        if depth<=1:
            return 0
        return value(grid(predict(next_b)),min(allowance,depth-1),depth-1)

    def feedback(allowance):
        return (1-p)*future(observe(b,0),allowance)+p*future(observe(b,1),allowance)

    result = {'pause':PAUSE+future(b,remaining)}
    if risk<PAUSE:
        result['play'] = risk + feedback(remaining)
    if remaining>0:
        result['check'] = PRICE + feedback(remaining-1)
    return result


def choose(mode,b,night,remaining,nights_left):
    p = probability(b)
    if mode=='look':
        values = costs(b,remaining,min(HORIZON,nights_left))
        return min(values,key=values.get), values
    if mode not in ('wait','first','periodic'):
        raise ValueError(mode)
    if min(p,1-p)*ERROR<PAUSE:
        return 'play', {}
    if remaining>0 and (mode=='first' or (mode=='periodic' and night%6==0)):
        return 'check', {}
    return 'pause', {}
