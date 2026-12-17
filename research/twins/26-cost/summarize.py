from probe import *
import glob
def score(files,ss,methods):
    d={}
    for path in sorted(glob.glob(files)):
        for m,s,w,a,start,z,seq in map(json.loads,open(path)):
            assert (m,s,w,a) not in d and all(y[1]==24*y[2]+4*(y[3]+y[4])+12*y[5] for y in z)
            d[m,s,w,a]=start,z,seq
    assert len(d)==len(ss)*len(methods)*len(worlds)*2
    out={}
    for m in (0,1):
        print(m,*methods)
        for w in worlds:
            group={}
            for a in methods:
                rows=[]
                for s in ss:
                    t,z,h=d[m,s,w,a]
                    t0,z0,h0=d[m,s,'stay',a]
                    if a=='shuffle':
                        assert z[1][5]==d[m,s,w,'active'][1][1][5]
                    else:
                        assert t==t0 and z[0]==z0[0] and h[:t]==h0[:t]
                        if w in ('swap','once','back'):assert h[:t+1]==d[m,s,'swap',a][2][:t+1]
                    rows.append(z[1]+z[2]+z[3]+[int(h[t]),int(h[t+1]),int(h[t+8])])
                group[a]=metric(rows)
            print(w,*[v[1] for v in group.values()],'active',group['active'][2],group['active'][5])
            out[f'{m}/{w}']=group
    return out
if __name__=='__main__':
    json.dump(score('probe*.jsonl',range(261000,261512),modes),open('probe-results.json','w'),indent=1)
