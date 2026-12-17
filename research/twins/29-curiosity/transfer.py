from second import extended
from lab import Learner,random,Path,json
import itertools
names=['normal','mirror','one','two','three','bycode','independent']
def partitions():
    yield (0,)*32
    for i in range(5):yield tuple(q>>i&1 for q in range(32))
    for i,j in itertools.combinations(range(5),2):
        for h in (2,4,6,8,14):
            yield tuple(h>>((q>>i&1)+2*(q>>j&1))&1 for q in range(32))
parts=list(partitions())
assert len(set(parts))==56
def select(a):
    return min(range(3),key=a.__getitem__)
def fit(rows):
    # observed loss table per sample code and machine reading
    cells=[[[0]*3 for _ in range(2)] for _ in range(32)]
    for q,s,loss in rows:
        cell=cells[q][s]
        for i in range(3):cell[i]+=loss[i]
    used=sorted(set((q,s) for q,s,_ in rows))
    models=[]
    for p in parts:
        acc=[[[0]*3 for _ in range(2)] for _ in range(2)]
        for q,s in used:
            row=acc[p[q]][s]
            for i,v in enumerate(cells[q][s]):row[i]+=v
        cv=0
        for q,s in used:
            v=cells[q][s]
            # other reading is fitted separately, hence also unseen
            other=[x-y for x,y in zip(acc[p[q]][s],v)]
            cv+=v[select(other)]
        models.append((sum(min(row) for z in acc for row in z),cv,[[select(row) for row in z] for z in acc]))
    a,b=[min(range(len(parts)),key=lambda i:models[i][j]) for j in (0,1)]
    return [0,a,b],models
def run(seed):
    rng=random.Random(880000+seed)
    left=set(rng.sample(range(32),16))
    pick=rng.sample(range(5),3)
    mask=[rng.randrange(2) for _ in range(32)]
    maps=[]
    for q in range(32):
        i,j,k=[q>>x&1 for x in pick]
        maps.append([0,1,i,i^j,i^j^k,mask[q],0])
    agent=Learner()
    train=[[] for _ in names]
    held=[]
    for t,(order,rest,c,y,other,_) in enumerate(extended(seed)):
        if t>=64:
            def err(a):return sum(v!=y[j] for v,j in zip(a,order))
            direct=agent.answer(order)
            if c==.5:
                allowed=[q for q in rest if (q in left)==(t<192)]
                q=max(allowed,key=lambda q:agent.quote(q,order))
                assert q not in order
                guesses=[direct]+[agent.answer(order,q,s) for s in (0,1)]
                values=[y[q]^m for m in maps[q][:-1]]+[other[q]]
                losses=list(map(err,guesses))
                if t<192:
                    for rows,s in zip(train,values):rows.append([q,s,losses])
                else:held.append([q,values,losses])
            elif t>=192:held.append([None,None,[err(direct)]])
        agent.add(order,y)
    scores=[]
    for w,rows in enumerate(train):
        assert len(rows)==64 and len(held)==64
        ids,models=fit(rows)
        total=[0]*6
        trace=[]
        for q,values,losses in held:
            if q is None:
                total=[v+losses[0] for v in total]
                continue
            assert q not in left
            s=values[w]
            g,a,b=[models[i][2][parts[i][q]][s] for i in ids]
            actions=[0,1+s,g,0,a,b]
            trace.append(actions)
            for j,u in enumerate(actions):total[j]+=losses[u]+.5*(j!=0)
        true=tuple(row[w] for row in maps)
        scores.append(dict(ids=ids,total=total,trace=trace,exact=w!=6 and (parts[ids[-1]]==true or parts[ids[-1]]==tuple(1-x for x in true))))
    return [seed,sorted(left),pick,train,held,scores]
if __name__=='__main__':
    with Path('transfer.jsonl').open('x') as fp:
        for seed in range(293000,293256):fp.write(json.dumps(run(seed),separators=(',',':'))+'\n')
