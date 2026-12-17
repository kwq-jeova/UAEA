import json
for n,(a,b,c) in enumerate(zip(*(open(k+'compose.jsonl') for k in ['../','../corrected/','']),strict=True)):
    x,y,z=map(json.loads,(a,b,c))
    for k in [0,1,2,3,4,5,7,6]:
        h=8 if k==6 else k
        for phase in [0,1]:assert x[1][phase][h]==y[1][phase][k]==z[1][phase][k]
        assert x[3][h]==y[3][k]==z[3][k]
    for a1,b1,c1 in zip(x[4],y[4],z[4]):
        assert a1[:4]==b1[:4]==c1[:4]
        if len(c1)==2:continue
        for A,B,C in zip(a1[4],b1[4],c1[4]):
            for aa,bb,cc in zip(A,B,C):
                assert aa[:6]+[aa[8],aa[7]]==bb[:8]==cc[:8]
assert n==255
print('256 trajectories: 7 unchanged + independent matches old last')
