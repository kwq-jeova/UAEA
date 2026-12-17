from compose import *
from horizon import batch
methods=['greedy','close','variety']
def selector(name,p,ids,v):
    if name=='greedy':return np.full(len(p),np.argmax(v))
    ok=np.asarray(v)>=max(v)*.9
    if name=='variety':return np.full(len(p),np.argmax(ok))
    d=4*p[:,ids]*(1-p[:,ids])
    return np.argmax(np.where(ok,d*v,-1.),axis=1)
def run_one(seed):
    gen=batch(seed)
    rng=random.Random(seed+166100)
    use=[8*j+rng.randrange(8) for j in range(16)]
    ws={(m,k):init(626) for m in range(3) for k in methods}
    cost=np.zeros((3,3,len(worlds)))
    out=[]
    trace=[]
    ix=np.arange(len(worlds))
    n=0
    for i in range(384):
        t,base,ids,v,observe=next(gen)
        assert t==64+i
        if not ids:cost+=base
        else:
            cache={}
            ll=[]
            for (m,k),w in ws.items():
                if m and t<192:continue
                pp=prob(w)
                js=selector(k,pp,ids,v)
                assert np.min(np.array(v)[js])>=.9*max(v)
                qs=np.array(ids)[js]
                f=(pp[ix,qs]>.5).astype(int)
                for q in set(qs):
                    if q not in cache:cache[q]=observe(q)
                s=np.array([cache[q][0][j] for j,q in enumerate(qs)])
                e=np.array([cache[q][1] for q in qs])
                cost[m,methods.index(k)]+=e[ix,s^f]+.5
                ll.append([int(qs[4]),int(f[4]),int(s[4]),e[4].tolist()])
                if t<192 or m==2 or (m==1 and n in use):
                    bits=P[:,qs].T
                    w*=np.exp(-np.hstack([bits,1-bits])*(e[ix,1-s]-e[ix,s])[:,None]/3)
                    w/=w.sum(axis=1,keepdims=True)
            if t<192:
                cost[1:]=cost[0]
                if len(trace)==63:
                    for k in methods:
                        for m in (1,2):ws[m,k]=ws[0,k].copy()
            else:n+=1
            trace.append([t,ll])
        if t in (191,447):out.append(cost.tolist())
    assert n==128 and len(trace)==192
    return [seed,use,out,trace]
if __name__=='__main__':
    with Path('trials.jsonl').open('x') as fp:
        for seed in range(296000,296256):fp.write(json.dumps(run_one(seed),separators=(',',':'))+'\n')
