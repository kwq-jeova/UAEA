from random import Random
from math import exp
# Packed recent observation mask and hit bits. Temporary views share the bit store.
class Agent:
 def __init__(self,seed):
    self._rng=Random(seed)
    self.m=self.z=0
    self.w=[.25]*4
 def act(self):
    self.audit=self._rng.random()<.105
    self.ps=[]
    for width in (32,96,256,768):
        keep=(1<<width)-1
        m,z=self.m&keep,self.z&keep
        a=4*((z&0xffffffff).bit_count()+.8)/((m&0xffffffff).bit_count()+2.4)
        b=4.;scale=min(1.,24/max(1,m.bit_count()))
        bits=m
        while bits:
            bit=bits&-bits;bits^=bit
            shift=bit.bit_length();seen=(m>>shift)&m
            diff=(z^(z>>shift))&seen
            run=min(18,(seen if not diff else seen&((diff&-diff)-1)).bit_count())
            w=scale*(.07+.22*run*run)
            n=seen.bit_count()
            if n>=8:
                s=(.28*n+(z&(z>>shift)).bit_count()-1.85*diff.bit_count())*min(1.,48/n)
                if s>1:w+=exp(min(10.,s))*.45
            a+=w*bool(z&bit);b+=w
        self.ps.append(a/b)
    return self.m.bit_count()<10 or self.audit or sum(w*p for w,p in zip(self.w,self.ps))>.25
 def observe(self,y):
    if y is not None:
        v=[w*(p if y else 1-p) for w,p in zip(self.w,self.ps)]
        self.w=[.98*x/sum(v)+.005 for x in v]
    self.m=(self.m<<1|int(y is not None))&((1<<768)-1)
    self.z=(self.z<<1|int(bool(y)))&((1<<768)-1)
class Fixed(Agent):
 def observe(self,y):
    super().observe(y)
    self.w=[.25]*4
