from trial import *
from functools import lru_cache
modes=['belief','alarm','sum','always','single','active','shuffle']
@lru_cache(None)
def fit(m):
    sums=[1,1]
    for i in range(64):
        for _,ok in c.stream(250000+i,0,m):
            for j in (0,1):sums[j]+=ok[j^m]
    return [v/770 for v in sums]
def posterior(p,l0,l1):
    return p*l1/((1-p)*l0+p*l1)
def action(p,horizon,prob,gap,force=False):
    best=(min(p,1-p)*gap,None)
    if not horizon:return best
    for i in (0,1):
        f,g=prob[i],prob[1-i]
        hit=p*g+(1-p)*f
        x=posterior(p,f,g);y=posterior(p,1-f,1-g)
        loss=12+hit*action(x,horizon-1,prob,gap)[0]+(1-hit)*action(y,horizon-1,prob,gap)[0]
        if loss<best[0]-1e-9 or (force and best[1] is None):best=(loss,i)
    return best
@lru_cache(None)
def likelihood(m,a,y):
    past=training_cache(m)
    return [1+sum(abs(x-y)<=24 for x in past[j^a]) for j in (0,1)]
@lru_cache(None)
def training_cache(m):return training(m)[1]
def play(s,m,start,w,data,mode,schedule=None):
    past=training_cache(m)
    gap=(sum(past[1])-sum(past[0]))/64
    prob=fit(m)
    rng=random.Random(s+900000)
    base=control(mode,s,past)
    orig=next(base)
    p=.02;log=[];qs=[]
    for t,v in enumerate(data):
        budget={'always':3,'single':1,'active':3}.get(mode,0)
        if mode=='shuffle':budget=len(schedule[t])
        q=[]
        for u in range(3):
            draw=rng.random()
            if u>=budget:continue
            i=schedule[t][u] if mode=='shuffle' else action(p,budget-u,prob,gap,mode=='always')[1]
            if i==None:
                budget=u
                continue
            q.append(i)
            kind=setting(w,t-start)
            hit=draw<(.95 if (1 if kind=='decoy' else kind)==i else .5)
            f,g=prob[i],prob[1-i]
            p=posterior(p,f,g) if hit else posterior(p,1-f,1-g)
        qs.append(q)
        a=orig if mode in ['alarm','sum'] else int(p>.5)
        loss,_,err,tests,buys=v[a]
        log.append([a,loss+12*len(q),err,tests,buys,len(q)])
        orig=base.send(loss)
        l=likelihood(m,a,loss)
        p=.02+.96*posterior(p,*l)
    return log,qs
def runs(s,m,prep):
    for w,start,data in tape(s,m,prep[0]):
        for mode in modes:
            log,q=play(s,m,start,w,data,mode,qs if mode=='shuffle' else None)
            if mode=='active':
                r=random.Random(s+330000)
                qs=[]
                for part in [q[:start],q[start:start+32],q[start+32:]]:
                    r.shuffle(part);qs.extend(part)
            z=log[start:start+32]
            yield [m,s,w,mode,start,[metric(x) for x in (log[:start],z,z[1:8],z[16:])],''.join(str(v[0]) for v in log)]
if __name__=='__main__':
    k=int(sys.argv[1])
    with open(f'probe{k}.jsonl','x') as f:
        for m in [0,1]:
            prep=training(m)
            for s in range(261000+k,261512,6):
                for row in runs(s,m,prep):print(json.dumps(row,separators=(',',':')),file=f)
