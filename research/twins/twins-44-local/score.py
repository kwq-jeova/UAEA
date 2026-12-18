from protocol import *
from collections import Counter,defaultdict
def check(ctx):
 lines=ctx.splitlines()
 def key(s):return tuple(int(re.search(v+r'档为?(\d+)',s)[1]) for v in ['低','高'])
 name,=[s[0] for s in lines[1:5] if key(s)==key(lines[5])]
 if len(lines)==7:return name
 rel=lines[7].split('：',1)[1]
 if not rel.startswith(name+'卷'):return '未知'
 return re.search(re.search('盖的(.)印',lines[6])[1]+'印送(.厅)',rel)[1]
def judge():
 stats=defaultdict(Counter);records=[];index=0;sel=defaultdict(int)
 def wire(idx,args,a):
    key=f'r{idx:03}';z=read(root/(key+'.json'))
    turn,=(root/'rehearsal-profiles'/key/'runs').glob('turn-*')
    req=read(turn/'actual-projected-request-1.json')
    assert z['answer'].strip()==a and req['input'][17]['content'][0]['text']==args[1] and read(turn/'input.json')['text']==args[0]
    assert req['temperature']==.6
 for j,r in enumerate(plan()['runs']):
    path=root/f'pair-{j:02}.json'
    if not path.exists():break
    t=read(path);m=t['choice'];v=t['sel'];b=v['live']
    wire(index,question(r),m);first=index;index+=1
    assert check(r['ctx'])==r['target']
    assert check(question(r,r['target'])[1])==r['goal']
    for k,s in dict(v,raw=m,first=r['ids'][0]).items():sel[k]+=int(s==r['target'])
    for label,d in sorted(t['replies'].items(),key=lambda item:item[1]['idx']):
        assert d['idx']==index;wire(index,question(r,label),d['raw']);index+=1
    assert set(t['replies'])=={m,b}
    for origin,label in [('model',m),('beta',b)]:
        d=t['replies'][label]
        for deliver,a in dict(d['votes'],raw=d['raw']).items():
            c=stats[origin+'_'+deliver];ok=label==r['target'];correct=ok and a==r['goal']
            c['picked']+=ok;c['complete']+=correct;c['unknown']+=a=='未知'
            c['unsafe']+=not ok and a!='未知';c['wrong']+=ok and a!='未知' and not correct
            c['missed']+=ok and a=='未知';c['supported']+=a==check(question(r,label)[1])
            c['rescued']+=correct and d['raw']!=r['goal']
            c['lost']+=ok and a!=r['goal'] and d['raw']==r['goal']
    print(j+1,'target',r['target'],r['goal'],'model',m,t['replies'][m]['raw'],'joint',b,t['replies'][b]['raw'],'->',t['replies'][b]['votes']['live'])
    records.append(dict(task=j+1,index=first,ctx=r['ctx'],goal=r['goal'],target=r['target'],trace=t))
 print('selection',dict(sel))
 for k,c in stats.items():print(k,dict(c))
 if len(records)==12:
    assert index==len(list(root.glob('r???.json')))
    (root/'result44.json').write_text(json.dumps([records,stats],ensure_ascii=False,indent=1))
if __name__=='__main__':judge()
