"""Only standard library, run from this directory. No services or private paths."""
import json, random, sys, hashlib
from collections import Counter
archive=json.load(open('archive.json'))
genes=[v['values'] for v in archive]
for rec in archive:
    data=''.join(' '.join(map(str,r))+' \n' for r in rec['values']).encode()
    assert hashlib.sha256(data).hexdigest()==rec['sha256']
def scene(seed,which):
    rng=random.Random(seed)
    test_station=0 if which=='decoy' else which
    if which=='decoy':which=1
    for t in range(12):
        test=[rng.random()<(.95 if j==test_station else .5) for j in range(2)]
        live=[rng.random()<(.95 if j==which else .5) for j in range(2)]
        yield test,live+[rng.random()<.5]
def play(g,data):
    h=0;last=[[],[]];trace=[];wrong=tests=buys=0
    for t,(test,live) in enumerate(data):
        if g==16:
            a=(t//4)%2 if t%4==0 else 2
            if a<2:last[a].append(test[a])
            means=[(sum(x)+1)/(len(x)+2) for x in last]
            b=means.index(max(means)) if max(means)>2/3 else 2
        else:
            row=genes[g][h];a=row[0]
            j=int(test[a]) if a!=2 else 2
            b=row[1+j];h=row[4+j]
        trace.extend((a,b))
        wrong+=not live[b];tests+=a<2;buys+=b<2
    return 24*wrong+4*(tests+buys),trace,wrong,tests,buys
def practice():
    data=[list(scene(240000+i,0)) for i in range(64)]
    runs=[[play(g,d) for d in data] for g in range(16)]
    history=[[r[0] for r in row] for row in runs]
    order=sorted(range(16),key=lambda g:sum(history[g]))
    seq=[sum([r[1] for r in row],[]) for row in runs]
    far=[order[0]]
    while len(far)<4:
        far.append(max((g for g in order if g not in far),key=lambda g:min(sum(x!=y for x,y in zip(seq[g],seq[j])) for j in far)))
    return order,history,far
order,old,far=practice()
def env(w,t):
    if t<24 or w=='stay' or (w=='back' and t>=48):return 0
    return dict(swap=1,lost=2,back=1,decoy='decoy')[w]
worlds=['stay','swap','lost','decoy','back']
arms=['one','top','far','random4','all','greedy','random','four']
def options(a,s):
    return dict(one=order[:1],top=order[:4],far=[g for g in order if g in far],
                random4=sorted(order[:1]+random.Random(s+319).sample(order[1:],3),key=order.index),
                all=order,greedy=order,random=order,four=[16])[a]
def choose(a,s):
    rng=random.Random(s+74019)
    eligible=options(a,s)
    history=[h[-4:] for h in old]+[[]]
    while True:
        prob,idx=rng.random(),int(rng.random()*len(eligible))
        if a=='random' or (a!='greedy' and prob<.1):g=eligible[idx]
        else:g=min(eligible,key=lambda j:sum(history[j]))
        cost=yield g
        history[g]=(history[g]+[cost])[-4:]
def run(s):
    samples={}
    def read(t,w,g):
        k=t,env(w,t)
        if k not in samples:samples[k]=list(scene(1000000+s*100+t,k[1]))
        return play(g,samples[k])
    for w in worlds:
        for a in arms:
            agent=choose(a,s);g=next(agent);log=[]
            for t in range(72):
                cost,_,err,probe,buy=read(t,w,g)
                log.append([g,cost,err,probe,buy])
                g=agent.send(cost)
            tail=Counter(x[0] for x in log[-8:])
            j,n=tail.most_common(1)[0]
            check=None
            if j!=16 and n>=6 and order.index(j)>=4:
                check=[j,sum(read(t,w,j)[0]-read(t,w,order[0])[0] for t in range(64,72)),
                       sum(read(t,w,j)[0]-read(t,w,order[0])[0] for t in range(72,88))]
            yield [s,w,a,log,check]
if __name__=='__main__':
    k=int(sys.argv[1])
    with open('raw%d.jsonl'%k,'x') as f:
        for s in range(241000+k,241512,6):
            for row in run(s):print(json.dumps(row,separators=(',',':')),file=f)
