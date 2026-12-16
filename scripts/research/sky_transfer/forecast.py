"""Post-hoc CPU diagnostic. No dispatch or changes to any model result."""
from experiment import HERE, read, ORDER, TARGET, estimate, observations, score
from compare import replay
import sys

def preview(mode, keys, target, history):
    if keys is None:
        return 'unparsed', None
    if mode=='auto':
        lag=(0,0,0)
    elif mode=='manual':
        if not history:
            return 'unknown',None
        try:
            lag=estimate(history)
        except ValueError:
            return 'unknown',None
    else:
        return 'unknown',None
    if len(target)!=3 or len(keys)!=3:
        raise ValueError('expected three channels')
    observed=[k+d for k,d in zip(keys,lag)]
    if observed==target:
        return 'match',None
    alternative=[t-d for t,d in zip(target,lag)]
    if min(alternative)<0:
        return 'too_late',None
    return 'mismatch',alternative

def main(path):
    rows=list(replay(read(path)))
    for n,(mode,w,arm) in enumerate(ORDER):
        records=[] if arm=='none' else observations(w)
        state,alt=preview(mode,rows[n].get('keys'),TARGET,records)
        print(n,mode,w,arm,state,alt,score(n,'灯=%d 音=%d 星=%d'%tuple(alt))['errors'] if alt else '')
if __name__=='__main__':
    main(sys.argv[1] if len(sys.argv)>1 else HERE/'bolt.json')
