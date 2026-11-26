import hashlib
import json
from pathlib import Path
import tempfile
import unittest


from daily_web import stage_resume_catalogue

class CompactCatalogue(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.out=self.root/'work'; self.home=self.out/'codex-home/sessions'
        self.home.mkdir(parents=True)
        self.src=self.root/'archive'; self.copy=self.home/'rollout.jsonl'
        self.local=[{'name':'read_section'},{'name':'goal_hypothesis'}]
        self.web=[*self.local,{'name':'web_fetch'}]

    def line(self,kind,tools,thread='t'):
        value={'thread_id':thread,'tools':tools}
        return {'type':kind,'payload':{'resume_metadata':{'dynamic_tools':value}} if kind=='compacted' else value}

    def adapt(self,header,events,wanted,*,mode=None):
        meta={'type':'session_meta','payload':{'id':'t','dynamic_tools':header}}
        if mode is not None:
            meta['payload']['history_mode']=mode
            meta['ordinal']=0
        raw=b''.join(json.dumps(v).encode()+b'\n' for v in [meta,*events])
        self.src.write_bytes(raw);self.copy.write_bytes(raw)
        proof=dict(thread_id='t',rollout_original=str(self.src),rollout_copy=str(self.copy),rollout_sha256=hashlib.sha256(raw).hexdigest(),dynamic_tools_SQLite_rows=0)
        (self.out/'native-copy-proof.json').write_text(json.dumps(proof))
        stage_resume_catalogue(self.out,'t',wanted,lambda p,x:p.write_text(json.dumps(x)))
        self.assertEqual(self.src.read_bytes(),raw)
        return raw,self.copy.read_bytes()

    def test_revocation_overrides_compaction_even_when_header_is_offline(self):
        raw,copy=self.adapt(self.local,[self.line('compacted',self.web)],self.local)
        self.assertTrue(copy.startswith(raw))
        self.assertEqual(json.loads(copy[len(raw):])['payload'],{'thread_id':'t','tools':self.local})

    def test_scoped_regrant_uses_current_schema_only(self):
        limited=[*self.local,{'name':'web_fetch','inputSchema':{'url':{'enum':['https://example.org/a']}}}]
        raw,copy=self.adapt(self.web,[self.line('compacted',self.local)],limited)
        self.assertEqual(json.loads(copy[len(raw):])['payload']['tools'],limited)

    def test_later_thread_owned_update_wins_foreign_entries_ignored(self):
        raw,copy=self.adapt(self.web,[self.line('compacted',self.web),self.line('dynamic_tools_updated',self.local),self.line('compacted',self.web,'other')],self.local)
        self.assertEqual(copy,raw)

    def test_unexpected_nonweb_drift_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'non-web'):
            self.adapt(self.local,[self.line('compacted',[{'name':'other'}])],self.local)
        self.assertEqual(self.src.read_bytes(),self.copy.read_bytes())


    def test_paginated_snapshot_needs_next_durable_ordinal(self):
        end=dict(self.line('compacted',self.web),ordinal=759)
        raw,copy=self.adapt(self.local,[end],self.local,mode='paginated')
        self.assertEqual(json.loads(copy[len(raw):])['ordinal'],760)
        with self.assertRaisesRegex(ValueError,'pagination'):
            self.adapt(self.local,[self.line('compacted',self.web)],self.local,mode='paginated')
