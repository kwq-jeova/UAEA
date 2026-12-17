from replay import *
import glob
def stats(d):
    report={}
    for w in worlds:
        print(w)
        report[w]={}
        for a in arms:
            rows=[d[s,w,a] for s in range(241000,241512)]
            def window(i,j):return sum(sum(r[1] for r in log[i:j]) for log,_ in rows)
            switched=sum(any(r[0]!=order[0] for r in log[24:]) for log,_ in rows)
            tests=[c for _,c in rows if c]
            score=[window(24,72),window(24,32),window(64,72),switched,len(tests),sum(c[1]<0 for c in tests),sum(c[2]<0 for c in tests),sum(c[2] for c in tests)]
            paired={}
            for b in arms:
                dif=[sum(i[1]-j[1] for i,j in zip(d[s,w,a][0][24:],d[s,w,b][0][24:])) for s in range(241000,241512)]
                paired[b]=[sum(x<0 for x in dif),sum(x==0 for x in dif),sum(x>0 for x in dif)]
            report[w][a]=dict(score=score,versus=paired)
            print(a,*score,paired['one'])
    return report
if __name__=='__main__':
    print('order',order,'far',far,'practice',[sum(old[g]) for g in order])
    d={}
    for f in sorted(glob.glob('raw*.jsonl')):
        for s,w,a,log,c in map(json.loads,open(f)):
            assert (s,w,a) not in d and len(log)==72
            assert all(r[1]==24*r[2]+4*(r[3]+r[4]) for r in log)
            d[s,w,a]=log,c
    assert len(d)==20480
    assert all(log[:24]==d[s,'stay',a][0][:24] for (s,w,a),(log,c) in d.items())
    print(json.dumps(stats(d),sort_keys=True),file=open('results.json','w'))
