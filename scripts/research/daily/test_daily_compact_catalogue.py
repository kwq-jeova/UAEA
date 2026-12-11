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

    def test_v0_177_null_output_schema_normalized_but_non_null_rejected(self):
        with_null_local=[{**t,'outputSchema':None} for t in self.local]
        with_null_web=[{**t,'outputSchema':None} for t in self.web]
        # Identical tools except v0.177 outputSchema: null -> no spurious rewrite
        raw,copy=self.adapt(with_null_local,[dict(self.line('compacted',with_null_local),ordinal=10)],self.local,mode='paginated')
        self.assertEqual(copy,raw)
        # Web revocation across v0.177 compacted snapshot appends paginated update cleanly
        raw2,copy2=self.adapt(with_null_web,[dict(self.line('compacted',with_null_web),ordinal=10)],self.local,mode='paginated')
        self.assertTrue(copy2.startswith(raw2))
        appended=json.loads(copy2[len(raw2):])
        self.assertEqual(appended['ordinal'],11)
        self.assertEqual(appended['payload'],{'thread_id':'t','tools':self.local})
        # Genuine non-null outputSchema change on non-web tool is still rejected
        with_non_null=[{**self.local[0],'outputSchema':{'type':'object'}},self.local[1]]
        with self.assertRaisesRegex(ValueError,'non-web'):
            self.adapt(with_non_null,[],self.local)

    def test_v0_177_retained_web_tool_output_schema_drift_rejected_while_null_grant_and_revocation_pass(self):
        # (a) Retained web_fetch with non-None outputSchema drift MUST be rejected (fail-closed)
        drifted_web=[*self.local,{'name':'web_fetch','outputSchema':{'type':'object'}}]
        with self.assertRaisesRegex(ValueError,'outputSchema'):
            self.adapt(drifted_web,[],self.web)
        with self.assertRaisesRegex(ValueError,'outputSchema'):
            self.adapt(self.local,[dict(self.line('compacted',drifted_web),ordinal=12)],self.web,mode='paginated')
        # (b) Retained web_fetch with outputSchema: None is normalized & accepted (no spurious rewrite)
        null_web=[*self.local,{'name':'web_fetch','outputSchema':None}]
        raw_null,copy_null=self.adapt(null_web,[dict(self.line('compacted',null_web),ordinal=12)],self.web,mode='paginated')
        self.assertEqual(copy_null,raw_null)
        # (c) Legitimate web grant (local -> web) & web revocation (web -> local) continue working cleanly
        raw_grant,copy_grant=self.adapt(self.local,[dict(self.line('compacted',self.local),ordinal=12)],self.web,mode='paginated')
        self.assertEqual(json.loads(copy_grant[len(raw_grant):])['payload']['tools'],self.web)
        raw_revoke,copy_revoke=self.adapt(null_web,[dict(self.line('compacted',null_web),ordinal=12)],self.local,mode='paginated')
        self.assertEqual(json.loads(copy_revoke[len(raw_revoke):])['payload']['tools'],self.local)

    def test_json_bool_vs_int_strictly_distinguished_on_nonweb_and_web_tools(self):
        for old_val, new_val in ((False, 0), (True, 1)):
            with self.subTest(old=old_val, new=new_val):
                # 1. Non-web tool (read_section): bool vs int in inputSchema MUST raise drift
                old_local=[{'name':'read_section','inputSchema':{'enum':[old_val]}},{'name':'goal_hypothesis'}]
                new_local=[{'name':'read_section','inputSchema':{'enum':[new_val]}},{'name':'goal_hypothesis'}]
                with self.assertRaisesRegex(ValueError,'non-web'):
                    self.adapt(old_local,[],new_local)
                # 2. Retained web_fetch & web_search: bool vs int in outputSchema MUST raise drift
                for web_name in ('web_fetch', 'web_search'):
                    old_w=[*self.local,{'name':web_name,'outputSchema':{'enum':[old_val]}}]
                    new_w=[*self.local,{'name':web_name,'outputSchema':{'enum':[new_val]}}]
                    with self.assertRaisesRegex(ValueError,'outputSchema'):
                        self.adapt(old_w,[],new_w)
                # 3. Retained web_fetch & web_search: bool vs int in inputSchema MUST NOT match as unchanged
                for web_name in ('web_fetch', 'web_search'):
                    old_w=[*self.local,{'name':web_name,'inputSchema':{'enum':[old_val]}}]
                    new_w=[*self.local,{'name':web_name,'inputSchema':{'enum':[new_val]}}]
                    raw,copy=self.adapt(self.local,[dict(self.line('compacted',old_w),ordinal=20)],new_w,mode='paginated')
                    self.assertNotEqual(copy,raw)
                    appended=json.loads(copy[len(raw):])
                    updated_tool=next(t for t in appended['payload']['tools'] if t['name']==web_name)
                    self.assertIs(type(updated_tool['inputSchema']['enum'][0]), int)
                    self.assertEqual(updated_tool['inputSchema']['enum'][0], new_val)
