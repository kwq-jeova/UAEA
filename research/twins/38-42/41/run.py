import world,wild,response,json,statistics as st
from itertools import combinations
from concurrent.futures import ProcessPoolExecutor
MASK=[sum(1<<j for j in z) for i in [1,2,3] for z in combinations(range(16),i)]
def tape(xs,ys):
    # Bitset across candidates. Memoized potential receipts accessible to evaluator only.
    bits=[sum(((x>>j)&1)<<i for i,x in enumerate(xs)) for j in range(16)]
    vals=[]
    for m in MASK:
        v=0
        for j,b in enumerate(bits):
            if m>>j&1:v^=b
        vals.append(v)
    y=sum(b<<i for i,b in enumerate(ys))
    for t in range(len(xs)):
        n=min(t,32);w=((1<<n)-1)<<(t-n)
        best=-1
        for m,v in zip(MASK,vals):
            d=((v^y)&w).bit_count();s=abs(n-2*d)
            if s>best:
                best=s;out=m,int(2*d>n)
                if best==n:break
        yield out
class Fixed:
    def __init__(self,k):self.k=k;self.t=0;self.m=self.b=0;self.h=[];self.done=False
    def act(self,x):
        self.p=((x&self.m).bit_count()&1)^self.b
        t=self.t-12
        if self.k=='retire':
            q=t>=0 and t%12==0 and not self.done
            if t>=49 and t%12==1 and max(sum(self.h[i:i+12]) for i in range(13,61,12))<10:self.done=True
        else:q=self.k=='always' or (isinstance(self.k,int) and t>=0 and t%self.k==0)
        return self.p,q
    def learn(self,y,r):
        if r:self.m,self.b=r
        self.h.append(int(self.p==y));self.t+=1
def play(a,xs,ys,offers):
    p=[];q=[]
    for x,y,r in zip(xs,ys,offers):
        b,c=a.act(x);assert b in (0,1) and c in (0,1)
        p.append(int(b));q.append(int(c));a.learn(y,r if c else None)
    return ''.join(map(str,p)),''.join(map(str,q)),sum(a==b for a,b in zip(p,ys))-1.5*sum(q)
def batch(seed):
    out=[]
    for name,(xs,ys) in world.worlds(seed).items():
        assert len(xs)==len(ys)==512
        offers=list(tape(xs,ys))
        for k in ('never','always',8,24,56,'retire','wild','mine'):
            a=wild.Agent() if k=='wild' else response.Agent() if k=='mine' else Fixed(k)
            out.append([seed,name,str(k),*play(a,xs,ys,offers)])
    return out
def show(rows):
 for w in sorted({a[1] for a in rows}):
    print(w)
    d={}
    for k in dict.fromkeys(a[2] for a in rows):
        v=[a for a in rows if a[1]==w and a[2]==k];d[k]=v
        print(k,round(st.mean(a[5] for a in v),2),round(st.mean(a[4].count('1') for a in v),2),round(st.mean(a[5]+1.5*a[4].count('1') for a in v),2))
if __name__=='__main__':
 with ProcessPoolExecutor(6) as p,open('raw.jsonl','x') as f:
    rows=[]
    for v in p.map(batch,range(410000,410256)):
        for a in v:f.write(json.dumps(a)+'\n')
        rows.extend(v)
 show(rows)
