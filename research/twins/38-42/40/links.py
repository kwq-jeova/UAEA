import random,json,statistics as st
from concurrent.futures import ProcessPoolExecutor
def sign(a):return 1 if a>=0 else -1
def fresh(seed):
 r=random.Random(seed);p=r.sample(range(16),16);ids=r.sample(range(16),16)
 s=r.sample([1,-1]*8,16)
 q=p[:];b=s[:]
 for i in ids[4:8]:b[i]*=-1
 for i,j in zip(ids[8:12],ids[9:12]+ids[8:9]):q[i]=p[j]
 z=[]
 for t in range(256):
    x=[1 if r.random()<.5 else -1 for _ in p]
    noise=[1 if r.random()>=.1 else -1 for _ in p]
    a=[x[k]*s[i]*noise[i] for i,k in enumerate(p)]
    y=[x[k]*b[i]*noise[i]*(x[(k+1)%16] if i in ids[12:] else 1) for i,k in enumerate(q)]
    z.append((x,a,y if t>=128 else a))
 return ids,p,s,q,b,z
def run(seed):
 ids,p,s,q,b,z=fresh(seed)
 modes=['diagonal','all','fade','delta']
 rec={}
 for j,i in enumerate(ids):
    hist={}
    for mode in modes:
        v=[0.]*16;tr=[]
        for t,(x,a,y) in enumerate(z):
            k=i if mode=='diagonal' else max(range(16),key=lambda l:abs(v[l]))
            u=sign(v[k])
            raw=sum(l*h for l,h in zip(v,x))
            guess=sign(raw) if mode=='delta' else u*x[k]
            if mode=='delta':
                influence=(sign(raw+v[p[i]]*(1-x[p[i]]))-sign(raw-v[p[i]]*(1+x[p[i]])))//2
            else:influence=u if k==p[i] else 0
            best=(p[i],s[i]) if t<128 else (q[i],b[i])
            tr.append(format(int(guess==y[i])+2*int((k,u)==best)+4*(1+s[i]*influence),'x'))
            rate=.92 if mode=='fade' else 1.
            err=(y[i]-raw)*.035 if mode=='delta' else y[i]
            v=[l*rate+err*h for l,h in zip(v,x)]
        hist[mode]=''.join(tr)
    rec[j]=hist
 return [seed,rec]
def show(rows):
 for g,name in enumerate(['stable','flip','move','product']):
    for k in ['diagonal','all','fade','delta']:
        data=[[v[k] for j,v in d.items() if int(j)//4==g] for seed,d in rows]
        out=[]
        for l,h in [(96,128),(128,144),(224,256)]:
            values=[int(a,16) for r in data for v in r for a in v[l:h]]
            out.append([round(sum(x&1 for x in values)/len(values),4),round(sum(x>>1&1 for x in values)/len(values),4) if g<3 or h<=128 else None,round(sum((x>>2)-1 for x in values)/len(values),4)])
        print(name,k,out)
if __name__=='__main__':
 with ProcessPoolExecutor(6) as p,open('links.jsonl','x') as f:
    rows=list(p.map(run,range(403000,403256)))
    for row in rows:f.write(json.dumps(row)+'\n')
 show(rows)
