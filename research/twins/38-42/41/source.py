import json,world,wild,run,statistics as st
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
class Recall(wild.Agent):
 def __init__(self,mode):
    super().__init__();self.mode=mode;self.saved=None;self.hist=[]
 def act(self,x):
    p,q=super().act(x)
    if self.saved:
        m,b=self.saved;self.bit=((x&m).bit_count()&1)^b
        if len(self.hist)==16:
            n=sum(self.hist)
            if n>=14:p=self.bit
            if n<=2 and self.mode!='direct':p=1-self.bit
    return p,q
 def learn(self,y,proposal):
    # Track future outcomes only, including when the original rule is dropped.
    if self.saved:self.hist=(self.hist+[int(y==self.bit)])[-16:]
    super().learn(y,proposal)
    if not self.saved and self.live:
        m,b=max(self.live,key=lambda k:self.live[k][0])
        if self.live[m,b][0]>=5:
            if self.mode=='placebo':m=((m<<5)|(m>>11))&65535
            self.saved=m,b
def batch(seed):
 w=world.worlds(seed);a,b,c,t,e=world.alignment(seed)
 xs,gap=w[a];_,old=w['d'];_,hard=w['f']
 _,other=world.worlds(seed+100000)[b]
 # independent new rule on this same stream
 import random
 r=random.Random(seed);m=sum(1<<i for i in r.sample(range(16),r.randint(1,3)));flip=r.randrange(2)
 other=[((x&m).bit_count()&1)^flip^int(r.random()<.1) for x in xs]
 rows=[]
 for k,tail in [('same',old),('inverted',[1-z for z in old]),('novel',other),('brief',w[c][1]),('random',gap),('hard',hard)]:
    y=old[:t]+tail[t:]
    offers=list(run.tape(xs,y));d={}
    for mode in ('base','direct','both','placebo'):
        agent=wild.Agent() if mode=='base' else Recall(mode)
        p,q,g=run.play(agent,xs,y,offers)
        d[mode]=[p,q,g,getattr(agent,'saved',None)]
        assert q==d['base'][1]
    rows.append([seed,k,t,e,''.join(map(str,y)),d])
 # matched no-initial-signal control for same
 y=w[b][1];offers=list(run.tape(xs,y));d={}
 for mode in ('base','direct','both','placebo'):
    agent=wild.Agent() if mode=='base' else Recall(mode)
    p,q,g=run.play(agent,xs,y,offers);d[mode]=[p,q,g,getattr(agent,'saved',None)]
    assert q==d['base'][1]
 rows.append([seed,'cold',t,e,''.join(map(str,y)),d])
 return rows
def show(rows):
 for k in dict.fromkeys(a[1] for a in rows):
    print(k)
    for mode in ['base','direct','both','placebo']:
        v=[]
        for _,name,t,e,y,d in rows:
            if k!=name:continue
            p,q,g,_=d[mode];b=d['base'][0]
            v.append([g,q.count('1'),*[sum(p[i]==y[i] for i in ix)/len(ix) for ix in [range(t-96,t),range(t,t+32),range(416,512)]],sum(a==z!=c for a,z,c in zip(p,y,b)),sum(c==z!=a for a,z,c in zip(p,y,b)),g-d['base'][2]])
        print(mode,[round(st.mean(x),4) for x in zip(*v)],sum(a[-1]>0 for a in v),sum(a[-1]<0 for a in v))
if __name__=='__main__':
 with ProcessPoolExecutor(6) as p,open('many-source.jsonl','x') as f:
    rows=[]
    for v in p.map(batch,range(412000,412256)):
        rows.extend(v)
        for a in v:f.write(json.dumps(a)+'\n')
 show(rows)
