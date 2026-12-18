import math, random
class Agent:
    def __init__(self,seed):
        self.r=random.Random(seed)
        self.t=0
        self.past=[]
        self.counts=[]
        self.n=self.s=0
    def act(self):
        mu=(self.s+1)/(self.n+4)
        mass=1.
        val=mu
        for i,x in self.past:
            a,b,c,d=self.counts[self.t-i-1]
            n=a+b+c+d
            if not n: continue
            # both polarities, covariance relative to support
            z=(a*d-b*c)/math.sqrt((a+b+1)*(a+c+1)*(b+d+1)*(c+d+1))
            w=math.expm1(min(12.,z*z*n*.38))
            h,m=(d,c+d) if x else (b,a+b)
            mass+=w
            val+=w*(h+3*mu)/(m+3)
        return val/mass>.25 or self.r.random()<.14
    def observe(self,y):
        self.counts.append([0]*4)
        if y is not None:
            for i,x in self.past:
                self.counts[self.t-i-1][2*x+y]+=1
            self.past.append((self.t,y))
            self.n+=1
            self.s+=y
        self.t+=1
