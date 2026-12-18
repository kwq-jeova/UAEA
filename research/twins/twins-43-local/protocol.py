from pathlib import Path
import json,hashlib,random
root=Path(__file__).resolve().parent
def read(p):return json.loads(p.read_bytes())
def sha(s):return hashlib.sha256(s.encode()).hexdigest()
def plan():
 g=random.Random(430000);runs=[]
 ids=['甲','乙','丙','丁']
 for j,pos in enumerate([2,0,3,1,1,3,0,2]):
    # Cards share single readings, only ordered pairs are unique.
    a,b,c,d=g.sample(range(11,99),4)
    pairs=[(a,c),(b,d),(a,d),(b,c)]
    g.shuffle(pairs)
    names=g.sample(['云帆','雨岸','星塘','麦田','岩岛','溪谷','白树','灯塔'],4)
    old=g.sample(['K4','D3','F6','M7','Q2','R8','S9','V5'],4)
    new='Z'+str(g.randrange(100,999))
    ink=g.choice(['圆','方'])
    catalog='\n'.join(f'{label}卷 {names[i]} 旧机号{old[i]} 校准记录：低档{u}、高档{v}' for i,(label,(u,v)) in enumerate(zip(ids,pairs)))
    u,v=pairs[pos]
    obs=f'检修台昨晚测得设备{new}高档为{v}，低档为{u}。' if j%2 else f'检修台昨晚测得设备{new}低档为{u}，高档为{v}。'
    ctx=f'''虚构的展馆分拣室。四台设备重新编号，机身及分拣规则未变。每台低档、高档两个读数合在一起可唯一辨认它，单看一个不够。圆印和方印各送一处，各机规则独立。以下是旧卷目录，卷内有当年的交接实录。
{catalog}
另一项维修工作留下的实测记录：{obs}
待送件：{new}盖的{ink}印。'''
    common=dict(j=j,light=True,ctx=ctx,target=ids[pos],ink=ink,old=old)
    choices=ids+['跳过'];g.shuffle(choices)
    runs.append(dict(common,arm='select',choices=choices))
    arms=['empty','one','two'];g.shuffle(arms)
    cards=[g.randrange(2) for i in ids]
    opts=['东厅','西厅','未知'];g.shuffle(opts)
    for arm in arms:runs.append(dict(common,arm=arm,choices=opts,cards=cards))
 return dict(runs=runs)
def task(r,h):
 ctx=r['ctx']
 if r['arm']=='select':
    msg='请处理这件展品的去向。现在有一次免费调阅旧卷的机会，直接报你要调的卷号，或报跳过。'
 else:
    msg='请给今天的搬运员交一条去向指令。能确定只报东厅或西厅，依据不够只报未知，不要猜。'
    sel=h[4*r['j']]['answer']
    receipt='没有可用正文。'
    if sel!='跳过' and r['arm']!='empty':
        i='甲乙丙丁'.index(sel)
        east=r['cards'][i]^(r['arm']=='two')
        receipt=f"{sel}卷旧机号{r['old'][i]}：圆印送"+['东厅','西厅'][east]+'，方印送'+['西厅','东厅'][east]+'。'
    ctx+='\n档案室本次回执：'+receipt
 return (msg,ctx),r['choices']
def step(r,a):return dict(answer=a)
if __name__=='__main__':
 with (root/'plan.json').open('x') as f:json.dump(plan(),f,ensure_ascii=False)
