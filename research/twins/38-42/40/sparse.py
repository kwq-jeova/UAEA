from search import keys,Random,json,st
from time import process_time
def solve(x,y):
 sel=0;pred=[];counts=[]
 for t in range(192):
    n=min(t,32);mask=((1<<n)-1)<<(t-n)
    truth=y&mask
    def rank(i):
        z=0
        for j in keys[i]:z^=x[j]&mask
        d=(z^truth).bit_count()
        return abs(n-2*d),-i,int(2*d>n)
    best=max(map(rank,range(16)));c=16
    if sel>=16:
        prev=rank(sel);c+=1
        if prev[0]>best[0]:best=prev
    if best[0]*2<n:
        p=max(map(rank,range(16,136)));c+=120
        if p[0]>best[0] or p[0]==best[0] and -best[1]>=16:best=p
        if best[0]*2<n:
            b=max(map(rank,range(136,696)));c+=560
            best=max(best,b)
    sel=-best[1];bit=best[-1]
    for j in keys[sel]:bit^=(x[j]>>t)&1
    pred.append(str(int(bit==((y>>t)&1))));counts.append(c)
 return ''.join(pred),counts
if __name__=='__main__':
 t0=process_time();total=0;cnt=0
 for seed,rows in map(json.loads,open('search.jsonl')):
    r=Random(seed);i,j,k,l=r.sample(range(16),4);s=r.randrange(2)
    x=[r.getrandbits(192) for _ in range(16)]
    noise=sum((r.random()<.1)<<t for t in range(192));coin=r.getrandbits(192)
    for name,new in zip(['stable','flip','move','pair','triple','iid'],[x[i],~x[i],x[j],x[j]^x[k],x[j]^x[k]^x[l],coin]):
        mask=(1<<96)-1;y=((x[i]&mask)|(new&~mask))^noise^(-s)
        a,c=solve(x,y)
        assert [a,c]==rows[name][2:],(seed,name)
        total+=sum(c);cnt+=len(c)
 print(cnt,total,696*cnt,process_time()-t0)
