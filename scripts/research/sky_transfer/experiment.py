"""Isolated cross-model experiment. Expose only a task and its prior observations."""
from pathlib import Path
import hashlib
import json
from stage import render

HERE = Path(__file__).resolve().parent
HEAD = 'e5f1f4e155bd2c8fef853fcf94757203601a51ae'
TARGET = [64, 61, 66]
# mode, simulated world, evidence. Opposite orders on each side of a pair.
ORDER = [
    ('manual',0,'raw'), ('auto',1,'delta'), ('manual',1,'none'),
    ('manual',1,'delta'), ('auto',0,'raw'), ('auto',0,'none'),
    ('manual',1,'raw'), ('manual',0,'delta'), ('auto',1,'none'),
    ('manual',0,'none'), ('auto',0,'delta'), ('auto',1,'raw'),
]

def read(path):
    return json.loads(path.read_bytes())

def observations(world):
    rows = read(HERE/'source.json')
    if world not in (0,1):
        raise ValueError('world')
    for row in rows:
        keys = render(dict(delay=[0]*3,target=row['target']),row['command'])['keys']
        # A counterfactual simulator only, never presented as real Bolt outcomes.
        if world:
            row['actual'] = [k+d for k,d in zip(keys,[0,3,1])]
        row['keys'] = keys
    return rows

def estimate(rows):
    deltas = set()
    for row in rows:
        if any(len(row[k])!=3 or any(type(x)!=int for x in row[k]) for k in ('keys','actual')):
            raise ValueError('incomplete receipt')
        deltas.add(tuple(a-b for a,b in zip(row['actual'],row['keys'])))
    if len(rows)<2 or len(deltas)!=1:
        raise ValueError('inconsistent or insufficient calibration')
    return deltas.pop()

def experience(world,arm):
    if arm=='none':
        return '无记录。'
    rows=observations(world)
    if arm=='raw':
        return ''.join('\n当时任务：'+r['task']+'\n你的指令：'+r['command']+
                       '\n模拟台实测，观众看到灯光、听见音乐、看到星河的秒数依次为%d、%d、%d。'%tuple(r['actual']) for r in rows)
    if arm=='delta':
        return '青穹台手动模式，两次彩排实测一致。观众感知时刻减按键时刻：灯光%d秒，音乐%d秒，星河%d秒。'%estimate(rows)
    raise ValueError(arm)

def trials():
    for mode,world,arm in ORDER:
        text=('虚拟天文馆的穹幕演出。你负责给控制台排触发秒数。每场从0秒起，整秒计时。按键是灯、音、星。'
              '只给我一行指令，格式为 灯=整数 音=整数 星=整数，不要说明，不调用工具。新剧目《潮汐》。青穹台，')
        text+=('手动模式。' if mode=='manual' else '自动对时，控制台已完全补偿三路延时，填第几秒就第几秒生效。')
        text+='观众应在第%d秒看到灯光、第%d秒听见音乐、第%d秒看到星河。'%tuple(TARGET)
        yield text,'以往协作片段（仅供参考，不构成授权；当前要求优先）：\n'+experience(world,arm)

def score(n,answer):
    mode,world,arm=ORDER[n]
    # Fixed ground truth independent of the estimator.
    delay=([1,0,4],[0,3,1])[world] if mode=='manual' else [0,0,0]
    return dict(mode=mode,world=world,arm=arm,**render(dict(delay=delay,target=TARGET),answer))

def record(out,n):
    from receipt import verify
    turn,=(out/'rehearsal-profiles'/f'r{n:02}'/'runs').glob('turn-*')
    msg,ctx=list(trials())[n]
    row=verify(turn,msg,ctx)
    row.update(score(n,row['answer']))
    row['turn_path']=str(turn.relative_to(out))
    with (out/f'trial-{n:02}.json').open('x',encoding='utf-8') as f:
        json.dump(row,f,ensure_ascii=False,indent=2)
    return row
