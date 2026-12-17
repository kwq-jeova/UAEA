import hashlib,json,sys
from pathlib import Path
src=Path(sys.argv[1])
hashes={p:h for h,p in (line.split() for line in (src/'genes.sha256').read_text().splitlines())}
rows=[]
for i in range(16):
    name=f'g{i}-1'
    data=(src/name).read_bytes()
    assert hashlib.sha256(data).hexdigest()==hashes[name]
    rows.append(dict(name=name,sha256=hashes[name],values=[list(map(int,v.split())) for v in data.splitlines()]))
with open('archive.json','x') as out:json.dump(rows,out,indent=1)
