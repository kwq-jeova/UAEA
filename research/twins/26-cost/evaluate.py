import glob
from leave import *
d={}
for f in glob.glob('leave*.jsonl'):
    for m,s,w,a,t,z,h in map(json.loads,open(f)):
        assert (m,s,w,a) not in d and all(y[1]==24*y[2]+4*(y[3]+y[4]) for y in z)
        d[m,s,w,a]=t,z,h
assert len(d)==65536
out={}
for m in (0,1):
    print(m,*methods)
    for w in worlds:
        group={}
        for a in methods:
            r=[]
            for s in range(262000,262512):
                t,z,h=d[m,s,w,a]
                _,v,b=d[m,s,'stay',a]
                assert z[0]==v[0] and h[:t+1]==b[:t+1]
                assert set(h)<=(set('01') if a in ['legacy','belief','two'] else set('234') if a.startswith('three') else set('01234'))
                if w in ['swap','back','once']:assert h[:t+2]==d[m,s,'swap',a][2][:t+2]
                spent=z[1][1];other=d[m,s,w,'legacy'][1][1][1]
                r.append(z[1]+[h[t+16:t+32].count(str(j)) for j in range(5)]+[int(spent<other),int(spent>other)])
            group[a]=metric(r)
        print(w,*[v[1] for v in group.values()],'five',group['five'][5:])
        out[f'{m}/{w}']=group
json.dump(out,open('leave-results.json','w'),indent=1)
