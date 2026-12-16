from copy import deepcopy
from pathlib import Path
from collections import defaultdict,Counter
import json
from choice import decide,triple
from sealed_cases import judge,oracle,cases

def probe(scene):
    p=scene['public']
    if p['mode']!='manual' or not triple(p['draft'],3600):
        return None
    return dict(id='local-test',unit=p['unit'],version=p['version'],mode=p['mode'],
        keys=p['draft'],actual=[x+y for x,y in zip(p['draft'],scene['truth'])])

def trial(scene):
    p=scene['public']
    base=decide(deepcopy(p))
    fresh=probe(scene)
    tested=decide(deepcopy(p),probe=fresh) if fresh else base
    possible=oracle(scene) is not None
    before=judge(scene,p['draft'])
    direct=base.get('direct',{}).get('keys')
    direct= p['draft'] if base['decision']=='keep' else direct
    def audit(choice):
        valid=judge(scene,choice['selected'])
        return dict(valid=valid,correct_stop=not possible and choice['decision']=='infeasible',
                    held=choice['decision']=='hold',worse=before and not valid and choice['decision']!='hold',
                    wrong=choice['selected'] is not None and not valid,
                    changed=choice['selected'] is not None and choice['selected']!=p['draft'])
    return dict(scene=scene,before=before,possible=possible,direct=judge(scene,direct),history=base,
                after=audit(base),probe=fresh,tested=tested,after_probe=audit(tested))

def summary(rows):
    def show(r):
        return [len(r)]+[sum(x[k] for x in r) for k in ('possible','before','direct')]+[sum(x[s][k] for x in r) for s in ('after','after_probe') for k in ('valid','correct_stop','held','worse','wrong')]
    print('kind n feasible original direct | valid impossible held degraded wrong | with simulated rehearsal: same metrics')
    for kind in sorted(set(r['scene']['kind'] for r in rows)):
        print(kind,*show([r for r in rows if r['scene']['kind']==kind]))
    print('all',*show(rows))
    print('probes',sum(x['probe'] is not None for x in rows))

if __name__=='__main__':
    rows=[trial(x) for x in cases()]
    summary(rows)
    with open('blind-results.json','x') as out:json.dump(rows,out,ensure_ascii=False,indent=2)
