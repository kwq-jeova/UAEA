from contrast import *
modes=['regular','random','cluster','switch','delayed']
def run_one(s,m,prep):
    order,old,opts=prep
    cache={}
    r=random.Random(s+74019)
    draws=[(r.random(),int(r.random()*2)) for _ in range(72)]
    u=random.Random(s+184344)
    rnd=set();block=set()
    for base in range(0,72,12):
        rnd.update(u.sample(range(base,base+12),3))
        start=base+u.randrange(10)
        block.update(range(start,start+3))
    for w in x.worlds:
        for a in modes:
            hist={g:old[g][-4:] for g in opts['mirror']}
            log=[];pending=[];prev=None
            for t,(p,i) in enumerate(draws):
                if t%12==0:budget=3
                g=opts['mirror'][i] if p<.1 else min(hist,key=lambda j:sum(hist[j]))
                ask={'switch':budget>0 and ((prev is not None and g!=prev) or 12-t%12==budget),
                     'regular':t%4==3,'random':t in rnd,'cluster':t in block,'delayed':t%4==3}[a]
                prev=g
                k=t,x.env(w,t),g
                if k not in cache:
                    cache[k]=cost(g,list(stream(1000000+s*100+t,k[1],m)),order[0])[0]
                value=cache[k]
                if ask:
                    pending.append((g,value));budget-=1
                assert budget>=0 and (t%12!=11 or not budget)
                if a!='delayed' or t%12==11:
                    for selected,v in pending:hist[selected]=(hist[selected]+[v])[-4:]
                    pending.clear()
                log.append((g,value,int(ask)))
            yield [m,s,w,a,log]
def tally():
    import glob
    d={}
    for path in sorted(glob.glob('clock*.jsonl')):
        for m,s,w,a,log in map(json.loads,open(path)):
            assert (m,s,w,a) not in d and len(log)==72
            assert all(sum(r[2] for r in log[j:j+12])==3 for j in range(0,72,12))
            d[m,s,w,a]=[log[:24],sum(r[1] for r in log[24:]),sum(r[1] for r in log[48:])]
    assert len(d)==25600 and all(v[0]==d[m,s,'stay',a][0] for (m,s,w,a),v in d.items())
    out={}
    for m in [0,1]:
        for w in x.worlds:
            g={}
            for a in modes:
                v=[d[m,s,w,a] for s in range(244000,244512)]
                ds=[r[2]-d[m,s,w,'regular'][2] for s,r in enumerate(v,244000)]
                g[a]=[sum(r[1] for r in v),sum(r[2] for r in v),sum(t<0 for t in ds),sum(t==0 for t in ds),sum(t>0 for t in ds)]
            print(m,w,*[r[0] for r in g.values()],'last',*[r[1] for r in g.values()])
            out[f'{m}/{w}']=g
    with open('timing-results.json','w') as f:json.dump(out,f,indent=1)
if __name__=='__main__':
    if sys.argv[1]=='score':tally()
    else:
        k=int(sys.argv[1])
        with open('clock%d.jsonl'%k,'x') as f:
            for m in [0,1]:
                prep=prepare(m)
                for s in range(244000+k,244512,6):
                    for row in run_one(s,m,prep):print(json.dumps(row,separators=(',',':')),file=f)
