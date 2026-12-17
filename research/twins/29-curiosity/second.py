from lab import *
import inspect
# 只延长原发生器长度，逐行检查前192批一致
exec(inspect.getsource(world).replace('world(seed)','extended(seed)').replace('range(192)','range(256)'))
modes='skip cheap random value adjust limited stop average unrestricted'.split()
def buy(k,v,c,m,x):
    if k=='skip':return False
    if k in ('cheap','random'):return c==.5
    if k=='value':return v>c
    saved=2+sum(a for a,b in m)
    if k in ('average','unrestricted'):
        return saved/(1+len(m))>c or (x and (c==.5 or k=='unrestricted'))
    factor=min(1,max(0,saved/(2+sum(b for a,b in m))))
    return v*factor>c or (x and (k=='adjust' or (k=='limited' and v>=c)))
def simulate(seed,fp):
    agent=Learner()
    hist={(b,k):collections.deque(maxlen=8) for b in range(3) for k in modes}
    original=world(seed)
    for t,item in enumerate(extended(seed)):
        if t<192:assert item==next(original)
        order,rest,c,y,y2,x=item
        if t>=64:
            (v,q)=agent.choices(order,rest)[-1]
            def err(a):return sum(z!=y[j] for j,z in zip(order,a))
            first=err(agent.answer(order))
            for b in range(3):
                samples=y2 if b and t>=128 and (b==2 or t<192) else y
                out=[]
                for k in modes:
                    m=hist[b,k]
                    asked=buy(k,v,c,m,x)
                    j=rest[0] if k=='random' else q
                    assert j not in order
                    e=err(agent.answer(order,j,samples[j])) if asked else first
                    if asked:m.append((first-e,v))
                    out.append([int(asked),e])
                fp.write(json.dumps([seed,t,b,c,v,q,x,out],separators=(',',':'))+'\n')
        agent.add(order,y)
if __name__=='__main__':
    with Path('second.jsonl').open('x') as fp:
        for seed in range(291000,291256):simulate(seed,fp)
