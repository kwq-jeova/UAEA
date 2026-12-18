from random import Random
from math import exp,log
from pathlib import Path
import json,sys,statistics,importlib,time
from concurrent.futures import ProcessPoolExecutor
class Last:
 def __init__(self,seed):self.r=Random(seed);self.a=True
 def act(self):return self.a or self.r.random()<.14
 def observe(self,y):
    if y is not None:self.a=bool(y)
class Period:
 def __init__(self,seed,k=48):
    self.i=0; self.r=Random(seed)
    self.bank=[[p,0 if p==1 else -log(47),{}] for p in range(1,k+1)]
 def act(self):
    m=max(x[1] for x in self.bank)
    self.pred=[]
    for p,w,t in self.bank:
        s,n=t.get(self.i%p,(1,2));self.pred.append(s/n)
    return self.r.random()<.08 or sum(exp(a[1]-m)*(4*v-1) for a,v in zip(self.bank,self.pred))>0
 def observe(self,y):
    if y is not None:
        for a,v in zip(self.bank,self.pred):
            p,w,t=a;a[1]+=log(v if y else 1-v)
            s,n=t.get(self.i%p,(1,2));t[self.i%p]=(s+y,n+1)
    self.i+=1
def new(k,seed):
 if k=='last':return Last(seed)
 if k=='flat':return Period(seed,1)
 if k=='period':return Period(seed)
 return importlib.import_module(k).Agent(seed)
def play(k,z,seed):
 a=None if k in ('all','none') else new(k,seed)
 mask=0
 for i in range(len(z)):
    buy=(k=='all') if a is None else a.act()
    assert type(buy) in (bool,int) and buy in (0,1)
    if buy:mask|=1<<i
    if a is not None:a.observe(z[i] if buy else None)
 return hex(mask)
def val(mask,z):
 m=int(mask,16)
 assert 0<=m<1<<len(z)
 n=len(z)//2
 x=[(4*y-1)*((m>>i)&1) for i,y in enumerate(z)]
 return [sum(x),sum(x[:n]),sum(x[n:]),m.bit_count()]
def batch(j):
 from worlds import worlds
 items=[]
 for label,v in worlds(350000+j,448).items():
    assert len(v)==448 and set(v)<={0,1}
    u=list(v[:224]);w=list(v[224:])
    r=Random(700000+j);r.shuffle(u);r.shuffle(w)
    for mix,z in enumerate([v,u+w]):
        masks={}
        for k in ['last','flat','period','all','none','synapse','latent','compression']:
            masks[k]=play(k,z,850000+j)
        items.append([j,label,mix,''.join(map(str,z)),masks])
 return items
def summary(rows):
 out=[]
 for l in sorted(set(x[1] for x in rows)):
    for sh in [0,1]:
        a=[{k:val(m,list(map(int,z))) for k,m in masks.items()} for j,b,s,z,masks in rows if b==l and s==sh]
        assert len(a)==128
        stats={}
        for k in a[0]:
            stats[k]=[round(statistics.mean(x[k][t] for x in a),2) for t in range(4)]+[sum(x[k][0]>x['last'][0] for x in a),sum(x[k][0]<x['last'][0] for x in a)]
        print(l,sh,{k:v[0] for k,v in stats.items()},flush=True)
        out.append([l,sh,stats])
 return out
if __name__=='__main__':
 with ProcessPoolExecutor(6) as pool,open('rows.jsonl','x') as f:
    for j,items in enumerate(pool.map(batch,range(128))):
        for x in items:f.write(json.dumps(x)+'\n')
        if j%16==0:print(j,flush=True)
 with open('scores.json','x') as f:json.dump(summary([json.loads(s) for s in open('rows.jsonl')]),f,indent=1)
