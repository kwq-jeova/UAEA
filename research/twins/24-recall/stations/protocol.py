import prior
from prior import read,root,sha,json,random
def plan():
    groups=[g for g in prior.plan()['groups'] if g['world']=='stable']
    runs=[dict(g=i,arm=a) for i in range(len(groups)) for a in ['original','reverse']]
    random.Random(250001).shuffle(runs)
    return dict(groups=groups,runs=runs)
def task(g,r):
    (m,c),opts=prior.task(g,r)
    if r['arm']=='reverse':
        title,a,b=c.splitlines()
        c='\n'.join([title,b,a])
    return (m,c),opts
if __name__=='__main__':
    p=plan()
    assert len({task(p['groups'][r['g']],r)[0] for r in p['runs']})==12
    (root/'plan.json').write_text(json.dumps(p,ensure_ascii=False))
