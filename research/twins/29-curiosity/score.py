from lab import *
from math import sqrt
from statistics import stdev,mean
r=collections.defaultdict(lambda:collections.defaultdict(lambda:[0]*5))
for n,line in enumerate(open('rows.jsonl')):
    seed,t,s,c,(v,q),factor,arms_data=json.loads(line)
    assert (seed,t,s)==(290000+n//256,64+n//2%128,n%2)
    if t<128 and s:
        assert row==[v,q,factor,arms_data]
        continue
    row=[v,q,factor,arms_data]
    group='early' if t<128 else 'steady' if s==0 else 'broken'
    for a,(j,e) in zip(arms,arms_data,strict=True):
        assert -1<=j<32 and 0<=e<=12
        b=int(j>=0)
        z=r[group,a][seed]
        for i,w in enumerate([e+c*b,e,b,b*(c==.5),b*(c==2.5)]):z[i]+=w
assert n==65535
out={}
for stage in ['early','steady','broken']:
    out[stage]={}
    for a in arms:
        series=r[stage,a]
        assert len(series)==256
        stats=[mean(col) for col in zip(*series.values())]
        print(stage,a,*[round(x,2) for x in stats])
        out[stage][a]=dict(stats=stats)
        for baseline in ['skip','random','value','always']:
            diff=[v[0]-r[stage,baseline][k][0] for k,v in series.items()]
            out[stage][a][baseline]=[mean(diff),1.96*stdev(diff)/sqrt(len(diff)),sum(d<0 for d in diff),diff.count(0),sum(d>0 for d in diff)]
Path('scores.json').write_text(json.dumps(out,indent=1))
