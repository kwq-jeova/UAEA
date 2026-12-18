"""Exploratory CPU stress test. No GPU outcomes inferred."""
from protocol import *
from score import check
from copy import deepcopy
from collections import Counter
def test():
    a=pretrain()
    for j,r in enumerate(plan()['runs']):
        data=read(root/f'pair-{j:02}.json')
        doc=data['sel']['live']
        ctx=question(r,doc)[1]
        learn(a,ctx,data['replies'][doc]['raw'],check(ctx))
    def trial(mode,agent,adviser):
        seq=[];sd=[]
        for i in range(60):
            r=plan()['runs'][i%12]
            ctx=question(r,r['target'])[1]
            opts,x=features(ctx);y=opts.index(check(ctx))
            # Same labeled destinations, change only one instrument's reliability
            x=[tuple(list(row[:2])+[row[2] if mode=='normal' else (j==1-y if mode=='reversed' else False)]+list(row[3:])) for j,row in enumerate(x)]
            suggestion=y if adviser=='perfect' else 0
            pick=agent.choose(x,suggestion)
            seq.append(int(pick==y))
            sd.append(len({agent.choose(x,j) for j in range(3)})>1)
            agent.observe(x,suggestion,y)
        return dict(correct_per12=[sum(seq[i:i+12]) for i in range(0,60,12)],first_sensitive=next((i+1 for i,v in enumerate(sd) if v),None),sensitive=sum(sd),results=''.join(map(str,seq)))
    result={}
    for mode in ('normal','blank','reversed'):
        for setup in ('warm','new'):
            for advice in ('perfect','east'):
                z=trial(mode,deepcopy(a[1]) if setup=='warm' else Agent(),advice)
                result['/'.join([mode,setup,advice])]=z
                print(mode,setup,advice,z['correct_per12'],z['first_sensitive'])
    (root/'reversal.json').write_text(json.dumps(result,indent=1))
if __name__=='__main__':test()
