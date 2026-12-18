from probe import Seq
import random,json,statistics as st
from concurrent.futures import ProcessPoolExecutor
def trial(bits):
 s=Seq();n=[[1,1],[1,1]];last=None;v=[]
 for t,y in enumerate(bits):
    q=s.predict()
    if t>=48:v.append([int(q>=.5),int(n[last][1]>=n[last][0]),last,1-last])
    if last!=None:n[last][y]+=1
    last=y;s.learn(y)
 s.predict()
 return [''.join(map(str,bits)),[''.join(str(a[i]) for a in v) for i in range(4)],s.predict(1)-s.predict(0)]
def batch(seed):
 r=random.Random(seed);b=r.randrange(2);pre=[b]*44+[1-b]*4;r.shuffle(pre)
 draws=[r.random() for _ in range(192)]
 out={}
 for lag in [1,2,3,5,8]:
    for p in ([.1,.25,.5,.75,.9] if lag==1 else [.1,.9]):
        bits=pre[:]
        for z in draws:bits.append(bits[-lag]^int(z<p))
        out[str(lag)+'/'+str(p)]=trial(bits)
 out['iid']=trial(pre+[int(r.random()<.5) for i in draws])
 return seed,out
def show(rows):
 for k in rows[0][1]:
    stat=[]
    for seed,d in rows:
        bits,v,h=d[k]
        stat.append([sum(x==y for x,y in zip(a[t:t+96],bits[t+48:t+144]))/96 for t in [0,96] for a in v]+[h])
    def ci(a):return [round(st.mean(a),4),round(1.96*st.stdev(a)/len(a)**.5,4)]
    print(k,[round(st.mean(c),4) for c in zip(*stat)],'diff late',ci([x[4]-x[5] for x in stat]))
if __name__=='__main__':
 with ProcessPoolExecutor(5) as p,open('transfer.jsonl','x') as f:
    rows=list(p.map(batch,range(402000,402256)))
    for a in rows:f.write(json.dumps(a)+'\n')
 show(rows)
