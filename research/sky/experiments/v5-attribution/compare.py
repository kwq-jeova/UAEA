"""CPU-only evaluator of a sanitized rehearsal card."""
import json,sys
from pathlib import Path
from paired import tasks,grade,PIN,BASE
def analyze(path):
    c=json.loads(path.read_bytes())
    assert c['plan']==PIN and c['base']==BASE
    groups={}
    scores=[]
    for i,(x,r) in enumerate(zip(tasks(),c['rows'],strict=True)):
        s=grade(x,r['answer'])
        assert s==r['score'] and r['index']==i
        groups.setdefault((x['w'],x['owner'],x['v']),[]).append(s['advance'])
        scores.append(s)
        print(i,x['w'],x['owner'],x['v'],r['answer'],s['advance'],s['errors'])
    print('model',set(r['model'] for r in c['rows']))
    for k in ('exact','mid','copy_action'):
        v=[s[k] for s in scores if s[k] is not None]
        print(k,sum(v),len(v))
    errors=[e for s in scores for e in (s['errors'] or [])]
    print('accepted channels',len(errors),'exact',errors.count(0),'MAE',sum(map(abs,errors))/len(errors) if errors else None)
    def diff(pairs):
        d=[b-a for l,r in pairs if l and r for a,b in zip(l,r)]
        print('delta',d,'increased',sum(x>0 for x in d),'same',d.count(0),'decreased',sum(x<0 for x in d))
    for owner in ('自己','他人'):
        print(owner,'6 minus 0')
        diff([(groups[w,owner,0][0],groups[w,owner,6][0]) for w in (0,2)])
    print('other minus self')
    diff([(groups[w,'自己',v][0],groups[w,'他人',v][0]) for w in (0,2) for v in (0,6)])
    print('masked repeat')
    diff([groups[w,'隐去',None] for w in (0,2)])
if __name__=='__main__':
    if not __debug__: raise SystemExit('no -O')
    analyze(Path(sys.argv[1]))
