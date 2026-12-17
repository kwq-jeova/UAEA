from replay import *
import glob
z={}
for path in glob.glob('raw*.jsonl'):
    for s,w,a,log,c in map(json.loads,open(path)):
        if w in ('swap','back') and a in ('one','far'):
            z.setdefault(s,{}).setdefault(w,{})[a]=[log,c]
data=[]
for s,v in sorted(z.items()):
    if v['swap']['far'][1] and v['swap']['far'][1][0]==order[-1] and v['back']['far'][1]:
        row=[]
        for w in ('swap','back'):
            a,c=v[w]['far'];b,_=v[w]['one']
            row.append(dict(seq=[order.index(u[0])+1 for u in a],save=[b[i][1]-u[1] for i,u in enumerate(a)],after=c[2]))
        data.append([s,row])
print(len(data))
doc="""<!doctype html><html lang=zh><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>第十六名</title>
<style>
body{max-width:820px;margin:5vh auto;padding:18px;background:#142732;color:#e4efed;font:16px/1.7 system-ui}small{color:#aac5c9}button{padding:8px 14px;background:#305565;color:white;cursor:pointer;border:none;border-radius:10px;font:inherit}h1,h2{font-weight:500}h2{font-size:19px;margin:0 0 10px}section{padding:18px;background:#1b3743;margin:16px 0;border-radius:14px}b{color:#f5d792}.cells{display:grid;grid-template-columns:repeat(24,1fr);gap:2px;text-align:center;font-size:clamp(9px,1.5vw,14px)}.cells span{border-radius:3px;margin:3px 0;padding:4px 0;color:#19353b}input{width:100%;accent-color:#e4c383}.labels{display:flex;justify-content:space-between}i{color:#86d8bf;font-style:normal}
</style>
<small>UAEA　24A　/　模拟工作记录</small><h1>第十六名也会翻身</h1>
以前甲站最准。第 25 批开始，乙站更准了。下面两条经历前 48 批完全相同，从第 49 批起走向不同的结局。
<p><i>绿色是原冠军</i>，<b>黄色是原来的最后一名</b>，其他格子也是当时实际采用的办法。数字为练习名次，每格负责十二件工作。</p>
<div id=cards></div><input id=slider type=range min=1 max=72 value=72 oninput="draw(+this.value)"><div class=labels><small>拖动查看前几批</small><button onclick="i=(i+1)%data.length;draw(+el('slider').value)">换一段经历</button></div>
<p id=note></p><small>为展示不同结局，选出两条分支中一条末期重用第十六名、另一条仍在重用原前四之外方法的交集。展示样本不能估计发生率。完整换站组 512 段中 245 段稳定重用末位；恢复组 512 段中 84 段稳定重用前四以外的方法。正数表示比固定用冠军省，负数表示多花。每错罚24，每次测试或询问花4。</small>
<script>
const data=PAYLOAD,el=k=>document.getElementById(k)
let i=0
function draw(n){
const [s,cases]=data[i]
el('cards').innerHTML=cases.map((v,j)=>'<section><h2>'+(j?'后来，甲站恢复了':'后来，乙站一直更准')+'</h2>'+[0,24,48].map((k,t)=>'<small>'+['甲站领先','乙站领先',j?'甲站恢复':'乙站继续领先'][t]+'</small><div class=cells>'+v.seq.slice(k,k+24).map((r,a)=>'<span style="background:'+(r==1?'#86d8bf':r==16?'#f5d792':'#a4bac7')+';opacity:'+(a+k<n?1:.08)+'">'+r+'</span>').join('')+'</div>').join('')+'截至第 '+n+' 批　累计节省 <b>'+v.save.slice(0,n).reduce((a,b)=>a+b,0)+'</b>'+(n==72?'<br>末期主力单独再做 16 批新题，节省 '+(-v.after):'')+'</section>').join('')
el('note').textContent='经历 '+s+'　·　'+(i+1)+' / '+data.length
}
draw(72)
</script></html>"""
open('第十六名.html','w').write(doc.replace('PAYLOAD',json.dumps(data)))
