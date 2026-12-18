from term import *
from functools import lru_cache
import itertools
MORE=cases+['early','late']
NAMES=['copy','cycle','four','soft','random','force','uncertain','active','recheck']
def seq(seed,w):
    if w not in ('early','late'):
        yield from shifts(seed,w)
        return
    for t,(xs,y) in enumerate(stream(seed,'group')):
        if t>=(9 if w=='early' else 23):y={k:1-v for k,v in y.items()}
        yield xs,y

def tag(i,a):return (-1,i%4,i)[a]

@lru_cache(maxsize=40000)
def probs(history,ids):
    values=[]
    for a in range(3):
        d={}
        for i,b in history:
            k=tag(i,a)
            if k in d and d[k]!=b:break
            d[k]=b
        else:values.append((2.**(-len(d)),[d.get(tag(i,a),.5) for i in ids]))
    if not values:raise ValueError('contradiction')
    total=sum(w for w,_ in values)
    return tuple(sum(w*z[j] for w,z in values)/total for j in range(len(ids)))
def risk(p):return sum(min(t,1-t) for t in p)
@lru_cache(maxsize=24000)
def quotes(history,ids):
    p=probs(history,ids)
    r=risk(p)
    return {i:(round(r-sum(weight*risk(probs(history+((i,b),),ids)) for b,weight in enumerate((1-q,q)) if weight),10),round(min(q,1-q),10)) for i,q in zip(ids,p)}
class Exact:
    def __init__(self,k):
        self.k=k
        self.hist=()
        self.known=set()
    def action(self,xs,opportunity):
        ids=tuple(sorted(i for i,_,_ in xs))
        p=probs(self.hist,ids)
        pred={i:y^int(p[ids.index(i)]>.5000001) for i,_,y in xs}
        if not opportunity:return pred,None
        new=bool(self.known and set(ids)-self.known)
        self.known.update(ids)
        if self.k=='random':return pred,xs[0]
        val=quotes(self.hist,ids)
        x=max(xs,key=lambda x:val[x[0]][int(self.k=='uncertain')])
        if self.k=='force' or val[x[0]][0]*4>=3:return pred,x
        if self.k=='recheck' and new:
            return pred,next((u for u in xs if u[0] in dict(self.hist)),x)
        return pred,None
    def update(self,x,target):
        q=(x[0],target^x[2])
        if x[0] in dict(self.hist) and dict(self.hist)[x[0]]!=q[1]:self.hist=()
        self.hist=tuple(sorted(set(self.hist+(q,))))
def replay(seed,w,writer):
    ps=[Policy('copy'),Policy('cycle'),Policy('cycle'),Term('soft')]+[Exact(k) for k in NAMES[4:]]
    rows=[]
    for t,(xs,truth) in enumerate(seq(seed,w)):
        row=[]
        for j,p in enumerate(ps):
            if j>=4:pred,q=p.action(xs,t%4==0)
            else:
                pred={x[0]:x[2]^p.bit(x) for x in xs}
                q=p.ask(xs) if t%4==0 and (j!=2 or t<16) else None
            if q:p.update(q,truth[q[0]])
            row.append([sum(pred[k]!=v for k,v in truth.items()),q[0] if q else -1])
        rows.append(row)
    writer.write(json.dumps([seed,w,rows],separators=(',',':'))+'\n')
if __name__=='__main__':
    with open('exact.jsonl','x') as fp:
        for seed in range(312000,312512):
            for w in MORE:replay(seed,w,fp)
    Path('exact-results.json').write_text(json.dumps(summarize('exact.jsonl',NAMES,MORE,312000),indent=1))
