from math import exp
rates=(0,.04,.18,.55,1.)
def pred(row,n):
 return [(row[0]+1)/(n+2)]+row[1:]
def renew(row,y):
 return [row[0]+y]+[p+a*(y-p) for p,a in zip(row[1:],rates[1:])]
def score(w,p,y,d):
 return [b*d-3*(v-y)**2 for b,v in zip(w,p)]
def avg(w,p):
 m=max(w);z=[exp(a-m) for a in w]
 return sum(a*b for a,b in zip(p,z))/sum(z)
class Agent:
 def __init__(self,kind):
    self.k=kind
    self.v=[[0,.5,.5,.5,.5] for _ in range(16)]
    self.w=[[0.]*5 for _ in range(16)]
    self.n=[0]*16
    self.good=[1.8]*16
    self.total=[2.]*16
 def act(self,x,c):
    p=pred(self.v[x],self.n[x]);w=self.w[0 if self.k=='global' else x]
    self.point=p[self.k] if isinstance(self.k,int) else avg(w,p)
    return 2 if self.good[x]/self.total[x]-c>max(self.point,1-self.point) else int(self.point>=.5)
 def learn(self,x,c,y,a):
    p=pred(self.v[x],self.n[x])
    if self.k=='local':self.w[x]=score(self.w[x],p,y,.94)
    if self.k=='global':self.w[0]=[v*.94**(1/16)-3*(b-y)**2/16 for v,b in zip(self.w[0],p)]
    self.v[x]=renew(self.v[x],y);self.n[x]+=1
    if a is not None:
        self.good[x]=.95*self.good[x]+int(a==y)
        self.total[x]=.95*self.total[x]+1
 def impact(self,x):
    p=pred(self.v[x],self.n[x])
    def out(y):
        w=score(self.w[x],p,y,.94)
        return avg(w,pred(renew(self.v[x],y),self.n[x]+1))
    return out(1)-out(0)
