"""Render one offline page for the first predetermined seed, not a selected success."""
from pathlib import Path
import json
import sys
from replay_loop import MODES, WORLDS

PAGE = """<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>纸船 · 暂停后的 96 晚</title><style>
body{background:#111b2b;color:#eee9de;max-width:900px;margin:32px auto;padding:0 16px;font:16px/1.6 system-ui}
h1{font-size:clamp(22px,4vw,36px)}small,p{color:#c2cfdf}select{font:inherit;border:1px solid #7692ae;border-radius:8px;color:inherit;background:#223551;padding:6px;margin:6px 5px 6px 0}
.line{display:grid;grid-template-columns:repeat(96,1fr);gap:1px;margin:6px 0 16px}
i{background:#425470;height:25px}.C{background:#ffbe60}.D{background:#73dbc2}.X{background:#fb7688}
.mark{border-top:4px solid white;height:21px}span{color:#ffbe60}strong{color:#73dbc2}em{color:#fb7688;font-style:normal}
article{background:#1c2d44;border-radius:12px;padding:16px}input{width:100%;accent-color:#73dbc2}
</style><small>UAEA　 /　虚拟天文馆　 /　CPU 模拟 · 固定首个种子 52016</small>
<h1>暂停之后，哪一晚值得再试？</h1>
<select id="world" aria-label="设备变化"><option value="normal">恢复正常</option><option value="slow">持续变慢</option><option value="unstable">始终不稳定</option><option value="short">只恢复八晚</option><option value="switch">先恢复再变慢</option></select>
<select id="channel" aria-label="可用反馈"><option value="silent">暂停无反馈</option><option value="incidental">每三晚有其他节目回执</option><option value="denied">无试放权限且无反馈</option></select>
<p>每格一晚，白线标出环境变化，仅评估者知道。蓝灰 暂停　<span>橙 试放后交付</span>　<strong>绿 直接成功</strong>　<em>红 直接出错</em></p>
<div id="rows"></div>
<article><label for="night">拖动查看前瞻组当晚决定</label><input id="night" type="range" min="1" max="96" value="37"><div id="detail"></div></article>
<p>损失越小越好。试放 9 点，暂停 8 点，错播 60 点。前瞻组比较从当晚开始最多七晚的预计总损失。风险过高时直接播出不可选。回执 0 表示正常，1 表示慢两秒。每三晚有附带回执时，它排在最后。</p>
<script>
const data=DATA_HERE, el=id=>document.getElementById(id);
function draw(){
 const world=el('world').value, d=data[world+'-'+el('channel').value], n=+el('night').value;
 const marks=world==='unstable'?[]:[d.change,d.change+(world==='short'?8:world==='switch'?24:999)];
 el('rows').innerHTML=Object.entries({mixture:'旧混合策略',wait:'只等反馈',first:'尽早用额度',periodic:'每六晚检查',look:'七晚前瞻'}).map(([key,label])=>{
 const [t,s]=d[key];return label+' · 损失 '+t[0]+' · 试放 '+t[3]+' · 直接成功 '+t[4]+' · 错播 '+t[1]+'<div class="line">'+Array.from(s,(x,i)=>'<i class="'+x+(marks.includes(i+1)?' mark':'')+'" style="'+(i===n-1?'outline:1px dashed white':'')+'"></i>').join('')+'</div>'}).join('');
 const r=d.trace[n-1], names={pause:'暂停',check:'试放',play:'直接播出'};
 el('detail').textContent='第 '+n+' 晚 · '+names[r.action]+'　预计变慢 '+(r.p*100).toFixed(1)+'%　剩余 '+r.remaining_after+' 次。预计损失 '+Object.entries(r.costs).map(([k,v])=>names[k]+' '+v.toFixed(2)).join(' / ')+'。晚末回执 '+(r.feedback.join('、')||'无')+'，实际损失 '+r.cost+'。'
}
document.addEventListener('input',draw);draw();
</script></html>"""


def build(folder):
    data = {}
    for world in WORLDS:
        for ch in ('silent','incidental','denied'):
            k = world+'-'+ch
            first = json.loads((folder/(k+'.json')).read_text())[0]
            trace = json.loads((folder/(k+'-trace.json')).read_text())
            if first['seed']!=52016 or len(trace)!=96 or any(len(first[m][1])!=96 for m in MODES):
                raise ValueError(k)
            first.update(trace=trace)
            data[k] = first
    with (folder/'reopening.html').open('x',encoding='utf8') as page:
        page.write(PAGE.replace('DATA_HERE',json.dumps(data)))


if __name__=='__main__':
    build(Path(sys.argv[1]))
