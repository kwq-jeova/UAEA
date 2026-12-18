import links,json
from concurrent.futures import ProcessPoolExecutor
base=links.fresh
def twin(seed):
 ids,p,s,q,b,z=base(seed)
 return ids,p,s,p,s,[(x,a,a) for x,a,_ in z]
links.fresh=twin
if __name__=='__main__':
 with ProcessPoolExecutor(5) as pool:
    w=list(pool.map(links.run,range(403000,403256)))
    for (seed,orig),(s,d) in zip(map(json.loads,open('links.jsonl')),w):
        assert s==seed
        for j,record in d.items():
            for k,v in record.items():
                assert orig[str(j)][k][:128]==v[:128]
                if j<4:assert v==orig[str(j)][k]
    links.show(w)
