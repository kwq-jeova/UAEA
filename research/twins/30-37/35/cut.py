from relay import *
def cut(j):
 out=[]
 for l,z in worlds(354000+j,640).items():
    if l not in ('w4','w5'):continue
    a=Agent(754000+j)
    advance(a,z[:384])
    recent=(1<<64)-1;full=(1<<256)-1
    masks=[full,recent,full^recent,0,full^(((1<<192)-1)<<32)]
    row=[j,l,pack(a).hex(),(a._m&recent).bit_count(),''.join(map(str,z[384:])),[]]
    for mask in masks:
        b=rebuild(pack(a),854000+j);b._m&=mask;b._z&=mask
        row[-1].append(advance(b,z[384:]))
    out.append(row)
 return out
if __name__=='__main__':
 with ProcessPoolExecutor(6) as pool,open('cut.json','x') as f:
    rows=sum(pool.map(cut,range(512)),[]);json.dump(rows,f)
 for l in ['w4','w5']:
    for r in [0,10]:
        xs=[[val(m,list(map(int,z))) for m in ms] for j,k,b,n,z,ms in rows if k==l and n>=r]
        print(l,r,len(xs),[[round(statistics.mean(x[i][t] for x in xs),2) for t in (0,3)]+[sum(x[i][0]>x[0][0] for x in xs),sum(x[i][0]<x[0][0] for x in xs)] for i in range(5)])
