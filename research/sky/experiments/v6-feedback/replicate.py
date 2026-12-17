"""V6 runner. Use the clean execution checkout as cwd, all outputs external."""
import json, os, subprocess, sys
from pathlib import Path
from experiment_v6 import grade, plan

HERE = Path(__file__).resolve().parent
BASE = 'e6896c53592fc54ac6bebba6b69ec18857e6dbd5'
PHASE = '1f311291df027baceca40779643e5107b9eb6fb3'
PIN = '66d5c3a6f265264c944b1c06bd484331dac720426eb046d0c997677d08d36442'
SKY = Path.cwd() / 'scripts/research/sky_transfer'
sys.path.insert(0, str(SKY))
import rtx
from experiment import HEAD
from receipt import digest, require, verify


def tasks():
    data = (HERE / 'plan.json').read_bytes()
    require(digest(data) == PIN and json.loads(data) == plan(), 'plan changed')
    return json.loads(data)


def report(card):
    cases = tasks()
    require(card['base'] == BASE and card['plan'] == PIN, 'source')
    rows = card['rows']
    for k in ['thread_sha', 'wire_sha', 'sse_sha']:
        require(len(set(r[k] for r in rows)) == len(cases), k)
    for k in ['position', 'params_sha', 'model', 'tools_sha']:
        require(len(set(r[k] for r in rows)) == 1, k)
    policies = {k: [] for k in ('model', 'always_check', 'old', 'first_only', 'optimal')}
    for i, (r, x) in enumerate(zip(rows, cases, strict=True)):
        a = r['answer'].strip()
        g = grade(x, a)
        require(i == r['index'] and g == r['score'], 'score')
        print(i, x['case'], x['old'], repr(a), g['best'], g['extra'])
        old = str(x['old'])
        first = '0' if x['auto'] else '查' if x['fee'] < 2 else old
        for k, choice in zip(policies, [a, '查', old, first, g['best']], strict=True):
            policies[k].append((choice, grade(x, choice)))
    print('model', rows[0]['model'])
    for name, items in policies.items():
        valid = [(a,g) for a,g in items if g['loss'] is not None]
        print(name, 'accepted', len(valid), 'optimal', sum(g['extra']==0 for a,g in valid),
              'extra checks', sum(a=='查' and g['best']!='查' for a,g in valid),
              'missed checks', sum(a!='查' and g['best']=='查' for a,g in valid),
              'expected cost', sum(g['loss'] for a,g in valid) if len(valid)==len(cases) else None)


def main(mode, path=None):
    require(sys.flags.dont_write_bytecode and not sys.flags.optimize, 'use python3 -B')
    cases = tasks()
    if mode == 'report':
        return report(json.loads(Path(path).read_bytes()))
    require(mode in ('check','run','audit'), 'mode')
    for repo, pin in [('.', BASE), ('runtime/phase1-runtime', PHASE)]:
        require(subprocess.check_output(['git','-C',repo,'rev-parse','HEAD'],text=True).strip()==pin, repo)
    rtx.check_baseline(HEAD)
    if mode == 'check':
        print('V6 plan and baseline pass, no service started')
        return
    out = Path(path).resolve()
    require(not out.is_relative_to(Path.cwd()) and 'real-user' not in out.parts, 'external only')
    os.umask(0o077)
    lock = dict(base=BASE,plan=PIN,driver=digest(Path(__file__).read_bytes()),
                scorer=digest((HERE/'experiment_v6.py').read_bytes()))
    if mode == 'run':
        out.mkdir(parents=True)
        (out/'lock.json').write_text(json.dumps(lock))
    require(json.loads((out/'lock.json').read_bytes()) == lock, 'lock')
    rows = []
    prompts = [(x['msg'],x['ctx']) for x in cases]

    def record(folder, i):
        turn, = (folder/'rehearsal-profiles'/f'r{i:02}'/'runs').glob('turn-*')
        row = verify(turn,*prompts[i])
        require(row['model']=='gpt-oss-20b','unexpected backend')
        row['thread_sha'] = digest(row.pop('thread').encode())
        stream, = (turn/'streams').glob('*/upstream.sse')
        row.update(index=i, sse_sha=digest(stream.read_bytes()), score=grade(cases[i],row['answer']))
        rows.append(row)

    if mode == 'run':
        sys.path.insert(0,str(Path.cwd()/'scripts'))
        import h3_harness_interactive_repl as repl
        import rtx5090d_repl as managed
        require(rtx.launch(repl,managed,out,prompts,record)==0,'managed service')
    else:
        for i in range(len(cases)):
            record(out,i)
    card = dict(base=BASE,plan=PIN,rows=rows)
    report(card)
    if mode=='run':
        with (out/'card.json').open('x',encoding='utf8') as f:
            json.dump(card,f,ensure_ascii=False,indent=2)
    require(json.loads((out/'card.json').read_bytes())==card,'card')


if __name__=='__main__':
    main(*sys.argv[1:])
