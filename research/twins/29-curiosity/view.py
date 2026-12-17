from pathlib import Path
import json
def read(p):return json.loads(Path(p).read_bytes())
def build():
    f=read('horizon/results.json')
    g=read('close/results.json')
    obj=[f,g]
    page="""<!doctype html><html lang=zh-CN><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>好奇心，什么时候回本？</title>
<style>
*{box-sizing:border-box}body{background:#f6f3ec;color:#243832;max-width:830px;margin:auto;font:16px/1.75 system-ui;padding:40px 20px}h1{font-size:clamp(26px,5vw,44px);margin:8px 0 14px;line-height:1.3}h2{font-size:21px;line-height:1.4;margin-top:4px}p{margin:10px 0}small{font-size:13px;letter-spacing:1px;color:#586b62}section{background:#fffefa;border:1px solid #e3e1d6;padding:clamp(14px,3vw,27px);border-radius:18px;margin:22px 0}button,select{font:inherit;cursor:pointer;border-radius:10px;padding:6px 12px;border:1px solid #becbc2;background:#fffefa;color:inherit;margin:4px 3px 4px 0}button[aria-pressed=true]{background:#244c43;color:white}button:hover{border-color:#244c43}svg{display:block;width:100%;margin-top:10px}text{font:15px system-ui;fill:#59685e}.note{color:#6c746f;font-size:.9rem}table{width:100%;border-collapse:collapse;text-align:right;font-variant-numeric:tabular-nums}td,th{padding:9px 0;border-bottom:1px solid #e9e5dc}th:first-child,td:first-child{text-align:left}.gain{color:#00705a}.loss{color:#a74829}strong{font-size:1.12em}@media(max-width:480px){button,table{font-size:14px}text{font-size:19px}}
</style>
<small>UAEA　/　TWINS 29　 ·　 CPU 模拟　 ·　每组 256 条经历</small>
<h1>好奇心，什么时候回本？</h1>
<p>想象一家印刷店，每批有 12 份订单，印错一份罚 1 分。试印一张可以帮忙判断其他订单该印哪一面。两位师傅能试印的次数一样。一位优先帮今天的订单，另一位特意挑能分清几种解释的材料。</p>
<label for=w>机器的规律　</label><select id=w onchange="world=this.value;render()"><option value=three>三个开关共同决定</option><option value=two>两个开关共同决定</option><option value=one>一个开关决定</option><option value=normal>始终正常</option><option value=mirror>始终反向</option><option value=bycode>每种材料各有规则</option><option value=independent>试样来自无关批次</option><option value=majority>三个开关少数服从多数</option><option value=mux>按一个开关选择另一个</option></select>
<section><small>01　/　先算上学费</small><h2>换了材料，还能继续学吗？</h2>
<p>前 128 批各自选试样，之后换一批没试印过的材料，双方试相同的样。切换下方按钮，改变他们能否继续调整读法。</p>
<button id=b0 onclick="state=0;render()">固定旧读法</button><button id=b1 onclick="state=1;render()">双方继续学</button>
<div id=chart></div><div id=caption></div>
<p class=note>纵轴为主动探索相对眼前优先累计省下的分数，含前期学费。横轴为换材料后的批数。竖线为按 256 条配对经历计算的近似 95% 均值区间。普通订单统计始终更新。</p></section>
<section><small>02　/　另一批新经历</small><h2>只在眼前差不多划算时，顺手探索</h2>
<p>只在预估价值达到最高者九成的试样里挑问题。下表看换材料 256 批后，算上前期学费的总账。</p>
<table><thead><tr><th>更新读法</th><th>平均省下</th><th>约 95% 区间</th><th>更省次数</th></tr></thead><tbody id=tbl></tbody></table><p id=what></p>
<p class=note>“每八次一次”指每八次低价试印随机选一次更新。这里只减少能用于改读法的反馈。每条经历都能拿到订单真值。两组种子不同，不作直接配对。</p></section>
<p>这两项都是程序模拟。开关影响试样读数，所有订单的正确面不随试样机变化。三个开关共同决定的情形采用奇偶规则，恰好能用程序提供的组合表示。切到“少数服从多数”可以看到它的盲区。</p>
<script>
const [f,g]=DATA, el=k=>document.getElementById(k)
let state=0,world='three'
function num(x){return x.toFixed(1)}
function gain(x){return '<strong class="'+(x>=0?'gain':'loss')+'">'+(x>0?'+':'')+num(x)+'</strong>'}
function render(){
 const arr=f[world][state],vals=arr.map(r=>-r.active[0]),a=arr[4].active
 const h=Math.max(20,Math.ceil(Math.max(...f[world][0].concat(f[world][1]).map(r=>Math.abs(r.active[0])+r.active[1]))/10)*10)
 const x=i=>58+132*i,y=v=>145-110*v/h
 let svg='<svg viewBox="0 0 650 320" role="img" aria-label="累计省下的分数">'
 for(let v of [h,0,-h])svg+='<path d="M48 '+y(v)+' H629" stroke="'+(v?'#deded6':'#82968a')+'"/><text x="4" y="'+(y(v)+5)+'">'+v+'</text>'
 svg+='<polyline fill="none" stroke="#6c8779" stroke-width="3" points="'+vals.map((v,i)=>x(i)+','+y(v)).join(' ')+'"/>'
 arr.forEach((r,i)=>{let v=vals[i],e=r.active[1],col=v>=0?'#00705a':'#a74829'
 svg+='<path d="M'+x(i)+' '+y(v-e)+' V'+y(v+e)+'" stroke="'+col+'" stroke-width="4" opacity=".5"/><circle cx="'+x(i)+'" cy="'+y(v)+'" r="5" fill="'+col+'"/><text text-anchor="middle" x="'+x(i)+'" y="'+(y(v+e)-10)+'">'+num(v)+'</text><text text-anchor="middle" x="'+x(i)+'" y="294">'+r.elapsed+' 批</text>'})
 el('chart').innerHTML=svg+'</svg>'
 el('caption').innerHTML='探索组平均净节省 '+gain(-a[0])+' 分。256 条经历里有 '+a[2]+' 条更省，'+a[3]+' 条打平，'+a[4]+' 条更贵。'
 for(let k of [0,1])el('b'+k).setAttribute('aria-pressed',String(state===k))
 el('tbl').innerHTML=g[world].slice(1).map((r,i)=>{const [d,e,n]=r.vs_greedy;return '<tr><td>'+['固定','每八次一次','每次'][i]+'</td><td>'+gain(-d)+'</td><td>'+num(-d-e)+' ～ '+num(-d+e)+'</td><td>'+n+'/256</td></tr>'}).join('')
 const [d,e]=g[world][3].vs_greedy;el('what').innerHTML=Math.abs(d)<=e?'每次都能学时，两者的差距还看不清。':d>0?'每次都能学时，眼前优先更省。':'每次都能学时，顺手探索更省。'
}
render()</script></html>"""
    Path('好奇心.html').write_text(page.replace('DATA',json.dumps(obj)))
if __name__=='__main__':build()
