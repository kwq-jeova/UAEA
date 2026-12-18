from itertools import combinations
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import json,statistics as st,random,alt,world
unit=[1<<i for i in range(16)]
def order(m):return (m.bit_count(),m)
all5=sorted([sum(c) for k in range(1,6) for c in combinations(unit,k)],key=order)
simple=all5[:136]
def pred(h,x):return ((h[0]&x).bit_count()&1)^h[1]
def train(data,masks):
    m=len(data)
    def fit(k):
        d=sum(((x&k).bit_count()&1)^y for x,y in data)
        return (min(d,m-d),k.bit_count(),k,int(d*2>m))
    return min(map(fit,masks))[2:]
def expand(new):
    return sorted({k^u for k in new for u in [0]+unit if k^u},key=order)
def derive(old,bridge,seed):
    new=alt.discover(list(bridge))
    assert 1<=len(new)<=8 and all(0<k<65536 for k in new)
    pool=expand(new)
    mix=[y for x,y in old];random.Random(seed).shuffle(mix)
    shuf=[(x,y) for (x,_),y in zip(old,mix)]
    h=train(old[:20],pool)
    ok=sum(pred(h,x)==y for x,y in old[20:])>=10
    orig=train(old,simple)
    return dict(empty=(0,0),old=orig,bridge=train(bridge,new),revisit=train(old,pool),shuffle=train(shuf,pool),brute=train(old,all5),gate=h if ok else orig),ok,new
def batch(seed):
    d=world.worlds(seed);a,b=world.pair()
    assert d[a][:2]==d[b][:2]
    rows=[];cache={}
    for name,(old,bridge,future) in d.items():
        assert (len(old),len(bridge),len(future))==(32,96,64)
        key=tuple(old+bridge)
        if key not in cache:cache[key]=derive(old,bridge,seed)
        rules,ok,new=cache[key]
        seen={x for x,y in old+bridge}
        future=[(x,y) for x,y in future if x not in seen]
        assert future
        rows.append([seed,name,ok,new,rules,''.join(str(y) for x,y in future),{k:''.join(str(pred(h,x)) for x,y in future) for k,h in rules.items()}])
    return rows
def show(rows):
 for name in dict.fromkeys(r[1] for r in rows):
    rs=[r for r in rows if r[1]==name]
    print(name,len(rs),sum(r[2] for r in rs),sum(len(r[5]) for r in rs))
    for k in rs[0][6]:
        score=lambda r,k:sum(a==b for a,b in zip(r[5],r[6][k]))/len(r[5])
        vals=[score(r,k) for r in rs];d=[v-score(r,'old') for v,r in zip(vals,rs)]
        print(k,sum(r[5][0]==r[6][k][0] for r in rs),round(st.mean(vals),5),round(st.mean(d),5),round(1.96*st.stdev(d)/len(rs)**.5,5))
if __name__=='__main__':
 with ProcessPoolExecutor(5) as pool,open('raw.jsonl','x') as f:
    rows=[]
    for batchrows in pool.map(batch,range(420000,420256)):
        rows.extend(batchrows)
        for row in batchrows:f.write(json.dumps(row)+'\n')
 show(rows)
