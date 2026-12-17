import random,json,collections
from pathlib import Path
arms='skip random uncertain always value adjust'.split()
def world(seed):
    r=random.Random(seed)
    classes=[0]*12+[1]*6+[2]*7+[3]*7
    r.shuffle(classes)
    flips=[r.randrange(2) for _ in classes]
    def batch():
        mode=[r.randrange(2),r.randrange(2),0]
        return [f^(mode[c] if c<3 else r.randrange(2))^int(r.random()<.05) for c,f in zip(classes,flips)]
    for t in range(192):
        if t%16==0:
            costs=[.5,2.5]*8
            r.shuffle(costs)
        order=r.sample(range(32),12)
        rest=[i for i in range(32) if i not in order]
        r.shuffle(rest)
        yield order,rest,costs[t%16],batch(),batch(),r.randrange(8)==0
class Learner:
    def __init__(self):
        self.cells=[[[0]*4 for _ in range(32)] for _ in range(32)]
        self.sides=[[0,0] for _ in range(32)]
    def add(self,order,y):
        for i in order:
            self.sides[i][y[i]]+=1
            for j in order:self.cells[i][j][2*y[i]+y[j]]+=1
    def quote(self,q,order):
        v=0
        for j in order:
            a,b,c,d=self.cells[q][j]
            n=a+b+c+d
            v+=(min(a+c,b+d)-min(a,b)-min(c,d))*n/((n+4)*(n+8))
        return v
    def choices(self,order,rest):
        qs=[(self.quote(q,order),q) for q in rest]
        top=max(qs,key=lambda x:x[0])
        def uncertainty(pair):
            a,b=self.sides[pair[1]]
            return -abs(a-b)/(a+b+2)
        return [None,qs[0],max(qs,key=uncertainty),top,top,top]
    def answer(self,order,q=None,side=None):
        out=[]
        for j in order:
            a,b=self.sides[j]
            v=int(b>a)
            if q is not None:
                counts=self.cells[q][j]
                if sum(counts)>=6:
                    x,y=counts[2*side:2*side+2]
                    if x!=y:v=int(y>x)
            out.append(v)
        return out
def trial(seed,fp):
    learner=Learner()
    memory=[collections.deque(maxlen=8) for _ in range(2)]
    for t,(order,rest,cost,y,other,explore) in enumerate(world(seed)):
        if t>=64:
            choices=learner.choices(order,rest)
            def wrong(pred):return sum(v!=y[j] for v,j in zip(pred,order))
            direct=wrong(learner.answer(order))
            for s in range(2):
                machine=other if s and t>=128 else y
                m=memory[s]
                factor=min(1,max(0,(2+sum(i for i,j in m))/(2+sum(j for i,j in m))))
                row=[]
                for k,item in enumerate(choices):
                    if item is None or (k==4 and item[0]<=cost) or (k==5 and not explore and factor*item[0]<=cost):
                        row.append([-1,direct])
                        continue
                    v,q=item
                    assert q not in order
                    errors=wrong(learner.answer(order,q,machine[q]))
                    if k==5:m.append((direct-errors,v))
                    row.append([q,errors])
                fp.write(json.dumps([seed,t,s,cost,choices[-1],factor,row],separators=(',',':'))+'\n')
        learner.add(order,y)
if __name__=='__main__':
    with Path('rows.jsonl').open('x') as f:
        for seed in range(290000,290256):trial(seed,f)
