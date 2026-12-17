import inspect
from compose import *
exec(inspect.getsource(__import__("second").world).replace("world(seed)","extended(seed)").replace("range(192)","range(448)"))
exec(inspect.getsource(batch))
def rollout(seed):
    methods=['greedy','active','quarter']
    ws={(mode,k):init(626) for mode in range(2) for k in methods}
    cost=np.zeros((2,3,len(worlds)))
    records=batch(seed)
    sig=[]
    target=[]
    seen=0
    for t in range(64,448):
        index,base,ids,val,observe=next(records)
        assert t==index
        if not ids:cost+=base
        else:
            seen+=1
            if t>=192:assert len(ids)==1
            cache={}
            ix=np.arange(len(worlds))
            log=[]
            for (mode,k),w in ws.items():
                ps=prob(w)
                style=k if k!='quarter' else ('active' if seen%4==1 else 'greedy')
                qs=np.array(ids)[choose(style,ps,ids,val)]
                flag=(ps[ix,qs]>.5).astype(int)
                for q in set(qs):
                    if q not in cache:cache[q]=observe(q)
                s=np.array([cache[q][0][i] for i,q in enumerate(qs)])
                errs=np.array([cache[q][1] for q in qs])
                cost[mode,methods.index(k)]+=errs[ix,s^flag]+.5
                log.append([int(qs[4]),int(s[4]),int(flag[4]),errs[4].tolist()])
                if mode or t<192:
                    bits=P[:,qs].T
                    diff=(errs[ix,1-s]-errs[ix,s])[:,None]
                    w*=np.exp(-np.hstack([bits,1-bits])*diff/3)
                    w/=w.sum(axis=1,keepdims=True)
            target.append([t,log])
        if t<192:assert np.array_equal(cost[0],cost[1])
        if t+1-192 in (0,32,64,128,256):sig.append(cost.tolist())
    assert seen==192
    return [seed,sig,target]
if __name__=='__main__':
    with Path('horizon.jsonl').open('x') as f:
        for seed in range(295000,295256):f.write(json.dumps(rollout(seed),separators=(',',':'))+'\n')
