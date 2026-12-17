import contrast as c
from replay import random,json,sys,worlds
def run(s,m,prep):
    order,old,opts=prep
    cache={}
    u=random.Random(s+481021)
    mask=[u.random() for _ in range(72)]
    for a in ['one','far','mirror','simple']:
        eligible=sorted(opts[a],key=lambda g:(sum(old[g]),g))
        r=random.Random(s+74019)
        draws=[(r.random(),int(r.random()*len(eligible))) for _ in mask]
        for w in worlds:
            for rate in (1,.25,0):
                hist={g:old[g][-4:] for g in eligible}
                log=[]
                for t,(p,i) in enumerate(draws):
                    g=eligible[i] if p<.1 else min(eligible,key=lambda j:sum(hist[j]))
                    k=t,c.x.env(w,t)
                    if k not in cache:cache[k]=list(c.stream(1000000+s*100+t,k[1],m))
                    cost=c.cost(g,cache[k],order[0])[0]
                    seen=mask[t]<rate
                    if seen:hist[g]=(hist[g]+[cost])[-4:]
                    log.append([g,cost,int(seen)])
                yield [m,s,w,a,rate,log]
def score(rows):
    d={};prefix={};fixed={}
    for m,s,w,a,rate,log in rows:
        assert len(log)==72
        key=m,s,a,rate
        assert prefix.setdefault(key,log[:24])==log[:24]
        if not rate:
            seq=[v[0] for v in log]
            assert fixed.setdefault(key,seq)==seq
        g=d.setdefault(f'{m}/{w}/{rate}',{}).setdefault(a,{})
        assert s not in g
        g[s]=sum(row[1] for row in log[24:])
    assert len(d)==30 and all(len(v)==4 and all(len(z)==512 for z in v.values()) for v in d.values())
    return {k:{a:sum(z.values()) for a,z in v.items()} for k,v in d.items()}
if __name__=='__main__':
    if sys.argv[1]=='score':
        import glob
        rows=(row for path in sorted(glob.glob('thin*.jsonl')) for row in map(json.loads,open(path)))
        z=score(rows)
        with open('sparse-results.json','w') as f:json.dump(z,f,indent=1,sort_keys=True)
        for k,v in sorted(z.items()):print(k,*v.values())
    else:
        k=int(sys.argv[1])
        with open('thin%d.jsonl'%k,'x') as f:
            for m in [0,1]:
                prep=c.prepare(m)
                for s in range(243000+k,243512,6):
                    for row in run(s,m,prep):print(json.dumps(row,separators=(',',':')),file=f)
