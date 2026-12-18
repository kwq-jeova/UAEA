"""Apply 45's alarm directly to 44's recorded end state. No new model calls."""
import sys, json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'twins-44-local'))
from protocol import pretrain,plan,read,root,question,learn,features
from score import check
from copy import deepcopy

def replay(anchor=False):
    a=pretrain()
    cases=plan()['runs']
    assert cases==read(root/'plan.json')['runs']
    for i,r in enumerate(cases):
        z=read(root/f'pair-{i:02}.json')
        lab=z['sel']['live']
        ctx=question(r,lab)[1]
        learn(a,ctx,z['replies'][lab]['raw'],check(ctx))
    for n in (0,1,2,60):
        agent=deepcopy(a[1])
        pending=flip=False
        previous=None
        raw=mistakes=checks=0
        hist=[]
        for i in range(60):
            r=cases[i%12]
            ctx=question(r,r['target'])[1]
            opts,x=features(ctx)
            y=opts.index(check(ctx))
            if i<n:
                x=[tuple(list(row[:2])+[j==1-y]+list(row[3:])) for j,row in enumerate(x)]
            guess=agent.choose(x,y) # perfect adviser in 44's original stress test
            raw+=guess!=y
            basis=previous.choose(x,y) if anchor and flip else guess
            pred=(basis^flip) if basis<2 else basis
            final=y if pending else pred
            checks+=pending
            mistakes+=final!=y
            hist.append('?' if pending else '-' if final!=y else '.')
            if pending and pred!=y:
                flip=not flip
                previous=deepcopy(agent)
            pending=((basis if flip else guess)^flip)!=y
            agent.observe(x,y,y)
        if n==60:assert raw==12
        yield dict(reversed_steps=n,original_errors=raw,paid_checks=checks,errors=mistakes,timeline=''.join(hist))
if __name__=='__main__':print(json.dumps(list(replay("--anchor" in sys.argv)),indent=1))
