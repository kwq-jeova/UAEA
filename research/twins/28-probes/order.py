"""Supplement only. Over all orderings, average marginal losses by prefix set."""
from learn import *
from math import comb
from functools import lru_cache
from statistics import mean
def run():
    seq=patterns('scores.json')
    n=len(seq)
    assert n==12
    raw=json.load(open('learning.json'))
    @lru_cache(None)
    def calc(key,e):
        c=prior()
        c.update(key)
        i=choose(c,e[0])
        tie=risk(c,e[0],1)==risk(c,e[0],2)
        q=[float((predict(c,e[0],u,e[u])-e[3])**2) for u in (1,2)]
        return q+[q[i-1],float((prob(c,{0:e[0]})[1]-e[3])**2),mean(q),int(tie),int(i==2)]
    out=[0.]*7
    for subset in range((1<<n)-1):
        key=tuple(sorted(e for j,e in enumerate(seq) if subset>>j&1))
        weight=1/(n*comb(n,len(key))*(n-len(key)))
        for j,e in enumerate(seq):
            if subset>>j&1:continue
            for k,v in enumerate(calc(key,e)):out[k]+=weight*v
    observed=[calc(tuple(sorted(seq[:j])),e) for j,e in enumerate(seq)]
    for r,s in zip(raw,observed):
        assert max(abs(x-y) for x,y in zip(r['loss'],s))<1e-12
    obs=list(map(mean,zip(*observed)))
    print('order',obs,'all-order',out)
    obj=dict(fixed=obs,all_orders=out,switched=sum(x['query']!=y['query'] for x,y in zip(raw,raw[1:])))
    Path('order.json').write_text(json.dumps(obj,indent=1))
if __name__=='__main__':run()
