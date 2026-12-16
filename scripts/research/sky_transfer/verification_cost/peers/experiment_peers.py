"""Closed CPU simulator, no service, caller or user data."""
from pathlib import Path
from statistics import median
import json
import random
import sys

from borrowing import Borrow, MODES
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'reopening'))
from replay_loop import SCHEDULE, JOB, valid, interval, PAUSE, PRICE, ERROR, CAP

WORLDS = ('stable','swap','lost','none','late','twins','echo')


def generate(seed,world):
    if world not in WORLDS:
        raise ValueError(world)
    rng = random.Random(seed)
    old,new = rng.sample(range(4),2)
    at = rng.randint(25,49)
    if world in ('stable','none','twins','echo'):
        at = 1
    pairs = []
    for n in range(-23,97):
        state = rng.randrange(2)
        bits = [rng.randrange(2) for _ in range(4)]
        correlated = state ^ int(rng.randrange(100)<2)
        if world not in ('none','late') and not (world in ('swap','lost','echo') and n>=at):
            bits[old] = correlated
        if world in ('late','swap') and n>=at:
            bits[new] = correlated
        if world=='echo' or (world=='twins' and n<=0):
            bits[new] = bits[old]
        pairs.append((tuple(bits),state))
    target = new if world in ('late','swap') else old if world in ('stable','twins') else None
    return pairs[:24],pairs[24:],at,old,target


def play(mode,history,rows,allowance=CAP,trace=None):
    policy = Borrow(mode,history,allowance)
    actions,leaders,confident = [],[],[]
    for bits,state in rows:
        d = policy.choose(bits)
        actual = None
        keys = None
        if d.action=='pause':
            mark = '-'
        else:
            # Dispatch was selected without knowing the current target result.
            index = state if d.action=='check' else d.prediction
            keys = SCHEDULE.options[index]
            ok = valid(JOB,keys,state)
            if d.action=='check' and not ok:
                raise RuntimeError('rehearsal mismatch')
            actual = state
            mark = 'C' if d.action=='check' else 'D' if ok else 'X'
        policy.finish(actual)
        actions.append(mark)
        leaders.append(str(d.top))
        confident.append(str(policy.weights.index(max(policy.weights))) if max(policy.weights)>.8 else '?')
        if trace is not None:
            trace.append(dict(night=policy.night,early=bits,decision=vars(d),keys=keys,
                              target_receipt=actual,mark=mark,posterior=policy.weights))
    wrong,pause,check,direct = (actions.count(c) for c in 'X-CD')
    if check>allowance or policy.spent!=check:
        raise RuntimeError('quota')
    return dict(totals=[wrong*ERROR+pause*PAUSE+check*PRICE,wrong,pause,check,direct],
                actions=''.join(actions),leaders=''.join(leaders),confident=''.join(confident))


def wait_report(waits):
    seen = [w for w in waits if w>0]
    return [len(seen),median(seen) if seen else None]


def summarize(data,m):
    waits,trust = [],[]
    old_direct = old_wrong = post_wrong = 0
    for d in data:
        start = d['at']-1
        log = d[m]
        actions = log['actions'][start:]
        k = actions.find('DDDDD')
        waits.append(k+5 if k>=0 else 0)
        label = str(d['target']+1 if d['target'] is not None else 0)
        trust.append(log['confident'][start:].find(label)+1)
        post_wrong += actions.count('X')
        for a,b in zip(actions,log['leaders'][start:],strict=True):
            if a in 'DX' and b==str(d['old']+1):
                old_direct += 1
                old_wrong += a=='X'
    return dict(totals=list(map(sum,zip(*(d[m]['totals'] for d in data)))),
                five=wait_report(waits),confidence=wait_report(trust),
                post_wrong=post_wrong,old_leader_direct=old_direct,old_leader_wrong=old_wrong)


def main(folder):
    folder.mkdir(parents=True,exist_ok=False)
    result = {}
    for world in WORLDS:
        data = []
        for seed in range(72016,72216):
            history,rows,at,old,target = generate(seed,world)
            d = dict(seed=seed,old=old,target=target,at=at)
            for mode in MODES:
                trace = [] if seed==72016 and mode=='paced' else None
                d[mode] = play(mode,history,rows,trace=trace)
                if trace is not None:
                    (folder/(world+'-trace.json')).write_text(json.dumps(dict(history=history,trace=trace),indent=2))
            if world=='twins':
                first = next(j for j,(bits,_) in enumerate(rows) if bits[old]!=bits[nextslot(seed)])
                d['first'] = first
                denied = play('paced',history,rows,0)
                d['without_permission'] = denied['actions'][first]
            data.append(d)
        stats = {m:summarize(data,m) for m in MODES}
        stats['paced_minus'] = {m:interval([(d['paced']['totals'][0]-d[m]['totals'][0])/96
                                           for d in data]) for m in MODES if m!='paced'}
        if world=='twins':
            stats['first_disagreement'] = {m:{a:sum((d['without_permission'] if m=='denied'
                else d[m]['actions'][d['first']])==a for d in data) for a in 'DXC-'}
                for m in ('paced','passive','rush','denied')}
        (folder/(world+'.json')).write_text(json.dumps(data))
        result[world] = stats
    (folder/'results.json').write_text(json.dumps(result,indent=2)+'\n')


def nextslot(seed):
    return random.Random(seed).sample(range(4),2)[1]


if __name__=='__main__':
    main(Path(sys.argv[1]))
