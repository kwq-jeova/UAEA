from bench import new,Random,json,statistics,ProcessPoolExecutor
from copy import deepcopy
def stream(j):
 r=Random(351000+j)
 p=r.randint(4,10)*4
 def pattern():
    ones=set(r.sample(range(p),p//4))
    return [int(i%p in ones) for i in range(640)]
 a=pattern();b=pattern()
 c=[x^int(r.random()<.07) for x in a]
 def chain(q):
    x=0;z=[]
    for i in range(640):
        x=int(r.random()<(q if x else (1-q)/3));z.append(x)
    return z
 return [(a,{'same':a,'new':b,'return':b[:432]+a[432:]}),(c,{'noise':c}),(chain(.84),{'reverse':chain(0)})]
def play(a,z):
 m=0;reset=[]
 for i,y in enumerate(z):
    x=a.act()
    if x:m|=1<<i
    old=getattr(a,'_restarts',0)
    a.observe(y if x else None)
    if getattr(a,'_restarts',0)>old:reset.append(i)
 return [hex(m),reset]
def batch(j):
 results=[]
 for pre,arms in stream(j):
    for k in ['latent','tiny','molt']:
        a=new(k,851000+j)
        before=play(a,pre[:320])
        cold=new(k,851000+j)
        cold._rng.setstate(a._rng.getstate())
        for label,z in arms.items():
            future=z[320:]
            results.append([j,label,k,before,play(deepcopy(a),future),play(deepcopy(cold),future),''.join(map(str,future))])
 return results
def utility(s,m):
 return [int(m[0],16)>>i&1 and (4*int(y)-1) for i,y in enumerate(s)]
def summarize(rows):
 out=[]
 for label in ['same','new','return','noise','reverse']:
    for k in ['latent','tiny','molt']:
        cells=[]
        for j,l,a,pre,m,n,z in rows:
            if (l,a)!=(label,k):continue
            u,v=utility(z,m),utility(z,n)
            cells.append([sum(u),sum(v),sum(u[:64]),sum(v[:64]),sum(u[112:]),sum(v[112:]),len(m[1]),int(m[0],16).bit_count()])
        assert len(cells)==128
        row=[label,k,*[round(statistics.mean(x),2) for x in zip(*cells)],sum(x[0]>x[1] for x in cells),sum(x[0]<x[1] for x in cells)]
        print(*row);out.append(row)
 return out
if __name__=='__main__':
 with ProcessPoolExecutor(6) as pool,open('fork.jsonl','x') as f:
    for group in pool.map(batch,range(128)):
        for row in group:f.write(json.dumps(row)+'\n')
 with open('fork_scores.json','x') as f:json.dump(summarize([json.loads(x) for x in open('fork.jsonl')]),f)
