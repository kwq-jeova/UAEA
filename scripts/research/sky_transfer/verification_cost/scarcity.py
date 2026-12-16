"""Matched feedback, more sensitive shows than probes. See scarcity.md."""
from pathlib import Path
from fractions import Fraction
import json
import random
import sys

from policy import Experience, Show, prepare, plan, LIMIT, PAUSE
from run import tasks, rates, valid, interval, WORLDS


def allocate(shows, probabilities, order):
    # Single-show decisions restore the pre-quota actions.
    bids = [plan([s], 'recent', probabilities)[0][2] for s in shows]
    order_key = {'first': lambda i:i, 'price':lambda i:shows[i].price,
                 'net':lambda i:-bids[i]}[order]
    eligible = sorted((i for i,bid in enumerate(bids) if bid>0),key=order_key)
    picked = set(eligible[:LIMIT])
    decisions = []
    for i, s in enumerate(shows):
        if i in picked:
            decisions.append(('check',None))
        else:
            # A price above the pause cost disables the probe option.
            closed = Show(s.schedule,s.signal,s.loss,PAUSE+1)
            decisions.append(plan([closed], 'recent', probabilities)[0][:2])
    return decisions, len(eligible)


def trial(world, seed, jobs, schedules):
    rng = random.Random(seed)
    recent, pool = Experience(), Experience(True)
    totals = {m:[0]*5 for m in ('net','first','price','fixed','pool','known')}
    contested = 0
    for night in range(90):
        ids = [0,2]+[1]*6
        rng.shuffle(ids)
        shows = [Show(schedules[i],rng.randrange(2),rng.choice((12,60)),rng.choice((1,3,9))) for i in ids]
        rate = rates(world,night)
        p = [recent.estimate(i) for i in range(2)]
        allocations = dict(net=[a[:2] for a in plan(shows,'recent',p)])
        if night>=60:
            for order in ('first','price'):
                allocations[order],n = allocate(shows,p,order)
            contested += n>LIMIT
            for m,q in [('fixed',[Fraction(3,10)]*2),('pool',[pool.estimate(0)]*2),
                        ('known',[Fraction(r,100) for r in rate])]:
                allocations[m] = [a[:2] for a in plan(shows,'recent',q)]
        states = [int(rng.randrange(100)<rate[s.signal]) for s in shows]
        for m,actions in allocations.items():
            for i,s,state,(action,keys) in zip(ids,shows,states,actions):
                if m=='net' and action!='pause':
                    recent.learn(s.signal,state)
                    pool.learn(s.signal,state)
                if night<60:
                    continue
                check, pause = action=='check', action=='pause'
                if check:
                    keys = s.schedule.options[state]
                wrong = not pause and not valid(jobs[i],keys,state)
                delta = [check*s.price+pause*PAUSE+wrong*s.loss,wrong,pause,check,not(pause or wrong)]
                totals[m] = [a+b for a,b in zip(totals[m],delta)]
    return contested, totals


def run(out):
    jobs = tasks()
    schedules = list(map(prepare,jobs))
    out.mkdir(parents=True,exist_ok=False)
    result = {}
    for world in WORLDS:
        rows = [trial(world,s,jobs,schedules) for s in range(22016,22116)]
        scores = [t for _,t in rows]
        stats = {m:[sum(col) for col in zip(*(t[m] for t in scores))] for m in scores[0]}
        gaps = {m:interval([(t['net'][0]-t[m][0])/240 for t in scores]) for m in stats if m!='net'}
        result[world] = dict(contested=sum(n for n,_ in rows),totals=stats,net_minus=gaps)
        (out/(world+'.json')).write_text(json.dumps(rows))
    (out/'summary.json').write_text(json.dumps(result,indent=2)+'\n')


if __name__=='__main__':
    run(Path(sys.argv[1]))
