from protocol import *
from score import check
from math import exp
# Counterfactual upper bound on model vote. Only the model expert's weight depends
# on what it said, other weights use the identity of a correct decision.
for mode in ['perfect','wrong']:
 agents=pretrain()
 for j,r in enumerate(plan()['runs']):
    ctx=r['ctx'];results=[]
    for i in [0,1]:
        opts,x=features(ctx);y=check(ctx)
        votes=[vote(agents,ctx,o) for o in opts];assert len(set(votes))==1
        out=votes[0];agent=agents[i]
        scores=[0.]*len(opts);top=max(agent.rules.values())
        for rule,sub in agent._votes(x,0):
            if rule is not None:
                for pos in sub:scores[pos]+=exp(agent.rules[rule]-top)/len(sub)
        best,second=sorted(scores,reverse=True)[:2]
        m=exp(agent.rules[None]-top)
        assert best-second>m+1e-10
        results.append((out,round((best-second)/m,3)))
        learn(agents,ctx,y if mode=='perfect' else next(o for o in opts if o!=y),y)
        if i==0:ctx=question(r,out)[1]
    print(mode,j+1,results)
