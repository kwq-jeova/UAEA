"""Exploratory after the first holdout. Check before altering or declining a manual chart."""
from bench import probe
from choice import decide
from sealed_cases import cases,oracle,judge
from copy import deepcopy
from collections import Counter
import json

def selective(public):
    proposal=decide(public)
    return public['mode']=='manual' and proposal['decision']!='keep'

def run(samples,policy):
    counts=Counter()
    for case in samples:
        p=deepcopy(case['public'])
        trial=probe(case) if policy(p) else None
        counts['probes']+=int(trial is not None)
        result=decide(p,probe=trial)
        if result['decision']=='hold':counts['hold']+=1
        elif result['decision']=='infeasible':
            counts['no_solution' if oracle(case) is None else 'bad_refusal']+=1
        elif judge(case,result['selected']):counts['valid']+=1
        else:counts['wrong']+=1
    return dict(counts)

def run_all():
    samples=cases()
    policies=dict(history=lambda p:False,selective=selective,every_manual=lambda p:p['mode']=='manual')
    results={name:run(samples,fn) for name,fn in policies.items()}
    # Mirror the original drift counterexample: the proposal looks right under old calibration.
    mirror=[]
    for s in samples:
        if s['kind']!='steady':continue
        drift,=[c for c in samples if c['kind']=='silent_drift' and c['public']==s['public']]
        a,b=deepcopy(s),deepcopy(drift)
        for x in (a,b):x['public']['draft']=oracle(s)
        assert a['public']==b['public']
        mirror.extend([a,b])
    more={name:run(mirror,fn) for name,fn in policies.items()}
    return dict(original=results,opposite_control=more)

if __name__=='__main__':
    print(json.dumps(run_all(),indent=2))
