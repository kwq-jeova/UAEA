import json,random,collections,statistics,math
from pathlib import Path
worlds=['stable','opposite','temporary','permanent','flat','switch']
arms=['hold','copy','periodic','random','rank','check','price','curious']

def episodes(seed):
    r=random.Random(seed)
    high=set(r.sample(range(4),2))
    probes={i+r.randrange(8) for i in range(0,96,8)}
    for t in range(96):
        pair=r.sample(range(4),2)
        u=[r.random(),r.random()]
        def labels(w):
            def p(c):
                if w in ('temporary','permanent','flat'):
                    return dict(temporary=0,permanent=1,flat=.475)[w]
                rev=w=='opposite' or (w=='switch' and t>=48)
                return .9 if ((c in high)^rev) else .05
            return [int(v<p(c)) for c,v in zip(pair,u)]
        yield t,pair,t in probes,{w:labels(w) for w in worlds}

class Policy:
    def __init__(self,k):
        self.k=k
        self.recent=[collections.deque(maxlen=8) for i in range(4)]
        self.last=[-1]*4
    def rate(self,c):
        d=self.recent[c]
        return (sum(d)+1)/(len(d)+2)
    def choose(self,t,pair,probe):
        if self.k in ('hold','copy'):return -1
        if self.k=='periodic':return 0 if t%4==0 else -1
        if self.k=='random':return 0
        if probe and self.k in ('check','curious'):
            return min((0,1),key=lambda j:self.last[pair[j]])
        j=max((0,1),key=lambda j:self.rate(pair[j]))
        if self.k in ('price','curious') and self.rate(pair[j])*4<=1.5:return -1
        return j
    def see(self,t,c,y):
        self.recent[c].append(y)
        self.last[c]=t

def trial(seed):
    agents={w:[Policy(k) for k in arms] for w in worlds}
    for t,pair,probe,truth in episodes(seed):
        out=[]
        for w in worlds:
            picks=[p.choose(t,pair,probe) for p in agents[w]]
            y=truth[w]
            for p,j in zip(agents[w],picks):
                if j>=0:p.see(t,pair[j],y[j])
            out.append([y,picks])
        yield [seed,t,pair,probe,out]

def summary(path,names,start):
    db=collections.defaultdict(lambda:collections.defaultdict(lambda:[0]*5))
    for i,line in enumerate(open(path)):
        seed,t,pair,probe,out=json.loads(line)
        assert seed==start+i//96 and t==i%96
        for w,(y,picks) in zip(worlds,out,strict=True):
            if t<48 and w=='switch':assert out[0]==[y,picks]
            for k,j in zip(names,picks,strict=True):
                assert j in (-1,0,1)
                paid=int(j>=0)
                errors=4*((2-sum(y)) if k=='copy' else sum(y)-(y[j] if paid else 0))
                total=errors+1.5*paid
                z=db[w,k][seed]
                for index,v in enumerate([total,errors,paid,total*(t>=48),paid*(t>=48)]):z[index]+=v
    assert i+1==512*96
    results={}
    for w in worlds:
        results[w]={}
        for k in names:
            a=db[w,k]
            z=results[w][k]=dict(mean=list(map(statistics.mean,zip(*a.values()))),vs={})
            for b in names:
                ds=[x[0]-db[w,b][s][0] for s,x in a.items()]
                z['vs'][b]=[statistics.mean(ds),1.96*statistics.stdev(ds)/math.sqrt(len(ds)),sum(v<0 for v in ds),ds.count(0),sum(v>0 for v in ds)]
        print(w,[round(z['mean'][0],2) for z in results[w].values()],results[w]['curious']['vs']['price'])
    return results
if __name__=='__main__':
    with open('rows.jsonl','x') as f:
        for seed in range(320000,320512):
            for line in trial(seed):f.write(json.dumps(line,separators=(',',':'))+'\n')
    Path('results.json').write_text(json.dumps(summary('rows.jsonl',arms,320000),indent=1))
