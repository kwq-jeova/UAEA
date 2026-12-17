"""Secondary, one-step counterfactual. Keep actual prefix. Do not feed predictions back."""
from collections import defaultdict
from pathlib import Path
import json,sys
base=Path(sys.argv[1]).resolve()
folder=Path.cwd()/'scripts/research/sky_transfer'
sys.path.insert(0,str(folder/'feedback_v4'))
from run import validate
from analyze_growth import reconstruct
from trajectory import lag
def strategies(history,actual_action):
    # Estimator sees only records already projected before this task.
    old=history[-1][0]
    sensor=next(s for a,s in reversed(history) if s is not None)
    return dict(model=actual_action,center=[3]*3,previous=old,last_observation=sensor)
def grade(w,n,version,prior,action):
    preds=strategies(prior,action)
    truth=lag(w,n,'shift')
    errors={key:sum(abs(a-b) for a,b in zip(values,truth,strict=True)) for key,values in preds.items()}
    return dict(w=w,n=n,version=version,pred=preds,truth=truth,errors=errors)
def replay():
    rows=[]
    for x in validate(json.loads((folder/'feedback_v4/rtx-card.json').read_text())):
        if x['arm']!='both':continue
        rows.append(grade(x['world'],x['night'],'V4',[(a,s) for _,_,a,s in x['past']],x['action']))
    hist=defaultdict(list)
    for x in reconstruct(json.loads((folder/'continuity_v3/rtx-series.json').read_text())):
        if x['arm'] not in ('shared','shift'):continue
        w,n=x['world'],x['night']
        goal,keys,actual=x['goal'],x['outcome']['keys'],x['outcome']['actual']
        action=[g-k for g,k in zip(goal,keys)]
        assert len(hist[w])==n-1
        if n>1:rows.append(grade(w,n,'V3',hist[w],action))
        hist[w].append((action,[a-k for a,k in zip(actual,keys)] if n<=24 else None))
    for v in ['V3','V4']:
        subset=[x for x in rows if x['version']==v]
        assert len(subset)==93
        for k in subset[0]['errors']:
            errors=[x['errors'][k] for x in subset]
            print(v,k,sum(errors),round(sum(errors)/279,3),errors.count(0))
        print('misses for last',[(x['w'],x['n']) for x in subset if x['errors']['last_observation']])
    (base/'rules.json').write_text(json.dumps(rows,indent=2))
if __name__=='__main__':replay()
