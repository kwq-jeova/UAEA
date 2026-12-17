from compose import worlds,policies,json,np,Path
results=[];hits=[]
for i,row in enumerate(open('compose.jsonl')):
    seed,costs,maps,pred,trace=json.loads(row)
    assert seed==294000+i
    actual=np.zeros_like(costs)
    used=[set(),set()]
    for j,r in enumerate(trace):
        t,base=r[:2]
        assert t==j+64
        b=int(t>=192)
        actual[b,:,0]+=base
        if len(r)==2:
            actual[b,:,1:]+=base
            continue
        ids,val,logs=r[2:]
        used[b].update(ids)
        if b:assert len(ids)==1
        for k,(qs,s,flip,errors) in enumerate(logs):
            assert set(qs)<=set(ids)
            actual[b,:,k+1]+=np.array(errors)[np.arange(len(worlds)),np.array(s)^flip]+.5
    assert not used[0]&used[1] and (actual==costs).all()
    results.append(costs)
    hits.append((np.array(pred)==np.array(maps).T[:,None,:]).all(axis=2))
assert len(results)==256
out={}
for i,w in enumerate(worlds):
    h=np.sum(hits,axis=0)[i].tolist() if w!='independent' else None
    out[w]={'exact':h}
    for key,cost in [('train',np.array(results)[:,0]),('test',np.array(results)[:,1]),('all',np.sum(results,axis=1))]:
        vals=cost[:,i,:]
        z=out[w][key]={'mean':vals.mean(axis=0).tolist()}
        for j,k in enumerate(['skip']+policies):
            d=vals[:,-1]-vals[:,j]
            z[k]=[d.mean(),1.96*d.std(ddof=1)/16,int(sum(d<0)),int(sum(d==0)),int(sum(d>0))]
    print(w,np.round(out[w]['test']['mean'],1),h,'total diff greedy',round(out[w]['all']['greedy'][0],2))
print(out['three'])
Path('compose-results.json').write_text(json.dumps(out,indent=1))
