import world,statistics as st,json
from collections import defaultdict
samples=defaultdict(list)
for seed,k,arm,p,q,g in map(json.loads,open('raw.jsonl')):
 if arm not in ['wild','retire','56'] or k not in ['a','b','c','f']:continue
 _,_,_,t,e=world.alignment(seed)
 y=world.worlds(seed)[k][1]
 samples[k,arm].append([q[t:].find('1'),sum(int(p[i])==y[i] for i in range(416,512))/96,sum(int(p[i])==y[i] for i in range(t,e))/(e-t),q[t:e].count('1')])
for k,v in samples.items():print(k,sum(a[0]<0 for a in v),[round(st.mean(l),4) for l in zip(*v)])
stats=defaultdict(list)
for seed,k,t,e,y,d in map(json.loads,open('return.jsonl')):
 for arm in ['base','both']:
    p=d[arm][0]
    stats[k,arm].append([sum(a==b for a,b in zip(p[i:i+8],y[i:i+8])) for i in range(t-32,t+128,8)])
for k,v in stats.items(): print(k,[round(st.mean(l)/8,3) for l in zip(*v)])
