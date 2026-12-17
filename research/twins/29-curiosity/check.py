import json,statistics as st,collections
from second import modes
z=collections.defaultdict(lambda:collections.defaultdict(lambda:[0]*5))
for i,line in enumerate(open('second.jsonl')):
    seed,t,b,c,v,q,x,out=json.loads(line)
    assert (seed,t,b)==(291000+i//576,64+i//3%192,i%3)
    if b==0:prev=out
    if t<128:assert prev==out
    if b==1:middle=out
    if b==2 and t<192:assert middle==out
    if t<128 and b or t<192 and b==2:continue
    stage=[['train'],['normal'],['stable','lost'],['continued','back','still']][t//64][b]
    for k,(a,e) in zip(modes,out,strict=True):
        assert 0<=e<=12 and a in (0,1)
        if not a:assert e==out[0][1]
        r=z[stage,k][seed]
        for j,w in enumerate([e+a*c,e,a,a*(c==.5),a*(c==2.5)]):r[j]+=w
assert i==147455
data={}
for stage in ('normal','stable','lost','continued','back','still'):
    data[stage]={}
    for k in modes:
        items=z[stage,k]
        assert len(items)==256
        d=data[stage][k]={'stats':[st.mean(h) for h in zip(*items.values())],'zero':sum(h[2]==0 for h in items.values())}
        for base in modes:
            ds=[v[0]-z[stage,base][s][0] for s,v in items.items()]
            d[base]=[st.mean(ds),1.96*st.stdev(ds)/16,sum(x<0 for x in ds),ds.count(0),sum(x>0 for x in ds)]
        if stage in ('lost','back','still','continued'):print(stage,k,*(round(v,2) for v in d['stats'][:3]),d['zero'])
open('checks.json','w').write(json.dumps(data,indent=1))
for s in data:
    print(s,data[s]['limited']['adjust'])
