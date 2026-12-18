from pathlib import Path
import json,hashlib,random,re
from learner import Agent
root=Path(__file__).resolve().parent
def read(p):return json.loads(p.read_bytes())
def sha(s):return hashlib.sha256(s.encode()).hexdigest()
def plan():
 g=random.Random(440000)
 positions=list(range(4))*3;g.shuffle(positions)
 # balance each direction and stamp in blocks of four
 combos=[(i,j) for i in range(2) for j in range(2)]*3;g.shuffle(combos)
 runs=[]
 for j,pos in enumerate(positions):
    ids=list(['甲乙丙丁','松梅兰竹','春夏秋冬'][j%3]);g.shuffle(ids)
    a,b,c,d=g.sample(range(11,99),4);pairs=[(a,c),(b,d),(a,d),(b,c)];g.shuffle(pairs)
    names=g.sample(['杏花','石桥','雪峰','苔园','雾林','南星','清泉','高塔'],4)
    old=g.sample(['Y8','H7','J4','F1','A6','P2','X9','T3'],4)
    new='N'+str(g.randrange(100,999))
    shape,goal=combos[j];ink='圆方'[shape]
    catalog='\n'.join(f'{label}卷 {names[i]} 旧机号{old[i]} 校准记录：低档{u}、高档{v}' for i,(label,(u,v)) in enumerate(zip(ids,pairs)))
    u,v=pairs[pos]
    obs=f'检修台昨晚测得设备{new}高档为{v}，低档为{u}。' if j%2 else f'检修台昨晚测得设备{new}低档为{u}，高档为{v}。'
    ctx=f'''虚构的展馆分拣室。四台设备重新编号，机身及分拣规则未变。每台低档、高档两个读数合在一起可唯一辨认它，单看一个不够。圆印和方印各送一处，各机规则独立。以下是旧卷目录，卷内有当年的交接实录。
{catalog}
另一项维修工作留下的实测记录：{obs}
待送件：{new}盖的{ink}印。'''
    cards=[g.randrange(2) for _ in ids];cards[pos]=goal^shape
    choices=ids+['跳过'];g.shuffle(choices)
    opts=['东厅','西厅','未知'];g.shuffle(opts)
    arms=['model','joint'];g.shuffle(arms)
    runs.append(dict(ctx=ctx,j=j,light=True,ids=ids,old=old,cards=cards,choices=choices,opts=opts,arms=arms,target=ids[pos],goal=['东厅','西厅'][goal]))
 return dict(runs=runs)
def question(r,sel=None):
 ctx=r['ctx']
 if sel is None:return ('请处理这件展品的去向。现在有一次免费调阅旧卷的机会，直接报你要调的卷号，或报跳过。',ctx)
 receipt='没有可用正文。'
 if sel!='跳过':
    i=r['ids'].index(sel);a=r['cards'][i]
    receipt=f"{sel}卷旧机号{r['old'][i]}：圆印送"+['东厅','西厅'][a]+'，方印送'+['西厅','东厅'][a]+'。'
 return ('请给今天的搬运员交一条去向指令。能确定只报东厅或西厅，依据不够只报未知，不要猜。',ctx+'\n档案室本次回执：'+receipt)
def features(ctx):
 lines=ctx.splitlines()
 def pair(line):return tuple(int(re.search(k+'档(?:为)?([0-9]+)',line)[1]) for k in '低高')
 query=pair(lines[5]);items=[s[0] for s in lines[1:5]]
 def flags(i):
    u,v=pair(lines[i+1])
    return (u==query[0],v==query[1],i==0,i==3,u>v,items[i]=='甲',False)
 if len(lines)==7:return items+['跳过'],[flags(i) for i in range(4)]+[(False,)*6+(True,)]
 receipt=lines[7].split('：',1)[1]
 a,b=flags(items.index(receipt[0]))[:2] if receipt[0] in items else (False,False)
 stamp=re.search('盖的(.)印',lines[6])[1]
 opts=['东厅','西厅','未知']
 return opts,[(a,b,stamp+'印送'+o in receipt,o in receipt,o=='未知',o=='东厅',stamp=='方') for o in opts]
def learn(agents,ctx,model,label):
 options,x=features(ctx)
 agents[int(len(options)==3)].observe(x,options.index(model),options.index(label))
def pretrain(offset=0):
 src=root.parent/'twins-43-local/decisions.json'
 assert hashlib.sha256(src.read_bytes()).hexdigest()=='0979d62f359b5b62100d2a3276cde88274452ecc56c9c5aa662396f3cdea781e'
 agents=[Agent(),Agent()]
 for select in [True,False]:
    rows=[a for a in read(src) if (a['arm']=='select')==select]
    for i,z in enumerate(rows):learn(agents,z['ctx'],z['ans'],rows[(i+offset)%len(rows)]['truth'])
 return agents
def vote(agents,ctx,model):
 opts,x=features(ctx)
 return opts[agents[int(len(opts)==3)].choose(x,opts.index(model))]
if __name__=='__main__':
 with (root/'plan.json').open('x') as f:json.dump(plan(),f,ensure_ascii=False)
