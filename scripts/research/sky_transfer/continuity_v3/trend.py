"""Offline evidence chart; standard library only, never touches runtime state."""
import sys
from pathlib import Path
from analyze_growth import reconstruct, select, metrics, read, PAIRS

COLORS = {"blind":"#7a8491","shared":"#263746","stable":"#008475","shift":"#b44520"}


def svg(card):
    rows = reconstruct(card)
    lines = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 1000" width="1200" height="1000">',
             '<rect width="1200" height="1000" fill="#ffffff"/>',
             '<g font-family="Microsoft YaHei, Noto Sans CJK SC, sans-serif" fill="#182d37">']
    def text(x,y,label,size=15,color="#182d37",weight=400):
        lines.append(f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" font-weight="{weight}">{label}</text>')
    def line(x,y,u,v,c,width=1):
        lines.append(f'<path d="M{x},{y} L{u},{v}" fill="none" stroke="{c}" stroke-width="{width}"/>')
    text(42,50,"真实反馈之后，行动有没有调整？",30,weight=700)
    text(42,84,"5090D · GPT-OSS-20B     /     每点是此前四场（含当场）的三路平均绝对误差，越低越好。前 8 场反馈记录只画一次。",16)
    for i,(key,label) in enumerate(zip(COLORS,("未提供实测","共享反馈","设备稳定","设备变化后恢复"))):
        x=45+i*278
        line(x,119,x+37,119,COLORS[key],4)
        text(x+47,125,label,16,COLORS[key],600)
    points = {}
    for w in range(3):
        for arm in COLORS:
            data = select(rows,arm,1,32,w)
            if arm in ("stable","shift"):
                data = select(rows,"shared",1,8,w)+data
            for j in range(3,len(data)):
                if arm in ("stable","shift") and j<7:
                    continue
                window = data[j-3:j+1]
                m=metrics(window)
                if not m["reject"]:
                    points[w,arm,j+1]=m["mae"]
    high = max(4, int(max(points.values(),default=0)//2+1)*2)
    x = lambda n: 88+34*(n-1)
    for w,(base,changed) in enumerate(PAIRS):
        y0 = 377+w*263
        y = lambda z: round(y0-z*164/high,1)
        text(42,y0-196,f"设备 {w+1}     {'灯音星'[w]}  {base[w]} → {changed[w]} → {base[w]} 秒",19,weight=600)
        for n,title in enumerate(("初始","仅橙线设备变化","恢复原状","无新实测 · 大数值")):
            xpos=x(n*8+1)-17
            color=("#f4f7f9","#fcf2ec","#f4f7f9","#edf5f3")[n]
            lines.append(f'<rect x="{xpos}" y="{y(high)}" width="272" height="164" fill="{color}"/>')
            if w==0:text(xpos+58,y(high)-6,title,13)
        for v in (0,high//2,high):
            line(71,y(v),1159,y(v),"#dbe1e5")
            text(28,y(v)+5,f"{v}s",13)
        for t in (1,4,8,12,16,20,24,28,32):
            text(x(t)-6,y0+23,t,13)
        for arm in COLORS:
            for n in range(4,33):
                if (w,arm,n) not in points:continue
                v=points[w,arm,n]
                if (w,arm,n-1) in points:
                    line(x(n-1),y(points[w,arm,n-1]),x(n),y(v),COLORS[arm],2.6)
                lines.append(f'<circle cx="{x(n)}" cy="{y(v)}" r="3" fill="{COLORS[arm]}"><title>{arm} / {n}: {v}s</title></circle>')
    text(42,965,"横轴为场次，窗口跨阶段。各线有重叠；有拒收的窗口不连线。图示在外部历史可读时的行为，不是参数学习曲线。",15)
    return "\n".join(lines+["</g></svg>"])


if __name__=="__main__":
    with Path(sys.argv[2]).open("x",encoding="utf8") as f:
        f.write(svg(read(Path(sys.argv[1]))))
