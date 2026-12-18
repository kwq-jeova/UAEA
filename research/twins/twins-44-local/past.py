from protocol import *
from score import check
from shadow import muted
past=[z for z in read(root.parent/'twins-43-local/decisions.json') if z['arm']!='select']
for keep in ['all','known','unknown','none']:
 a=[Agent(),Agent()]
 for z in past:
    if keep=='all' or keep==('unknown' if z['truth']=='未知' else 'known'):
        learn(a,z['ctx'],z['ans'],z['truth'])
 answers=[];no_model=[]
 for i,r in enumerate(plan()['runs']):
    b=read(root/f'pair-{i:02}.json')
    lab=b['sel']['live'];ctx=question(r,lab)[1];p=b['replies'][lab]['raw']
    assert lab==check(r['ctx'])
    choices,x=features(ctx)
    answers.append(vote(a,ctx,p))
    no_model.append(choices[muted(a[1],x)])
    if keep=='all':assert answers[-1]==b['replies'][lab]['votes']['live']
    learn(a,ctx,p,check(ctx))
 for method,seq in [('actual_vote',answers),('muted',no_model)]:
    print(keep,method,' '.join(seq),sum(z==r['goal'] for z,r in zip(seq,plan()['runs'])))
