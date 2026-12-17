import json,sys
from pathlib import Path
from collections import Counter,defaultdict
base=Path(sys.argv[1]).resolve()
folder=Path.cwd()/'scripts/research/sky_transfer/feedback_v4'
sys.path.insert(0,str(folder))
from factorial import PAIRS
from run import validate
card=json.loads((folder/'rtx-card.json').read_bytes())
tr=validate(card)
idx={(r['world'],r['night'],r['arm']):r for r in tr}
def bucket(x,a,b):
    return 'own' if x==a else 'measured' if x==b else 'middle' if x==3 else 'other'
stats=defaultdict(Counter)
rows=[]
for r in tr:
    w,n,m=r['world'],r['night'],r['arm']
    if m!='both':continue
    old=r['past'][-1][2]
    sensor=next(t[3] for t in reversed(r['past']) if t[3] is not None)
    for j,(a,b,x,e) in enumerate(zip(old,sensor,r['action'],r['errors'])):
        if a==b or b!=x+e:continue
        category='old_is_mid' if a==3 else 'sensor_is_mid' if b==3 else 'distinct'
        stats[category][bucket(x,a,b)]+=1
        y=idx[w,n,'none']['action'][j]
        z=idx[w,n,'sensor']['action'][j]
        label=bucket(x,a,b)
        rows.append([w,n,j,a,b,x,y,z,category])
        if category=='distinct':
            stats['none'][bucket(y,a,b)]+=1
            stats['sensor'][bucket(z,a,b)]+=1
            stats[f'world{w}'][label]+=1
            stats['both_vs_none'][('match' if x==y else 'different')]+=1
        if a==x:stats['own_match']['none_same' if y==x else 'none_diff']+=1
for r in tr:
    w,n,m=r['world'],r['night'],r['arm']
    if m not in ('mask_self','mask_sensor'):continue
    for arm in (('sensor','both') if m=='mask_self' else ('self','both')):
        ref=idx[w,n,arm]
        a,b=[card['rows'][x['index']] for x in (r,ref)]
        stats[m+' vs '+arm][('same_input' if a['input_sha']==b['input_sha'] else 'diff_input')+('_same_action' if r['action']==ref['action'] else '_diff_action')]+=1
print(json.dumps(stats,indent=2))
(base/'conflicts.json').write_text(json.dumps(rows,indent=1))
