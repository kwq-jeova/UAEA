import json,random,statistics as st
from concurrent.futures import ProcessPoolExecutor
from learner import Agent
def enc(r):return format(sum(v<<i for i,v in enumerate(r)),'x')
def batch(j):
 r=random.Random(374000+j)
 rows=[tuple(int(r.random()<.65) for _ in range(4)) for t in range(432)]
 times={t+r.randrange(4):r.randrange(4) for t in range(0,384,4)}
 lag=r.sample(range(3,44),4);p=r.sample(range(4),4)
 noise=[[int(r.random()<.10) for _ in range(4)] for t in range(384)]
 rand=[[int(r.random()<.65) for _ in range(4)] for t in range(384)]
 flip=r.randrange(140,204)
 two=[lag[k%2] for k in p]
 out=[]
 for name in ['shared','two','split','noise','shift','iid']:
    ag=Agent();traj=[];truth=[];observed=[]
    for t in range(384):
        x=rows[t+48:t:-1]
        pred=ag.act(x)+[[1]*4,x[0]]
        traj.append(''.join(map(enc,pred)))
        d={'shared':[lag[0]]*4,'two':two,'split':lag,'noise':two,'shift':lag if t>=flip else [lag[0]]*4,'iid':lag}[name]
        y=rand[t] if name=='iid' else [x[d[i]][i]^(noise[t][i] if name=='noise' else 0) for i in range(4)]
        truth.append(enc(y))
        if t in times:
            i=times[t]
            ag.update(x,i,y[i]);observed.append([t,i,y[i]])
    ag.compute()
    out.append(dict(seed=j,name=name,flip=flip,lags=d if name!='iid' else [],truth=''.join(truth),traj=traj,feedback=observed,selected=ag.cache[0],null=ag.cache[1]))
 return out
def show(rows):
 for k in sorted(set(x['name'] for x in rows)):
    a=[x for x in rows if x['name']==k]
    vals=[]
    for i in range(6):
        acts=[[4-(int(s[i],16)^int(y,16)).bit_count() for s,y in zip(x['traj'],x['truth'])] for x in a]
        vals.append([round(st.mean(st.mean(v[h:]) for v in acts),3) for h in [0,-96]])
    def ok(x):
        groups={sum(1<<i for i,v in enumerate(x['lags']) if v==d) for d in x['lags']}
        return x['null']>.5 if k=='iid' else x['null']<.5 and set(x['selected'])==groups
    print(k,vals,sum(map(ok,a)),round(st.mean(x['null'] for x in a),4))
if __name__=='__main__':
 with ProcessPoolExecutor(6) as pool,open('raw.json','x') as f:
    rows=sum(pool.map(batch,range(128)),[]);json.dump(rows,f)
 show(rows)
