from fast import *
groups=dict(direct=[0,1,2],copies=[0,1]*3,pick=[0,1,3,4,5,6],home=[],each=[3],three=[4],six=[5],twelve=[6])
def menu(data,m):
    out=[]
    for j in range(7):
        a=m if j>=3 else j
        err=tests=0
        for t,(test,live) in enumerate(data):
            if j>=3 and t%(1,3,6,12)[j-3]==0:
                tests+=1
                if not test[a]:a=1-a
            err+=not live[a]
        out.append((err*24+4*tests+48*(j!=2),err,tests,12*int(j!=2)))
    return out
past=[[menu(list(c.stream(250000+i,0,m)),m) for i in range(64)] for m in (0,1)]
def series(s,m):
    start=random.Random(s+21).randrange(24,40)
    pre=[menu(batch(s,t,m,'steady'),m) for t in range(start)]
    for w in kinds:
        tape=pre+[menu(batch(s,t,m,w),m) for t in range(start,start+32)]
        for arm,ids in groups.items():
            ids=sorted(ids or [m],key=lambda j:sum(p[j][0] for p in past[m]))
            n=[4.]*len(ids);h=[sum(p[j][0] for p in past[m][-4:]) for j in ids]
            log=[]
            for opts in tape:
                i=min(range(len(ids)),key=lambda j:h[j]/n[j]-36/math.sqrt(n[j]))
                g=ids[i]
                row=opts[g]
                log.append([g,*row])
                n=[v*.85 for v in n];h=[v*.85 for v in h]
                n[i]+=1;h[i]+=row[0]
            yield [m,s,w,arm,start,metric(log[-32:])[1:],metric(log[-16:])[1:],''.join(str(v[0]) for v in log)]
def score():
    import glob
    d={}
    for f in glob.glob('pace*.jsonl'):
        for m,s,w,a,t,z,u,h in map(json.loads,open(f)):
            assert (m,s,w,a) not in d and all(v[0]==24*v[1]+4*(v[2]+v[3]) for v in (z,u))
            d[m,s,w,a]=t,z,u,h
    assert len(d)==49152
    out={}
    for m in (0,1):
        for w in kinds:
            g={}
            for a in groups:
                rows=[]
                for s in range(264000,264512):
                    t,z,u,h=d[m,s,w,a]
                    assert h[:t+1]==d[m,s,'steady',a][3][:t+1]
                    diff=z[0]-d[m,s,w,'direct'][1][0]
                    rows.append(z+u+[h[-16:].count(str(i)) for i in range(7)]+[int(diff<0),int(diff>0)])
                g[a]=metric(rows)
            print(m,w,*[r[0] for r in g.values()],g['pick'][8:],g['pick'][4],g['direct'][4])
            out[f'{m}/{w}']=g
    json.dump(out,open('pace-results.json','w'),indent=1)
if __name__=='__main__':
    if sys.argv[1]=='score':score()
    else:
        k=int(sys.argv[1])
        with open(f'pace{k}.jsonl','x') as f:
            for m in (0,1):
                for s in range(264000+k,264512,6):
                    for row in series(s,m):print(json.dumps(row,separators=(',',':')),file=f)
