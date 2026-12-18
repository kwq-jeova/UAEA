import random,json,statistics
from pathlib import Path
def world(seed,kind):
    rng=random.Random(450000+seed)
    t=rng.randrange(8,32)
    for j in range(64):
        cue=rng.randrange(2)
        flip=[False,j==t,j>=t,t<=j<t+2,rng.random()<.1][kind]
        yield cue,cue^flip

def trial(seed,k,fee,feedback):
    rules=('trust','last','two','probe','all','bayes')
    scores={}
    for rule in rules:
        # pending is one contradiction to the current mapping
        inv=pending=False
        p=.001
        misses=checks=0
        for cue,y in world(seed,k):
            prior=.02+.96*p
            risk=.05+.9*prior
            check=rule=='all' or rule=='probe' and pending or rule=='bayes' and min(risk,1-risk)>fee
            action=y if check else cue^(risk>.5 if rule=='bayes' else inv)
            misses+=action!=y
            checks+=check
            if not check and not feedback:
                p=prior
                continue
            rev=cue!=y
            p=(.95 if rev else .05)*prior/(risk if rev else 1-risk)
            if rule=='last': inv=rev
            if rule in ('two','probe'):
                if pending and rev!=inv: inv=rev
                pending=rev!=inv
        scores[rule]=(misses,checks,misses+fee*checks)
    return scores
def run(fee,feedback):
    vals={}
    for k,name in enumerate(('stable','single','change','brief','noise')):
        rows=[trial(i,k,fee,feedback) for i in range(512)]
        vals[name]={r:[round(statistics.mean(a),4) for a in zip(*(z[r] for z in rows))] for r in rows[0]}
    vals['mean']={r:[round(statistics.mean(a),4) for a in zip(*(z[r] for z in vals.values()))] for r in rows[0]}
    return vals
if __name__=='__main__':
    data={str(f)+'/'+str(b):run(f,b) for f,b in [(.2,True),(.6,True),(.2,False)]}
    print(json.dumps(data,indent=1))
