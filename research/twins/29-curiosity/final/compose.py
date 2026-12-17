from transfer import parts,names
from second import extended
from lab import Learner,random,Path,json
import numpy as np
from collections import Counter
worlds=names+['majority','mux']
policies=['small','greedy','random','disagree','active']
def grow():
    allp=dict.fromkeys(parts)
    for p in parts:
        for j in range(5):
            for f in range(0,16,2): # first bit zero; complement later
                allp[tuple((f>>(2*v+(q>>j&1)))&1 for q,v in enumerate(p))]=None
    return np.array(list(allp),dtype=float)
P=grow()
assert P.shape==(626,32)
def init(n):
    sizes=[1,5,50]+([570] if n>56 else [])
    return np.tile(np.repeat(1/np.array(sizes),sizes),(len(worlds),2))/(len(sizes)*2)
def batch(seed):
    rng=random.Random(seed+881200)
    left=set(rng.sample(range(32),16))
    pick=rng.sample(range(5),3)
    mask=[rng.randrange(2) for _ in range(32)]
    maps=[]
    for q in range(32):
        i,j,k=[q>>x&1 for x in pick]
        maps.append([0,1,i,i^j,i^j^k,mask[q],0,int(i+j+k>=2),j if i else k])
    agent=Learner()
    for t,(order,rest,c,y,other,_) in enumerate(extended(seed)):
        if t>=64:
            def err(a):return sum(v!=y[j] for v,j in zip(a,order))
            base=err(agent.answer(order))
            if c==.5:
                allowed=[q for q in rest if (q in left)==(t<192)]
                assert not set(allowed)&set(order)
                values=[agent.quote(q,order) for q in allowed]
                if t>=192:
                    idx=values.index(max(values))
                    allowed,values=[allowed[idx]],[values[idx]]
                # simulate only the world outcomes, isolated from selector
                def observe(q):
                    labels=np.array([y[q]^m for m in maps[q]])
                    errors=np.array([err(agent.answer(order,q,s)) for s in (0,1)])
                    labels[worlds.index("independent")]=other[q]
                    return labels,errors
                yield t,base,allowed,values,observe
            else:yield t,base,[],[],None
        agent.add(order,y)
    yield maps
def prob(w):
    n=w.shape[1]//2
    return (w[:,:n]-w[:,n:])@P[:n]+w[:,n:].sum(axis=1,keepdims=True)
def choose(policy,ps,ids,val):
    d=4*ps[:,ids]*(1-ps[:,ids])
    if policy=='random':return np.zeros(len(ps),dtype=int)
    if policy=='greedy':return np.full(len(ps),np.argmax(val))
    return np.argmax(d if policy=='disagree' else d*val,axis=1)
def run(seed):
    records=batch(seed)
    ws={k:init(56 if k=='small' else 626) for k in policies}
    costs=np.zeros((2,len(worlds),len(policies)+1))
    trace=[]
    ix=np.arange(len(worlds))
    for _ in range(192):
        t,base,ids,val,observe=next(records)
        phase=int(t>=192)
        costs[phase,:,0]+=base
        if not ids:
            costs[phase,:,1:]+=base
            trace.append([t,base])
            continue
        cache={}
        log=[]
        for j,k in enumerate(policies):
            w=ws[k]
            ps=prob(w)
            selected=choose(k,ps,ids,val)
            qs=np.array(ids)[selected]
            flip=(ps[ix,qs]>.5).astype(int)
            for q in set(qs):
                if q not in cache:cache[q]=observe(q)
            s=np.array([cache[q][0][i] for i,q in enumerate(qs)])
            errs=np.array([cache[q][1] for q in qs])
            costs[phase,:,j+1]+=errs[ix,s^flip]+.5
            log.append([qs.tolist(),s.tolist(),flip.tolist(),errs.tolist()])
            if not phase:
                bits=P[:w.shape[1]//2,qs].T
                diff=(errs[ix,1-s]-errs[ix,s])[:,None]
                w*=np.exp(-np.hstack([bits,1-bits])*diff/3)
                w/=w.sum(axis=1,keepdims=True)
        trace.append([t,base,ids,val,log])
    maps=next(records)
    pred=np.stack([prob(ws[k])>.5 for k in policies],axis=1)
    return [seed,costs.tolist(),maps,pred.astype(int).tolist(),trace]
if __name__=='__main__':
    with Path('compose.jsonl').open('x') as f:
        for seed in range(294000,294256):f.write(json.dumps(run(seed),separators=(',',':'))+'\n')
