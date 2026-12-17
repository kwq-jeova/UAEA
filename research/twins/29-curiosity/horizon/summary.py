from horizon import *
d=[json.loads(s) for s in open('horizon.jsonl')]
assert len(d)==256
for i,(seed,tabs,trace) in enumerate(d):
    assert seed==295000+i
    for n,elapsed in enumerate([0,32,64,128,256]):
        calc=np.zeros((2,3))
        for t,log in trace:
            if t>=192+elapsed:break
            if t>=192:assert len(set(r[0] for r in log))==1
            for j,(q,s,flip,loss) in enumerate(log):calc[j//3,j%3]+=loss[s^flip]
        ref=np.array(tabs)[n,:,:,4]
        assert np.all((ref-calc)==(ref-calc)[0,0])
z=np.array([h[1] for h in d])
out={}
for i,world in enumerate(worlds):
    out[world]={}
    for mode in (0,1):
        table=[]
        for j,e in enumerate([0,32,64,128,256]):
            x=z[:,j,mode,:,i]
            def paired(k):
                dif=x[:,k]-x[:,0]
                return [float(dif.mean()),float(1.96*dif.std(ddof=1)/16),int(sum(dif<0)),int(sum(dif==0)),int(sum(dif>0))]
            table.append(dict(elapsed=e,means=x.mean(axis=0).tolist(),active=paired(1),quarter=paired(2)))
        out[world][mode]=table
        print(world,mode,[round(t['active'][0],1) for t in table],round(table[-1]['quarter'][0],1))
Path('results.json').write_text(json.dumps(out,indent=1))
