"""Post-hoc timing controls; no change to frozen primary trial."""
from functools import lru_cache
from pathlib import Path
import json
import random
import sys

from replay_loop import JOB, SCHEDULE, opening, run, valid
from planner import observe, probability, predict, ERROR, PRICE, PAUSE


@lru_cache(maxsize=300000)
def unrounded(b, depth):
    # At first probe there are 16 remaining slots and only seven nights in scope.
    if depth==0:
        return 0, float('inf')
    p = probability(b)
    wait = PAUSE + min(unrounded(predict(b),depth-1))
    examine = PRICE
    if ERROR*min(p,1-p)<PAUSE:
        examine = ERROR*min(p,1-p)
    for state,weight in enumerate((1-p,p)):
        examine += weight*min(unrounded(predict(observe(b,state)),depth-1))
    return wait,examine


def first_check():
    b = opening()
    for n in range(1,91):
        wait,check = unrounded(b,7)
        if check<wait:
            return n
        b = predict(b)


def fixed(rows,calendar):
    b = opening()
    totals = [0]*5
    for (state,_),symbol in zip(rows,calendar,strict=True):
        p = probability(b)
        if symbol=='C':
            totals[0]+=PRICE
            totals[3]+=1
        elif ERROR*min(p,1-p)>=PAUSE:
            totals[0]+=PAUSE
            totals[2]+=1
            b = predict(b)
            continue
        elif valid(JOB,SCHEDULE.options[int(p>.5)],state):
            totals[4]+=1
        else:
            totals[0]+=ERROR
            totals[1]+=1
        b = predict(observe(b,state))
    return totals


def main(out):
    out.mkdir(parents=True,exist_ok=False)
    result = {'unrounded':first_check()}
    for key,lo,hi in [('early',3,12),('original',17,41),('late',60,75),('never',97,97)]:
        data = []
        for seed in range(62016,62216):
            rng = random.Random(seed)
            change = rng.randint(lo,hi)
            rows = [(int(rng.randrange(100)<(50 if n<change else 2)),None) for n in range(1,97)]
            counts,calendar = run('look',rows,'silent')
            data.append(dict(seed=seed,change=change,rows=rows,calendar=calendar,look=counts,
                             periodic=run('periodic',rows,'silent')[0]))
        for i,d in enumerate(data):
            d['matched'] = fixed(d['rows'],data[i-1]['calendar'])
        result[key] = {m:list(map(sum,zip(*(d[m] for d in data)))) for m in ('look','matched','periodic')}
        (out/(key+'.json')).write_text(json.dumps(data))
    (out/'control.json').write_text(json.dumps(result,indent=2)+'\n')


if __name__=='__main__':
    main(Path(sys.argv[1]))
