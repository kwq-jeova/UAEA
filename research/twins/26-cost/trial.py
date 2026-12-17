import sys,random,json,math
from pathlib import Path
root=Path(__file__).resolve().parent
import os
sys.path.insert(0,os.environ.get('RECALL_DIR',str(root.parent/'24-recall')))
import contrast as c
worlds=['stay','bad','once','swap','back','lost','decoy','storm']
arms=['one','legacy','alarm','twice','sum','belief']
def setting(w,n):
    if n<0:return 0
    if w=='decoy':return 'decoy'
    if w=='storm':return 2 if n<2 else 1
    if w=='lost' or (w=='bad' and not n):return 2
    return int(w=='swap' or (w=='back' and n<8) or (w=='once' and not n))
def outcomes(s,m,champ,w,n,t):
    kind=setting(w,n)
    data=list(c.stream(s*1000+t,kind,m))
    return [c.cost(g,data,champ) for g in (champ,17)]
def control(mode,s,past):
    limit=sorted(past[0])[60]
    mu=sum(past[0])/64
    std=(sum((x-mu)**2 for x in past[0])/64)**.5
    prior=.02
    h=[v[-4:] for v in past]
    rng=random.Random(s+74019)
    a=0;z=0
    while True:
        if mode=='legacy':
            p,i=rng.random(),int(rng.random()*2)
            a=i if p<.1 else int(sum(h[1])<sum(h[0]))
        y=yield a
        h[a]=(h[a]+[y])[-4:]
        if mode in ('alarm','twice'):
            z=(z+1) if y>limit else 0
            if z>=(1 if mode=='alarm' else 2):a=1-a;z=0
        if mode=='sum':
            z=max(0,z+(y-mu)/std-1)
            if z>=4:a=1-a;z=0
        if mode=='belief':
            # Empirical likelihood from within 24 cost units, both directions.
            l=[1+sum(abs(v-y)<=24 for v in past[j^a]) for j in range(2)]
            posterior=prior*l[1]/((1-prior)*l[0]+prior*l[1])
            prior=.02+.96*posterior
            a=int(prior>.5)
def tape(s,m,champ):
    start=random.Random(s+21).randrange(24,40)
    cache={}
    for w in worlds:
        data=[]
        for t in range(96):
            k=t,setting(w,t-start)
            if k not in cache:cache[k]=outcomes(s,m,champ,w,t-start,t)
            data.append(cache[k])
        yield w,start,data
def training(m):
    order,old,_=c.prepare(m)
    return order[0],[old[order[0]],old[17]]
def metric(z):
    return [sum(v[j] for v in z) for j in range(len(z[0]))]
def run(s,m,prep):
    champ,past=prep
    for w,start,data in tape(s,m,champ):
        for mode in arms:
            ctrl=control(mode,s,past)
            a=next(ctrl);log=[]
            for v in data:
                loss,_,err,tests,buys=v[a]
                log.append([a,loss,err,tests,buys])
                a=ctrl.send(loss)
            z=log[start:start+32]
            yield [m,s,w,mode,start,[metric(x) for x in (log[:start],z,z[1:8],z[16:])],''.join(str(v[0]) for v in log)]
if __name__=='__main__':
    i=int(sys.argv[1])
    with open(f'batch{i}.jsonl','x') as f:
        for m in (0,1):
            prep=training(m)
            for s in range(260000+i,260512,6):
                for row in run(s,m,prep):print(json.dumps(row,separators=(',',':')),file=f)
