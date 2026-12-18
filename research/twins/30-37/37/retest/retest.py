import sys
sys.path.insert(0,'..')
from main import Agent,enc,random,ProcessPoolExecutor,st,json
from pathlib import Path
from learner import P
def marginal(a):
 m=[sum(v)/48 for v in a.L]
 import math
 return .5*(sum(math.prod(m[g] for g in part) for part in P)/len(P)+a.null)
def prob(a,x):
 if a.cache is None:a.compute()
 _,q,v=a.cache
 return [q*.65+(1-q)*sum(u for u,r in zip(v[i],x) if r[i]) for i in range(4)]
def decide(bank,x):
 probs=[(w,prob(a,x)) for w,a in bank]
 return [int(sum(w*p[i] for w,p in probs)>.5) for i in range(4)]
def update(bank,x,i,y):
 z=[]
 for w,a in bank:
    old=marginal(a);a.update(x,i,y)
    z.append((w*marginal(a)/old,a))
 total=sum(w for w,a in z)
 return [(w/total,a) for w,a in z]
def batch(j):
 r=random.Random(375000+j)
 rows=[tuple(int(r.random()<.65) for _ in range(4)) for t in range(432)]
 times={t+r.randrange(4):r.randrange(4) for t in range(0,384,4)}
 lag=r.sample(range(3,44),4);p=r.sample(range(4),4)
 noise=[[int(r.random()<.10) for _ in range(4)] for t in range(384)]
 rand=[[int(r.random()<.65) for _ in range(4)] for t in range(384)]
 flip=r.randrange(140,204)
 two=[lag[k%2] for k in p]
 out=[]
 for name in ['shared','two','split','noise','shift','iid']:
    bank=[(1.,Agent())];view=Agent();buf=[];records=[]
    for t in range(384):
        x=rows[t+48:t:-1]
        pred=[decide([(1.,bank[0][1])],x),decide([(1.,view)],x),decide(bank,x)]
        d={'shared':[lag[0]]*4,'two':two,'split':lag,'noise':two,'shift':lag if t>=flip else [lag[0]]*4,'iid':lag}[name]
        y=rand[t] if name=='iid' else [x[d[i]][i]^(noise[t][i] if name=='noise' else 0) for i in range(4)]
        records.append(''.join(map(enc,pred+[y])))
        if t in times:
            i=times[t]
            bank=update(bank,x,i,y[i]);buf.append((x,i,y[i]))
            if len(buf)%8==0:bank=[(.9*w,a) for w,a in bank]+[(.1,Agent())]
            view=Agent()
            for visit in buf[-24:]:view.update(*visit)
    out.append([j,name,flip,times,records])
 return out
def show(rows):
 for k in sorted(set(x[1] for x in rows)):
    a=[x[-1] for x in rows if x[1]==k]
    v=[[[4-(int(s[i],16)^int(s[3],16)).bit_count() for s in r] for r in a] for i in range(3)]
    print(k,[[round(st.mean(st.mean(s[h:]) for s in arm),4) for h in [0,-96]] for arm in v],[(sum(sum(x[-96:])>sum(y[-96:]) for x,y in zip(arm,v[0])),sum(sum(x[-96:])<sum(y[-96:]) for x,y in zip(arm,v[0]))) for arm in v[1:]])
if __name__=='__main__':
 with ProcessPoolExecutor(6) as pool,open('raw.json','x') as f:
    rows=sum(pool.map(batch,range(128)),[]);json.dump(rows,f)
 show(rows)
