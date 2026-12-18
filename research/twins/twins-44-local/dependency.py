from protocol import *
from shadow import muted
from score import check
from collections import Counter
def play():
 a=pretrain(); c=pretrain(); counts=Counter()
 for j,r in enumerate(plan()['runs']):
    f=root/f'pair-{j:02}.json'
    if not f.exists():return
    z=read(f);route=z['sel']['live'];reply=z['replies'][route]
    def test(i,ctx,proposal,result):
        opts,x=features(ctx)
        counter={o:vote(a,ctx,o) for o in opts}
        assert counter[proposal]==result
        silent=opts[muted(c[i],x)]
        counts['sensitive_'+str(i)]+=len(set(counter.values()))>1
        counts['silent_diff_'+str(i)]+=silent!=result
        return silent
    sm=test(0,r['ctx'],z['choice'],route)
    ctx=question(r,route)[1]
    sd=test(1,ctx,reply['raw'],reply['votes']['live'])
    altctx=question(r,sm)[1];opts,x=features(altctx)
    sa=opts[muted(c[1],x)]
    counts['nocall_complete']+=sm==r['target'] and sa==r['goal']
    print(j+1,sm,sa)
    learn(a,r['ctx'],z['choice'],check(r['ctx']))
    learn(a,ctx,reply['raw'],check(ctx))
    # The placeholder model rule is excluded in every future muted decision.
    learn(c,r['ctx'],r['ids'][0],check(r['ctx']))
    learn(c,altctx,'未知',check(altctx))
 print(dict(counts))
if __name__=='__main__':play()
