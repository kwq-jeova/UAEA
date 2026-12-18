# Reproduce every selection without loading a future label into the selector.
from trial import world,train,all5,expand
from random import Random
import json
def blind(files,bridge):
    pool=expand([train(bridge,all5[:2516])[0]])
    previews=[h[:16] for h in files]
    fits=[train(h,pool) for h in previews]
    def count(h,r):return sum((((x&r[0]).bit_count()&1)^r[1])==y for x,y in h)
    scores=[count(h,r) for h,r in zip(previews,fits)]
    best=scores.index(max(scores))
    opened=scores[best]>=15
    return best,opened,opened and count(files[best][16:],fits[best])>=12
for path in ('choose.jsonl','follow.jsonl'):
 n=0
 for line in open(path):
    seed,k,pos,_,best,_,_,op,used=json.loads(line)
    w=world.worlds(seed);files=[world.worlds(seed*20+j)['a'][0] for j in range(16)]
    if k!='null':files[pos]=w[k][0]
    assert blind(files,w['a'][1])==(best,op,used)
    n+=1
 print(path,n)
