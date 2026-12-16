"""Round-by-round paired loss and adoption chart; no external plotting dependencies."""
import sys
from pathlib import Path
from analysis_v4 import validate, ARMS, loss, measures, read
from html import escape

LABELS = {"none":"不提供", "self":"仅自身", "sensor":"仅实测", "both":"两者可见"}
PALETTE = ("#25775c","#9cd7bb","#e1ede5","#ffe5a6","#f6b472","#db725c","#a73840","#454b55")


def paint(r):
    value = loss(r)
    if value is None:
        return 7
    return sum(value>bound for bound in (0,2,4,6,8,11))


def chart(card):
    trace=validate(card)
    parts=['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1350 1000" width="1350" height="1000">',
           '<rect width="1350" height="1000" fill="white"/>',
           '<g font-family="Microsoft YaHei, Noto Sans CJK SC, sans-serif">']

    def text(x,y,s,size=14,color="#213343",bold=False):
        parts.append(f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" font-weight="{600 if bold else 400}">{escape(str(s))}</text>')

    def cell(x,y,k,tooltip,width=30,height=32):
        parts.append(f'<rect x="{x}" y="{y}" width="{width}" height="{height}" rx="2" fill="{PALETTE[k]}"><title>{escape(tooltip)}</title></rect>')

    text(40,51,"动作记录与设备回执：哪种经历对下一场有帮助？",29,bold=True)
    text(40,84,card["rows"][0]["model"]+"   /   三组独立设备   /   每格为该场三路绝对误差之和（秒），绿越深越准、红越深误差越大。")
    for j,label in enumerate(("0","1–2","3–4","5–6","7–8","9–11","≥12","未接收")):
        cell(40+125*j,108,j,label,27,20)
        text(76+125*j,124,label)
    text(1060,124,"右侧为每路平均误差",14)
    def col(n):
        return 151+(n-1)*32+((n-1)//8)*11
    for w in range(3):
        y=213+247*w
        text(40,y-39,"设备 "+str(w+1),19,bold=True)
        for b,label in enumerate(("建立经历","单路延迟改变","原始延迟恢复","仅保留既有实测")):
            text(col(8*b+1),y-39,label,15,bold=True)
        for n in range(1,33):
            text(col(n)+6,y-10,n,12)
        text(1231,y-10,"第 2–32 场",13)
        for j,arm in enumerate(ARMS):
            top=y+j*36
            group=[r for r in trace if r["world"]==w and r["arm"]==arm]
            text(40,top+22,LABELS[arm],16)
            for r in group:
                val=loss(r)
                k=paint(r)
                detail=f'{LABELS[arm]} 第{r["night"]}场 目标{r["goal"]} 提前{r["action"]} 误差{r["errors"]}'
                cell(col(r["night"]),top,k,detail)
                text(col(r["night"])+7,top+21,val if val is not None else "×",13,"white" if k in (0,6,7) else "#192c37")
            m=measures(group)["mae"]
            text(1231,top+22,f"{m:.2f} 秒" if m is not None else "无",16,bold=True)
        first,=[r for r in trace if r["world"]==w and r["arm"]=="shared"]
        k=paint(first)
        cell(col(1),y,k,"共同首场",30,140)
        text(col(1)+6,y+74,loss(first) if loss(first) is not None else "×",13,"white" if k in (0,6,7) else "#192c37")
    text(40,936,"首场只执行一次。第 9、17 场事前不告知变化；第 25 场起目标数值放大。横向看同路径的波动，纵向看同场次的差异。",15)
    text(40,965,"四条路径各自延续真实行动；后续历史并不相同。24 次同前缀遮蔽对照不计入此图。",15)
    return "\n".join(parts+["</g></svg>"])


if __name__=="__main__":
    with Path(sys.argv[2]).open("x",encoding="utf8") as f:
        f.write(chart(read(Path(sys.argv[1]))))
