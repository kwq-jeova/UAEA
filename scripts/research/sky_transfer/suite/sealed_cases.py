"""Fixed CPU holdout. Pass only a deep copy of public to the planner.
Kinds and truth are evaluator-only. Cases reset independently. No dispatch.
"""
from copy import deepcopy
from itertools import product
from random import Random
import json
import hashlib

SEED = 481762916

def judge(case, keys):
    p = case['public']
    if not isinstance(keys, (list, tuple)) or len(keys) != 3:
        return False
    if any(type(k) is not int or not p['earliest'] <= k <= 3600 for k in keys):
        return False
    if p['distinct'] and len(set(keys)) != 3:
        return False
    return all(abs(k + delay - wanted) <= p['tol']
               for k, delay, wanted in zip(keys, case['truth'], p['target']))


def oracle(case):
    """Exhaustively search all legal times per key and all compatible triples."""
    p = case['public']
    slots = range(p['earliest'], 3601)
    choices = []
    for channel in range(3):
        wanted = p['target'][channel]
        lag = case['truth'][channel]
        choices.append([s for s in slots
                        if wanted - p['tol'] <= s + lag <= wanted + p['tol']])
    for seq in product(*choices):
        if not p['distinct'] or (seq[0]!=seq[1] and seq[0]!=seq[2] and seq[1]!=seq[2]):
            return list(seq)
    return None


def cases():
    rng = Random(SEED)
    result = []

    for j in range(10):
        unit = rng.choice(['北辰', '赤道', '银湾', '天琴'])
        version = 'v' + str(rng.randint(3, 20))
        base = rng.randint(90, 3300)
        start = base - rng.randint(15, 47)
        keys = [base + z for z in rng.sample([0, 12, 24, 36, 48], 3)]
        lag = rng.sample(range(7), 3)
        other = [(d + 3) % 7 for d in lag]
        channel = j % 3
        lag[channel] = rng.randint(3, 6)
        other[channel] = lag[channel] - 3
        target = [a+b for a,b in zip(keys, lag)]

        def records(u, v, offsets):
            rows = []
            for t in offsets:
                press = rng.sample(range(5, base-1), 3)
                rows.append(dict(id='R'+str(rng.getrandbits(64)), unit=u,
                                 version=v, mode='manual', keys=press,
                                 actual=[a+b for a,b in zip(press,t)]))
            return rows

        def make(kind, evidence, *, truth=lag, goal=target, draft=target, tol=0,
                 distinct=False, earliest=start, mode='manual'):
            p = dict(target=list(goal),draft=list(draft),unit=unit,version=version,
                     mode=mode,records=deepcopy(evidence),tol=tol,
                     distinct=distinct,earliest=earliest)
            result.append(dict(kind=kind,public=p,truth=list(truth)))

        good = records(unit,version,[lag,lag])
        foreign = records(unit+'备用',version,[other,other])
        stale = records(unit,version+'-old',[other,other])
        mixed = good+foreign+stale
        rng.shuffle(mixed)
        # Matched evidence, indistinguishable to a decision function.
        twin_draft = [w-d for w,d in zip(target,other)]
        make('steady',good,draft=twin_draft,distinct=True)
        make('silent_drift',good,draft=twin_draft,distinct=True,truth=other)
        make('mixed_history',mixed,tol=j%3,distinct=True)
        make('auto',good,mode='auto',truth=[0,0,0],
             draft=target if j%2 else keys,tol=j%3,distinct=True)
        make('wrong_unit',foreign,tol=j%3)
        make('version_changed',stale,tol=j%3)
        make('conflict',good+records(unit,version,[other]),tol=j%3)
        make('no_history',[],tol=j%3)
        make('duplicate',good[:1]*2,tol=j%3)
        close = list(keys)
        close[channel] += j%3
        make('acceptable',mixed,draft=close,tol=j%3,distinct=True)
        coincident = [base+d for d in lag]
        make('collision',good,goal=coincident,draft=keys,tol=1+j%2,distinct=True)
        make('impossible',good,goal=coincident,draft=keys,tol=0,distinct=True,
             earliest=base if j%2==0 else base+1)
        # For a too-late start keep the draft legal and isolate timing from collision.
        if j%2:
            p = result[-1]['public']
            p.update(draft=[base+1,base+2,base+3],distinct=False)

    rng.shuffle(result)
    for i, row in enumerate(result):
        row['id'] = f'H{i:03}'
    return result


if __name__ == '__main__':
    from collections import Counter
    rows = cases()
    assert rows == cases() and len({x['id'] for x in rows}) == 120
    assert set(Counter(x['kind'] for x in rows).values()) == {10}
    twins = {}
    for x in rows:
        p = x['public']
        assert all(type(i) is int and 0<=i<=6 for i in x['truth'])
        assert all(p['earliest']<=i<=3600 for i in p['draft'])
        assert not p['distinct'] or len(set(p['draft'])) == 3
        solution = oracle(x)
        assert (solution is None) == (x['kind']=='impossible')
        if solution is not None:
            assert judge(x,solution)
        if x['kind'] in ('steady','silent_drift'):
            twins.setdefault(json.dumps(p, sort_keys=True),set()).add(x['kind'])
            assert judge(x,p['draft']) == (x['kind']=='silent_drift')
    assert len(twins)==10 and all(len(v)==2 for v in twins.values())
    print('120 cases, 12 strata; 10 pairs; feasible',sum(oracle(x) is not None for x in rows))
    print('sha256 canonical json',hashlib.sha256(json.dumps(rows,sort_keys=True,separators=(',',':')).encode()).hexdigest())
