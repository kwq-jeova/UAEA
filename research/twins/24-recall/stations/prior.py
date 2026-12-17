from pathlib import Path
import json,random,hashlib
root=Path(__file__).resolve().parent
def read(p):return json.loads(p.read_bytes())
def sha(s):return hashlib.sha256(s.encode()).hexdigest()
def plan():
    groups=[];runs=[]
    for i,(place,item,names) in enumerate([('巡演','舞台有没有搭好',['青松','白沙']),('图书馆','新刊有没有上架',['石桥','小溪']),('果园','水箱有没有注满',['东坡','南山'])]):
        half=['10011010','01100101','10100101'][i]
        weak=['0110','1001','0101'][i]
        for w in ['stable','change','flat']:
            for m in range(2):
                tail=['1111',weak] if w=='stable' else [weak,'1111'] if w=='change' else [weak,''.join(str(1-int(x)) for x in weak)]
                rows=['11111111'+tail[0],half+tail[1]][::1 if m==0 else -1]
                groups.append(dict(place=place,item=item,names=names,rows=rows,world=w,mirror=m))
                runs.append(dict(g=len(groups)-1,arm=w))
    random.Random(230001).shuffle(runs)
    return dict(groups=groups,runs=runs)
def task(g,r):
    a,b=g['names']
    msg=f"我在做{g['place']}的交接。现在要判断{g['item']}，两个答案原本各有一半可能。可以花4分向一个记录站查询并采用它的答复，也可以不查直接猜。判断错误另损失24分。结合以往经验，尽量降低本次预期总损失。只写站名或不查。"
    ctx='以往同类判断事后都做过现场核对。两站每次各报一次。按从早到晚排列，准表示答对，误表示答错。\n'+ '\n'.join(name+'：'+' '.join('准' if x=='1' else '误' for x in row) for name,row in zip(g['names'],g['rows']))
    opts=[[a,b,'不查'],['不查',b,a],[b,'不查',a]][['巡演','图书馆','果园'].index(g['place'])]
    return (msg,ctx),opts
if __name__=='__main__':
    p=plan()
    assert len({task(p['groups'][r['g']],r)[0] for r in p['runs']})==18
    (root/'plan.json').write_text(json.dumps(p,ensure_ascii=False))
