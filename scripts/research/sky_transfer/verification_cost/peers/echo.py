"""Reversible withholding after a demonstrable miss; never extends the quota."""
from collections import deque
from pathlib import Path
import json
import sys
from experiment_peers import (Borrow,WORLDS,generate,nextslot,interval,JOB,
                              SCHEDULE,valid,PAUSE,PRICE,ERROR,CAP,play)


def follow(history,rows,rule):
    base = Borrow('paced',history,CAP)
    recent = deque((bits for bits,_ in history),maxlen=12)
    held = {}
    marks = ''
    for bits,state in rows:
        recent.append(bits)
        d = base.choose(bits)
        action = d.action
        if action=='direct' and d.top-1 in held:
            action = 'pause'
            if base.spent<CAP and base.spent*6<base.night:
                action = 'check'
                base.spent += 1
            base.pending = bits,action
        if action=='pause':
            base.finish(None)
            marks+='-'
            continue
        keys = SCHEDULE.options[state if action=='check' else d.prediction]
        ok = valid(JOB,keys,state)
        if action=='check' and not ok:
            raise RuntimeError('bad rehearsal')
        base.finish(state)
        for j in list(held):
            held[j] = held[j]+1 if bits[j]==state else 0
            if held[j]==2:
                del held[j]
        if not ok:
            patterns = list(zip(*recent))
            for j,bit in enumerate(bits):
                if bit==d.prediction and (rule=='all' or patterns.count(patterns[j])>1):
                    held[j] = 0
        marks += 'C' if action=='check' else 'D' if ok else 'X'
    x,p,c,s = (marks.count(a) for a in 'X-CD')
    if c!=base.spent or c>CAP:
        raise RuntimeError('quota')
    return dict(actions=marks,totals=[x*ERROR+p*PAUSE+c*PRICE,x,p,c,s])


def sample(seed,world):
    h,rows,_,old,_ = generate(seed,'twins' if world=='reliable_twins' else world)
    if world=='reliable_twins':
        twin = nextslot(seed)
        rows = [(tuple(bits[old] if j==twin else b for j,b in enumerate(bits)),state)
                for bits,state in rows]
    return h,rows


def main(folder):
    folder.mkdir(parents=True,exist_ok=False)
    summary = {}
    for w in (*WORLDS,'reliable_twins'):
        data = []
        for seed in range(82016,82216):
            h,rows = sample(seed,w)
            data.append(dict(base=play('paced',h,rows),
                             all=follow(h,rows,'all'),duplicate=follow(h,rows,'duplicate')))
        summary[w] = dict(totals={m:list(map(sum,zip(*(d[m]['totals'] for d in data))))
                                  for m in data[0]},
                          minus_base={m:interval([(d[m]['totals'][0]-d['base']['totals'][0])/96
                                                   for d in data]) for m in ('all','duplicate')})
        (folder/(w+'.json')).write_text(json.dumps(data))
    (folder/'echo-results.json').write_text(json.dumps(summary,indent=2)+'\n')


if __name__=='__main__':
    main(Path(sys.argv[1]))
