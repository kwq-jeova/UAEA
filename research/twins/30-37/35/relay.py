from bench import *
from worlds import worlds
from tiny import Agent
def advance(a,z):
 m=0
 for i,y in enumerate(z):
    x=a.act()
    m|=int(x)<<i
    a.observe(y if x else None)
 return hex(m)
def pack(a):
 assert not a._z&~a._m
 return a._m.to_bytes(32,'little')+a._z.to_bytes(32,'little')
def rebuild(b,seed):
 assert len(b)==64
 a=Agent(seed);a._m=int.from_bytes(b[:32],'little');a._z=int.from_bytes(b[32:],'little')
 assert pack(a)==b
 return a
def part1(j):
 out=[]
 for label,z in worlds(353000+j,640).items():
    a=Agent(753000+j)
    advance(a,z[:384])
    b=pack(a)
    a._rng=Random(853000+j)
    out.append([j,label,b.hex(),advance(a,z[384:])])
 return out
def part2(arg):
 j,blocks=arg
 out=[]
 sh=list(range(256));Random(653000+j).shuffle(sh)
 for label,z in worlds(353000+j,640).items():
    seed=853000+j
    b,other=blocks[label]
    a=rebuild(b,seed)
    def perm(m):return sum(((m>>v)&1)<<i for i,v in enumerate(sh))
    a._m,a._z=perm(a._m),perm(a._z)
    out.append([j,label,''.join(map(str,z[384:])),[advance(rebuild(c,seed),z[384:]) for c in (b,bytes(64),pack(a),other)]])
 return out
if __name__=='__main__':
 if sys.argv[1]=='encode':
    with ProcessPoolExecutor(6) as pool,open('reference.json','x') as f:json.dump(sum(pool.map(part1,range(128)),[]),f)
 elif sys.argv[1]=='split':
    rows=json.load(open('reference.json'))
    with open('payload.bin','xb') as f:
        for j,l,h,m in rows:f.write(bytes.fromhex(h))
 elif sys.argv[1]=='decode':
    data=Path('payload.bin').read_bytes()
    labels=list(worlds(353000,640))
    assert len(data)==128*len(labels)*64
    def get(j,k):
        p=(j*len(labels)+k)*64
        return data[p:p+64]
    with ProcessPoolExecutor(6) as pool,open('decoded.json','x') as f:
        args=[(j,{l:(get(j,k),get(j^1,k)) for k,l in enumerate(labels)}) for j in range(128)]
        json.dump(sum(pool.map(part2,args),[]),f)
 elif sys.argv[1]=='check':
    a=json.load(open('reference.json'));b=json.load(open('decoded.json'))
    assert len(a)==len(b)==896 and all(x[:2]==y[:2] and x[3]==y[3][0] for x,y in zip(a,b))
    for l in sorted({x[1] for x in a}):
        rows=[[val(m,list(map(int,z)))[0] for m in ms] for j,t,z,ms in b if t==l]
        print(l,[round(statistics.mean(v),2) for v in zip(*rows)],sum(r[0]>r[1] for r in rows),sum(r[0]<r[1] for r in rows))
