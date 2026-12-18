from pathlib import Path
src=Path('../test.py').read_text().split("if __name__")[0].replace("364000+j","365000+j")
src=src[:src.index("    for name,bank,how in")]+"""    for name in ['all','positive','negative','none']:
        s=choose(p,partial,name,order,lambda i:int(i in c))
        methods[name]=s
    assert len({tuple(s[:3]) for s in methods.values()})==1
    out.append([key,j,p,sorted(a),sorted(partial),sorted(c),methods])
 return out
"""
src=src.replace('        for j in range(p):',"""        if how=='none' or how=='positive' and not y or how=='negative' and y:continue
        for j in range(p):""")
exec(src)
rows=[x for j in range(1024) for x in run(j)]
with open('raw.json','x') as f:json.dump(rows,f)
for k in ['one','half','fresh']:
 for misses in [False,True]:
    s=[{a:sum(y for i,y in v) for a,v in x[-1].items()} for x in rows if x[0]==k and (not misses or not any(y for i,y in x[-1]['all'][:3]))]
    print(k,misses,len(s),{a:round(st.mean(x[a] for x in s),4) for a in s[0]})
    for a,b in [('all','positive'),('negative','none')]:
        v=[x[a]-x[b] for x in s]
        print(a,b,round(st.mean(v),4),round(st.stdev(v)/len(v)**.5,4),sum(x>0 for x in v),sum(x<0 for x in v))
