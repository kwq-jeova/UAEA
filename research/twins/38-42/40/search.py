from random import Random
from itertools import combinations
from concurrent.futures import ProcessPoolExecutor
import json,statistics as st
keys=[(i,) for i in range(16)]+list(combinations(range(16),2))+list(combinations(range(16),3))
def batch(seed):
 r=Random(seed);i,j,k,l=r.sample(range(16),4);s=r.randrange(2)
 x=[r.getrandbits(192) for _ in range(16)]
 noise=sum((r.random()<.1)<<t for t in range(192))
 coin=r.getrandbits(192)
 vals=x+[x[a]^x[b] for a,b in keys[16:136]]+[x[a]^x[b]^x[c] for a,b,c in keys[136:]]
 out={}
 for name,new in zip(['stable','flip','move','pair','triple','iid'],[x[i],~x[i],x[j],x[j]^x[k],x[j]^x[k]^x[l],coin]):
    mask=(1<<96)-1
    y=((x[i]&mask)|(new&~mask))^noise^(-s)
    acts=[[],[],[]];counts=[];sel=0
    for t in range(192):
        n=min(32,t);h=((1<<n)-1)<<(t-n)
        diff=[((z^y)&h).bit_count() for z in vals]
        scores=[abs(n-2*v) for v in diff]
        a=max(range(16),key=scores.__getitem__)
        b=max(range(696),key=scores.__getitem__)
        count=16+int(sel>=16)
        if scores[a]>=scores[sel]:sel=a
        if scores[sel]*2<n:
            count+=120
            p=max(range(136),key=scores.__getitem__)
            if scores[p]>=scores[sel]:sel=p
            if scores[sel]*2<n:count+=560;sel=b
        counts.append(count)
        for arm,w in zip(acts,[a,b,sel]):
            pred=((vals[w]>>t)&1)^int(2*diff[w]>n)
            arm.append(str(int(pred==((y>>t)&1))))
    out[name]=[''.join(a) for a in acts]+[counts]
 return seed,out
if __name__=='__main__':
 with ProcessPoolExecutor(6) as p,open('search.jsonl','x') as f:
    rows=list(p.map(batch,range(404000,404256)))
    for a in rows:f.write(json.dumps(a)+'\n')
 for k in rows[0][1]:
    print(k,[[round(st.mean(a[k][m][t:t+n].count('1')/n for _,a in rows),4) for m in range(3)] for t,n in [(96,16),(160,32),(96,96)]],round(st.mean(sum(a[k][3][96:])/96 for _,a in rows),2))
