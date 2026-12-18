from math import prod
def parts(i):
 if i==0:
    yield ();return
 b=1<<(i-1)
 for s in parts(i-1):
    yield s+(b,)
    for j,v in enumerate(s):yield s[:j]+(v|b,)+s[j+1:]
P=list(parts(4))
assert len(set(P))==15
class Agent:
 def __init__(self):
    self.L=[[1.]*48 for _ in range(16)]
    self.null=1.
    self.cache=None
 def update(self,x,i,y):
    self.null*=.65 if y else .35
    scale=[.95 if r[i]==y else .05 for r in x]
    for g in range(1,16):
        if g>>i&1:self.L[g]=[v*a for v,a in zip(self.L[g],scale)]
    self.cache=None
 def compute(self):
    m=[sum(a)/48 for a in self.L]
    w=[prod(m[g] for g in s) for s in P]
    top=P[w.index(max(w))]
    q=self.null/(self.null+sum(w)/15)
    v=[a/sum(w) for a in w]
    alpha=[sum(t for t,s in zip(v,P) if g in s) for g in range(16)]
    blend=[[sum(alpha[g]*self.L[g][d]/(48*m[g]) for g in range(1,16) if g>>i&1) for d in range(48)] for i in range(4)]
    self.cache=(top,q,blend)
 def act(self,x):
    if self.cache is None:self.compute()
    top,q,blend=self.cache
    result=[[],[],[],[]]
    for i in range(4):
        z=[d for d,r in enumerate(x) if r[i]]
        allp,one=[sum(self.L[g][d] for d in z)/sum(self.L[g]) for g in (15,1<<i)]
        p=sum(blend[i][d] for d in z)
        for a,b in zip(result,[allp,one,p,p*(1-q)+.65*q]):a.append(int(b>.5))
    return result
