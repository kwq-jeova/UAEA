from silence import *
from statistics import mean
from score import stats
cases=worlds+['local','single']
def shifts(seed,w):
    r=random.Random(seed+1870)
    target=r.randrange(8)
    for t,(xs,y) in enumerate(stream(seed,'group' if w in ('local','single') else w)):
        if t>=16 and w in ('local','single'):
            for i in y:
                if i==target or w=='local' and i%4==target%4:y[i]^=1
        yield xs,y
class Term(Policy):
    def __init__(self,arm):
        super().__init__(arm)
        self.log=[]
    def bit(self,x):
        if self.arm!='soft' and x[0] in self.answers:return self.answers[x[0]]
        return super().bit(x)
    def ask(self,xs):
        if self.arm=='audit':
            k=self.round%4
            self.round+=1
            return next((x for x in xs if x[1]==k and x[0] in self.answers),next(x for x in xs if x[1]==k))
        r=self.model.risk(xs)
        val={}
        for x in xs:
            key=(x[1],self.model.cnt[2].get(x[0]))
            if key not in val:val[key]=(round(self.model.gain(xs,x,r),10),x)
        g,x=max(val.values(),key=lambda z:z[0])
        return x if 4*g>=3 else None
    def update(self,x,target):
        b=x[2]^target
        if self.arm in ('restart','audit') and x[0] in self.answers and b!=self.answers[x[0]]:self.log=[]
        self.log.append((x,b))
        if self.arm=='recent':self.log=self.log[-4:]
        self.answers={u[0]:v for u,v in self.log}
        self.model=Belief()
        for u,v in self.log:self.model.observe(u,v)
keys=['copy','cycle','priced','soft','lock','recent','restart','audit']
def run(seed,w):
    ps=[Policy(k) if k in arms else Term(k) for k in keys]
    rows=[]
    for t,(xs,y) in enumerate(shifts(seed,w)):
        block=[]
        for p in ps:
            pred={i:x[2]^p.bit(x) for x in xs for i in [x[0]]}
            q=p.ask(xs) if t%4==0 else None
            if q:p.update(q,y[q[0]])
            block.append([sum(pred[k]!=v for k,v in y.items()),q[0] if q else -1])
        assert block[3][1]==block[4][1]
        rows.append(block)
    return rows
def summarize(path,keys,cases,start):
    db=defaultdict(list)
    for i,line in enumerate(open(path)):
        seed,w,rows=json.loads(line)
        assert seed==start+i//len(cases) and w==cases[i%len(cases)]
        for k,col in zip(keys,zip(*rows),strict=True):
            n=sum(q>=0 for e,q in col)
            err=sum(e for e,q in col)
            db[w,k].append([err+3*n,err,n,sum(e for e,q in col[16:]),len(set(q for e,q in col if q>=0))])
    assert i+1==512*len(cases)
    out={}
    for w in cases:
        out[w]={}
        for k in keys:
            z=db[w,k]
            out[w][k]=dict(avg=list(map(mean,zip(*z))),vs={a:stats([m[0]-n[0] for m,n in zip(z,db[w,a])]) for a in keys})
        print(w,[round(out[w][k]['avg'][0],1) for k in keys], 'queries',[round(out[w][k]['avg'][2],1) for k in keys])
    return out
if __name__=='__main__':
    with open('term.jsonl','x') as fp:
        for seed in range(311000,311512):
            for w in cases:fp.write(json.dumps([seed,w,run(seed,w)],separators=(',',':'))+'\n')
    Path('term-results.json').write_text(json.dumps(summarize('term.jsonl',keys,cases,311000),indent=1))
