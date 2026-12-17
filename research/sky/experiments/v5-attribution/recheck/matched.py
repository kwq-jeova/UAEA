"""V4 secondary analysis only. Compare repeated model-visible task/context pairs."""
from pathlib import Path
from collections import defaultdict,Counter
import json,sys
root=Path(sys.argv[1]).resolve()
folder=Path.cwd()/'scripts/research/sky_transfer/feedback_v4'
sys.path.insert(0,str(folder))
from run import validate
from factorial import stream
data=json.loads((folder/'rtx-card.json').read_bytes())
t=validate(data)
rows=data["rows"]
pairs=defaultdict(list)
prefix=[]
for i,item in enumerate(stream(prefix)):
    pairs[item].append(i)
    prefix.append(rows[i])
print('distinct',len(pairs),Counter(map(len,pairs.values())))
groups=Counter()
for item,ids in pairs.items():
    if len(ids)>1:
        groups[tuple(sorted(r['arm'] for r in (t[i] for i in ids)))]+=1
print(groups)
idx={(r['world'],r['night'],r['arm']):r for r in t}
def loss(r):
    return sum(map(abs,r['errors']))
comp=[]
for r in t:
    if r['arm']!='mask_self':continue
    w,n=r['world'],r['night']
    s=idx[w,n,'sensor'];b=idx[w,n,'both']
    assert rows[s['index']]['input_sha']==rows[r['index']]['input_sha']
    comp.append(dict(w=w,n=n,group=[dict(arm=x['arm'],index=x['index'],advance=x['action'],error=loss(x)) for x in (s,r,b)]))
for j in range(3):
    e=[c['group'][j]['error'] for c in comp]
    print(j,sum(e),sum(e)/36,sum(v==0 for v in e))
for a,b in ((0,1),(0,2),(1,2)):
    diff=[c['group'][a]['error']-c['group'][b]['error'] for c in comp]
    print(a,b,'improve tie worse',sum(v>0 for v in diff),sum(v==0 for v in diff),sum(v<0 for v in diff),'absolute difference',sum(map(abs,diff)))
(root/'matched.json').write_text(json.dumps(comp,indent=2))
for c in comp:
    print(c['w'],c['n'],[(x['index'],x['advance'],x['error']) for x in c['group']])
