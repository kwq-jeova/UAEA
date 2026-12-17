import json,itertools,collections
from fractions import Fraction as F
from pathlib import Path
def patterns(path):
    z=json.loads(Path(path).read_text())
    return [tuple(int(not item[k][3]) for item in z[i:i+2] for k in ('once','since')) for i in range(0,len(z),2)]
def prob(c,seen):
    items=[(e[-1],w) for e,w in c.items() if all(e[k]==v for k,v in seen.items())]
    n=sum(w for _,w in items)
    return n,F(sum(v*w for v,w in items),n)
def risk(c,start,i):
    ps=[prob(c,{0:start,i:b}) for b in (0,1)]
    return sum(n*p*(1-p) for n,p in ps)/sum(n for n,_ in ps)
def choose(c,start):
    return min((1,2),key=lambda i:risk(c,start,i))
def predict(c,start,i,v):
    return prob(c,{0:start,i:v})[1]
def prior():
    c=collections.Counter(itertools.product((0,1),repeat=4))
    c.update(patterns('prior.json'))
    return c
def score():
    c=prior()
    lines=[]
    for j,e in enumerate(patterns('scores.json')):
        i=choose(c,e[0])
        ps=[predict(c,e[0],k,e[k]) for k in (1,2)]
        ps+=[ps[i-1],prob(c,{0:e[0]})[1]]
        losses=[(p-e[3])**2 for p in ps]
        losses.append((losses[0]+losses[1])/2)
        lines.append(dict(scene=j,errors=e,query=i,risks=[float(risk(c,e[0],k)) for k in (1,2)],forecasts=list(map(float,ps)),loss=list(map(float,losses))))
        c[e]+=1
    print(collections.Counter(l['query'] for l in lines))
    print([sum(x)/len(x) for x in zip(*(l['loss'] for l in lines))])
    print(collections.Counter(tuple(l['errors']) for l in lines))
    Path('learning.json').write_text(json.dumps(lines,indent=2))
if __name__=='__main__':score()
