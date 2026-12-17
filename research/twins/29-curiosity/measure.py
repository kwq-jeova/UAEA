from flip import worlds,arms,collections,Path,json
from statistics import mean,stdev
data=collections.defaultdict(lambda:collections.defaultdict(lambda:[0]*6))
for n,line in enumerate(open('flip.jsonl')):
    seed,t,b,*row=json.loads(line)
    if t<128:continue
    for k in range(5) if b==-1 else [b]:
        for mode in ('whole','last') if t>=192 else ('whole',):
            for i,a in enumerate(arms):
                z=data[mode,k,a][seed]
                z[5]+=1
                if b==-1:z[0]+=row[0];continue
                q,s,actions,loss=row
                assert actions[2] in (0,1+s) and actions[1]==1+s
                u=actions[i]
                z[0]+=loss[u]+.5*(i>0)
                z[1]+=loss[u]-loss[0]
                z[2]+=int(u==2-s)
                z[3]+=int(u==1+s)
                z[4]+=int(u==0)
assert n+1==256*96*6
d={}
for mode in ['whole','last']:
    d[mode]={}
    for k,w in enumerate(worlds):
        part=d[mode][w]={}
        for a in arms:
            col=data[mode,k,a]
            assert len(col)==256
            assert all(z[5]==(128 if mode=='whole' else 64) and sum(z[2:5])==z[5]//2 for z in col.values())
            diff=[z[0]-data[mode,k,'gate'][seed][0] for seed,z in col.items()]
            part[a]=dict(stats=list(map(mean,zip(*col.values()))),vs_gate=[mean(diff),1.96*stdev(diff)/16,sum(x<0 for x in diff),diff.count(0),sum(x>0 for x in diff)])
        print(mode,w,[round(part[a]['stats'][0],1) for a in arms],part['pool'])
Path('mirror.json').write_text(json.dumps(d,indent=1))
