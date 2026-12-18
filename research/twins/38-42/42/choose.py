from trial import *
from random import Random
def batch2(seed):
 w=world.worlds(seed)
 pool=[world.worlds(seed*20+j)['a'] for j in range(16)]
 rng=Random(seed);pos=rng.randrange(16);pick=rng.randrange(16)
 old=[x[0] for x in pool];fut=[x[2] for x in pool]
 new=train(w['a'][1],all5[:2516])[0]
 masks=expand([new]);out=[]
 for scenario in ['a','b','f','null']:
    if scenario=='null':old[pos],_,fut[pos]=pool[pos]
    else:old[pos],_,fut[pos]=w[scenario]
    seen=set(x for x,y in w['a'][1])
    for file in old:seen.update(x for x,y in file)
    rows=[]
    for i,h in enumerate(old):
        a=train(h,simple);b=train(h,masks);c=train(h[:16],masks)
        hits=lambda r,data:sum(pred(r,x)==y for x,y in data)
        t=[]
        for x,y in fut[i]:
            if x not in seen:t.append((x,y));seen.add(x)
            if len(t)==8:break
        assert len(t)==8
        rows.append([hits(c,h[:16]),hits(c,h[16:]),hits(b,t)-hits(a,t),hits(c,t)-hits(a,t)])
    best=max(range(16),key=lambda i:rows[i][0])
    opened=int(rows[best][0]>=15);used=opened*int(rows[best][1]>=12)
    out.append([seed,scenario,pos,pick,best,rows,[rows[pick][2]-1,rows[best][2]-1,used*rows[best][3]-opened,sum(a[2]-1 for a in rows),rows[pos][2]-1],opened,used])
 return out
if __name__=='__main__':
 with ProcessPoolExecutor(5) as p,open('choose.jsonl','x') as f:
    rows=[]
    for a in p.map(batch2,range(421000,421256)):
        rows.extend(a)
        for r in a:f.write(json.dumps(r)+'\n')
 for k in ['a','b','f','null']:
    v=[r for r in rows if r[1]==k]
    print(k,'hit,opened,used,used_hit',sum(r[2]==r[4] for r in v),sum(r[7] for r in v),sum(r[8] for r in v),sum(r[8] and r[2]==r[4] for r in v),'net',[round(st.mean(l),3) for l in zip(*(r[6] for r in v))])
