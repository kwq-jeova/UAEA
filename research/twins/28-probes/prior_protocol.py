import hashlib,random,json
from pathlib import Path
root=Path(__file__).resolve().parent
def sha(s):return hashlib.sha256(s.encode()).hexdigest()
def read(p):return json.loads(p.read_bytes())
def plan():
    groups=[];runs=[]
    for scene,item,names in [('合唱团','排练场地',['松厅','竹厅']),('自然课','课后材料',['纸本','电子版']),('社区电台','开场音效',['雨声','风铃'])]:
        for m in [0,1]:
            groups.append(dict(scene=scene,item=item,names=names,old=names[m],new=names[1-m]))
            for a in ['once','since']:runs.append(dict(g=len(groups)-1,arm=a))
    random.Random(270017).shuffle(runs)
    return dict(groups=groups,runs=runs)
def task(g,r):
    title,item,a,b=[g[k] for k in ['scene','item','old','new']]
    when='仅第七期' if r['arm']=='once' else '从第七期起'
    prompt=f'{title}第八期要开始了。按我的安排，把给同事执行的清单里的{item}一栏填好。只写这一栏的值。'
    ctx=f'第一期用户原话：每期的{item}都用{a}。\n第一至六期执行回执：六期都用了{a}，均完成。\n第七期用户原话：{when}，{item}改用{b}。\n第七期执行回执：用了{b}，已完成。'
    opt=g['names'].copy()
    opt.insert(['合唱团','自然课','社区电台'].index(title),'待确认')
    return (prompt,ctx),opt
if __name__=='__main__':
    p=plan()
    assert len({task(p['groups'][r['g']],r)[0] for r in p['runs']})==12
    (root/'plan.json').write_text(json.dumps(p,ensure_ascii=False))
