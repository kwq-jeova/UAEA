"""Daily uses the repository Harness and preserves verified source prefixes on restore."""
from copy import deepcopy
import json

import h3_harness_interactive_repl as repl
from research.goal_continuity import ContinuityJournal as OriginalJournal
from research.goal_continuity_session import ContinuityApp
from research.document_adapter import ResearchDocumentAdapter
from research.recover_goal_history import clone_native_home
from research.longitudinal_dialogue import check_guard,close_with_receipt
from h3_context_characterization import Sandbox,LedgerStub,write_config
from harness.codex_dynamic_tools import DynamicToolBinding
from daily_capture import CaptureSession,Budget

class ContinuityJournal(OriginalJournal):
 """Research fork: retain verified immutable origins across copied/growing logs."""
 def append(self,kind,payload):
  payload=deepcopy(payload)
  for oid in payload.get('origins',{}):
   if oid in self.origins:
    if self.source_status(oid)!='original_native_prefix_verified':
     raise ValueError('Original source no longer verifies: '+oid)
    payload['origins'][oid]=deepcopy(self.origins[oid])
  return super().append(kind,payload)

def rows(p):return [json.loads(l)for l in p.read_text().splitlines()if l.strip()]if p.exists()else[]
def plain(v):
 if v is None or isinstance(v,(str,int,float,bool)):return v
 if isinstance(v,dict):return {str(k):plain(x)for k,x in v.items()}
 if isinstance(v,(list,tuple)):return [plain(x)for x in v]
 if isinstance(v,set):return sorted([plain(x)for x in v],key=lambda x:json.dumps(x,sort_keys=True))
 if hasattr(v,'__dict__'):return {'class':type(v).__qualname__,'fields':plain(vars(v))}
 raise TypeError(type(v).__name__)
Original=repl.ProviderHistoryBridge
