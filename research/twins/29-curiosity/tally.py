from transfer import names,parts,json,Path
from statistics import mean,stdev
rows=[json.loads(v) for v in open('transfer.jsonl')]
assert len(rows)==256
results={}
for w,name in enumerate(names):
    samples=[]
    for n,(seed,left,pick,train,held,scores) in enumerate(rows):
        assert seed==293000+n
        assert all(q in left for q,s,loss in train[w])
        out=[0]*6
        r=scores[w]
        itr=iter(r['trace'])
        assert len(r['trace'])==32
        for q,v,loss in held:
            assert q not in left
            if q==None:out=[z+loss[0] for z in out]
            else:
                actions=next(itr)
                for i,a in enumerate(actions):out[i]+=loss[a]+.5*(i>0)
        assert out==r['total']
        samples.append(r)
    def pair(j):
        d=[s['total'][5]-s['total'][j] for s in samples]
        return [mean(d),1.96*stdev(d)/16,sum(x<0 for x in d),d.count(0),sum(x>0 for x in d)]
    results[name]=dict(means=list(map(mean,zip(*(s['total'] for s in samples)))),exact=sum(s['exact'] for s in samples),vs_skip=pair(0),vs_global=pair(2),vs_fit=pair(4))
    z=results[name]
    print(name,[round(x,2) for x in z['means']],z['exact'],z['vs_global'])
Path('transfer-results.json').write_text(json.dumps(results,indent=1))
