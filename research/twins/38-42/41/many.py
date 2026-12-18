import wild,world,run,json,statistics as st
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
def batch(seed):
 x=world.worlds(seed)['a'][0]
 out=[]
 for k,t,y,d in sources[seed]:
    base=wild.Agent()
    rec={};ever=set()
    acts=[[],[]];ticks=0;counter=0
    # shared purchased receipts, recomputed only where queried
    for i,(a,b) in enumerate(zip(x,y)):
        p,q=base.act(a)
        assert p==int(d['base'][0][i]) and q==int(d['base'][1][i])
        r=None
        if q:
            r=list(run.tape(x[max(i-32,0):i+1],y[max(i-32,0):i+1]))[-1]
        best=[13,13];choice=[p,p]
        for m,h in rec.items():
            counter+=1
            z=(a&m).bit_count()%2
            if len(h)==16:
                n=sum(h);s=max(n,16-n)
                for j in range(2):
                    if j==1 and m in ever:continue
                    if s>best[j]:choice[j]=z^int(n<8);best[j]=s
            h.append(int(b==z))
            if len(h)>16:h.pop(0)
        for j in range(2):acts[j].append(str(choice[j]))
        base.learn(b,r)
        for (m,f),(v,_) in base.live.items():
            if v>=5:ever.add(m)
        if r:rec.setdefault(r[0],[])
    out.append([seed,k,t,counter,len(rec),*[''.join(z) for z in acts]])
 return out
if __name__=='__main__':
 import return41
 sources=defaultdict(list)
 for seed,k,t,e,y,d in map(json.loads,open('many-source.jsonl')):
    sources[seed].append([k,t,list(map(int,y)),d])
 with ProcessPoolExecutor(5) as pool,open('many.jsonl','x') as f:
    rows=list(pool.map(batch,range(412000,412256)))
    for group in rows:
        for row in group:f.write(json.dumps(row)+'\n')
 for j,k in enumerate([a[0] for a in sources[412000]]):
    out=[]
    for group in rows:
        seed,name,t,c,n,p,q=group[j]
        name2,t2,y,d=sources[seed][j];assert (name,t)==(k,t2) and name==name2
        z=list(map(str,y));b=d['both'][0]
        out.append([c,n,*[sum(a==v for a,v in zip(s,z)) for s in (d['base'][0],b,p,q)],sum(a==v!=u for a,v,u in zip(p,z,b)),sum(u==v!=a for a,v,u in zip(p,z,b))])
    print(k,[round(st.mean(v),3) for v in zip(*out)])
