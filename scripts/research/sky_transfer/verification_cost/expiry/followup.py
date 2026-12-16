"""Same public tasks, forward scoring and pricing. New seeds and mixed estimator."""
import json
import random
from pathlib import Path
import sys

from mixture import Mixture
from replay import Detector, WORLDS, tasks, prepare, threshold, Show, plan, valid, PAUSE, LIMIT, interval

FACTORIES = dict(full=lambda: Detector(0), recent=lambda: Detector(0,32),
                 short=lambda: Detector(0,8), confirmed=Detector, mixed=Mixture)


def trial(seed, world, jobs, schedules, trace=None):
    rng = random.Random(seed)
    strategies = {m:[factory(),factory()] for m,factory in FACTORIES.items()}
    totals = {m:[0]*5 for m in strategies}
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
            feedback = [[],[]]
            if sum(a[0]=='check' for a in decisions)>LIMIT:
                raise RuntimeError('quota')
            for i,s,(action,keys,_),state in zip(ids,shows,decisions,states):
                check, pause = action=='check',action=='pause'
                if check:
                    keys = s.schedule.options[state]
                if not pause:
                    feedback[s.signal].append(state)
                if night<=30:
                    continue
                wrong = not pause and not valid(jobs[i],keys,state)
                row = totals[m]
                row[0] += check*s.price + pause*PAUSE + wrong*s.loss
                row[1] += wrong
                row[2] += pause
                row[3] += check
                row[4] += not (wrong or pause)
            if trace is not None and m=='mixed':
                trace.write(json.dumps(dict(world=world,night=night,
                    weights=[d.weights for d in strategies[m]],p=beliefs[m],feedback=feedback,
                    ids=ids,shows=[[s.signal,s.loss,s.price] for s in shows],
                    decisions=decisions,states=states),default=str)+'\n')
            for d,results in zip(strategies[m],feedback):
                d.observe(results)
    return totals


def main(out):
    jobs = tasks()
    schedules = list(map(prepare,jobs))
    out.mkdir(parents=True,exist_ok=False)
    summary = {}
    with (out/'trace.jsonl').open('x') as trace:
        for world in WORLDS:
            logs = [trial(seed,world,jobs,schedules,trace if seed==42016 else None)
                    for seed in range(42016,42116)]
            summary[world] = dict(
                totals={m:list(map(sum,zip(*(r[m] for r in logs)))) for m in FACTORIES},
                mixed_minus={m:interval([(r['mixed'][0]-r[m][0])/480 for r in logs])
                             for m in FACTORIES if m!='mixed'})
            (out/(world+'.json')).write_text(json.dumps(logs))
    (out/'followup.json').write_text(json.dumps(summary,indent=2)+'\n')


if __name__ == '__main__':
    main(Path(sys.argv[1]))
