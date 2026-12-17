from contrast import *
import glob
def tally():
    d={}
    for f in sorted(glob.glob('mirror*.jsonl')):
        for m,s,w,a,log,diff in map(json.loads,open(f)):
            assert len(log)==72 and all(r[1]==24*r[2]+4*(r[3]+r[4]) for r in log)
            assert (m,s,w,a) not in d
            d[m,s,w,a]=log[:24],sum(r[1] for r in log[24:]),diff
    assert len(d)==46080
    report={}
    for m in (0,1):
        order,old,arms=prepare(m)
        print('first',m,'order',order,'far',arms['far'],*arms)
        report[m]={}
        ss=range(242000,242512)
        for w in x.worlds:
            group={};prices=[]
            for a in arms:
                assert all(d[m,s,w,a][0]==d[m,s,'stay',a][0] for s in ss)
                ds=[d[m,s,w,a][2] for s in ss if d[m,s,w,a][2]!=None]
                total=sum(d[m,s,w,a][1] for s in ss)
                prices.append(total)
                pair=[d[m,s,w,a][1]-d[m,s,w,'far'][1] for s in ss]
                group[a]=dict(cost=total,last=len(ds),validated=sum(u<0 for u in ds),vs_far=[sum(u<0 for u in pair),sum(u==0 for u in pair),sum(u>0 for u in pair)])
            print(w,*prices,'simple vs far',group['simple']['vs_far'],'last',group['far']['last'],group['far']['validated'])
            report[m][w]=group
    return report
if __name__=='__main__':
    with open('contrast-results.json','w') as f:json.dump(tally(),f,indent=1)
