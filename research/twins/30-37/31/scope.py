from exact import seq,Exact,Path,stats,json
from statistics import mean
def run(seed):
    prefix=list(seq(seed,'group'))
    state=Exact('active')
    for t,(xs,y) in enumerate(prefix[:16]):
        _,q=state.action(xs,t%4==0)
        if q:state.update(q,y[q[0]])
    ids=dict(state.hist)
    xs,y=prefix[16]
    p,q=state.action(xs,True)
    old=[x for x in xs if x[0] in ids]
    if q or not old or not any(x[0]<16 and x[0] not in ids for x in xs):return
    key,group,_=first=old[0]
    current=1-y[key]
    assert p[key]==y[key]
    local=dict(p)
    local[key]=current
    state.update(first,current)
    assert len(state.hist)==1
    reset=state.action(xs,False)[0]
    together={i:1-v if i%4==group else v for i,v in p.items()}
    same=next(x for x in xs if x[0]!=key and x[1]==group)
    other=next(x for x in xs if x[1]!=group)
    split=next((x for x in xs if x[1]!=group and local[x[0]]!=reset[x[0]]),other)
    proposals=[same,other,split]
    def err(a,z):return sum(a[i]!=z[i] for i in a)
    costs={}
    for k in ['single','channel','all']:
        truth={i:v^int(k=='all' or (k=='channel' and i%4==group) or i==key) for i,v in y.items()}
        assert truth[key]==current
        c=[err(p,truth)+15*err(plan,truth)+3 for plan in (reset,local,together)]
        for probe in proposals:
            j=probe[0]
            plan=local
            if truth[j]!=local[j]:
                a=Exact('active')
                a.update(first,current)
                a.update(probe,truth[j])
                plan=a.action(xs,False)[0]
            c.append(err(p,truth)+4*err(local,truth)+11*err(plan,truth)+6)
        costs[k]=c
    return [seed,key,current,[q[0] for q in proposals],costs]
if __name__=='__main__':
    rows=[z for seed in range(314000,314512) if (z:=run(seed))]
    out={}
    for k in rows[0][-1]:
        v=[r[-1][k] for r in rows]
        out[k]=dict(n=len(v),mean=list(map(mean,zip(*v))),reset_minus_local=stats([a[0]-a[1] for a in v]))
    print(out)
    Path('scope.jsonl').write_text(''.join(json.dumps(z)+'\n' for z in rows))
    Path('scope-results.json').write_text(json.dumps(out,indent=1))
