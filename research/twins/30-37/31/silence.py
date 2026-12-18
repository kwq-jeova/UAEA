from collections import defaultdict
from pathlib import Path
import random,json,math
worlds=['clean','group','mirror','scattered','reversal']
arms=['copy','personal','cycle','random','active','priced']
def stream(seed,world):
    r=random.Random(seed)
    a=[r.randrange(2) for _ in range(4)]
    y=[r.randrange(2) for _ in range(24)]
    independent=[r.randrange(2) for _ in range(24)]
    for t in range(32):
        ids=list(range(16)) if t<16 else list(range(8))+list(range(16,24))
        r.shuffle(ids)
        def rule(i):
            if world=='clean':return 0
            if world=='scattered':return independent[i]
            return a[i%4]^int(world=='mirror' or (world=='reversal' and t>=16))
        yield [(i,i%4,y[i]) for i in ids],{i:y[i]^rule(i) for i in ids}
class Belief:
    def __init__(self):
        self.w=[1/3]*3
        self.cnt=[{} for _ in self.w]
    def components(self,x):
        v=[]
        for d,k in zip(self.cnt,(-1,x[1],x[0])):
            n,s=d.get(k,(0,0))
            v.append((1+s)/(2+n))
        return v
    def prediction(self,x):
        return sum(w*p for w,p in zip(self.w,self.components(x)))
    def observe(self,x,b):
        a=[w*(p if b else 1-p) for w,p in zip(self.w,self.components(x))]
        self.w=[v/sum(a) for v in a]
        for d,k in zip(self.cnt,(-1,x[1],x[0])):
            n,s=d.get(k,(0,0))
            d[k]=n+1,s+b
    def risk(self,xs):
        return sum(min(p,1-p) for p in map(self.prediction,xs))
    def gain(self,xs,x,prior):
        p=self.prediction(x)
        saved=prior
        for b,prob in enumerate([1-p,p]):
            nxt=Belief()
            nxt.w=self.w.copy()
            nxt.cnt=[d.copy() for d in self.cnt]
            nxt.observe(x,b)
            saved-=prob*nxt.risk(xs)
        return saved
class Policy:
    def __init__(self,arm):
        self.arm=arm
        self.model=Belief()
        self.answers={}
        self.round=0
    def bit(self,x):
        if self.arm=='copy':return 0
        if self.arm=='personal':return self.answers.get(x[0],0)
        if self.arm=='cycle':return self.answers.get(x[1],0)
        return int(self.model.prediction(x)>.500000001)
    def ask(self,xs):
        if self.arm=='copy':return None
        if self.arm=='personal':return next(x for x in xs if x[0] not in self.answers)
        if self.arm=='cycle':
            k=self.round%4
            self.round+=1
            return next(x for x in xs if x[1]==k)
        if self.arm=='random':return xs[0]
        r=self.model.risk(xs)
        choices={}
        for x in xs:
            key=tuple((d.get(k,(0,0))) for d,k in zip(self.model.cnt,(-1,x[1],x[0])))+(x[1],)
            if key not in choices:choices[key]=(round(self.model.gain(xs,x,r),10),x)
        score,x=max(choices.values(),key=lambda z:z[0])
        if self.arm=='priced' and score<3:return None
        return x
    def update(self,x,target):
        b=x[2]^target
        if self.arm in ('personal','cycle'):self.answers[x[self.arm=='cycle']]=b
        self.model.observe(x,b)
def experiment(seed,world):
    ps=[Policy(k) for k in arms]
    rows=[]
    for t,(xs,truth) in enumerate(stream(seed,world)):
        arms_data=[]
        for p in ps:
            result={x[0]:x[2]^p.bit(x) for x in xs}
            q=p.ask(xs) if t%4==0 else None
            if q is not None:p.update(q,truth[q[0]])
            err=sum(result[i]!=truth[i] for i in result)
            arms_data.append([err,q[0] if q is not None else -1])
        rows.append(arms_data)
    return rows
if __name__=='__main__':
    with Path('rows.jsonl').open('x') as out:
        for seed in range(310000,310512):
            for world in worlds:out.write(json.dumps([seed,world,experiment(seed,world)],separators=(',',':'))+'\n')
