from latent import Agent as Core
from math import log

def _ll(a,n):
    if a == 0 or a == n: return 0.
    return a*log(a/n)+(n-a)*log((n-a)/n)

class Agent(Core):
    def __init__(self,seed):
        super().__init__(seed)
        self._sum=[0]
        self._gap=0.
        self._ticks=0
        self._restarts=0

    def act(self):
        return super().act()

    def observe(self,y):
        z,m=self._z,self._m
        self._ticks+=1
        if y is None:
            return super().observe(y)
        # Accumulate evidence against the most confidently recurring key.
        a=b=0.
        for x,mask,v in self._bank:
            overlap=m&mask
            n=overlap.bit_count()
            if n<12:continue
            s=(.28*n+(x&z).bit_count()-1.85*((x^z)&overlap).bit_count())*min(1.,48/n)
            if s>6.:
                w=min(10.,s)-6.
                a+=w*v
                b+=w
        if b:
            p=(a+.25)/(b+.5)
            self._gap=max(0.,self._gap+log(.5/(p if y else 1-p)))
        super().observe(y)
        self._sum.append(self._sum[-1]+int(y))
        n=len(self._bank)
        if n<24:return
        # A second detector compares paid results only; unobserved steps
        # cannot vote against the existing structure.
        total=self._sum[-1]
        null=_ll(total,n)
        shift=0.
        for k in (4,8,12,18,24):
            if n-k<16:break
            old=self._sum[-k-1]
            shift=max(shift,_ll(old,n-k)+_ll(total-old,k)-null)
        if self._gap>6.8 or shift>7.6:
            self._bank=[]
            self._sum=[0]
            self._gap=0.
            self._m=self._z=0
            self._restarts+=1
