from fork import *
import mix
from tiny import Agent as Tiny
from latent import Agent as Full
def batch2(j):
 r=Random(352000+j)
 p=4*r.randint(4,14)
 def gen():
    a=set(r.sample(range(p),p//4))
    return [int(i%p in a) for i in range(704)]
 a=gen();b=gen()
 result=[]
 for k,cls in [('mix',mix.Agent),('fixed',mix.Fixed),('tiny',Tiny),('full',Full)]:
    agent=cls(852000+j)
    before=play(agent,a[:320])[0]
    for d in [0,64,192,384]:
        future=b[320:320+d]+a[320+d:]
        inst=deepcopy(agent)
        m=play(inst,future)[0]
        result.append([j,k,d,before,m,''.join(map(str,future))])
 return result
if __name__=='__main__':
 with ProcessPoolExecutor(6) as pool,open('follow.jsonl','x') as f:
    for group in pool.map(batch2,range(96)):
        for row in group:f.write(json.dumps(row)+'\n')
 rows=[json.loads(x) for x in open('follow.jsonl')]
 for d in [0,64,192,384]:
    vals={k:[utility(z,[m]) for j,arm,t,b,m,z in rows if arm==k and t==d] for k in ('mix','fixed','tiny','full')}
    for k,v in vals.items():
        print(d,k,*[round(statistics.mean(sum(x[s]) for x in v),2) for s in (slice(None),slice(d),slice(d,d+64))],sum(sum(x)>sum(y) for x,y in zip(v,vals['fixed'])),sum(sum(x)<sum(y) for x,y in zip(v,vals['fixed'])))
