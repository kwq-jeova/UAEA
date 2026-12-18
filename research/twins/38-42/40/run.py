import alt,flux,world,json,statistics as st
from concurrent.futures import ProcessPoolExecutor
from collections import defaultdict
def play(s,k):
 a=alt.Agent() if k=='alt' else flux.Agent(k)
 acts=[];g=0;last=[0]*16;impact=[]
 for x,y,z,c in s:
    if k=='local':impact.append(round(a.impact(x),5))
    if k=='last':u=last[x];last[x]=y
    elif k=='ask':u=2
    else:
        u=a.act(x,c);assert u in (0,1,2)
        a.learn(x,c,y,z if u==2 else None)
    g+=int((z if u==2 else u)==y)-c*(u==2);acts.append(str(int(u)))
 return [round(g,4),''.join(acts),impact]
def batch(seed):
 return [dict(seed=seed,name=n,r={str(k):play(s,k) for k in ['last','ask',0,1,2,3,4,'global','local','alt']}) for n,s in world.worlds(seed).items()]
def show(rows):
 for n in sorted(set(a['name'] for a in rows)):
    t=[a['r'] for a in rows if a['name']==n]
    print(n)
    for k in t[0]:
        print(k,round(st.mean(a[k][0] for a in t),2),round(st.mean(a[k][1].count('2') for a in t),1),sum(a[k][0]>a['global'][0] for a in t),sum(a[k][0]<a['global'][0] for a in t))
if __name__=='__main__':
 with ProcessPoolExecutor(5) as pool,open('raw.jsonl','x') as f:
    rows=[]
    for a in pool.map(batch,range(400000,400128)):
        rows.extend(a)
        for row in a:f.write(json.dumps(row)+'\n')
 show(rows)
