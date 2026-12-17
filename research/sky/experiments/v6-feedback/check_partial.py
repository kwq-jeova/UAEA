"""Check the published partial card only; raw-byte verification stays on N1X."""
import json
from replicate import tasks, grade, require, PIN, BASE, HERE

card=json.loads((HERE/'n1x/partial.json').read_bytes())
require(card['base']==BASE and card['plan']==PIN and card['model']=='nemotron-bolt-n1x','baseline')
rows=card['rows']
for i,(r,x) in enumerate(zip(rows,tasks(),strict=True)):
    require(r['index']==i,'order')
    if i>=2:
        require(r==dict(index=i,status='not_run'),'unobserved')
        continue
    require(r['http']==200 and r['host']['state_recoverable'],'transport')
    if i==0:
        answer,=r['answers']
        require(r['status']=='completed' and r['host']['delivery_complete'] and
                grade(x,answer)==r['score'],'score')
    else:
        require(r['status']=='incomplete' and r['reason']['reason']=='max_output_tokens'
                and r['output_tokens']==12288 and not r['answers']
                and not r['host']['delivery_complete'] and not r['host']['advance_allowed']
                and r['host']['classification']=='task_incomplete','truncation')
for k in ('thread_sha','wire_sha','sse_sha'):
    require(rows[0][k]!=rows[1][k],'identity')
print('N1X partial: 1 scored, 1 incomplete, 6 not run')
