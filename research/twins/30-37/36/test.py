import random,statistics as st,json
def choose(p,bank,how,order,get):
 w=[1.]*p
 hits={}
 for count in (3,3,2):
    def val(i):
        if how=='random':return 0
        a=sum(w[(i-u)%p] for u in bank)/sum(w)
        return a if how=='likely' else -abs(a-.5)
    selected=sorted([i for i in order if i not in hits],key=val,reverse=True)[:count]
    for i in sorted(selected):
        y=get(i)
        hits[i]=y
        for j in range(p):
            if ((i-j)%p in bank)!=y:w[j]/=3
 return list(hits.items())
def run(j):
 r=random.Random(364000+j);p=r.randrange(20,49,4);k=p//4
 a=set(r.sample(range(p),k));partial=a-{r.choice(sorted(a))}
 fake=set(r.sample(range(p),k-1))
 rotation=r.randrange(p)
 b={(i+rotation)%p for i in a}
 pos=r.sample(sorted(b),k);neg=r.sample(sorted(set(range(p))-b),k)
 order=r.sample(range(p),p)
 out=[]
 for key,n in [('one',1),('half',k//2),('fresh',0)]:
    c=(b-set(pos[:n]))|set(neg[:n]) if n else set(r.sample(range(p),k))
    assert len(partial)==len(fake)==len(c)-1
    methods={}
    for name,bank,how in [('random',partial,'random'),('wrong',partial,'variance'),('likely',partial,'likely'),('unrelated',fake,'variance'),('old',a,'variance')]:
        s=choose(p,bank,how,order,lambda i:int(i in c))
        assert len(s)==len(dict(s))==8
        methods[name]=s
    out.append([key,j,p,sorted(a),sorted(partial),sorted(c),methods])
 return out
if __name__=='__main__':
 rows=[x for j in range(512) for x in run(j)]
 with open('raw.json','x') as f:json.dump(rows,f)
 for key in ['one','half','fresh']:
    s=[{k:sum(dict(v).values()) for k,v in x[-1].items()} for x in rows if x[0]==key]
    print(key,{k:round(st.mean(t[k] for t in s),4) for k in s[0]})
    for k in s[0]:
        d=[t['wrong']-t[k] for t in s]
        print(k,round(st.mean(d),4),round(st.stdev(d)/len(d)**.5,4),sum(v>0 for v in d),sum(v<0 for v in d))
