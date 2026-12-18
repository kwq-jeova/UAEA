import json,statistics as st
from follow import policy
def rows(p):return [json.loads(l) for l in open(p)]
for path in ('choose.jsonl','follow.jsonl'):
 d={(r[0],r[1]):r for r in rows(path)}
 for seed in {s for s,k in d}:
    a=d[seed,'a'];b=d[seed,'b']
    assert a[2:5]==b[2:5] and a[7:]==b[7:]
    if path.startswith('follow'):
        assert a[5][:3]==b[5][:3]
        for j in (a,b):
            old,p,c,y=[list(map(int,z)) for z in j[5]]
            pa=policy(old,p,y)
            for i in range(8):
                pb=policy(old,p,y[:i]+[1-x for x in y[i:]])
                assert all(u[:i+1]==v[:i+1] for u,v in zip(pa,pb))
for k in 'abcf':
 vals=[]
 for r in rows('follow.jsonl'):
    if r[1]!=k:continue
    old,p,c,y=[list(map(int,z)) for z in r[5]]
    pa=policy(old,p,y)
    hits=[sum(v==w for v,w in zip(u[1:],y[1:])) for u in pa]
    vals.append([*(v/7 for v in hits),int(hits[2]>hits[1]),int(hits[2]<hits[1]),int(r[2]==r[4]),int(p[0]==y[0])])
 print(k,[round(st.mean(l),5) if i<7 else sum(l) for i,l in enumerate(zip(*vals))])
