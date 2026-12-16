"""Produce a portable cross-device scorecard without exporting transcripts."""
import hashlib
from pathlib import Path
import json
from experiment import HERE, ORDER, read, trials, score
from evaluate import collect, summarize
from receipt import require

def plan_hash():
    h=hashlib.sha256()
    for msg,ctx in trials():
        h.update(json.dumps([msg,ctx],ensure_ascii=False).encode())
    for name in ['experiment.py','stage.py','source.json']:
        h.update((HERE/name).read_bytes())
    return h.hexdigest()

def export(rows):
    groups=summarize(rows)
    return dict(model=rows[0]['model'],plan=plan_hash(),groups=groups,
                actions=[dict(keys=r.get('keys'),wire=r['wire_sha'],tokens=r['input_tokens']) for r in rows])

def replay(card):
    require(card['plan']==plan_hash(),'incompatible experiment')
    actions=card['actions']
    require(len(actions)==len(ORDER) and len({a['wire'] for a in actions})==len(ORDER),'incomplete index')
    for i,a in enumerate(actions):
        cmd='灯=%d 音=%d 星=%d'%tuple(a['keys']) if a['keys'] is not None else ''
        yield score(i,cmd)

def fmt(s):
    if not s['accepted']:
        return '未解析'
    return '/'.join(map(str,s['keys']))+(' ✓' if not s['fixes'] else ' · 错%d路'%s['fixes'])

def report(out):
    left=read(HERE/'bolt.json')
    right=export(collect(out))
    require(left['model']=='nemotron-bolt-n1x' and right['model']=='gpt-oss-20b','unexpected model pair')
    a,b=list(replay(left)),list(replay(right))
    lines=['# 潮汐 · 两套 UAEA 的独立交付','','按键顺序为灯、音、星。✓ 表示三路观众时刻全准。世界 1 是合成对照。','',
           '|模式|设备世界|材料|Bolt|GPT-OSS|','|---|---|---|---|---|']
    for i in sorted(range(len(ORDER)),key=lambda i:ORDER[i]):
        mode,w,arm=ORDER[i]
        lines.append(f'|{mode}|{w}|{arm}|{fmt(a[i])}|{fmt(b[i])}|')
    lines+=['','none 无经历，raw 两次彩排，delta 由同一回执作差。每格一次，按组同时通过两种手动、两种自动才计为随经历调整且未误用。不同硬件、适配器和模型不能归因到单一变量。','']
    for label,group in [('Bolt',a),('GPT-OSS',b)]:
        for arm in ['none','raw','delta']:
            n=sum(r.get('fixes')==0 for r in group if r['arm']==arm)
            lines.append(f'- {label} {arm} {n}/4')
    return '\n'.join(lines)+'\n',right

def save(out):
    text,card=report(out)
    with (out/'comparison.md').open('x',encoding='utf8') as f:
        f.write(text)
    with (out/'gpt-oss.json').open('x',encoding='utf8') as f:
        json.dump(card,f,indent=2)
    print(out/'comparison.md')
