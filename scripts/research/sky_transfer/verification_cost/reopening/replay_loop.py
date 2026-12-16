"""CPU-only independent execution; all pre-existing experiment sources read only."""
from pathlib import Path
import json
import random
from statistics import median
import sys

from planner import CAP, PRICE, PAUSE, ERROR, observe, predict, probability, choose
BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE),str(BASE/'expiry')]
from run import prepare, tasks, valid, interval
from policy import plan, Show
from mixture import Mixture

JOB = tasks()[1]
SCHEDULE = prepare(JOB)
SHOW = Show(SCHEDULE,0,ERROR,PRICE)
WORLDS = ('normal','slow','unstable','short','switch')
MODES = ('mixture','wait','first','periodic','look')
START = [0,1]*16


def stream(seed, world):
    rng = random.Random(seed)
    change = rng.randint(17,41)
    rows = []
    for night in range(1,97):
        age = night-change
        rate = 50
        if age>=0 and world!='unstable' and not (world=='short' and age>=8):
            rate = 98 if world=='slow' or (world=='switch' and age>=24) else 2
        rows.append((int(rng.randrange(100)<rate),int(rng.randrange(100)<rate)))
    return change, rows


def opening():
    b = (1/3,)*3
    for x in START:
        b = observe(b,x)
    return predict(b)


def run(mode,rows,channel,trace=None):
    remaining = 0 if channel=='denied' else CAP
    b = opening()
    mix = Mixture()
    mix.observe(START)
    totals = [0]*5
    actions = ''
    for night,(state,other) in enumerate(rows,1):
        if mode=='mixture':
            p = mix.estimate()
            action = plan([SHOW],'recent',[p])[0][0]
            costs = {}
        else:
            p = probability(b)
            action,costs = choose(mode,b,night,remaining,len(rows)-night+1)
        if action=='check':
            if remaining<=0:
                raise RuntimeError('unauthorized')
            remaining -= 1
        if action=='play' and min(p,1-p)*ERROR>=PAUSE:
            raise RuntimeError('unsafe direct action')
        # Only paid checks know the state before choosing a schedule.
        keys = None if action=='pause' else SCHEDULE.options[state if action=='check' else int(p>.5)]
        wrong = keys is not None and not valid(JOB,keys,state)
        if action=='check' and wrong:
            raise RuntimeError('inconsistent device')
        symbol = 'X' if wrong else {'pause':'-','check':'C','play':'D'}[action]
        actions += symbol
        cost = {'X':ERROR,'C':PRICE,'-':PAUSE,'D':0}[symbol]
        totals[0] += cost
        totals[' X-CD'.index(symbol)] += 1
        feedback = [] if action=='pause' else [state]
        if channel=='incidental' and night%3==0:
            feedback.append(other)
        if trace is not None:
            trace.append(dict(night=night,p=float(p),remaining_after=remaining,
                              costs=costs,action=action,keys=keys,feedback=feedback,cost=cost))
        if mode=='mixture':
            mix.observe(feedback)
        else:
            for x in feedback:
                b = observe(b,x)
            b = predict(b)
    return totals, actions


def measure(logs,mode):
    totals = list(map(sum,zip(*(d[mode][0] for d in logs))))
    waits = []
    for d in logs:
        i = d[mode][1][d['change']-1:].find('DDDDD')
        if i>=0:
            waits.append(i+5)
    return dict(totals=totals,missed=len(logs)-len(waits),
                median=median(waits) if waits else None,
                any_wrong=sum('X' in d[mode][1] for d in logs))


def main(out):
    out.mkdir(parents=True,exist_ok=False)
    summary = {}
    for world in WORLDS:
        for channel in ('silent','incidental','denied'):
            key = world+'-'+channel
            logs = []
            for seed in range(52016,52216):
                change,rows = stream(seed,world)
                d = dict(seed=seed,change=change)
                for mode in MODES:
                    trace = [] if seed==52016 and mode=='look' else None
                    d[mode] = run(mode,rows,channel,trace)
                    if trace is not None:
                        (out/(key+'-trace.json')).write_text(json.dumps(trace,indent=2))
                logs.append(d)
            summary[key] = {m:measure(logs,m) for m in MODES}
            summary[key]['look_minus_periodic'] = interval(
                [(d['look'][0][0]-d['periodic'][0][0])/96 for d in logs])
            (out/(key+'.json')).write_text(json.dumps(logs))
    (out/'results.json').write_text(json.dumps(summary,indent=2)+'\n')


if __name__=='__main__':
    main(Path(sys.argv[1]))
