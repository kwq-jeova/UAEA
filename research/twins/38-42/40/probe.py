import flux,alt,random,json,statistics as st
from concurrent.futures import ProcessPoolExecutor
from collections import defaultdict
class Seq:
 def __init__(self):
    self.v=[0]+[.5]*4;self.w=[0.]*11;self.h='';self.n=0;self.tab={}
 def predict(self,y=None):
    row=self.v;w=self.w;n=self.n;h=self.h
    if y!=None:
        w=flux.score(w,self.p,y,.94);row=flux.renew(row,y);h=(h+str(y))[-6:];n+=1
    p=flux.pred(row,n)
    for k in range(1,7):
        if len(h)<k:p.append(.5);continue
        key=h[-k:];a,b=self.tab.get(key,(0,0))
        if y!=None and self.h.endswith(key):a+=y;b+=1
        p.append((a+.5)/(b+1))
    if y==None:self.p=p
    return flux.avg(w,p)
 def learn(self,y):
    self.w=flux.score(self.w,self.p,y,.94)
    for k in range(1,len(self.h)+1):
        key=self.h[-k:];a,b=self.tab.get(key,(0,0));self.tab[key]=(a+y,b+1)
    self.h=(self.h+str(y))[-6:];self.n+=1;self.v=flux.renew(self.v,y)
def trial(bits):
 seq=Seq();l=flux.Agent('local');a=alt.Agent()
 sc=[[0]*5 for _ in range(3)];imp=[]
 for t,y in enumerate(bits):
    q=seq.predict();l.act(0,1);v=a.act(0,1);assert v!=2
    if t>=48:
        for j,b in enumerate([t<56,t>=80,True]):
            if b:
                for i,h in enumerate([int(l.v[0][0]*2>=t),int(l.v[0][2]>=.5),int(l.point>=.5),v,int(q>=.5)]):sc[j][i]+=int(h==y)
        if t-48 in [0,4,8,16,32]:imp.append([l.impact(0),seq.predict(1)-seq.predict(0)])
    seq.learn(y);l.learn(0,1,y,None);a.learn(0,1,y,None)
 seq.predict();imp.append([l.impact(0),seq.predict(1)-seq.predict(0)])
 return sc,imp
def batch(seed):
 rng=random.Random(seed);rows=[]
 for j in range(16):
    b=rng.randrange(2);a=rng.randrange(2)
    pre=[b]*44+[1-b]*4;rng.shuffle(pre)
    for k,s in [('stable',[b]*44+[1-b]*4),('flip',[b]*4+[1-b]*44),('alternating',[a,1-a]*24),('shuffled',[a,1-a]*24)]:
        if k!='alternating':rng.shuffle(s)
        rows.append([seed,j,k,''.join(map(str,pre+s)),*trial(pre+s)])
 return rows
def show(rows):
 for k in ['stable','flip','alternating','shuffled']:
    r=[x for x in rows if x[2]==k]
    print(k,[[round(st.mean(x[4][i][j]/n for x in r),4) for j in range(5)] for i,n in enumerate([8,16,48])])
    print('signed impact',[[round(st.mean(x[5][i][j] for x in r),4) for i in range(6)] for j in range(2)])
if __name__=='__main__':
 with ProcessPoolExecutor(6) as pool,open('probe.jsonl','x') as f:
    rows=[]
    for a in pool.map(batch,range(401000,401256)):
        for row in a:f.write(json.dumps(row)+'\n')
        rows.extend(a)
 show(rows)
