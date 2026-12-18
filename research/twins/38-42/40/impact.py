import json,world,statistics as st
from collections import defaultdict
rows={(r['seed'],r['name']):r['r'] for r in map(json.loads,open('raw.jsonl'))}
data=defaultdict(list)
for seed in range(400000,400128):
 w=world.worlds(seed);s,l,g,t,xs=world.alignment(seed)
 assert w[s][:t]==w[l][:t]
 for u,v in zip(w[s],w[l]):assert (u[0],u[3])==(v[0],v[3])
 for k in ['local','global','2']:
    assert rows[seed,s][k][1][:t]==rows[seed,l][k][1][:t]
 for b in (t,1280):
    for changed in (True,False):
        ix=[i for i in range(b,b+256) if (w[l][i][0] in xs)==changed]
        z=[st.mean(rows[seed,k]['local'][2][i] for i in ix) for k in (s,l)]
        data[b==t,changed].append(z[1]-z[0])
for k,v in data.items():print(k,st.mean(v),st.stdev(v)/len(v)**.5,sum(x>0 for x in v))
