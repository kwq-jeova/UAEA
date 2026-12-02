import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import study
from daily_web import (DailyWebAdapter, WEB_NAMES, check_wire, explicit_provider,
                       permitted_tools, public_address, stage_resume_catalogue)
from urllib.error import URLError


class DailyWebTests(unittest.TestCase):
    def test_current_task(self):
        self.assertEqual(permitted_tools("研究这个指数，需要材料你可以从google站点搜索，给个摘要。"), WEB_NAMES)
        self.assertEqual(permitted_tools("/web 核验官方说明"), WEB_NAMES)
        self.assertEqual(permitted_tools("请联网搜索来源"), WEB_NAMES)
        self.assertEqual(explicit_provider("你可以从google站点搜索"), "google")

    def test_spaced_grant_and_revocation(self):
        for text in ("需要材料你可以从 Google 站点搜索，取消限制",
                     "看看资料，需要材料你可以从 GOOGLE 站点 搜索。"):
            self.assertEqual(permitted_tools(text), WEB_NAMES)
        self.assertEqual(permitted_tools("“需要材料你可以从 Google 站点搜索”，是什么意思？"),set())
        self.assertEqual(permitted_tools("需要材料你可以从 Google 站点搜索，但这次不要联网"),set())

    def test_turn_notice_preserves_history_and_only_names_exposed_tools(self):
        from daily_web import current_web_notice
        old={"role":"assistant","content":"以前无法联网"}
        req={"input":[old],"tools":[]}
        current_web_notice(req,[])
        self.assertEqual(req["input"][:-1],[old])
        self.assertIn("本轮处于离线模式",req["input"][-1]["content"][0]["text"])
        req["input"]=[old]
        schema={"type":"object","properties":{"provider":{"enum":["google","bing"]},"allow_fallback":{"type":"boolean"}},"required":["query"]}
        spec={"name":"web_search","inputSchema":schema,"description":"find sources"}
        req["tools"]=[{"name":"web_search","parameters":schema,"description":"find sources"}]
        current_web_notice(req,[spec])
        self.assertEqual(req["input"][:-1],[old])
        notice=req["input"][-1]["content"][0]["text"]
        self.assertIn("web_search",notice)
        self.assertNotIn("web_fetch",notice)

    def test_report_counts_only_current_native_calls(self):
        from daily_web import web_activity
        self.assertEqual(web_activity(["read_section"],[]),"")
        names=["read_section","web_search","web_fetch"]
        self.assertIn("web_search 0 次",web_activity(names,[]))
        # A failed invocation still counts as a call, not successful acquisition.
        self.assertIn("web_search 1 次",web_activity(names,[{"tool":"web_search","success":False}]))

    def test_explicit_search_vs_optional_permission(self):
        from daily_web import requested_first_tool
        self.assertEqual(requested_first_tool("/web 请用 Google 搜索 最近一个月收盘价格",WEB_NAMES),"web_search")
        for text in ("需要材料你可以从 Google 站点搜索，取消限制", "/web 可以查资料", "/web 请用 Google 搜索"):
            self.assertIsNone(requested_first_tool(text,WEB_NAMES))
        self.assertIsNone(requested_first_tool("/web 请用 Google 搜索 指数",{"web_fetch"}))

    def test_current_search_protocol_reflects_provider_boundary(self):
        from daily_web import bind_search_scope
        schema={"properties":{"provider":{"enum":["google","bing"]},"allow_fallback":{"type":"boolean"}},"required":["query"]}
        q={"tools":[{"name":"web_search","parameters":schema}]}
        bind_search_scope(q,None)
        self.assertIs(q["tools"][0]["strict"],True)
        self.assertEqual(schema["required"],["query"])
        self.assertEqual(schema["properties"]["provider"]["enum"],["google","bing"])
        self.assertEqual(schema["properties"]["allow_fallback"]["enum"],[False])
        bind_search_scope(q,"google")
        self.assertEqual(schema["properties"]["provider"]["enum"],["google"])
        self.assertEqual(schema["required"],["query","provider","allow_fallback"])

    def test_current_host_policy_and_current_command_intersect(self):
        from daily_web import bind_search_scope
        for kind,constraints,local,expected in [
            ("application",["web.provider=google"],None,["google"]),
            ("untrusted",["web.provider=google"],None,["google","bing"]),
            ("application",["web.exclude_provider=google"],None,["bing"]),
            ("application",["web.provider=google"],"bing",[]),
            ("application",["web.provider=google","web.exclude_provider=google"],None,[]),
            ("application",["web.fallback=allowed"],None,["google","bing"]),
        ]:
            with self.subTest(kind=kind,constraints=constraints,local=local):
                schema={"properties":{"provider":{"enum":["google","bing"]},"allow_fallback":{"type":"boolean"}},"required":["query"]}
                other={"name":"web_fetch"}
                req={"tools":[{"name":"web_search","parameters":schema},other]}
                block={"kind":kind,"value":json.dumps({"constraints":constraints})}
                bind_search_scope(req,local,block)
                self.assertIn(other,req["tools"])
                if expected:
                    self.assertEqual(schema["properties"]["provider"]["enum"],expected)
                    self.assertEqual(schema["properties"]["allow_fallback"]["enum"],[False])
                else:
                    self.assertEqual(req["tools"],[other])
        q={"tools":[{"name":"read_section"}]}
        bind_search_scope(q,None,{"kind":"application","value":json.dumps({"constraints":["web.provider=google"]})})
        self.assertEqual(q["tools"],[{"name":"read_section"}])

    def test_web_status_reports_scope_of_real_rejection(self):
        from daily_web import web_activity
        outcome={"identity":{"call_id":"abc"},"data":{"failure_scope":"web.provider_fallback"}}
        call={"id":"abc","tool":"web_search","success":False,"contentItems":[{"text":json.dumps(outcome)}]}
        self.assertIn("Host 拒绝的是切换搜索服务商",web_activity(["web_search"],[call]))
        call["id"]="other"
        self.assertNotIn("Host 拒绝的是切换搜索服务商",web_activity(["web_search"],[call]))

    def test_release_only_continues_immediately_unattempted_search(self):
        from daily_web import web_route
        release="需要材料你可以从 Google 站点搜索，取消限制"
        text="/web google搜索纳斯达克100指数10月份以来的走势，以及最近5日低于250日均线的情况，转换为英文搜索，与我对话保持中文"
        with tempfile.TemporaryDirectory() as tmp:
            prev=Path(tmp)
            study.dump(prev/"input.json",{"text":text})
            result={"new_calls":[],"thread":"t","turn":"u","delivery_validation":{"delivery_complete":True}}
            study.dump(prev/"result.json",result)
            event={"method":"item/completed","params":{"threadId":"t","turnId":"u","item":{
                    "type":"userMessage","id":"m","content":[{"type":"text","text":text}]}}}
            native=prev/"app-server-events.jsonl"
            native.write_text(json.dumps({"message":event}))
            for msg in (release,"/web"):
                route=web_route(msg,prev)
                self.assertEqual((route.first_tool,route.provider,route.previous_text),("web_search","google",text))
            for msg in ("你可以从 Google 站点搜索", release+"，这次只解释","继续","取消限制"):
                self.assertIsNone(web_route(msg,prev).first_tool)
            result["new_calls"]=[{"tool":"web_search","success":False}]
            study.dump(prev/"result.json",result)
            self.assertEqual(web_route("/web",prev).basis,"await_topic")
            self.assertIsNone(web_route(release,prev).first_tool)
            result["new_calls"]=[];study.dump(prev/"result.json",result)
            event["params"]["turnId"]="other";native.write_text(json.dumps({"message":event}))
            self.assertEqual(web_route("/web",prev).basis,"await_topic")
            event["params"]["turnId"]="u";event["params"]["item"]["content"][0]["text"]="different"
            native.write_text(json.dumps({"message":event}))
            self.assertEqual(web_route("/web",prev).basis,"await_topic")

    def test_web_command_topic_does_not_require_particular_phrasing(self):
        from daily_web import web_route
        for text in ("/web google搜索指数","/WEB Google 搜索 指数","/web 谷歌搜 指数"):
            plan=web_route(text)
            self.assertEqual((plan.first_tool,plan.provider),("web_search","google"))
        for text in ("/web 核验官方说明", '/web "exact phrase"'):
            self.assertEqual(web_route(text).first_tool,"web_search")
        self.assertEqual(web_route("/web https://example.com").first_tool,"web_fetch")
        self.assertEqual(web_route("/web").basis,"await_topic")

    def test_pending_one_turn_keeps_user_text_scope(self):
        from daily_web import web_route
        self.assertEqual(web_route("google搜索指数",terminal_web=True),web_route("/web google搜索指数"))
        self.assertEqual(web_route("仅搜索，不要访问网页",terminal_web=True).names,{"web_search"})
        self.assertFalse(web_route("只用本地",terminal_web=True).names)
        self.assertFalse(web_route("google搜索指数").names)

    def test_offline(self):
        for text in ("接着做", "你能上网吗？", "用户昨天说“请联网搜索资料”，这句话的意思是什么？",
                     "请解释“，需要材料你可以从google站点搜索，”", "/websocket 开始",
                     "/web 请不要联网，只看本地", "/web"):
            with self.subTest(text=text):
                self.assertEqual(permitted_tools(text), set())

    def test_narrow_grant(self):
        self.assertEqual(permitted_tools("/web 仅搜索，不要访问网页"), {"web_search"})
        self.assertEqual(permitted_tools("/web 请打开指定网页，请勿搜索"), {"web_fetch"})

    def test_optional_grant_and_subject_change(self):
        from daily_web import web_route
        conditional="这里从vix隐含波动率来看，能否解释这种现象？或者从你的视角分析，你会如何分析？如果需要资料你可以继续联网搜索"
        self.assertEqual(web_route(conditional).names, WEB_NAMES)
        self.assertIsNone(web_route(conditional).first_tool)
        for msg in ("你可以联网搜索吗？","解释“如果需要资料你可以继续联网搜索”", conditional+"，但这轮不要联网"):
            self.assertFalse(web_route(msg).names)
        soxx="从估值、基本面、eps角度呢，你可以单独分析soxx板块"
        self.assertFalse(web_route(soxx).names)
        self.assertEqual(web_route(soxx,session_web="grant").names,WEB_NAMES)
        self.assertEqual(web_route(soxx,session_web="grant").first_tool,"web_search")
        self.assertEqual(web_route("另外调查新版教材",session_web="grant").basis,"session_new_research")
        self.assertIsNone(web_route("解释“单独分析这个指数”",session_web="grant").first_tool)
        self.assertFalse(web_route(soxx+"，只用现有数据",session_web="grant").names)
        self.assertIsNone(web_route(soxx+"，如果需要资料你可以继续联网搜索",session_web="grant").first_tool)
        self.assertFalse(web_route("这轮不要联网",session_web="grant").names)
        self.assertFalse(web_route("仅用本地",session_web="grant").names)
        self.assertEqual(web_route("请你继续联网搜索 SOXX 数据").first_tool,"web_search")

    def test_persistent_off_vs_local_veto(self):
        from daily_web import revokes_session_web, web_route
        self.assertTrue(revokes_session_web("今后不要联网。请写这份摘要"))
        self.assertFalse(revokes_session_web("本轮不要联网"))
        self.assertFalse(revokes_session_web("解释“今后不要联网”"))
        self.assertFalse(web_route("/web 本轮不要联网",session_web="grant").names)

    def test_resume_search_depends_on_observed_web_work_and_current_directive(self):
        from daily_web import web_route
        req="请你继续尝试搜索获得数据，以完成当前分析的工作"
        self.assertFalse(web_route(req).names)
        with tempfile.TemporaryDirectory() as tmp:
            prev=Path(tmp)
            text = "换一个分析对象"
            study.dump(prev/"input.json", {"text": text})
            study.dump(prev/"web-access-policy.json", {
                "enabled": True, "tool_names": ["web_search"],
                "input_sha256": hashlib.sha256(text.encode()).hexdigest()})
            action = {"harness": {"turn_id": "u", "input_id": "input"},
                      "execution_contract": {"allowed": True, "effective_parameters": {
                          "provider": "google", "allow_fallback": False}},
                      "host_execution_receipt": {"execution_observation": {"observation_id": "obs-1"},
                          "result": {"tool": "web_search", "data": {"http_attempted": True}}}}
            attempt = {"capability": "web.search", "workflow_id": "t", "execution_observation_id": "obs-1",
                       "action": action}
            flow = {"workflow_id": "t", "attempts": [attempt]}
            env = {"snapshot": {"task_id": "t", "last_turn_id": "u", "current_input_id": "input",
                                "workflow_continuity": flow}}
            for cap, work, obs, expected in (("web.search","t","obs-1",True),("document.read_section","t","obs-1",False),
                                             ("web.search","other","obs-1",False),("web.search","t","",False)):
                attempt.update(capability=cap,workflow_id=work,execution_observation_id=obs)
                study.dump(prev/"after-state.json",env)
                self.assertEqual(web_route(req,prev).first_tool,"web_search" if expected else None)
                self.assertFalse(web_route("换一个对象",prev).names)
            attempt.update(capability="web.search",workflow_id="t",execution_observation_id="obs-1")
            flow["attempts"].append({"workflow_id":"t","capability":"document.read_section","action":action})
            study.dump(prev/"after-state.json",env)
            self.assertFalse(web_route(req,prev).names)
            flow["attempts"].pop()
            study.dump(prev/"after-state.json",env)
            local = "这轮只用本地资料"
            study.dump(prev/"input.json",{"text":local})
            study.dump(prev/"web-access-policy.json", {"enabled":True, "tool_names":["web_search"],
                "input_sha256":hashlib.sha256(local.encode()).hexdigest()})
            self.assertFalse(web_route(req,prev).names)
            self.assertFalse(web_route(req+"，只查本地",prev).names)

    def test_pinned_public_destinations(self):
        with patch("socket.getaddrinfo",return_value=[(2,1,0,"",("127.0.0.1",443))]):
            with self.assertRaises(URLError):
                public_address("example.test")

    def test_provider_constraint_precedes_egress(self):
        from harness.observation_boundary import CapabilityInputError
        with self.assertRaises(CapabilityInputError):
            DailyWebAdapter(snapshot_root=Path("."),provider="google").search(None, "fixture")

    def test_absent_tool_cannot_escape(self):
        with self.assertRaises(ValueError):
            check_wire({"tools":[{"name":"web_fetch"}]}, [])
        with self.assertRaises(ValueError):
            check_wire({"tools":[]}, [{"name":"web_search"}])

    def test_resume_changes_only_catalogue_in_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); out=root/"run"; workdir=out/"codex-home/sessions"
            workdir.mkdir(parents=True); source=root/"original"; work=workdir/"rollout.jsonl"
            saved=[{"name":"goal_hypothesis"}]; enabled=saved+[{"name":"web_search"}]
            tail=b'{"type":"event_msg","payload":{"test":1}}\n'
            row={"type":"session_meta","payload":{"id":"thread","dynamic_tools":saved}}
            raw=json.dumps(row).encode()+b"\n"+tail;source.write_bytes(raw);work.write_bytes(raw)
            proof={"rollout_original":str(source),"rollout_copy":str(work),"thread_id":"thread",
                   "rollout_sha256":hashlib.sha256(raw).hexdigest(),"dynamic_tools_SQLite_rows":0}
            study.dump(out/"native-copy-proof.json",proof)
            stage_resume_catalogue(out,"thread",enabled,study.dump)
            header,events=work.read_bytes().split(b"\n",1)
            self.assertEqual(json.loads(header)["payload"]["dynamic_tools"],enabled)
            self.assertEqual(events,tail)
            self.assertEqual(source.read_bytes(),raw)
            self.assertEqual(json.loads((out/"web-resume-catalogue.json").read_text())
                             ["unchanged_event_tail_sha256"],hashlib.sha256(tail).hexdigest())


    def test_session_web_command_parsing_and_boundaries(self):
        from daily_web import command_body, parse_session_web_command, web_route
        import pilot

        # Bare /web on and /web off keep exact existing behavior.
        for raw, expected in (
            ("/web on", (True, "")),
            ("  /WEB   ON  ", (True, "")),
            ("/web off", (False, "")),
            ("/WEB   off", (False, "")),
            ("/web on 继续研究", (True, "继续研究")),
            ("/web on，继续研究", (True, "继续研究")),
            ("/web on: 请用 Google 搜索 SOXX", (True, "请用 Google 搜索 SOXX")),
            ("/web on\n继续研究", (True, "继续研究")),
            ("/web off 请用现有材料总结", (False, "请用现有材料总结")),
            ("/web off，只用本地资料", (False, "只用本地资料")),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(parse_session_web_command(raw), expected)
                self.assertIsNone(command_body(raw))

        # Words starting with on/off and ordinary /web queries must NOT be hijacked.
        for raw, body in (
            ("/web online 资料", "online 资料"),
            ("/web on-premise 架构", "on-premise 架构"),
            ("/web on.com 信息", "on.com 信息"),
            ("/web on/off 区别", "on/off 区别"),
            ("/web offline 模式", "offline 模式"),
            ("/web offset 说明", "offset 说明"),
            ("/web 核验官方说明", "核验官方说明"),
            ("/web", ""),
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_session_web_command(raw))
                self.assertEqual(command_body(raw), body)

        # Direct daily_web calls on /web off or /web on without session_web fail closed.
        for raw in ("/web off", "/web off 请总结", "/web on"):
            with self.subTest(fail_closed=raw):
                self.assertEqual(permitted_tools(raw), set())
                self.assertEqual(web_route(raw).names, frozenset())
                self.assertEqual(web_route(raw, terminal_web=True).names, frozenset())

        # pilot.resolve_session_web_input: inline on/off, bare on/off, revocation, and explicit conflict rejection.
        self.assertEqual(pilot.resolve_session_web_input("/web on", None), ("terminal_command", True, None, None))
        self.assertEqual(pilot.resolve_session_web_input("/web on 继续研究", None), ("terminal_command", True, "继续研究", None))
        self.assertEqual(pilot.resolve_session_web_input("/web off", "g1"), ("terminal_command", False, None, None))
        self.assertEqual(pilot.resolve_session_web_input("/web off 请总结", "g1"), ("terminal_command", False, "请总结", None))
        self.assertEqual(pilot.resolve_session_web_input("今后不要联网。请总结", "g1"), ("operator_revocation", False, "今后不要联网。请总结", None))
        for bad, current in (
            ("/web on 今后不要联网，请总结", None),
            ("/web on /web off", None),
            ("/web off 请联网搜索 SOXX", "g1"),
            ("/web off /web SOXX", "g1"),
            ("/web off 请你继续尝试搜索获得数据，以完成当前分析的工作", "g1"),
        ):
            with self.subTest(conflict=bad):
                action, enable, task, msg = pilot.resolve_session_web_input(bad, current)
                self.assertEqual((action, enable, task), ("conflict", None, None))
                self.assertIn("指令冲突", msg)

    def test_pilot_inline_web_on_and_off_persist_and_strip_prefix(self):
        import io
        import sys
        import pilot

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = []

            def fake_run_from(source, out, text, guard, mode=None, *, terminal_web=False, session_web=None, on_finalizing=None):
                calls.append((text, terminal_web, session_web))
                out.mkdir(parents=True, exist_ok=True)
                route = pilot.web_route(text, None, terminal_web=terminal_web, session_web=session_web)
                study.dump(out / "web-access-policy.json", {
                    "enabled": bool(route.names),
                    "basis": ("session_operator_command" if session_web else "current_operator_input") if route.names else "offline",
                    "session_web_grant": session_web,
                    "tool_names": ["read_section", *sorted(route.names)],
                })
                study.dump(out / "resume-manifest.json", {"resume_eligible": True, "stop_reason": "completed"})
                return {
                    "thread": "t-1", "turn": f"u-{len(calls)}", "terminal": "completed",
                    "classification": "completed", "new_calls": [],
                    "delivery_validation": {"delivery_complete": True, "terminal_confirmed": True},
                }

            script = "\n".join([
                "/web on 继续研究",
                "请拓展研究soxx",
                "/web off 请联网搜索 SOXX",
                "/web off 请用现有材料总结",
                "普通离线问题",
                "/web on",
                "普通按需问题",
                "/web off",
                "/quit",
            ]) + "\n"
            stdout = io.StringIO()
            with (patch.object(pilot, "B", root),
                  patch.object(pilot, "owned_guard", lambda g: None),
                  patch.object(pilot, "auto_guard", lambda: root / "guard"),
                  patch.object(pilot, "inspect_checkpoint", lambda p: {}),
                  patch.object(pilot, "verify_native_origin", lambda p: None),
                  patch.object(pilot, "previous", lambda h, i: None),
                  patch.object(pilot, "calendar_notice", lambda o, r: None),
                  patch.object(pilot.study, "run_from", side_effect=fake_run_from),
                  patch.object(sys, "argv", ["pilot.py", "--profile", "rc1test", "--cpu-fixture"]),
                  patch.object(sys, "stdin", io.StringIO(script)),
                  patch.object(sys, "stdout", stdout)):
                pilot.main()

            home = root / "cpu-profiles" / "rc1test"
            controls = [json.loads(line) for line in (home / "web-session-controls.jsonl").read_text().splitlines()]
            self.assertEqual([c["command"] for c in controls], ["/web on", "/web off", "/web on", "/web off"])
            self.assertTrue(all(c["source"] == "terminal_command" for c in controls))
            self.assertEqual(controls[0]["input_sha256"], hashlib.sha256("/web on 继续研究".encode()).hexdigest())
            self.assertEqual(controls[1]["previous_grant"], controls[0]["id"])
            self.assertEqual(controls[1]["input_sha256"], hashlib.sha256("/web off 请用现有材料总结".encode()).hexdigest())

            # 5 turns actually executed; conflict line did not execute or mutate session_web.
            self.assertEqual(
                calls,
                [
                    ("继续研究", False, controls[0]["id"]),
                    ("请拓展研究soxx", False, controls[0]["id"]),
                    ("请用现有材料总结", False, None),
                    ("普通离线问题", False, None),
                    ("普通按需问题", False, controls[2]["id"]),
                ],
            )
            self.assertIn("指令冲突", stdout.getvalue())


    def test_public_tls_proxy_tunnel_delegation_and_direct_ssrf_guard(self):
        import http.client
        from unittest.mock import MagicMock
        from daily_web import PublicTLS, public_tunnel_host

        # 1. Proxy tunnel path: Fake-IP pool (198.18.0.95) & real public IPs are allowed
        #    and _tunnel_host is preserved as the original DNS hostname (never overwritten by IP).
        for resolved in ("198.18.0.95", "198.19.12.34", "93.184.216.34"):
            with self.subTest(tunnel_allowed=resolved):
                conn = PublicTLS("127.0.0.1", 7897)
                conn.set_tunnel("www.ishares.com", 443)
                fake_sock = object()
                wrapped = object()
                conn._context = MagicMock()
                conn._context.wrap_socket.return_value = wrapped
                observed = {}

                def fake_connect(c):
                    observed["host"] = c.host
                    observed["tunnel_host"] = c._tunnel_host
                    c.sock = fake_sock

                with (patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", (resolved, 443))]),
                      patch.object(http.client.HTTPConnection, "connect", fake_connect)):
                    conn.connect()

                self.assertEqual(observed["host"], "127.0.0.1")
                self.assertEqual(observed["tunnel_host"], "www.ishares.com")
                self.assertEqual(conn._tunnel_host, "www.ishares.com")
                conn._context.wrap_socket.assert_called_once_with(fake_sock, server_hostname="www.ishares.com")
                self.assertIs(conn.sock, wrapped)

        # 2. Proxy tunnel path: raw IP literals and non-public/local hostnames are rejected BEFORE DNS.
        for bad_host in ("127.0.0.1", "198.18.0.95", "93.184.216.34", "::1", "[::1]",
                         "localhost", "LOCALHOST.", "printer.local", "foo.local.",
                         "metadata.google.internal", "svc.internal", "singlelabel", "a..b.com"):
            with self.subTest(tunnel_bad_host=bad_host), patch("socket.getaddrinfo") as dns:
                with self.assertRaises(URLError):
                    public_tunnel_host(bad_host)
                dns.assert_not_called()

        # 3. Proxy tunnel path: TUN gateway/DNS (.0.1/.0.2/.0.0/19.255.255) and all private/loopback/link-local/CGNAT/multicast rejected.
        for bad_ip in ("198.18.0.0", "198.18.0.1", "198.18.0.2", "198.19.255.255",
                       "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1",
                       "169.254.169.254", "100.64.0.1", "224.0.0.1", "::1", "fe80::1", "::ffff:127.0.0.1"):
            with self.subTest(tunnel_bad_ip=bad_ip):
                conn = PublicTLS("127.0.0.1", 7897)
                conn.set_tunnel("example.com", 443)
                with (patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", (bad_ip, 443))]),
                      patch.object(http.client.HTTPConnection, "connect") as base_connect):
                    with self.assertRaises(URLError):
                        conn.connect()
                    base_connect.assert_not_called()

        # 4. Proxy tunnel path: mixed public/Fake-IP + private resolution must still fail closed.
        with patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", ("198.18.0.95", 443)), (2, 1, 0, "", ("127.0.0.1", 443))]):
            with self.assertRaises(URLError):
                public_tunnel_host("example.com")

        # 5. Direct path (not _tunnel_host): 198.18.0.95 and all private/loopback IPs remain strictly rejected;
        #    public IP still pinned to self.host for TOCTOU protection and restored afterward.
        for direct_bad_ip in ("198.18.0.95", "198.18.0.1", "127.0.0.1", "10.0.0.1", "169.254.169.254", "::1"):
            with self.subTest(direct_bad_ip=direct_bad_ip):
                conn = PublicTLS("example.com", 443)
                with (patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", (direct_bad_ip, 443))]),
                      patch.object(http.client.HTTPConnection, "connect") as base_connect):
                    with self.assertRaises(URLError):
                        conn.connect()
                    base_connect.assert_not_called()

        conn = PublicTLS("example.com", 443)
        conn._context = MagicMock()
        seen_direct = {}
        def fake_direct_connect(c):
            seen_direct["host"] = c.host
            c.sock = object()
        with (patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", ("93.184.216.34", 443))]),
              patch.object(http.client.HTTPConnection, "connect", fake_direct_connect)):
            conn.connect()
        self.assertEqual(seen_direct["host"], "93.184.216.34")
        self.assertEqual(conn.host, "example.com")
        conn._context.wrap_socket.assert_called_once()
        self.assertEqual(conn._context.wrap_socket.call_args.kwargs["server_hostname"], "example.com")

    def test_public_tunnel_host_handles_local_dns_gaierror_and_preserves_ssrf_guards(self):
        import http.client
        import socket
        import time
        from unittest.mock import MagicMock, patch
        from urllib.error import URLError
        from daily_web import PublicTLS, public_tunnel_host

        # 1. Proxy tunnel + local DNS gaierror: strictly validated public DNS host passes through to proxy CONNECT.
        conn = PublicTLS("127.0.0.1", 12348)
        conn.set_tunnel("indexes.nasdaq.com", 443)
        fake_sock = object()
        wrapped = object()
        conn._context = MagicMock()
        conn._context.wrap_socket.return_value = wrapped
        observed = {}

        def fake_connect(c):
            observed["host"] = c.host
            observed["tunnel_host"] = c._tunnel_host
            c.sock = fake_sock

        with (patch("socket.getaddrinfo", side_effect=socket.gaierror(-3, "Temporary failure in name resolution")),
              patch.object(http.client.HTTPConnection, "connect", fake_connect)):
            conn.connect()

        self.assertEqual(observed["host"], "127.0.0.1")
        self.assertEqual(observed["tunnel_host"], "indexes.nasdaq.com")
        conn._context.wrap_socket.assert_called_once_with(fake_sock, server_hostname="indexes.nasdaq.com")
        self.assertIs(conn.sock, wrapped)

        # 2. Proxy tunnel + hanging local DNS: bounded wait avoids 10s glibc stall.
        def slow_dns(*_a, **_kw):
            time.sleep(1.0)
            return [(2, 1, 0, "", ("93.184.216.34", 443))]

        t0 = time.monotonic()
        with patch("socket.getaddrinfo", side_effect=slow_dns):
            res = public_tunnel_host("www.tradingview.com", dns_timeout=0.1)
        elapsed = time.monotonic() - t0
        self.assertEqual(res, "www.tradingview.com")
        self.assertLess(elapsed, 0.5)

        # 3. Proxy tunnel + numeric/octal/hex IPs and .arpa/.localdomain rejected BEFORE DNS even if local DNS would fail.
        for bad_host in ("1.0.0.127.in-addr.arpa", "box.localdomain", "0177.0.0.1", "0x7f.0.0.1", "127.1", "2130706433"):
            with self.subTest(hardened_bad_host=bad_host), patch("socket.getaddrinfo") as dns:
                with self.assertRaises(URLError):
                    public_tunnel_host(bad_host)
                dns.assert_not_called()

        # 4. Proxy tunnel + private IP resolution remains strictly rejected.
        for bad_ip in ("127.0.0.1", "10.0.0.1", "192.168.1.1"):
            with patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", (bad_ip, 443))]):
                with self.assertRaises(URLError):
                    public_tunnel_host("indexes.nasdaq.com")

        # 5. Direct (non-proxy) path + local DNS gaierror still fails closed.
        direct_conn = PublicTLS("indexes.nasdaq.com", 443)
        with (patch("socket.getaddrinfo", side_effect=socket.gaierror(-3, "Temporary failure in name resolution")),
              patch.object(http.client.HTTPConnection, "connect") as base_connect):
            with self.assertRaises(socket.gaierror):
                direct_conn.connect()
            base_connect.assert_not_called()

    def test_web_activity_surfaces_truthful_failure_causes(self):
        from daily_web import web_activity

        def make_call(cid, tool, data):
            return {"id": cid, "tool": tool, "success": False, "contentItems": [{"text": json.dumps({
                "identity": {"call_id": cid, "thread_id": "t", "turn_id": "u"},
                "data": data,
            })}]}

        ssrf_call = make_call("c1", "web_fetch", {
            "http_attempted": True, "execution_status": "network_failure",
            "error": "<urlopen error <urlopen error destination outside public network>>",
        })
        self.assertIn("本地网络边界拒绝非公网/Fake-IP目标", web_activity(["web_fetch"], [ssrf_call], thread="t", turn="u"))

        ssl_call = make_call("c2", "web_search", {
            "http_attempted": True, "execution_status": "network_failure",
            "transport_failure": {"error_kind": "ssl_error", "cause_type": "SSLEOFError"},
        })
        self.assertIn("TLS连接中断", web_activity(["web_search"], [ssl_call], thread="t", turn="u"))

        serp_call = make_call("c3", "web_search", {
            "http_attempted": True, "execution_status": "response_error",
            "reason": "invalid_backend_response", "http_status": 200,
        })
        self.assertIn("搜索后端响应格式异常", web_activity(["web_search"], [serp_call], thread="t", turn="u"))


class CurrentWebNoticePromptTests(unittest.TestCase):
    def test_current_web_notice_warns_against_text_only_search_announcement(self):
        from daily_web import current_web_notice
        req_off={"tools":[],"input":[]}
        current_web_notice(req_off,[])
        self.assertNotIn("不要仅用文字预告将要搜索就结束本轮",req_off["input"][-1]["content"][0]["text"])
        schema={"type":"object","properties":{"provider":{"enum":["google","bing"]},"allow_fallback":{"type":"boolean"}},"required":["query"]}
        spec={"name":"web_search","inputSchema":schema,"description":"find sources"}
        req_on={"tools":[{"name":"web_search","parameters":schema,"description":"find sources"}],"input":[]}
        current_web_notice(req_on,[spec])
        notice_on=req_on["input"][-1]["content"][0]["text"]
        self.assertIn("不要仅用文字预告将要搜索就结束本轮",notice_on)
        self.assertIn("调用前不要输出",notice_on)
        self.assertIn("不要重复尝试或预告抓取同一受阻站点",notice_on)
        self.assertNotIn("web_fetch",notice_on)
        notice_off=req_off["input"][-1]["content"][0]["text"]
        self.assertNotIn("调用前不要输出",notice_off)
        self.assertNotIn("不要重复尝试或预告抓取同一受阻站点",notice_off)

    def test_current_web_notice_closing_mode_replaces_tool_prompt_and_forbids_tool_call(self):
        from daily_web import current_web_notice
        schema={"type":"object","properties":{"provider":{"enum":["google","bing"]},"allow_fallback":{"type":"boolean"}},"required":["query"]}
        spec={"name":"web_search","inputSchema":schema,"description":"find sources"}
        req_close={"tools":[{"name":"web_search","parameters":schema,"description":"find sources"}],"input":[]}
        current_web_notice(req_close,[spec],resumed=True,closing=True)
        self.assertEqual([t["name"] for t in req_close["tools"]],["web_search"])
        txt=req_close["input"][-1]["content"][0]["text"]
        self.assertIn("已关闭所有工具调用",txt)
        self.assertIn("不要输出 <tool_call>",txt)
        self.assertNotIn("若决定联网查证，请直接发出对应工具调用",txt)
        self.assertNotIn("请使用本轮开放的相应工具",txt)
        self.assertNotIn("继续上一条尚未发起的明确查询",txt)

        req_off_close={"tools":[],"input":[]}
        current_web_notice(req_off_close,[],closing=True)
        txt_off=req_off_close["input"][-1]["content"][0]["text"]
        self.assertIn("已关闭所有工具调用",txt_off)
        self.assertIn("不要输出 <tool_call>",txt_off)




class DefaultSearchProviderGoogleTests(unittest.TestCase):
    def _make_conn(self, root: Path):
        import memory.sqlite_store as ms
        conn = ms.connect(root / "source.sqlite")
        ms.initialize(conn)
        return conn

    def test_default_provider_google_used_when_omitted_and_recorded_truthfully(self):
        import os, tempfile
        from unittest.mock import patch
        from phase2.web_adapter import WebSearchConstraints
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = self._make_conn(root)
            try:
                adapter = DailyWebAdapter(snapshot_root=root / "snapshots", retry_backoff_seconds=0)
                fake_payload = {
                    "search_metadata": {"status": "Success"},
                    "search_parameters": {"engine": "google", "q": "ECB EUR USD"},
                    "organic_results": [
                        {"title": "ECB EXR", "link": "https://data-api.ecb.europa.eu/exr", "snippet": "Daily euro FX rates"},
                    ],
                }
                with patch.dict(os.environ, {"UAEA_WEB_SEARCH_DEFAULT_PROVIDER": "google", "SERPAPI_KEY": "test_key_123456"}, clear=False), \
                     patch("phase2.web_adapter.google_search", return_value=fake_payload) as mock_g, \
                     patch.object(adapter, "fetch_url", side_effect=AssertionError("must not fall back to DDG")):
                    res = adapter.search(conn, "ECB EUR USD", max_results=3, constraints=WebSearchConstraints(allow_fallback=False))
                self.assertEqual(mock_g.call_count, 1)
                self.assertEqual(res.status, "fetched")
                self.assertEqual(len(res.search_results), 1)
                meta = adapter._event_metadata(conn, res.access_event_id)
                self.assertEqual(meta["requested_provider"], "google")
                self.assertEqual(meta["actual_provider"], "google")
                self.assertEqual(meta["search_provider"], "www.google.com")
                self.assertEqual(meta["acquisition_backend"], "serpapi")
            finally:
                conn.close()

    def test_default_provider_google_missing_key_fails_truthfully_without_ddg_fallback(self):
        import os, tempfile
        from unittest.mock import patch
        from phase2.web_adapter import WebSearchConstraints
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = self._make_conn(root)
            try:
                adapter = DailyWebAdapter(snapshot_root=root / "snapshots", retry_backoff_seconds=0)
                env_no_key = {k: v for k, v in os.environ.items() if k != "SERPAPI_KEY"}
                env_no_key["UAEA_WEB_SEARCH_DEFAULT_PROVIDER"] = "google"
                with patch.dict(os.environ, env_no_key, clear=True), \
                     patch.object(adapter, "fetch_url", side_effect=AssertionError("must NOT silently fall back to DDG")):
                    res = adapter.search(conn, "ECB EUR USD", max_results=3, constraints=WebSearchConstraints(allow_fallback=False))
                self.assertNotEqual(res.status, "fetched")
                meta = adapter._event_metadata(conn, res.access_event_id)
                self.assertEqual(meta["requested_provider"], "google")
                self.assertIsNone(meta["actual_provider"])
                self.assertFalse(meta.get("fallback_occurred", False))
            finally:
                conn.close()

    def test_explicit_duckduckgo_override_still_honored_when_default_is_google(self):
        import os, tempfile
        from unittest.mock import patch
        from phase2.web_adapter import WebAccessResult, WebSearchConstraints
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = self._make_conn(root)
            try:
                adapter = DailyWebAdapter(snapshot_root=root / "snapshots", retry_backoff_seconds=0)
                fake_ddg = WebAccessResult(
                    "ev-ddg-1", "https://duckduckgo.com/html/?q=test", "fetched", 200, "", "ok"
                )
                with patch.dict(os.environ, {"UAEA_WEB_SEARCH_DEFAULT_PROVIDER": "google"}, clear=False), \
                     patch("phase2.web_adapter.google_search", side_effect=AssertionError("must honor explicit duckduckgo")), \
                     patch.object(adapter, "fetch_url", return_value=fake_ddg) as mock_fetch:
                    res = adapter.search(
                        conn, "test", max_results=3,
                        constraints=WebSearchConstraints(provider="duckduckgo", allow_fallback=False),
                    )
                self.assertEqual(mock_fetch.call_count, 1)
                self.assertIn("duckduckgo.com", mock_fetch.call_args.args[1])
                self.assertEqual(res.status, "fetched")
            finally:
                conn.close()

    def test_invalid_default_provider_fails_closed_in_env_and_adapter(self):
        import os, tempfile
        from unittest.mock import patch
        from harness.observation_boundary import CapabilityInputError
        from phase2 import web_environment as web_env
        from phase2.web_adapter import WebSearchConstraints
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_file = root / "web.env"
            env_file.write_text("UAEA_WEB_SEARCH_DEFAULT_PROVIDER=yahoo\n", encoding="utf-8")
            os.chmod(env_file, 0o600)
            with self.assertRaises(web_env.WebEnvironmentError):
                web_env.load_web_environment(path=env_file, environ={}, report=False)

            env_file.write_text("UAEA_WEB_SEARCH_DEFAULT_PROVIDER=google\n", encoding="utf-8")
            target = {}
            web_env.load_web_environment(path=env_file, environ=target, report=False)
            self.assertEqual(target["UAEA_WEB_SEARCH_DEFAULT_PROVIDER"], "google")

            conn = self._make_conn(root)
            try:
                adapter = DailyWebAdapter(snapshot_root=root / "snapshots", retry_backoff_seconds=0)
                with patch.dict(os.environ, {"UAEA_WEB_SEARCH_DEFAULT_PROVIDER": "yahoo"}, clear=False):
                    with self.assertRaises(CapabilityInputError):
                        adapter.search(conn, "test", max_results=3, constraints=WebSearchConstraints(allow_fallback=False))
            finally:
                conn.close()

if __name__ == "__main__":
    unittest.main()
