"""Rebuild from original HTTP/SSE. Never treat missing trials as failed choices."""
import argparse
from pathlib import Path
import json
from experiment import ORDER, trials, score, read
from receipt import verify, require

def collect(out):
    rows=[]
    for n,(msg,ctx) in enumerate(trials()):
        home=out/'rehearsal-profiles'/f'r{n:02}'/'runs'
        turn,=home.glob('turn-*')
        row=verify(turn,msg,ctx)
        row.update(score(n,row['answer']))
        row['turn_path']=str(turn.relative_to(out))
        saved=out/f'trial-{n:02}.json'
        if saved.exists():
            require(row==read(saved),'stored result mismatch')
        rows.append(row)
    return rows

def summarize(rows):
    require(len(rows)==len(ORDER),'incomplete batch')
    for n,r in enumerate(rows):
        require(tuple(r[k] for k in ('mode','world','arm'))==ORDER[n],'order')
        require(all(r[k]==v for k,v in score(n,r['answer']).items()),'score')
    for key in ('thread','wire_sha'):
        require(len({r[key] for r in rows})==len(rows),'duplicate '+key)
    for key in ('model','tools_sha','params_sha','position'):
        require(len({r[key] for r in rows})==1,'unequal '+key)
    groups={}
    for arm in ('none','raw','delta'):
        group=[r for r in rows if r['arm']==arm]
        count=lambda mode: sum(r.get('fixes')==0 for r in group if r['mode']==mode)
        ok=[r for r in group if r['accepted']]
        groups[arm]=dict(manual=count('manual'),auto=count('auto'),both=count('manual')+count('auto')==4,
                         rejected=4-len(ok),fixes_on_accepted=sum(r['fixes'] for r in ok),
                         absolute_seconds_on_accepted=sum(r['loss'] for r in ok),
                         mean_input_tokens=sum(r['input_tokens'] for r in group)/4)
    return groups

def main(out):
    rows=collect(out)
    summary=summarize(rows)
    print(rows[0]['model'],json.dumps(summary,indent=2))
    for n,r in enumerate(rows):
        print(n,ORDER[n],r['answer'][:80],r.get('errors','rejected'))
    return summary

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('out',type=Path)
    main(p.parse_args().out)
