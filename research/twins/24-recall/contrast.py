import replay as x
from replay import random,json,sys,Counter
def stream(seed,world,mirror):
    for test,live in x.scene(seed,world):
        if mirror:test.reverse();live[0],live[1]=live[1],live[0]
        yield test,live
def cost(g,d,first,mem=None):
    if g<16:return x.play(g,d)
    if g==16:
        wrong=probes=buy=0
        for t,(test,live) in enumerate(d):
            if t%4==0:
                j=mem[2]%2;mem[2]+=1;probes+=1;mem[j].append(test[j]);mem[j]=mem[j][-4:]
            m=[(sum(z)+1)/(len(z)+2) for z in mem[:2]]
            j=m.index(max(m)) if max(m)>2/3 else 2
            buy+=j<2;wrong+=not live[j]
        return 24*wrong+4*(buy+probes),[],wrong,probes,buy
    if g==17:return x.play(first,[(q[::-1],[v[1],v[0],v[2]]) for q,v in d])
    j=g-18
    wrong=sum(not v[j] for q,v in d)
    buy=12*(j<2)
    return 24*wrong+4*buy,[],wrong,0,buy
def prepare(m):
    base=[list(stream(250000+i,0,m)) for i in range(64)]
    old={g:[x.play(g,b)[0] for b in base] for g in range(16)}
    order=sorted(old,key=lambda g:sum(old[g]))
    head=order[0]
    for g in range(17,21):old[g]=[cost(g,b,head)[0] for b in base]
    seq=[sum([x.play(g,b)[1] for b in base],[]) for g in range(16)]
    far=[head]
    while len(far)<4:
        far.append(max((g for g in order if g not in far),key=lambda g:min(sum(i!=j for i,j in zip(seq[g],seq[h])) for h in far)))
    choices=dict(one=[head],far=far,ends=[head,order[-1]],mirror=[head,17],simple=[18,19,20],top=order[:4],all=order,four=[16],skip=[20])
    return order,old,choices
def run(s,m,prep):
    order,old,opts=prep
    cache={}
    for w in x.worlds:
        for a,select in opts.items():
            mem=[[],[],0]
            hist={g:old.get(g,[])[-4:] for g in select}
            eligible=sorted(select,key=lambda g:(sum(old.get(g,[])),g))
            rng=random.Random(s+74019)
            log=[]
            for t in range(72):
                u,i=rng.random(),int(rng.random()*len(select))
                g=eligible[i] if u<.1 else min(eligible,key=lambda j:sum(hist[j]))
                k=t,x.env(w,t)
                if k not in cache:cache[k]=list(stream(1000000+s*100+t,k[1],m))
                price,_,err,test,buy=cost(g,cache[k],order[0],mem)
                hist[g]=(hist[g]+[price])[-4:]
                log.append([g,price,err,test,buy])
            top,n=Counter(r[0] for r in log[-8:]).most_common(1)[0]
            diff=None
            if top==order[-1] and n>=6:
                more=[list(stream(1000000+s*100+t,x.env(w,t),m)) for t in range(72,88)]
                diff=sum(cost(top,d,order[0])[0]-cost(order[0],d,order[0])[0] for d in more)
            yield [m,s,w,a,log,diff]
if __name__=='__main__':
    k=int(sys.argv[1])
    with open('mirror%d.jsonl'%k,'x') as f:
        for m in [0,1]:
            prep=prepare(m)
            for s in range(242000+k,242512,6):
                for row in run(s,m,prep):print(json.dumps(row,separators=(',',':')),file=f)
