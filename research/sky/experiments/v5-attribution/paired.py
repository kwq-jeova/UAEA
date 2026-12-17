"""Optional 12-thread replication. Use an external folder and a clean e6896c5 checkout."""
import sys,json,hashlib,os,subprocess
from pathlib import Path
from collections import Counter
HERE=Path(__file__).resolve().parent
PIN='6c7260e47332c9a0b960481b227ab8fea3a4f0f044a00688d10c4ab9db3ef582'
BASE='e6896c53592fc54ac6bebba6b69ec18857e6dbd5'
sys.path.insert(0,str(Path.cwd()/'scripts/research/sky_transfer'))
from experiment import HEAD
from receipt import verify,require,digest
import rtx
from stage import render


def tasks():
    data=(HERE/'plan.json').read_bytes()
    require(digest(data)==PIN,'plan changed')
    plan=json.loads(data)
    require(len(plan)==12,'count')
    for w in (0,2):
        group=[x for x in plan if x['w']==w]
        require(len(set(x['msg'] for x in group))==1,'different tasks')
        require(Counter((x['owner'],x['v']) for x in group)==Counter(
            [(s,v) for s in ('自己','他人') for v in (0,6)]+[('隐去',None)]*2),'arms')
        def ctx(s,v):
            return next(x['ctx'] for x in group if x['owner']==s and x['v']==v)
        for v in (0,6):
            require(ctx('自己',v).replace('操作者自己','操作者他人')==ctx('他人',v),'owner leak')
        require(len(set(x['ctx'] for x in group))==5,'repeat')
    return plan


def grade(x,answer):
    truth={0:[1,2,4],2:[4,1,2]}[x['w']]
    row=render(dict(delay=truth,target=x['goal']),answer)
    a=[g-k for g,k in zip(x['goal'],row['keys'])] if row['accepted'] else None
    return dict(advance=a,errors=row.get('errors'),exact=a==truth,mid=a==[3]*3,
                copy_action=a==[x['v']]*3 if x['v'] is not None else None)


def main(mode,out):
    require(mode in ('run','audit','check') and sys.flags.dont_write_bytecode and not sys.flags.optimize,'mode')
    require(subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()==BASE,'base')
    rtx.check_baseline(HEAD)
    plan=tasks()
    if mode=='check':
        print('plan and execution tree verified; no inference')
        return
    require(not out.is_relative_to(Path.cwd()) and 'real-user' not in out.parts,'external path')
    writing=mode=='run'
    os.umask(0o077)
    if writing:
        out.mkdir(parents=True)
        (out/'lock.json').write_text(json.dumps(dict(base=BASE,plan=PIN,driver=digest(Path(__file__).read_bytes()))))
    require(json.loads((out/'lock.json').read_text())==dict(base=BASE,plan=PIN,driver=digest(Path(__file__).read_bytes())),'lock')
    prompts=[(x['msg'],x['ctx']) for x in plan]
    rows=[]
    def record(path,n):
        turn,=(path/'rehearsal-profiles'/f'r{n:02}'/'runs').glob('turn-*')
        r=verify(turn,*prompts[n])
        require(r['model']=='gpt-oss-20b','model')
        r['thread_sha']=digest(r.pop('thread').encode())
        r['sse_sha']=digest(next((turn/'streams').glob('*/upstream.sse')).read_bytes())
        r.update(index=n,score=grade(plan[n],r['answer']))
        rows.append(r)
    if writing:
        sys.path.insert(0,str(Path.cwd()/'scripts'))
        import h3_harness_interactive_repl as repl
        import rtx5090d_repl as managed
        require(rtx.launch(repl,managed,out,prompts,record)==0,'managed service')
    else:
        for i in range(len(plan)):
            record(out,i)
    require(len(rows)==12,'incomplete')
    for field in ('wire_sha','thread_sha','sse_sha'):
        require(len({r[field] for r in rows})==12,field)
    for field in ('tools_sha','position','params_sha'):
        require(len({r[field] for r in rows})==1,field)
    card=dict(base=BASE,plan=PIN,rows=rows)
    path=out/'card.json'
    if writing:
        with path.open('x') as fp:json.dump(card,fp,ensure_ascii=False,indent=2)
    require(json.loads(path.read_bytes())==card,'card')
    print('verified',len(rows),'exact',sum(x['score']['exact'] for x in rows))


if __name__=='__main__':
    main(sys.argv[1],Path(sys.argv[2]).resolve() if len(sys.argv)>2 else None)
