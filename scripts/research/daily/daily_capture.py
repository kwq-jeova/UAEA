"""Research-only bounded byte sink; no authority or execution decisions."""
from pathlib import Path
import json
import threading

class Tape:
 def __init__(self,path,limit=16*1024*1024):
  self.f=path.open('xb');self.limit=limit;self.total=0;self.stored=0;self.eof=False;self.limited=False;self.headers=None;self.error=None
 def read(self,chunk):
  self.total+=len(chunk);self.eof|=not bool(chunk)
  if not self.limited and self.error is None:
   remaining=max(0,self.limit-self.stored);prefix=chunk[:remaining]
   try:
    if prefix:self.f.write(prefix);self.f.flush();self.stored+=len(prefix)
   except Exception as ex:self.error=type(ex).__name__
   if len(prefix)!=len(chunk):self.limited=True
  # Observation failures/limits never replace bytes consumed by the transport.
  return chunk

class Budget:
 def __init__(self,limit=16*1024*1024):
  self.remaining={'upstream':limit,'downstream':limit};self.limit=limit;self.lock=threading.RLock()
class CaptureSession:
 def __init__(self,root,budget,max_requests=512):
  self.root=Path(root);self.root.mkdir(exist_ok=False);self.budget=budget;self.states={};self.max_requests=max_requests;self.skipped=0;self.closed=False
 def __call__(self,stage,rid,chunk,metadata):
  with self.budget.lock:
   if self.closed:return
   if rid not in self.states:
    if len(self.states)>=self.max_requests:self.skipped+=1;return
    folder=self.root/rid;folder.mkdir()
    self.states[rid]={'folder':folder,'upstream':Tape(folder/'upstream.sse'),'downstream':Tape(folder/'downstream.sse'),'finished':False}
   state=self.states[rid]
   if stage in ['upstream','downstream']:
    tape=state[stage]
    if not tape.limited and tape.error is None:
     tape.limit=min(tape.limit,tape.stored+self.budget.remaining[stage])
     reserve=min(len(chunk),max(0,tape.limit-tape.stored))
     self.budget.remaining[stage]-=reserve
    tape.read(chunk)
   elif stage=='finished':
    state['finished']=True;state['transport']=metadata
    for name in ['upstream','downstream']:state[name].f.close()
    self.save(rid)
 def save(self,rid):
  x=self.states[rid];data={'request_id':rid,'finished_callback':x['finished'],'transport':x.get('transport'),
    'scope':'captured HTTP body prefixes only; no model understanding or Workflow completion'}
  for k in ['upstream','downstream']:
   t=x[k];data[k]={'total':t.total,'stored':t.stored,'limit_hit':t.limited,'error':t.error}
  (x['folder']/'capture.json').write_text(json.dumps(data,indent=2)+'\n')
 def close(self):
  with self.budget.lock:
   self.closed=True
   for rid,x in self.states.items():
    for name in ['upstream','downstream']:
     if not x[name].f.closed:x[name].f.close()
    self.save(rid)
   (self.root/'session.json').write_text(json.dumps({'requests':len(self.states),'skipped_callbacks':self.skipped,
    'budget_per_layer':self.budget.limit,'remaining':self.budget.remaining,'scope':'storage budget only'},indent=2)+'\n')
