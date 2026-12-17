from leave import *
kinds=['steady','twelve','six','three','one','decoy']
choices=dict(always=[5],direct=[2,3,4],old=[0,1],five=[0,1,2,3,4],four=[2,3,4,5],six=list(range(6)))
def follow(data,m):
    a=m;errors=0
    for test,live in data:
        if not test[a]:a=1-a
        errors+=not live[a]
    return [24*errors+96,errors,12,12]
def batch(s,t,m,kind):
    r=random.Random(s*1000+t)
    v=random.Random(s*1000+t+500000000)
    rows=[]
    for j in range(12):
        if j%dict(steady=12,twelve=12,six=6,three=3,one=1,decoy=6)[kind]==0:
            good=m if kind=='steady' else m^v.randrange(2)
        tag=m if kind=='decoy' else good
        # Same random values in both directions, reversing station identity only.
        tests=[r.random()<(.95 if (i^m)==tag else .5) for i in range(2)]
        live=[r.random()<(.95 if (i^m)==good else .5) for i in range(2)]
        if m:tests.reverse();live.reverse()
        rows.append((tests,live+[r.random()<.5]))
    return rows
def vec(head,data,m):
    out=[]
    for g in [head,17,18,19,20]:
        loss,_,err,probe,buy=c.cost(g,data,head)
        out.append((loss,err,probe,buy))
    return out+[follow(data,m)]
def play_one(s,m):
    head,old,_=prepared[m]
    prices=[old[j] for j in [head,17,18,19,20]]+[[follow(list(c.stream(250000+i,0,m)),m)[0] for i in range(64)]]
    start=random.Random(s+21).randrange(24,40)
    pre=[vec(head,batch(s,t,m,'steady'),m) for t in range(start)]
    for w in kinds:
        tape=pre+[vec(head,batch(s,t,m,w),m) for t in range(start,start+32)]
        for mode,ids in choices.items():
            ids=sorted(ids,key=lambda i:sum(prices[i]))
            n=[4.]*6;total=[sum(p[-4:]) for p in prices];log=[]
            for options in tape:
                i=min(ids,key=lambda k:total[k]/n[k]-36/math.sqrt(n[k]))
                loss,err,pr,buy=options[i]
                log.append([i,loss,err,pr,buy])
                for j in ids:
                    total[j]*=.85;n[j]*=.85
                total[i]+=loss;n[i]+=1
            yield [m,s,w,mode,start,metric(log[-32:]),''.join(str(v[0]) for v in log)]
def summarize():
    import glob
    d={}
    for path in glob.glob('fast*.jsonl'):
        for m,s,w,a,t,z,h in map(json.loads,open(path)):
            assert z[1]==24*z[2]+4*(z[3]+z[4]) and (m,s,w,a) not in d
            d[m,s,w,a]=t,z,h
    assert len(d)==36864
    out={}
    for m in (0,1):
        for w in kinds:
            g={}
            for a,ids in choices.items():
                rows=[]
                for s in range(263000,263512):
                    t,z,h=d[m,s,w,a]
                    assert h[:t+1]==d[m,s,'steady',a][2][:t+1] and set(map(int,h))<=set(ids)
                    delta=z[1]-d[m,s,w,'direct'][1][1]
                    rows.append(z[1:]+[h[-16:].count('5'),int(delta<0),int(delta>0)])
                g[a]=metric(rows)
            out[f'{m}/{w}']=g
            print(m,w,*[v[0] for v in g.values()],g['four'][4:],g['direct'][1],g['always'][1])
    json.dump(out,open('fast-results.json','w'),indent=1)
if __name__=='__main__':
    if sys.argv[1]=='score':summarize()
    else:
        k=int(sys.argv[1])
        with open(f'fast{k}.jsonl','x') as f:
            for m in (0,1):
                for s in range(263000+k,263512,6):
                    for row in play_one(s,m):print(json.dumps(row,separators=(',',':')),file=f)
