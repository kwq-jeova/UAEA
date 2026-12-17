"""No model. Historical actions remain fixed. Counterfactual scores only."""
from collections import Counter
from pathlib import Path
import json

def loss(a,b):
    return sum(abs(x-y) for x,y in zip(a,b,strict=True))

def trial(rows,mode):
    # The challenger is from the simulator. Only the scorer sees it.
    changed=rows[7]['truth']
    assert [r['n'] for r in rows]==list(range(2,33))
    ledger={'center':0,'previous':0,'last_observation':0}
    sensor=rows[0]['pred']['last_observation']
    records=[]
    for r in rows:
        n=r['n']
        proposals={'center':[3]*3,'previous':r['pred']['previous'],'last_observation':sensor}
        which=min(ledger,key=ledger.get)
        action=proposals[which]
        truth=changed if (mode=='spike' and n==6 or mode=='blind_shift' and n>=25) else r['truth']
        if mode=='archive':
            assert sensor==r['pred']['last_observation']
        losses={k:loss(v,truth) for k,v in proposals.items()}
        records.append(dict(w=r['w'],n=n,which=which,action=action,ledger=dict(ledger),
                            losses=dict(losses,adaptive=loss(action,truth))))
        if n<=24:
            sensor=truth
            for k in ledger:
                ledger[k]+=losses[k]
    return records

def main():
    rows=json.loads(Path(__file__).with_name('rules.json').read_bytes())
    for v in ('V3','V4'):
        for mode in ('archive','spike','blind_shift'):
            out=[]
            for w in range(3):
                t=trial([x for x in rows if x['version']==v and x['w']==w],mode)
                assert all(r['ledger']==t[-1]['ledger'] for r in t[-8:])
                out.extend(t)
            print(v,mode,Counter(x['which'] for x in out))
            for k in out[0]['losses']:
                e=[r['losses'][k] for r in out]
                print(k,e.count(0),sum(e),round(sum(e)/279,3))
if __name__=='__main__':main()
