from trial import *
from random import Random
def batch2(seed):
 w=world.worlds(seed)
 pool=[world.worlds(seed*20+j)['a'] for j in range(16)]
 rng=Random(seed);pos=rng.randrange(16);pick=rng.randrange(16)
 old=[x[0] for x in pool];fut=[x[2] for x in pool]
 new=train(w['a'][1],all5[:2516])[0]
 masks=expand([new]);out=[]
 for scenario in ['a','b','c','f','null']:
    if scenario=='null':old[pos],_,fut[pos]=pool[pos]
    else:old[pos],_,fut[pos]=w[scenario]
    seen=set(x for x,y in w['a'][1])
    for file in old:seen.update(x for x,y in file)
    rows=[];traces=[]
    for i,h in enumerate(old):
        a=train(h,simple);b=train(h,masks);c=train(h[:16],masks)
        hits=lambda r,data:sum(pred(r,x)==y for x,y in data)
        t=[]
        for x,y in fut[i]:
            if x not in seen:t.append((x,y));seen.add(x)
            if len(t)==8:break
        assert len(t)==8
        traces.append(["".join(str(pred(rule,x)) for x,y in t) for rule in (a,b,c)]+["".join(str(y) for x,y in t)])
        rows.append([hits(c,h[:16]),hits(c,h[16:]),hits(b,t)-hits(a,t),hits(c,t)-hits(a,t)])
    best=max(range(16),key=lambda i:rows[i][0])
    opened=int(rows[best][0]>=15);used=opened*int(rows[best][1]>=12)
    out.append([seed,scenario,pos,pick,best,traces[best],[rows[pick][2]-1,rows[best][2]-1,used*rows[best][3]-opened,sum(a[2]-1 for a in rows),rows[pos][2]-1],opened,used])
 return out
def policy(old,p,y):
 def orient(u,n):
    return [b ^ int(i>=n and sum(v!=w for v,w in zip(u[:n],y[:n]))>n/2) for i,b in enumerate(u)]
 return [old,p,orient(p,1),orient(p,3),[p[0]]+y[:-1],[p[0]]+[1-t for t in y[:-1]],orient(old,1)]
def show3(rows):
 for k in ['a','b','c','f','null']:
    for gated in [False,True]:
        vals=[]
        for seed,name,pos,pick,best,tr,_,opened,used in rows:
            if name!=k:continue
            old,b,c,y=[list(map(int,z)) for z in tr]
            preds=policy(old,c if gated else b,y)
            hits=[sum(v==w for v,w in zip(u,y)) for u in preds]
            if gated and not used:hits=[hits[0]]*len(hits)
            vals.append([*(v/8 for v in hits),*((v-hits[0]-(opened if gated else 1)) for v in hits[1:4]),int(hits[2]>hits[1]),int(hits[2]<hits[1])])
        print(k,'gate' if gated else 'best',[round(st.mean(l),4) for l in zip(*vals)])
if __name__=='__main__':
 with ProcessPoolExecutor(5) as p,open('follow.jsonl','x') as f:
    rows=[]
    for a in p.map(batch2,range(422000,422256)):
        rows.extend(a)
        for r in a:f.write(json.dumps(r)+'\n')
 show3(rows)
