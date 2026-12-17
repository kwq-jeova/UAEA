from trial import *
methods=['belief','legacy','five4','three4','two','five','three','never']
def decide(a,s,m):
    head,old,_=prepared[m]
    if a in ('belief','legacy'):
        yield from control(a,s,[old[head],old[17]])
    options=[head,17,18,19,20]
    ids=([0,1] if a=='two' else [2,3,4] if a.startswith('three') else list(range(5)))
    ids.sort(key=lambda i:(sum(old[options[i]]),options[i]))
    h=[old[j][-4:] for j in options]
    n=[4.]*5
    total=list(map(sum,h))
    rng=random.Random(s+74019)
    while True:
        if a.endswith('4'):
            u,j=rng.random(),int(rng.random()*len(ids))
            i=ids[j] if u<.1 else min(ids,key=lambda k:sum(h[k]))
        else:i=min(ids,key=lambda k:total[k]/n[k]-36/math.sqrt(n[k]))
        price=yield i
        h[i]=(h[i]+[price])[-4:]
        for j in ids:
            discount=1 if a=='never' else .85
            total[j]*=discount;n[j]*=discount
        total[i]+=price;n[i]+=1
prepared=[(order[0],old,opts) for order,old,opts in map(c.prepare,(0,1))]
def simulate(s,m):
    head=prepared[m][0]
    start=random.Random(s+21).randrange(24,40)
    cache={}
    for w in worlds:
        data=[]
        for t in range(96):
            k=t,setting(w,t-start)
            if k not in cache:
                x=c.stream(s*1000+t,k[1],m)
                v=list(x)
                cache[k]=[c.cost(g,v,head) for g in [head,17,18,19,20]]
            data.append(cache[k])
        for a in methods:
            ctrl=decide(a,s,m);i=next(ctrl)
            log=[]
            for options in data:
                loss,_,err,probe,buy=options[i]
                log.append([i,loss,err,probe,buy])
                i=ctrl.send(loss)
            z=log[start:start+32]
            yield [m,s,w,a,start,[metric(u) for u in (log[:start],z,z[1:8],z[16:])],''.join(str(t[0]) for t in log)]
if __name__=='__main__':
    k=int(sys.argv[1])
    with open(f'leave{k}.jsonl','x') as f:
        for m in (0,1):
            for s in range(262000+k,262512,6):
                for row in simulate(s,m):print(json.dumps(row,separators=(',',':')),file=f)
