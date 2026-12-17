from close import *
dat=[json.loads(l) for l in open('trials.jsonl')]
assert len(dat)==256
for i,(seed,use,out,trace) in enumerate(dat):
    assert seed==296000+i and [j//8 for j in use]==list(range(16))
    z=np.zeros((3,3))
    for r,(t,ll) in enumerate(trace):
        if r>=64:assert len(set(row[0] for row in ll))==1
        z+=np.array([loss[f^s] for q,f,s,loss in ll]).reshape(-1,3)
        if r in (63,191):
            ref=np.array(out[int(r>63)])[:,:,4]
            assert np.all((ref-z)==(ref-z)[0,0])
a=np.array([x[2] for x in dat])
scores={}
for j,w in enumerate(worlds):
    row=scores[w]=[]
    for t,m in [(0,0),(1,0),(1,1),(1,2)]:
        costs=a[:,t,m,:,j]
        def diff(k):
            d=costs[:,1]-costs[:,k]
            return [float(d.mean()),float(1.96*d.std(ddof=1)/16),int(sum(d<0)),int(sum(d==0)),int(sum(d>0))]
        row.append(dict(mean=costs.mean(axis=0).tolist(),vs_greedy=diff(0),vs_variety=diff(2)))
    print(w,[round(r['vs_greedy'][0],2) for r in row],[round(r['vs_variety'][0],2) for r in row])
print(scores['three'])
Path('results.json').write_text(json.dumps(scores,indent=1))
