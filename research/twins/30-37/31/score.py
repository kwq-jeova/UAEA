from silence import *
from statistics import mean,stdev
def stats(ds):
    return [mean(ds),1.96*stdev(ds)/math.sqrt(len(ds)),sum(d<0 for d in ds),ds.count(0),sum(d>0 for d in ds)]
def score(path,keys,start):
    db=defaultdict(list)
    for j,line in enumerate(open(path)):
        seed,w,rows=json.loads(line)
        assert seed==start+j//5 and w==worlds[j%5] and len(rows)==32
        for k,v in zip(keys,zip(*rows),strict=True):
            err=sum(x[0] for x in v)
            paid=[x[1] for x in v if x[1]!=-1]
            assert all(q==-1 or (i%4==0 and q in (list(range(16)) if i<16 else list(range(8))+list(range(16,24)))) for i,(a,q) in enumerate(v))
            assert len(paid)<=8
            db[w,k].append([err+3*len(paid),err,len(paid),len(set(paid)),len({q%4 for q in paid}),sum(x[0] for x in v[16:])])
    assert j==2559
    for a,b in zip(db['group','copy'],db['mirror','copy']):assert a[1]+b[1]==512
    result={}
    for w in worlds:
        result[w]={}
        for k in keys:
            r=db[w,k]
            result[w][k]=dict(avg=list(map(mean,zip(*r))),vs={p:stats([a[0]-b[0] for a,b in zip(r,db[w,p])]) for p in keys})
        print(w,'cost',[round(result[w][k]['avg'][0],2) for k in keys])
    return result
if __name__=='__main__':
    z=score('rows.jsonl',arms,310000)
    for w in worlds:print(w,z[w]['active']['avg'],z[w]['priced']['avg'])
    Path('scores.json').write_text(json.dumps(z,indent=1))
