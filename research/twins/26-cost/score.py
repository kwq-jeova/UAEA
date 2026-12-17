from trial import *
import glob
def total(files,ss,which):
    d={}
    for path in sorted(glob.glob(files)):
        for m,s,w,a,start,z,seq in map(json.loads,open(path)):
            assert (m,s,w,a) not in d and all(y[1]==24*y[2]+4*(y[3]+y[4]) for y in z)
            d[m,s,w,a]=start,z,seq
    assert len(d)==len(ss)*len(which)*len(worlds)*2
    report={}
    for m in (0,1):
        report[m]={}
        print(m,'costs',*which)
        for w in worlds:
            group={}
            for a in which:
                rows=[]
                for s in ss:
                    t,z,h=d[m,s,w,a]
                    t0,z0,h0=d[m,s,'stay',a]
                    assert t==t0 and z[0]==z0[0] and h[:t+1]==h0[:t+1]
                    for near in [('bad','storm','lost'),('once','swap','back')]:
                        if w in near:assert h[:t+2]==d[m,s,near[0],a][2][:t+2]
                    if w in ('swap','back'):assert h[:t+9]==d[m,s,'back',a][2][:t+9]
                    rows.append(z[1]+z[2]+z[3]+[int(h[t+1]),int(h[t+8]),int(h[t]!=h[t+1])])
                group[a]=metric(rows)
            report[m][w]=group
            print(w,*[v[1] for v in group.values()])
            if w in ('swap','once','back'):print('alt t+1/8',*[str(v[-3])+'/'+str(v[-2]) for v in group.values()])
    return report
if __name__=='__main__':
    z=total('batch*.jsonl',range(260000,260512),arms)
    open('result.json','w').write(json.dumps(z,indent=2))
