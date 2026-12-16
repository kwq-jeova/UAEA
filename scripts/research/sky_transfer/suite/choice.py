"""Pure proposal comparison; no model, oracle, device or execution capability."""
from itertools import product

def triple(values,limit=None):
    return (isinstance(values,(list,tuple)) and len(values)==3 and
            all(type(v) is int and v>=0 and (limit is None or v<=limit) for v in values))

def calibration(job):
    if job['mode']=='auto':
        return [0,0,0],[], 'automatic'
    if job['mode']!='manual':
        return None,[], 'mode_unknown'
    unique={}
    settings=set()
    offsets=set()
    for r in job['records']:
        if any(r[k]!=job[k] for k in ['unit','version','mode']):
            continue
        rid=r['id']
        if not rid or not triple(r['keys'],3600) or not triple(r['actual']):
            return None,[], 'invalid_source'
        pair=tuple(r['keys']),tuple(r['actual'])
        if rid in unique and unique[rid]!=pair:
            return None,[], 'conflicting_id'
        unique[rid]=pair
        settings.add(pair[0])
        delta=tuple(a-b for a,b in zip(r['actual'],r['keys']))
        if not triple(delta):
            return None,[], 'invalid_offset'
        offsets.add(delta)
    ids=list(unique)
    if len(offsets)>1:
        return None,ids,'disagreement'
    if len(settings)<2:
        return None,ids,'insufficient'
    return list(next(iter(offsets))),ids,'repeated_offset'

def decide(job,*,probe=None):
    target,draft,tol=job['target'],job['draft'],job['tol']
    if not (triple(target) and type(tol) is int and 0<=tol<=2 and
            type(job['earliest']) is int and 0<=job['earliest']<=3600 and
            type(job['distinct']) is bool and all(isinstance(job[k],str) and job[k] for k in ('unit','version','mode'))):
        raise ValueError('invalid contract')
    delay,ids,reason=calibration(job)
    if probe is not None:
        if (job['mode']!='manual' or not triple(draft,3600) or not triple(probe['actual'])
            or probe['keys']!=draft or any(job[k]!=probe[k] for k in ('mode','unit','version'))):
            raise ValueError('unbound private rehearsal')
        delta=[a-b for a,b in zip(probe['actual'],draft)]
        if not triple(delta):
            raise ValueError('invalid probe')
        delay,reason,ids=delta,'simulated_current_trial',[probe['id']]
    log=dict(reason=reason,delay=delay,sources=ids,decision='hold',selected=None,alternatives=[])
    if delay is None:
        return log
    def assess(keys):
        if not triple(keys,3600):
            return dict(keys=keys,valid=False,issues=['missing_or_invalid'])
        actual=[k+d for k,d in zip(keys,delay)]
        errors=[a-t for a,t in zip(actual,target)]
        problems=[]
        if min(keys)<job['earliest']:
            problems.append('before_window')
        if job['distinct'] and len(set(keys))<len(keys):
            problems.append('simultaneous')
        if max(map(abs,errors))>tol:
            problems.append('timing')
        cost=[max(map(abs,errors)),sum(map(abs,errors)),sum(k!=v for k,v in zip(keys,draft)) if triple(draft) else 0]
        return dict(keys=list(keys),actual=actual,errors=errors,valid=not problems,issues=problems,cost=cost)
    old=log['draft']=assess(draft)
    center=[t-d for t,d in zip(target,delay)]
    log['direct']=assess(center)
    if old['valid']:
        log.update(decision='keep',selected=list(draft))
        return log
    # The allowed band gives an exhaustive finite set, not merely a local heuristic.
    axes=[range(max(job['earliest'],c-tol),min(3600,c+tol)+1) for c in center]
    pool=[assess(keys) for keys in product(*axes)]
    options=sorted((p for p in pool if p['valid']),key=lambda p:(p['cost'],p['keys']))
    log.update(considered=len(pool),admissible=len(options),alternatives=options[:3])
    if not options:
        log['decision']='infeasible'
    else:
        log.update(decision='replace' if triple(draft) else 'propose',selected=options[0]['keys'])
    return log
