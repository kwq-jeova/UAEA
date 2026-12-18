from scarce import Budget
from alarm import events,worlds,random
import json,statistics,math
from pathlib import Path
names=['random','rank','first','both','timing','ten','simple10','simple12','shuffle']
class Agent(Budget):
    def __init__(self,k):
        self.name=k
        super().__init__(dict(first='rank',ten='timing',shuffle='both').get(k,k))
    def ask(self,t,pair,slot):
        n=10 if self.name in ('ten','simple10') else 12
        if (t-1)*n//96!=t*n//96:self.ready=True
        last=(t+1)*n//96!=t*n//96
        j=max(range(2),key=lambda i:self.rate(pair[i]))
        if self.name=='first':slot=True
        if self.name.startswith('simple'):slot=self.rate(pair[j])>.5 or last
        if self.k in ('timing','both'):
            m=statistics.fmean(max(self.rate(c) for c in pp) for pp in self.pre) if self.pre else .5
            slot=self.rate(pair[j])+1e-10>=m or last
        self.pre=(self.pre+[pair])[-16:]
        if not self.ready or not slot:return -1
        self.ready=False
        if self.k=='random':return 0
        if self.k=='both' and self.cool:return min(range(2),key=lambda i:self.last[pair[i]])
        return j
def trial(seed):
    rng=random.Random(seed+77544)
    agents={w:[Agent(k) for k in names] for w in worlds}
    for t,pair,slot,truth in events(seed):
        placebo=rng.sample(range(4),2)
        out=[]
        for w in worlds:
            y=truth[w]
            ps=agents[w]
            picks=[a.ask(t,placebo if a.name=='shuffle' else pair,slot) for a in ps]
            for a,j in zip(ps,picks):
                if j>=0:a.seen(t,(placebo if a.name=='shuffle' else pair)[j],y[j])
            out.append([y,picks])
        yield [seed,t,pair,slot,out,placebo]
def score():
    db={}
    for i,line in enumerate(open('ten.jsonl')):
        seed,t,pair,slot,out,fake=json.loads(line)
        assert seed==323000+i//96 and t==i%96
        for w,(y,picks) in zip(worlds,out,strict=True):
            if w=='switch' and t<48:assert [y,picks]==out[0]
            for k,j in zip(names,picks,strict=True):
                assert j in (-1,0,1)
                z=db.setdefault((w,k,seed),[0,0])
                z[0]+=4*(sum(y)-(y[j] if j>=0 else 0))
                z[1]+=j>=0
    assert i==49151
    scores={}
    for w in worlds:
        r={}
        for k in names:
            n=10 if k in ('ten','simple10') else 12
            es,ns=zip(*(db[w,k,s] for s in range(323000,323512)))
            assert set(ns)=={n}
            mean=statistics.mean(es)
            z=r[k]=dict(wrong=mean,asks=n,cost=mean+1.5*n,vs={})
            for b in ['random','rank','first','timing','simple10','simple12','shuffle']:
                ds=[e-db[w,b,s][0] for s,e in enumerate(es,323000)]
                z['vs'][b]=[statistics.mean(ds),1.96*statistics.stdev(ds)/math.sqrt(512),sum(d<0 for d in ds),ds.count(0),sum(d>0 for d in ds)]
        scores[w]=r
        print(w,[round(r[k]['wrong'],1) for k in names],r['ten']['vs']['random'])
    Path('ten-results.json').write_text(json.dumps(scores,indent=1))
if __name__=='__main__':
    with open('ten.jsonl','x') as f:
        for seed in range(323000,323512):
            for line in trial(seed):f.write(json.dumps(line,separators=(',',':'))+'\n')
    score()
