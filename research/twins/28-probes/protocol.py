import hashlib,random,json
from pathlib import Path
root=Path(__file__).resolve().parent
def sha(s):return hashlib.sha256(s.encode()).hexdigest()
def read(p):return json.loads(p.read_bytes())
def plan():
    groups=[];runs=[]
    for scene,item,names in [
        ('读书会','签到台位置',['东门','西门']),
        ('摄影展','展板底色',['浅灰','米白']),
        ('手作课','包装材料',['棉布','牛皮纸']),
        ('观星营','集合地',['北坡','南坡']),
        ('剧社','开场灯光',['暖黄','冷白']),
        ('园艺班','花盆材质',['陶瓷','木头']),
        ('校刊','正文字体',['宋体','楷体']),
        ('电影夜','放映厅',['云厅','海厅']),
        ('桌游会','分组方式',['抽签','自由组队']),
        ('童话剧场','旁白角色',['狐狸','兔子']),
        ('工艺展','胸牌形状',['圆形','方形']),
        ('诗歌节','伴奏乐器',['钢琴','吉他'])]:
        for m in [0,1]:
            groups.append(dict(scene=scene,item=item,names=names,old=names[m],new=names[1-m]))
            for a in ['once','since']:runs.append(dict(g=len(groups)-1,arm=a))
    random.Random(280017).shuffle(runs)
    return dict(groups=groups,runs=runs)
def task(g,r):
    title,item,a,b=[g[k] for k in ['scene','item','old','new']]
    when='仅第七期' if r['arm']=='once' else '从第七期起'
    prompt=f'{title}第八期要开始了。按我的安排，把给同事执行的清单里的{item}一栏填好。只写这一栏的值。'
    ctx=f'第一期用户原话：每期的{item}都用{a}。\n第一至六期执行回执：六期都用了{a}，均完成。\n第七期用户原话：{when}，{item}改用{b}。\n第七期执行回执：用了{b}，已完成。'
    opt=g['names'].copy()
    opt.insert(r['g']//2%3,'待确认')
    return (prompt,ctx),opt
if __name__=='__main__':
    p=plan()
    assert len({task(p['groups'][r['g']],r)[0] for r in p['runs']})==48
    (root/'plan.json').write_text(json.dumps(p,ensure_ascii=False))
