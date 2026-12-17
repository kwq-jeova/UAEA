from second import extended
from lab import Learner,collections,json,random,Path
worlds=['normal','mirror','independent','bycode','coin']
arms=['skip','same','gate','pool','local']
def simulate(seed,fp):
    agent=Learner()
    rng=random.Random(999000+seed)
    mask=[rng.randrange(2) for _ in range(32)]
    hist=collections.defaultdict(lambda:collections.deque(maxlen=8))
    for t,(order,rest,c,y,other,_) in enumerate(extended(seed)):
        if t>=64:
            direct=agent.answer(order)
            def err(a):return sum(z!=y[j] for j,z in zip(order,a))
            if c==.5:
                v,q=agent.choices(order,rest)[-1]
                assert q not in order
                candidates=[direct]+[agent.answer(order,q,s) for s in (0,1)]
                obs=[y[q],1-y[q],other[q],y[q]^mask[q],y[q]^rng.randrange(2)]
                for b,s in enumerate(obs):
                    if t<128:s=y[q]
                    global_log,local_log=hist[b,-1,s],hist[b,q,s]
                    def select(log,actions):
                        return min(actions,key=lambda j:sum(row[j] for row in log))
                    actions=[0,1+s,select(global_log,[0,1+s]),select(global_log,[0,1+s,2-s]),select(local_log,[0,1+s,2-s])]
                    loss=list(map(err,candidates))
                    fp.write(json.dumps([seed,t,b,q,s,actions,loss],separators=(',',':'))+'\n')
                    global_log.append(loss)
                    local_log.append(loss)
            else:fp.write(json.dumps([seed,t,-1,err(direct)])+'\n')
        agent.add(order,y)
if __name__=='__main__':
    with Path('flip.jsonl').open('x') as fp:
        for seed in range(292000,292256):simulate(seed,fp)
