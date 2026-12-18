from random import Random

class Agent:
    def __init__(self,seed):
        self.rng=Random(seed)
        self.bits=[0,0]
        self.m=.5
        self.w=[.25]*4

    def act(self):
        a,b=self.bits
        seen=a|b
        n=seen.bit_count()
        prior=(b.bit_count()+.5)/(n+1)
        p=q=prior
        candidates=seen
        # End positions of matching suffixes. Missing letters neither
        # disqualify a match nor supply a bit of corroboration.
        bins=[seen]+[0]*11
        depth=0
        for _ in range(min(n,40)):
            bit=seen&-seen
            d=bit.bit_length()
            seen^=bit
            candidates&=~((a if b&bit else b)>>d)
            if not candidates:break
            witness=candidates&((a|b)>>d)
            if not witness:continue
            for j in range(depth,-1,-1):
                m=bins[j]&witness
                bins[j]^=m
                if j<11:bins[j+1]|=m
                else:bins[j]|=m
            depth=min(depth+1,11)
            while depth and not (bins[depth]&candidates):depth-=1
            if depth:
                matched=bins[depth]&candidates
                p=((b&matched).bit_count()+1.5*p)/(matched.bit_count()+1.5)
                q=((b&matched).bit_count()+.1)/(matched.bit_count()+.2)
            if depth==11:break
        self.ps=(prior,self.m,p,q)
        prob=sum(x*y for x,y in zip(self.w,self.ps))
        self.take=prob>=.25 or self.rng.random()<.10
        return self.take

    def observe(self,y):
        if self.take!=(y is not None):raise ValueError('unmatched observation')
        self.bits[0]<<=1
        self.bits[1]<<=1
        if y is not None:
            self.bits[y]|=1
            self.m+=.27*(y-self.m)
            # Relative code lengths, with a small switching budget.
            w=[x*(p if y else 1-p) for x,p in zip(self.w,self.ps)]
            z=.98/sum(w)
            self.w=[x*z+.005 for x in w]
