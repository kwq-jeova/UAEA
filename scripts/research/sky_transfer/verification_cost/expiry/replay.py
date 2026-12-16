"""CPU only. Run from this directory, scripts use sibling policy unchanged."""
import json
from pathlib import Path
import random
from statistics import median
import sys

from detector import Detector
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from policy import Show, plan, prepare, PAUSE, LIMIT
from run import tasks, valid, interval

WORLDS = ('stable','flip','pulse','one','gradual')
MODES = ('full','recent','immediate','confirmed')
PERIODS = ((31,90),(31,40),(41,60),(61,90))


def threshold(world, night):
    # Units of 1/600 allow exact steps of 50 percentage points over 30 nights.
    if night <= 30 or world == 'stable' or (world == 'pulse' and night > 32):
        return (30,330)
    if world == 'one':
        return (330,330)
    if world == 'gradual':
        d = min(30,night-30)*10
        return (30+d,330-d)
    return (330,30)


def trial(seed, world, jobs, schedules, trace=None):
    rng = random.Random(seed)
    strategies = {m:[Detector(dict(full=0,recent=0,immediate=1,confirmed=2)[m],
                              32 if m=='recent' else None) for _ in range(2)] for m in MODES}
    logs = {m:dict(updates=[[],[]], nights=[]) for m in MODES}
    for night in range(1,91):
        ids = [0,2]+[1]*6
        rng.shuffle(ids)
        shows = [Show(schedules[i],rng.randrange(2),rng.choice((12,60)),rng.choice((1,3,9)))
                 for i in ids]
        beliefs = {m:[d.estimate() for d in pair] for m,pair in strategies.items()}
        actions = {m:plan(shows,'recent',p) for m,p in beliefs.items()}
        rates = threshold(world,night)
        states = [int(rng.randrange(600)<rates[s.signal]) for s in shows]
        for m, decisions in actions.items():
            row = [0]*5
            feedback = [[],[]]
            for i,s,(action,keys,_),state in zip(ids,shows,decisions,states):
                check, pause = action=='check',action=='pause'
                if check:
                    keys = s.schedule.options[state]
                if not pause:
                    feedback[s.signal].append(state)
                wrong = not pause and not valid(jobs[i],keys,state)
                row[0] += check*s.price + pause*PAUSE + wrong*s.loss
                row[1] += wrong
                row[2] += pause
                row[3] += check
                row[4] += not (wrong or pause)
            if row[3]>LIMIT or sum(row[j] for j in (1,2,4))!=8:
                raise RuntimeError('accounting')
            logs[m]['nights'].append(row)
            for signal,d in enumerate(strategies[m]):
                if d.observe(feedback[signal]):
                    logs[m]['updates'][signal].append(night)
            if trace is not None:
                trace.write(json.dumps(dict(world=world,night=night,mode=m,
                    ids=ids,shows=[[s.signal,s.loss,s.price] for s in shows],
                    p=list(map(str,beliefs[m])),plans=decisions,hidden=states,feedback=feedback,
                    scores=[str(d.score) for d in strategies[m]],
                    active=[len(d.history)-d.start for d in strategies[m]],result=row),
                    default=str)+'\n')
    return logs


def summarize(logs):
    output = {}
    for first,last in PERIODS:
        n = (last-first+1)*8
        rows = {m:[[sum(col) for col in zip(*run[m]['nights'][first-1:last])]
                   for run in logs] for m in MODES}
        output[f'{first}-{last}'] = dict(
            totals={m:list(map(sum,zip(*rows[m]))) for m in MODES},
            confirmed_minus={m:interval([(a[0]-b[0])/n for a,b in zip(rows['confirmed'],rows[m])])
                             for m in MODES[:-1]})
    for m in MODES[2:]:
        events = [run[m]['updates'] for run in logs]
        stats = dict(any90=sum(any(pair) for pair in events),
                     any31_40=sum(any(31<=t<=40 for group in pair for t in group) for pair in events))
        for s in range(2):
            delays = [min(t-30 for t in pair[s] if t>30) for pair in events if any(t>30 for t in pair[s])]
            stats[s] = dict(missed=len(logs)-len(delays),median=median(delays) if delays else None)
        output[m] = stats
    return output


def main(out):
    out.mkdir(parents=True,exist_ok=False)
    jobs = tasks()
    schedules = list(map(prepare,jobs))
    summary = {}
    with (out/'trace.jsonl').open('x') as trace:
        for world in WORLDS:
            logs = [trial(seed,world,jobs,schedules,trace if seed==32016 else None)
                    for seed in range(32016,32116)]
            summary[world] = summarize(logs)
            (out/(world+'.json')).write_text(json.dumps(logs))
    (out/'results.json').write_text(json.dumps(summary,indent=2)+'\n')


if __name__ == '__main__':
    main(Path(sys.argv[1]))
