"""Offline paired experiment. Writes only a new output directory."""
import argparse
import csv
import json
import random
from fractions import Fraction
from pathlib import Path
from statistics import mean

from policy import Experience, Show, prepare, plan, PAUSE, LIMIT

ROOT = Path(__file__).resolve().parent
MODES = ('draft','compatible','cheap','pool','cumulative','recent','known','all')
WORLDS = ('stable','reverse','weak')


def tasks():
    jobs = [r['job'] for r in json.loads((ROOT/'seeds.json').read_text(encoding='utf8'))]
    return jobs + [dict(jobs[1], tol=1)]


def valid(job, keys, state):
    # Independent forward simulation against the recorded calibration.
    r = job['records'][0]
    if len(keys)!=3 or min(keys)<job['earliest'] or max(keys)>3600:
        return False
    if job['distinct'] and len(set(keys))<3:
        return False
    actual = [k+a-b+(2*state if j==0 else 0)
              for j,(k,a,b) in enumerate(zip(keys,r['actual'],r['keys']))]
    return all(abs(x-y)<=job['tol'] for x,y in zip(actual,job['target']))


def rates(world, night):
    if world == 'weak':
        return (30,30)
    return (55,5) if world=='reverse' and night>=30 else (5,55)


def batch(world, seed, jobs, schedules, trace):
    rng = random.Random(seed)
    learners = {m: Experience(m=='pool', None if m=='cumulative' else 32)
                for m in ('pool','recent','cumulative')}
    totals = {(block,m):[0]*5 for block in range(3) for m in MODES}
    for night in range(90):
        rate = rates(world,night)
        ids = list(range(4))*2
        rng.shuffle(ids)
        shows = [Show(schedules[i],rng.randrange(2),rng.choice((12,60)),rng.choice((1,3,9))) for i in ids]
        beliefs = {m:[learner.estimate(s) for s in (0,1)] for m,learner in learners.items()}
        beliefs['known'] = [Fraction(r,100) for r in rate]
        decisions = {m:plan(shows,m,beliefs.get(m)) for m in MODES}
        hidden = [int(rng.randrange(100)<rate[s.signal]) for s in shows]
        for m, actions in decisions.items():
            if m!='all' and sum(a[0]=='check' for a in actions)>LIMIT:
                raise ValueError('quota')
            t = totals[night//30,m]
            for j,(i,s,(action,keys,saving),state) in enumerate(zip(ids,shows,actions,hidden)):
                check = action=='check'
                pause = action=='pause'
                if check:
                    keys = s.schedule.options[state]
                wrong = not pause and not valid(jobs[i],keys,state)
                cost = check*s.price + pause*PAUSE + wrong*s.loss
                t[0]+=cost
                t[1]+=wrong
                t[2]+=pause
                t[3]+=check
                t[4]+=not (wrong or pause)
                if not pause and m in learners:
                    learners[m].learn(s.signal,state)
                if seed==12016 and m=='recent':
                    trace.writerow([world,night+1,j,i,s.signal,s.loss,s.price,
                                    beliefs[m][s.signal],saving,action,state,keys,cost])
    return totals


def interval(values):
    rng = random.Random(440)
    draws = sorted(sum(rng.choices(values,k=len(values)))/len(values) for _ in range(2000))
    return [round(x,4) for x in (mean(values),draws[49],draws[1949])]


def run(out):
    jobs = tasks()
    schedules = list(map(prepare,jobs))
    out.mkdir(parents=True,exist_ok=False)
    summary = {}
    with (out/'trace.csv').open('x',newline='') as f, (out/'scores.csv').open('x',newline='') as g:
        trace, scores = csv.writer(f), csv.writer(g)
        trace.writerow('world night slot task signal loss price p net action hidden final cost'.split())
        scores.writerow('world seed block mode cost wrong pause check success'.split())
        for world in WORLDS:
            runs = []
            for seed in range(12016,12116):
                totals = batch(world,seed,jobs,schedules,trace)
                runs.append(totals)
                for (b,m),row in totals.items():
                    scores.writerow([world,seed,b,m,*row])
            for b in range(3):
                rows = {m:[sum(xs) for xs in zip(*(run[b,m] for run in runs))] for m in MODES}
                diffs = {m:interval([(run[b,'recent'][0]-run[b,m][0])/240 for run in runs])
                         for m in ('cheap','pool','cumulative','known')}
                summary[f'{world}-{b}'] = dict(totals=rows,recent_minus=diffs)
    (out/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('out',type=Path)
    run(parser.parse_args().out)
