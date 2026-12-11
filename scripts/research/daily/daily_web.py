"""Current-input opt-in for public web reads in the daily entry."""
from __future__ import annotations

from daily_adapter import note_role
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import threading
import time
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, build_opener

from harness.execution_host import SharedExecutionHost
from runtime.tools import ToolRegistry
from phase2.web_adapter import SUPPORTED_SEARCH_PROVIDERS, WebAdapter

WEB_NAMES = {"web_search", "web_fetch"}
WEB_NOTICE_HEADER = "[UAEA Host · 本轮联网状态与执行规则]\n"
WEB_FETCH_DEFAULT_CHARS = 5000
WEB_FETCH_MAX_CHARS = 6000
WEB_FETCH_MICRO_TAIL_CHARS = 1000
WEB_FETCH_ABSORB_HARD_CAP = 6500
NATURAL = re.compile(r"^(?:本轮允许联网[，。,:：\s]|请联网(?:搜索|核查|查证|查阅)|请(?:用|通过)\s*(?:Google|谷歌)\s*(?:搜索|查询)|需要材料[，,]?\s*你可以从\s*(?:Google|谷歌)\s*站点\s*搜索)", re.I)


# Only accept a command, a direct instruction at the start, or a complete
# explicit grant clause. Never derive network permission from stored dialogue.
GRANT_CLAUSE = re.compile(
    r"(?:^|[，,。；;\n])\s*(?:需要材料[，,]?\s*)?你可以从\s*(?:Google|谷歌)\s*站点\s*搜索"
    r"(?=\s*(?:[，,。；;\n]|$))", re.I)
NEGATIVE = r"(?:不要|请勿|禁止|不许|无需|不需要|不可|不能|不允许|不必|不准|不再|不用|不得|别|勿|不)\s*(?:(?:再|继续)\s*)?"
ONLY = r"(?:只|仅)(?:允许|能|可|需|限于|限)?\s*"
DENY_WEB = re.compile(
    rf"{NEGATIVE}(?:使用网络|联网|上网|网上(?:搜索|查询|查阅))|{ONLY}(?:搜索|查阅|检索|使用|用|查|看)?本地"
    r"|(?:保持离线|离线(?:答复|回答|处理))")
SEARCH_ACTION = r"(?:搜索|检索|查询)"
FETCH_ACTION = r"(?:打开|访问|抓取|读取|取页)"
DENY_FETCH = re.compile(rf"{ONLY}{SEARCH_ACTION}|{NEGATIVE}{FETCH_ACTION}(?:网页|页面|链接|网站|网址)")
DENY_SEARCH = re.compile(rf"{ONLY}{FETCH_ACTION}|{NEGATIVE}{SEARCH_ACTION}")
QUOTED = re.compile(r'“[^”]*(?:”|$)|「[^」]*(?:」|$)|『[^』]*(?:』|$)|‘[^’]*(?:’|$)|"[^"]*(?:"|$)|`[^`]*(?:`|$)|(?<![A-Za-z0-9])\x27[^\x27]*\x27')


OPTIONAL_SEARCH = re.compile(
    r"(?:^|[，,。！？!?；;\n])\s*(?:(?:如果|若|如)?(?:需要|需)(?:数据|资料|材料|时)?[，,\s]*)?"
    r"(?:你|您)?(?:可以|可按需|可)(?:继续)?(?:联网|上网)(?:搜索|查找|查询|查阅|核实|查证)"
    r"(?=\s*(?:[，,。！!；;\n]|$))")
DIRECT_WEB = re.compile(
    r"^(?:请(?:你|您)?|麻烦(?:你|您)?)(?:再|继续)?(?:尝试|试着)?(?:联网|上网)"
    r"(?:搜索|搜一下|检索|查找|查询|核查|查证|查阅)")
# In operator-selected web research mode, an explicit assignment to research
# another subject starts a fresh lookup. Discussion and conditional grants stay auto.
NEW_RESEARCH = re.compile(
    r"(?:^|[，,。！？!?；;\n])\s*(?:(?:请(?:你|您)?|你(?:可以)?|您(?:可以)?|帮我|接下来|现在)\s*)*"
    r"(?:(?:单独|另外|另行|改为|转而|换成|(?:用|按|沿用)(?:同样|相同)的?方法)(?:研究|分析|调查|考察)"
    r"|(?:换(?:一个|个)?(?:对象|标的|主题)[，,：:\s]*(?:研究|分析|调查)))\s*[^，,。！？!?\s]")
EXISTING_ONLY = re.compile(r"(?:只|仅)(?:用|按|根据|基于|用到)(?:当前|现有|已有|上述|以上|刚才|上轮)(?:的)?(?:数据|资料|材料|结果)|(?:不用|不必)(?:再)?查(?:新资料|网络|网页|网上)|不查新资料")
# A request to resume an unspecified search is ambiguous in a fresh or local
# task. Only resolve this wording against a recorded public-search operation.
RESUME_SEARCH = re.compile(
    r"^(?:请(?:你|您)?|麻烦(?:你|您)?)?(?:继续|再次|再)(?:尝试|试着)?(?:搜索|检索)"
    r"(?:以|来)?(?:获取|获得|收集)(?:所需|相关)?(?:资料|数据)"
    r"(?:[，,]?\s*(?:以|来)?完成(?:当前|本次|这次|上述)(?:分析|研究|查询)(?:的工作|任务)?)?[。！!\s]*$")



FETCH_DIRECTIVE = re.compile(rf"{ONLY}(?:打开|访问|读取|抓取)")
TARGET_WORDS = r"(?:(?:这(?:一?个|些|几个)|该|此|指定的?|目标|以下|下列|下面的?)\s*(?:网址|链接|网页|页面|URL))"
URI_TOKEN = re.compile(r"""[a-z][a-z0-9+.-]*://[^\s<>"'《》“”‘’【】（）\x60，。；！？、]+""", re.I)
TARGET_PREFIX = re.compile(rf"^\s*(?:{TARGET_WORDS})?\s*[：:\s<《“‘\x22\x27\x60]*$", re.I)


def explicit_fetch_targets(text):
    """None gives the ordinary fetch tool. An empty tuple grants no destination."""
    # Preserve offsets so a literal URL can be written in quotes or backticks.
    unquoted = QUOTED.sub(lambda match: " " * len(match[0]), text)
    for marker in FETCH_DIRECTIVE.finditer(unquoted):
        tail = text[marker.end():]
        urls = list(URI_TOKEN.finditer(tail))
        if not urls:
            first_clause = re.split(r"[，,。；;！？!?\n]", tail, maxsplit=1)[0].strip()
            if re.fullmatch(r"(?:网页|页面|网址|链接|网站)?", first_clause):
                continue
            return ()
        if len(urls) != 1 or not TARGET_PREFIX.fullmatch(tail[:urls[0].start()]):
            return ()
        url = urls[0][0]
        try:
            parts = urlsplit(url)
            if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                    or parts.password is not None or parts.port not in (443, None)):
                return ()
        except ValueError:
            return ()
        return (url,)
    return None


def revokes_session_web(text):
    plain = QUOTED.sub(" ", text).strip()
    return bool(re.search(r"(?:^|[，,。；;！？!?\n])\s*(?:从现在(?:开始|起)|以后|今后|后续|接下来)"
                          r"[，,\s]*(?:请)?(?:都)?(?:不再|不要|禁止|别)(?:再)?(?:联网|上网|使用网络)",plain))


def permitted_tools(text, *, session_web=False, resumed_search=False):
    request = QUOTED.sub(" ", text.strip())
    if DENY_WEB.search(request) or EXISTING_ONLY.search(request) or revokes_session_web(text):
        return set()
    if not (session_web or resumed_search or bool(command_body(text)) or NATURAL.match(request)
            or DIRECT_WEB.match(request) or GRANT_CLAUSE.search(request) or OPTIONAL_SEARCH.search(request)):
        return set()
    names = set(WEB_NAMES)
    if DENY_FETCH.search(request):
        names.discard("web_fetch")
    if DENY_SEARCH.search(request):
        names.discard("web_search")
    return names


PROVIDER = r"Google|谷歌|Bing|DuckDuckGo"
SEARCH_VERB = r"搜索|查询|检索|查找|搜一下|搜一搜|搜|search"
SEARCH_COMMAND = re.compile(
    rf"^(?:请)?(?:(?:(?:用|通过|使用)\s*)?(?P<provider>{PROVIDER})\s*|联网\s*)?"
    rf"(?:{SEARCH_VERB})[：:，,\s]*(?P<subject>.*)$", re.I)
OPTIONAL = re.compile(r"^(?:如需|如果|可以|允许|需要(?:材料|时)|按需|不必|无需|先别|先不要|不要|仅授权|只授权|请解释)|(?:能|可以)联网吗")
RELEASE = re.compile(r"^(?P<grant>.+)[，,。；;]\s*取消限制[。！!]?$",re.I)


SESSION_WEB_COMMAND = re.compile(
    r"^\s*/web\s+(?P<state>on|off)(?:(?:\s+|[，,：:；;。！!]+)(?P<rest>.*))?$",
    re.I | re.S,
)


def parse_session_web_command(text):
    """Parse `/web on [task]` or `/web off [task]`. Returns `(enable, rest)` or `None`."""
    match = SESSION_WEB_COMMAND.match(text)
    if not match:
        return None
    return match["state"].casefold() == "on", (match["rest"] or "").strip()


def command_body(text):
    if parse_session_web_command(text) is not None:
        return None
    words = text.strip().split(maxsplit=1)
    if words and words[0].casefold() == "/web":
        return words[1].strip() if len(words) > 1 else ""
    return None


def requested_first_tool(text, names):
    body = command_body(text)
    content = text.strip() if body is None else body
    plain = QUOTED.sub(" ",content).strip()
    if not names or not content or OPTIONAL.search(plain):
        return None
    match = SEARCH_COMMAND.match(content)
    if match:
        if "web_search" in names and match["subject"].strip(" 。，：:！!？?"):
            return "web_search"
        return None
    if body is None:
        return None
    # A URL supplied as a destination is a page read. An ordinary /web topic
    # requests discovery even when the operator has not used a search verb.
    if re.search(r"https?://",content,re.I):
        return "web_fetch" if "web_fetch" in names else None
    return "web_search" if "web_search" in names else None


PROVIDER_GROUP = rf"(?:{PROVIDER})(?:\s*(?:、|,|，|/|或(?:者)?|与|和|及)\s*(?:{PROVIDER}))*"
PROVIDER_VERB = r"(?:使用|通过|用|从|切换到|改用|选用)"
PROVIDER_CLAUSE = re.compile(
    rf"(?:(?P<deny>{NEGATIVE})(?:{PROVIDER_VERB})?|{PROVIDER_VERB})\s*(?P<choices>{PROVIDER_GROUP})",
    re.I)


def provider_scope(text):
    plain = QUOTED.sub(" ", text).strip()
    body = command_body(plain)
    command = SEARCH_COMMAND.match(plain if body is None else body)
    positive, excluded = set(), set()

    def canonical(name):
        return "google" if name == "谷歌" else name.casefold()

    if command and command["provider"]:
        positive.add(canonical(command["provider"]))
    for match in PROVIDER_CLAUSE.finditer(plain):
        target = excluded if match["deny"] else positive
        target.update(canonical(p) for p in re.findall(PROVIDER, match["choices"], re.I))
    if len(positive) > 1:
        excluded.update(SUPPORTED_SEARCH_PROVIDERS - positive)
    return next(iter(positive)) if len(positive) == 1 else None, frozenset(excluded)


def explicit_provider(text):
    return provider_scope(text)[0]


def unattempted_search(previous_run):
    if previous_run is None:
        return None
    result = json.loads((previous_run/"result.json").read_text())
    calls = result.get("new_calls")
    if (result.get("delivery_validation",{}).get("delivery_complete") is not True
            or not isinstance(calls,list) or any(c.get("tool") in WEB_NAMES for c in calls)):
        return None
    text = json.loads((previous_run/"input.json").read_text())["text"]
    if requested_first_tool(text,permitted_tools(text)) != "web_search":
        return None
    # A continuation can initiate real egress. Bind its task to the actual
    # Native user message for the selected sealed Turn, not just input.json.
    user_items = {}
    with (previous_run/"app-server-events.jsonl").open() as stream:
        for line in stream:
            event=json.loads(line).get("message",{})
            params=event.get("params") or {}
            item=params.get("item") or {}
            if (event.get("method")=="item/completed" and params.get("threadId")==result["thread"]
                    and params.get("turnId")==result["turn"] and item.get("type")=="userMessage"):
                content=item.get("content",[])
                if len(content)!=1 or content[0].get("type")!="text" or content[0].get("text")!=text:
                    return None
                user_items[item["id"]]=text
    return text if len(user_items)==1 else None


@dataclass(frozen=True)
class WebRoute:
    names: frozenset
    provider: str | None = None
    first_tool: str | None = None
    basis: str = "auto"
    previous_text: str | None = None
    excluded_providers: frozenset = frozenset()
    fetch_targets: tuple[str, ...] | None = None


def prior_public_search(previous_run):
    """Resolve a current request to continue searching against the immediately preceding input."""
    if previous_run is None or not (previous_run / "web-access-policy.json").is_file():
        return None
    policy = json.loads((previous_run / "web-access-policy.json").read_text())
    if policy.get("enabled") is not True or "web_search" not in policy.get("tool_names", ()):
        return None
    last_input = json.loads((previous_run / "input.json").read_text())["text"]
    if (policy.get("input_sha256") != hashlib.sha256(last_input.encode()).hexdigest()
            or "web_search" not in permitted_tools(last_input, session_web=True)):
        return None

    snapshot = json.loads((previous_run / "after-state.json").read_text())["snapshot"]
    workflow = snapshot["workflow_continuity"]
    task, turn, input_id = (snapshot.get(k) for k in ("task_id", "last_turn_id", "current_input_id"))
    if not all((task, turn, input_id)) or workflow.get("workflow_id") != task:
        return None
    # Attempts accumulate across turns. Neither a prior grant nor that list's
    # last entry, by itself, identifies a search made for the preceding input.
    attempts = []
    for step in workflow["attempts"]:
        harness = step.get("action", {}).get("harness", {})
        if (step.get("workflow_id") == task and harness.get("turn_id") == turn
                and harness.get("input_id") == input_id):
            attempts.append(step)
    if not attempts or attempts[-1].get("capability") not in {"web.search", "web.fetch"}:
        return None
    for step in reversed(attempts):
        if step.get("capability") != "web.search":
            continue
        action = step["action"]
        contract = action.get("execution_contract", {})
        receipt = action.get("host_execution_receipt", {})
        observed = receipt.get("execution_observation", {}).get("observation_id")
        result = receipt.get("result", {})
        params = contract.get("effective_parameters", {})
        if (contract.get("allowed") is True and observed and observed == step.get("execution_observation_id")
                and result.get("tool") == "web_search" and result.get("data", {}).get("http_attempted") is True
                and params.get("allow_fallback") is False):
            observed_provider = result["data"].get("actual_provider")
            provider = params.get("provider") or observed_provider
            if provider in SUPPORTED_SEARCH_PROVIDERS and observed_provider in (None, provider):
                return provider
    return None

def web_route(text, previous_run=None, *, terminal_web=False, session_web=None):
    # A separate /web line can authorize a single following terminal input.
    control = "/web "+text if terminal_web and command_body(text) is None and parse_session_web_command(text) is None else text
    continue_search = bool(RESUME_SEARCH.fullmatch(text.strip()))
    previous_provider = prior_public_search(previous_run) if continue_search and not (session_web or terminal_web) else None
    resume = continue_search and bool(session_web or terminal_web or previous_provider)
    names = frozenset(permitted_tools(control, session_web=bool(session_web), resumed_search=resume))
    provider, excluded = provider_scope(control)
    if previous_provider:
        names = names & {"web_search"}
        provider = previous_provider
    bare = command_body(text) == ""
    release = RELEASE.fullmatch(text.strip()) if names else None
    if bare or (release and GRANT_CLAUSE.fullmatch(release["grant"].strip())):
        previous = unattempted_search(previous_run)
        if previous and (bare or ("web_search" in names and explicit_provider(previous)==explicit_provider(text))):
            # Carry forward restrictions on the previous request, never broaden it.
            continued = frozenset(permitted_tools(previous))
            previous_provider, previous_exclusions = provider_scope(previous)
            return WebRoute(continued if bare else names & continued, previous_provider,
                            "web_search", "resume_unattempted_search", previous, excluded | previous_exclusions)
        if bare:
            return WebRoute(frozenset(),basis="await_topic")
    fetch_targets = explicit_fetch_targets(control) if "web_fetch" in names else None
    if fetch_targets == ():
        names = names - {"web_fetch", "web_search"}
    first = requested_first_tool(control,names)
    if "web_search" in names and (resume or DIRECT_WEB.match(QUOTED.sub(" ",text.strip()))):
        first = "web_search"
    basis = "explicit_web_action" if first else "auto"
    if resume and first:
        basis = "continue_public_search"
    plain = QUOTED.sub(" ",text.strip())
    if (session_web and "web_search" in names and NEW_RESEARCH.search(plain)
            and not OPTIONAL_SEARCH.search(plain)):
        first, basis = "web_search", "session_new_research"
    if first == "web_search" and (provider in excluded or excluded >= SUPPORTED_SEARCH_PROVIDERS):
        first, basis = None, "auto"
    if fetch_targets == ():
        basis = "ambiguous_fetch_target"
    return WebRoute(names, provider if "web_search" in names else None, first, basis,
                    excluded_providers=excluded, fetch_targets=fetch_targets)



class DailyToolRegistry(ToolRegistry):
    def __init__(self, *args, fetch_targets=None, web_adapter=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fetch_targets = fetch_targets
        self.web_adapter = web_adapter

    def _execute_web_fetch(self, arguments, objective):
        from harness.observation_boundary import CapabilityInputError
        args = dict(arguments) if isinstance(arguments, dict) else {}
        if self.fetch_targets is not None and args.get("url") not in self.fetch_targets:
            raise CapabilityInputError("Fetch URL is outside the current input's allowed destination; no request made")
        req_max = args.get("max_chars", WEB_FETCH_DEFAULT_CHARS)
        if type(req_max) is not int or req_max < 1 or req_max > WEB_FETCH_MAX_CHARS:
            raise CapabilityInputError(
                f"Use integer start_char>=0, max_chars in 1..{WEB_FETCH_MAX_CHARS} and a valid source_event_id"
            )
        first_args = {**args, "max_chars": min(req_max, 3000)}
        result = super().execute("web_fetch", first_args, objective)
        if getattr(result, "ok", None) is not True or not isinstance(getattr(result, "data", None), dict):
            return result
        excerpt = result.data.get("source_excerpt")
        if not isinstance(excerpt, dict):
            return result
        total_chars = excerpt.get("extracted_text_chars")
        s0 = excerpt.get("start_char")
        e0 = excerpt.get("end_char")
        src_eid = excerpt.get("source_event_id") or result.data.get("access_event_id")
        url = result.data.get("url") or args.get("url")
        if (isinstance(total_chars, int) and isinstance(s0, int) and isinstance(e0, int)
                and excerpt.get("has_more") is True and isinstance(src_eid, str) and src_eid and isinstance(url, str) and url):
            target_end = min(total_chars, s0 + req_max)
            # Absorb micro-tails <= 1,000 chars in one hop for standard research fetches (within 12 KB dispatch cap).
            if (req_max >= 3000 and 0 < (total_chars - target_end) <= WEB_FETCH_MICRO_TAIL_CHARS
                    and (total_chars - s0) <= WEB_FETCH_ABSORB_HARD_CAP):
                target_end = total_chars
            cur_end = e0
            parts = [str(excerpt.get("text") or "")]
            continuation_failed = False
            continuation_error = None
            while cur_end < target_end:
                chunk = min(3000, target_end - cur_end)
                cont = super().execute(
                    "web_fetch",
                    {"url": url, "source_event_id": src_eid, "start_char": cur_end, "max_chars": chunk},
                    objective,
                )
                if getattr(cont, "ok", None) is not True or not isinstance(getattr(cont, "data", None), dict):
                    continuation_failed = True
                    cdata = getattr(cont, "data", None)
                    continuation_error = (
                        (cdata.get("error") or cdata.get("reason")) if isinstance(cdata, dict) else None
                    ) or getattr(cont, "message", None) or "continuation_fetch_failed"
                    break
                cex = cont.data.get("source_excerpt")
                if not isinstance(cex, dict) or not isinstance(cex.get("end_char"), int) or cex["end_char"] <= cur_end:
                    continuation_failed = True
                    continuation_error = "continuation_excerpt_no_progress"
                    break
                parts.append(str(cex.get("text") or ""))
                cur_end = cex["end_char"]
                if cex.get("has_more") is False:
                    break
            if cur_end > e0:
                combined = "".join(parts)
                excerpt["text"] = combined
                excerpt["text_sha256"] = hashlib.sha256(combined.encode("utf-8")).hexdigest()
                excerpt["end_char"] = cur_end
                excerpt["has_more"] = cur_end < total_chars
                excerpt["next_start_char"] = cur_end if excerpt["has_more"] else None
                pm = result.data.get("projection_metrics")
                if isinstance(pm, dict):
                    pm["projected_chars"] = len(combined)
                    pm["per_source_chars"] = max(pm.get("per_source_chars", 0), len(combined))
                    pm["total_chars"] = max(pm.get("total_chars", 0), len(combined))
            fy = result.data.get("fetch_yield")
            if isinstance(fy, dict):
                fy["projected_chars"] = len(str(excerpt.get("text") or ""))
                fy["continuation_failed"] = continuation_failed
                fy["continuation_error"] = continuation_error
                fy["has_new_usable_evidence"] = bool(
                    fy.get("http_ok") and not fy.get("static_html_low_yield")
                    and not continuation_failed and fy["projected_chars"] > 0
                )
            if continuation_failed:
                result.data["continuation_failed"] = True
                result.data["continuation_error"] = continuation_error
        else:
            continuation_failed = False
            continuation_error = None
        fy = result.data.get("fetch_yield")
        low_yield = bool(isinstance(fy, dict) and fy.get("static_html_low_yield") is True)
        # De-imperativize has_more=True wording (Contract 2.2) while preserving Fix 1 EOF prefix.
        if continuation_failed:
            result.message = (
                f"Automatic continuation fetch failed after {excerpt['start_char']}..{excerpt['end_char']} "
                f"(error={continuation_error}); partial prefix only, not complete requested range."
            )
        elif excerpt.get("has_more") is True and isinstance(excerpt.get("extracted_text_chars"), int):
            result.message = (
                f"Showing {excerpt['start_char']}..{excerpt['end_char']} of {excerpt['extracted_text_chars']} chars "
                f"(next_start_char={excerpt['next_start_char']}). "
                "Do NOT fetch further slices if current excerpts already answer the user's question; "
                "synthesize directly, or emit the next web_fetch call immediately in this response without a text-only announcement."
            )
        elif excerpt.get("has_more") is False:
            result.message = "End of saved extracted text; not a guarantee of full-page coverage or semantic support."
        if low_yield and isinstance(fy, dict):
            result.message += (
                f" [static_html_low_yield: raw_html_bytes={fy.get('raw_html_bytes')} "
                f"full_extracted_chars={fy.get('full_extracted_chars')}; static web_fetch cannot execute client-side JS; "
                "avoid retrying similar JS-rendered pages]"
            )
        return result

    def execute(self, tool_name, arguments, objective):
        # This is before WebFetchCapability chooses network or saved-snapshot reads.
        if tool_name == "web_fetch":
            return self._execute_web_fetch(arguments, objective)
        result = super().execute(tool_name, arguments, objective)
        if (tool_name == "web_search" and self.web_adapter is not None
                and isinstance(getattr(result, "data", None), dict)):
            ev_id = result.data.get("access_event_id")
            retry_n = self.web_adapter.retry_count_for(ev_id)
            if retry_n is not None:
                result.data["transport_retry_count"] = retry_n
                if isinstance(result.data.get("transport_failure"), dict):
                    result.data["transport_failure"]["transport_retry_count"] = retry_n
        return result


def scoped_web_bindings(bindings, route):
    for binding in bindings:
        if binding.tool_name not in route.names:
            continue
        if binding.tool_name == "web_fetch":
            schema = deepcopy(binding.input_schema)
            props = schema.get("properties") or {}
            if isinstance(props.get("max_chars"), dict):
                props["max_chars"]["maximum"] = WEB_FETCH_MAX_CHARS
                props["max_chars"]["description"] = (
                    f"Maximum extracted text characters to return (default {WEB_FETCH_DEFAULT_CHARS}, max {WEB_FETCH_MAX_CHARS})."
                )
            if route.fetch_targets is not None:
                props["url"]["enum"] = list(route.fetch_targets)
            binding = replace(binding, input_schema=schema)
        yield binding


class TurnReadOnlyHost(SharedExecutionHost):
    def authority_reference(self, workflow_id, input_id):
        # A resumed workflow can have both offline and network-authorized inputs.
        return f"system:daily-read-only-v1:{workflow_id}:{input_id}"


FAKE_IP_POOL = ipaddress.ip_network("198.18.0.0/15")
TUN_RESERVED = frozenset((
    ipaddress.ip_address("198.18.0.0"),
    ipaddress.ip_address("198.18.0.1"),
    ipaddress.ip_address("198.18.0.2"),
    ipaddress.ip_address("198.19.255.255"),
))
NON_PUBLIC_SUFFIXES = (".localhost", ".local", ".internal", ".arpa", ".localdomain")
TUNNEL_LOCAL_DNS_TIMEOUT_SECONDS = 1.5
_TLS_DNS_STATE = threading.local()


def public_address(host):
    if not host or "." not in host and ":" not in host or "%" in host:
        raise URLError("public DNS name or address required")
    addresses = list(dict.fromkeys(x[4][0] for x in socket.getaddrinfo(
        host, 443, type=socket.SOCK_STREAM)))
    if not addresses or any(not ipaddress.ip_address(ip).is_global or
                            ipaddress.ip_address(ip).is_multicast for ip in addresses):
        raise URLError("destination outside public network")
    return next((ip for ip in addresses if ":" not in ip), addresses[0])


def _bounded_local_getaddrinfo(host, timeout):
    """Run local DNS lookup with a short wall-clock bound so HTTP-proxy CONNECT
    targets are not stalled 10-15s when local WSL/ISP DNS cannot resolve overseas hosts.
    Returns (resolved_ok, addresses_or_none); raises non-gaierror exceptions.
    """
    box = {}
    def _worker():
        try:
            box["infos"] = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except BaseException as exc:
            box["exc"] = exc
    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return False, None
    if "exc" in box:
        if isinstance(box["exc"], socket.gaierror):
            return False, None
        raise box["exc"]
    return True, list(dict.fromkeys(x[4][0] for x in box.get("infos", ())))


def public_tunnel_host(host, *, dns_timeout=TUNNEL_LOCAL_DNS_TIMEOUT_SECONDS):
    """Validate an HTTPS CONNECT target hostname for an operator-owned proxy."""
    if not isinstance(host, str) or not host or host != host.strip() or any(c.isspace() for c in host) or "%" in host:
        raise URLError("proxy tunnel requires public DNS hostname")
    stripped = host.strip("[]")
    try:
        ipaddress.ip_address(stripped)
    except ValueError:
        pass
    else:
        raise URLError("proxy tunnel requires public DNS hostname")
    normalized = host.rstrip(".").lower()
    labels = normalized.split(".")
    if (not normalized or "." not in normalized or ":" in normalized
            or any(not label for label in labels)
            or labels[-1].isdigit()
            or normalized == "localhost" or normalized.endswith(NON_PUBLIC_SUFFIXES)):
        raise URLError("proxy tunnel requires public DNS hostname")
    try:
        socket.inet_aton(normalized)
    except OSError:
        pass
    else:
        raise URLError("proxy tunnel requires public DNS hostname")
    resolved_ok, addresses = _bounded_local_getaddrinfo(host, dns_timeout)
    if not resolved_ok:
        # Local DNS unavailable/timed out (e.g., pure HTTP proxy without local Fake-IP TUN):
        # allow the strictly validated public DNS hostname through so the operator-owned proxy
        # performs remote DNS resolution while TLS still authenticates server_hostname=host.
        _TLS_DNS_STATE.dns_resolution_mode = "remote_proxy_unverified_egress"
        return host
    if not addresses:
        raise URLError("destination outside public network")
    for ip in addresses:
        addr = ipaddress.ip_address(ip)
        is_public = addr.is_global and not addr.is_multicast
        is_fake_ip = isinstance(addr, ipaddress.IPv4Address) and addr in FAKE_IP_POOL and addr not in TUN_RESERVED
        if not (is_public or is_fake_ip):
            raise URLError("destination outside public network")
    _TLS_DNS_STATE.dns_resolution_mode = "local_dns_verified"
    return host


class PublicTLS(http.client.HTTPSConnection):
    def connect(self):
        # Direct sockets pin the checked public IP (TOCTOU protection).
        # Operator-owned proxy tunnels keep the verified hostname for CONNECT
        # so the proxy performs remote DNS resolution; TLS still authenticates host.
        if self._tunnel_host:
            host = public_tunnel_host(self._tunnel_host)
            http.client.HTTPConnection.connect(self)
            self.sock = self._context.wrap_socket(self.sock, server_hostname=host)
            return
        host = self.host
        address = public_address(host)
        _TLS_DNS_STATE.dns_resolution_mode = "direct_local_dns_verified"
        self.host = address
        try:
            http.client.HTTPConnection.connect(self)
            self.sock = self._context.wrap_socket(self.sock, server_hostname=host)
        finally:
            self.host = host


class PublicTLSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(PublicTLS, req, context=self._context)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DailyWebAdapter(WebAdapter):
    def __init__(self, *, provider=None, excluded_providers=(), retry_backoff_seconds=1.0, retry_sleep=time.sleep, **kwargs):
        super().__init__(**kwargs)
        self.required_provider = provider
        self.excluded_providers = frozenset(excluded_providers)
        self.retry_backoff_seconds = float(retry_backoff_seconds)
        self._retry_sleep = retry_sleep
        self._search_lock = threading.Lock()
        self._retry_counts = {}

    def retry_count_for(self, access_event_id):
        if not access_event_id:
            return None
        return self._retry_counts.get(access_event_id)

    @staticmethod
    def _event_metadata(connection, access_event_id):
        try:
            row = connection.execute(
                "SELECT metadata_json FROM web_access_events WHERE access_event_id = ?",
                (access_event_id,),
            ).fetchone()
        except Exception:
            return None
        if not row or not row[0]:
            return None
        try:
            data = json.loads(row[0])
            return data if isinstance(data, dict) else None
        except ValueError:
            return None

    @staticmethod
    def _record_retry_count(connection, access_event_id, retry_count):
        meta = DailyWebAdapter._event_metadata(connection, access_event_id)
        if meta is None:
            return
        nd = meta.get("network_diagnostics")
        if not isinstance(nd, dict):
            nd = {}
            meta["network_diagnostics"] = nd
        nd["transport_retry_count"] = retry_count
        meta["transport_retry_count"] = retry_count
        try:
            connection.execute(
                "UPDATE web_access_events SET metadata_json = ? WHERE access_event_id = ?",
                (json.dumps(meta, ensure_ascii=False, sort_keys=True), access_event_id),
            )
            connection.commit()
        except Exception:
            pass

    @staticmethod
    def _is_retryable_open_tls_or_timeout(result, meta):
        if getattr(result, "status", None) == "fetched" or not isinstance(meta, dict):
            return False
        if meta.get("execution_status") not in ("network_failure", "timeout"):
            return False
        nd = meta.get("network_diagnostics") if isinstance(meta.get("network_diagnostics"), dict) else {}
        if nd.get("network_error_stage") != "open":
            return False
        err_kind = str(nd.get("error_kind") or "")
        cause = str(nd.get("cause_type") or "")
        exc_type = str(nd.get("exception_type") or "")
        return (
            err_kind in ("ssl_error", "timeout")
            or "SSLEOFError" in cause
            or "TimeoutError" in (cause, exc_type)
        )

    @staticmethod
    def _configured_default_search_provider() -> str:
        from harness.observation_boundary import CapabilityInputError
        raw = os.environ.get("UAEA_WEB_SEARCH_DEFAULT_PROVIDER", "").strip().lower()
        if not raw:
            return ""
        if raw not in ("google", "duckduckgo", "bing"):
            raise CapabilityInputError(f"Unsupported UAEA_WEB_SEARCH_DEFAULT_PROVIDER={raw!r}; no query sent")
        return raw

    def search(self, connection, query, *, max_results=5, constraints=None):
        from harness.observation_boundary import CapabilityInputError
        from phase2.web_adapter import WebSearchConstraints
        provider = getattr(constraints, "provider", "")
        if not provider and not self.required_provider:
            default_provider = self._configured_default_search_provider()
            if default_provider:
                if default_provider in self.excluded_providers:
                    raise CapabilityInputError(f"Default search provider {default_provider} is excluded; no query sent")
                base = constraints if constraints is not None else WebSearchConstraints(allow_fallback=False)
                constraints = replace(base, provider=default_provider)
                provider = default_provider
        if self.required_provider and provider != self.required_provider:
            raise CapabilityInputError(f"This input specifies provider={self.required_provider}; no query sent")
        if self.excluded_providers and (not provider or provider in self.excluded_providers):
            raise CapabilityInputError("An explicitly permitted search provider is required; no query sent")
        if getattr(constraints, "allow_fallback", True) is not False:
            raise CapabilityInputError("Daily does not authorize provider fallback; no query sent")
        # Contract 3.1: serialize SerpAPI TLS handshakes + at most 1 immediate retry on stage='open' SSLEOFError/TimeoutError.
        with self._search_lock:
            first = super().search(connection, query, max_results=max_results, constraints=constraints)
            meta = self._event_metadata(connection, getattr(first, "access_event_id", None))
            if not self._is_retryable_open_tls_or_timeout(first, meta):
                if getattr(first, "access_event_id", None):
                    self._retry_counts[first.access_event_id] = 0
                    self._record_retry_count(connection, first.access_event_id, 0)
                return first
            if self.retry_backoff_seconds > 0:
                self._retry_sleep(self.retry_backoff_seconds)
            second = super().search(connection, query, max_results=max_results, constraints=constraints)
            if getattr(second, "access_event_id", None):
                self._retry_counts[second.access_event_id] = 1
                self._record_retry_count(connection, second.access_event_id, 1)
            rel = tuple(dict.fromkeys((*(getattr(first, "related_access_event_ids", ()) or ()),
                                       *(getattr(second, "related_access_event_ids", ()) or ()))))
            return replace(second, related_access_event_ids=rel) if rel else second

    def open_request(self, request, *, timeout):
        url = urlsplit(request.full_url)
        if (url.scheme != "https" or not url.hostname or url.port not in (None, 443)
                or url.username is not None or url.password is not None):
            raise URLError("daily accepts public HTTPS pages on port 443")
        _TLS_DNS_STATE.dns_resolution_mode = None
        response = build_opener(PublicTLSHandler(), NoRedirect()).open(request, timeout=timeout)
        mode = getattr(_TLS_DNS_STATE, "dns_resolution_mode", None)
        if mode:
            try:
                setattr(response, "_uaea_dns_resolution_mode", mode)
            except Exception:
                pass
        return response


def _json_strict_equal(a, b):
    """Recursive JSON equality that strictly distinguishes bool from int/float."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_json_strict_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_strict_equal(x, y) for x, y in zip(a, b))
    return a == b


def stage_resume_catalogue(out, thread, specs, dump):
    """Align the verified Native working copy with this turn’s Host catalogue."""
    proof = json.loads((out / "native-copy-proof.json").read_text())
    original = Path(proof["rollout_original"]).resolve(strict=True)
    work = Path(proof["rollout_copy"]).resolve(strict=True)
    if (not work.is_relative_to((out / "codex-home/sessions").resolve()) or
            original.is_relative_to(out) or os.path.samefile(work, original) or
            proof["thread_id"] != thread):
        raise ValueError("Invalid working rollout identity")
    with work.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != proof["rollout_sha256"]:
            raise ValueError("Working rollout differs from verified copy")
        stream.seek(0)
        first = stream.readline()
        meta = json.loads(first)
        if meta.get("type") != "session_meta" or meta["payload"].get("id") != thread:
            raise ValueError("Unknown Native catalogue format")
        saved = meta["payload"]["dynamic_tools"]
        # 0.170 history::latest_dynamic_tools prefers the last thread-owned
        # compacted snapshot or dynamic_tools_updated event over SessionMeta.
        # Preserve those historical events verbatim. If one supersedes the
        # header, append the current Host catalogue only to the working copy.
        effective = saved
        selected = "session_meta"
        tail_position = stream.tell()
        last_ordinal = meta.get("ordinal")
        for line in stream:
            event = json.loads(line)
            kind = event["type"]
            last_ordinal = event.get("ordinal")
            if kind == "session_meta":
                raise ValueError("Ambiguous Native session metadata")
            if kind == "compacted":
                snapshot = (event["payload"].get("resume_metadata") or {}).get("dynamic_tools")
            elif kind == "dynamic_tools_updated":
                snapshot = event["payload"]
            else:
                continue
            if snapshot is None:
                continue
            if not isinstance(snapshot, dict) or not snapshot.get("thread_id") or not isinstance(snapshot.get("tools"), list):
                raise ValueError("Invalid Native catalogue snapshot")
            if snapshot["thread_id"] == thread:
                effective, selected = snapshot["tools"], kind
        norm = lambda tools: [
            {k: v for k, v in tool.items() if not (k == "outputSchema" and v is None)}
            for tool in tools
        ]
        norm_eff = norm(effective)
        norm_specs = norm(specs)
        keep = lambda tools: [tool for tool in tools if tool["name"] not in WEB_NAMES]
        if not _json_strict_equal(keep(norm_eff), keep(norm_specs)):
            raise ValueError("Unexpected change to non-web Native tools")
        specs_by_name = {tool["name"]: tool for tool in norm_specs}
        for tool in norm_eff:
            if tool["name"] in WEB_NAMES and tool["name"] in specs_by_name:
                if not _json_strict_equal(tool.get("outputSchema"), specs_by_name[tool["name"]].get("outputSchema")):
                    raise ValueError(f"Unexpected outputSchema drift on retained web tool: {tool['name']}")
        if _json_strict_equal(norm_eff, norm_specs):
            return
        if proof["dynamic_tools_SQLite_rows"]:
            raise ValueError("Conflicting Native tool store requires review")
        if selected != "session_meta":
            update = {"timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                      "type": "dynamic_tools_updated", "payload": {"thread_id": thread, "tools": specs}}
            mode = meta["payload"].get("history_mode", "legacy")
            if mode == "paginated":
                if type(last_ordinal) is not int or not 0 <= last_ordinal < 2**64 - 2:
                    raise ValueError("Invalid Native pagination tail for catalogue update")
                start = meta["payload"].get("subagent_history_start_ordinal")
                if start is not None and last_ordinal + 1 < start:
                    raise ValueError("Incomplete Native pagination prefix")
                update["ordinal"] = last_ordinal + 1
            elif mode != "legacy" or last_ordinal is not None:
                raise ValueError("Unknown Native catalogue pagination mode")
            encoded = (json.dumps(update, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
            # Private pre-start clone. Refuse a torn line before appending.
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                raise ValueError("Incomplete Native rollout tail")
            with work.open("ab") as dst:
                dst.write(encoded)
                dst.flush()
                os.fsync(dst.fileno())
            dump(out / "web-resume-catalogue.json", {
                "thread": thread, "sealed_source_sha256": proof["rollout_sha256"],
                "unchanged_prefix_bytes": stream.tell(), "prior_effective_source": selected,
                "old": [t["name"] for t in effective], "new": [t["name"] for t in specs],
                "update_sha256": hashlib.sha256(encoded).hexdigest(),
                "scope": "Host catalogue update for this working copy; original rollout prefix intact"})
            return
        stream.seek(tail_position)
        meta["payload"]["dynamic_tools"] = specs
        with tempfile.NamedTemporaryFile(dir=work.parent, delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                tmp.write((json.dumps(meta, ensure_ascii=False, separators=(",", ":"))+"\n").encode())
                remainder = hashlib.sha256()
                for line in stream:
                    if json.loads(line).get("type") == "session_meta":
                        raise ValueError("Ambiguous Native session metadata")
                    tmp.write(line)
                    remainder.update(line)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(temp, work)
            finally:
                temp.unlink(missing_ok=True)
    dump(out / "web-resume-catalogue.json", {
        "thread": thread, "sealed_source_sha256": proof["rollout_sha256"],
        "unchanged_event_tail_sha256": remainder.hexdigest(),
        "old": [s["name"] for s in saved], "new": [s["name"] for s in specs],
        "scope": "working SessionMeta dynamic_tools only; sealed source retained"})


def bind_search_scope(request, provider, authority_block=None, *, excluded_providers=()):
    """Constrain proposals to the intersection of current Host and daily provider policy."""
    search = next((t for t in request["tools"] if t.get("name") == "web_search"), None)
    if search is None:
        return
    # turn_context_payload has separated authority-checked bindings from
    # untrusted interpretations. Read only the current Host application block.
    constraints = []
    if authority_block and authority_block.get("kind") == "application":
        facts = json.loads(authority_block["value"])
        constraints = facts["constraints"]
    schema = search["parameters"]
    properties = schema["properties"]
    supported = properties["provider"]["enum"]
    required = {value.split("=", 1)[1] for value in constraints if value.startswith("web.provider=")}
    excluded = {value.split("=", 1)[1] for value in constraints if value.startswith("web.exclude_provider=")}
    excluded.update(excluded_providers)
    if provider:
        required.add(provider)
    eligible = [name for name in supported if name not in excluded and (not required or required == {name})]
    if not eligible:
        request["tools"].remove(search)
        return
    search["strict"] = True
    properties["provider"]["enum"] = eligible
    # SharedExecutionHost supplies false and issues no provider_switch grant.
    # Even when no provider is named on THIS line, true cannot execute here.
    if properties["allow_fallback"]["type"] != "boolean":
        raise ValueError("Unexpected web search fallback protocol")
    properties["allow_fallback"].update(enum=[False], description="Use false. This daily Host only executes a same-provider search.")
    if required or excluded:
        schema["required"] = list(dict.fromkeys([*schema["required"], "provider", "allow_fallback"]))


def current_web_notice(request, specs, *, resumed=False, provider=None, authority_block=None, received_at=None, excluded_providers=(), closing=False):
    """Render the operations permitted for this input, after ordinary historical material."""
    check_wire(request, specs)
    bind_search_scope(request, provider, authority_block, excluded_providers=excluded_providers)
    names = sorted(t["name"] for t in request["tools"] if t.get("name") in WEB_NAMES)
    unavailable = any(s["name"] == "web_search" for s in specs) and "web_search" not in names
    clock = ""
    if received_at is not None:
        from datetime import datetime
        when = datetime.fromisoformat(received_at)
        if when.utcoffset() is None:
            raise ValueError("Daily input timestamp requires a UTC offset")
        clock = ("本轮用户输入的本地日期 " + when.date().isoformat() + "（UTC" + when.strftime("%z") + "）。"
                 "当前或最近的数值，需要可见资料把对象、指标和数据日期对应起来。"
                 "网页取得日期只说明何时访问；无法对应时标明尚未核实。")
    if not names and not unavailable:
        if closing:
            offline = (clock + "UAEA Host 本轮处于离线模式，本轮没有网页查询或取页工具。历史网页调用只属于原轮。"
                       "本次为收尾回复，已关闭所有工具调用。请直接用纯文本基于已有材料回答，需要新资料时说明尚缺什么，"
                       "不要发出工具调用，也不要输出 <tool_call> 或任何工具调用标签。")
        else:
            offline = (clock + "UAEA Host 本轮处于离线模式，本轮没有网页查询或取页工具。历史网页调用只属于原轮。"
                       "用已有材料回答；需要新资料时说明尚缺什么。用户可用 /web 加查询内容，或 /web on 开启连续研究。")
        request["input"].append({"type":"message","role":note_role(),"content":[{"type":"input_text","text":WEB_NOTICE_HEADER + offline}]})
        return
    if closing:
        notice = (clock + "UAEA Host 本轮联网状态（仅当前用户请求）：本轮原本开放 " + ("、".join(names) or "零项网页工具") +
                  "，但本次为收尾回复，已关闭所有工具调用。历史中的不可用回执只描述原调用；"
                  "请直接用纯文本基于本轮已有可见回执作答，尚未核实或缺失的部分如实标明，"
                  "不要发出工具调用，也不要输出 <tool_call> 或任何工具调用标签。")
        if unavailable:
            notice += "当前约束没有共同允许的搜索服务商，本次无法发起搜索。"
        request["input"].append({"type":"message","role":note_role(),"content":[{"type":"input_text","text":WEB_NOTICE_HEADER + notice}]})
        return
    notice = (clock + "UAEA Host 本轮联网状态（仅当前用户请求）：已开放 " + ("、".join(names) or "零项网页工具") +
              "。历史中的不可用回执只描述原调用；当前原生 Shell 的网络限制只适用于 Shell。"
              "如果用户要求查询网上的资料，请使用本轮开放的相应工具，按本次回执报告执行与取证结果。"
              "用户只是允许按需联网时，由你判断是否需要查询。")
    if names:
        notice += ("若决定联网查证，请直接发出对应工具调用，调用前不要输出“我会搜索”“让我获取”等过渡文字，"
                   "也不要仅用文字预告将要搜索就结束本轮。若某网站返回 403、HTTP 错误或网络失败，"
                   "不要重复尝试或预告抓取同一受阻站点，请改用其他来源或基于已有回执直接作答。")
    if unavailable:
        notice += "当前约束没有共同允许的搜索服务商，本次无法发起搜索。"
    if resumed:
        notice += "本轮单独授权继续上一条尚未发起的明确查询，查询主题和语言以原用户消息为准。"
    request["input"].append({"type":"message","role":note_role(),"content":[{"type":"input_text","text":WEB_NOTICE_HEADER + notice}]})


def web_activity(names, calls, *, thread=None, turn=None):
    exposed = sorted(WEB_NAMES.intersection(names))
    if not exposed:
        return ""
    actual = [c for c in calls if c.get("tool") in WEB_NAMES]
    counts = [f"{name} {sum(c.get('tool') == name for c in actual)} 次" for name in exposed]
    message = "[UAEA Host] 本轮开放 " + "、".join(exposed) + "。实际工具调用：" + "，".join(counts) + "。"
    if not actual:
        return message + "本轮没有新的 Host 网页工具回执。"
    succeeded = sum(call.get("success") is True for call in actual)
    message += f"成功回执 {succeeded}/{len(actual)}。"
    facts = []
    for call in actual:
        for part in call.get("contentItems", []):
            try:
                receipt = json.loads(part["text"])
            except (KeyError, ValueError, TypeError):
                continue
            if not isinstance(receipt, dict):
                continue
            identity, data = receipt.get("identity"), receipt.get("data")
            if not (call.get("id") and isinstance(identity, dict) and identity.get("call_id") == call["id"]
                    and isinstance(data, dict)):
                continue
            if thread is not None and identity.get("thread_id") != thread:
                continue
            if turn is not None and identity.get("turn_id") != turn:
                continue
            detail = None
            if call.get("success") is False:
                status = data.get("http_status")
                err = str(data.get("error") or "")
                tf = data.get("transport_failure") if isinstance(data.get("transport_failure"), dict) else {}
                if data.get("http_attempted") is True and type(status) is int and 300 <= status < 400 and call["tool"] == "web_fetch":
                    detail = f"取页收到 HTTP {status} 重定向；本次没有跟随跳转，未取得目标正文。"
                elif data.get("failure_scope") == "web.provider_fallback":
                    detail = "Host 拒绝的是切换搜索服务商；同服务商查询仍按本轮权限校验。"
                elif data.get("http_attempted") is True and type(status) is int and 400 <= status <= 599:
                    detail = f"{call['tool']} 收到 HTTP {status}，该次未取得所需资料。"
                elif data.get("execution_status") == "validation_failed":
                    detail = "Host 校验未通过，该次未执行网页操作。"
                elif data.get("http_attempted") is True and any(marker in err for marker in (
                        "destination outside public network", "public DNS name or address required",
                        "proxy tunnel requires public DNS hostname")):
                    detail = "本地网络边界拒绝非公网/Fake-IP目标，未建立远端连接。"
                elif data.get("http_attempted") is True and (
                        tf.get("error_kind") == "ssl_error" or "SSL" in str(tf.get("cause_type") or "")):
                    detail = "TLS连接中断，未取得所需资料。"
                elif data.get("http_attempted") is True and (
                        data.get("execution_status") == "response_error" or data.get("reason") == "invalid_backend_response"):
                    detail = "搜索后端响应格式异常，未取得所需资料。"
                elif data.get("http_attempted") is True and (
                        data.get("execution_status") == "timeout" or data.get("reason") == "request_timeout"):
                    detail = "网络请求超时，未取得所需资料。"
                elif data.get("http_attempted") is True:
                    detail = "该次已尝试联网，未取得所需资料。"
            elif call.get("success") is True and receipt.get("ok") is True:
                if call["tool"] == "web_search" and data.get("access_event_id"):
                    detail = "搜索取得的是结果列表，数据日期仍需核验。"
                if call["tool"] == "web_fetch" and isinstance(data.get("source_excerpt"), dict):
                    excerpt = data["source_excerpt"]
                    if isinstance(excerpt.get("text"), str) and excerpt.get("scope") == "extracted_snapshot_segment_not_full_page":
                        detail = f"该次取页的可见正文为 {len(excerpt['text'])} 字符。"
            if detail and detail not in facts:
                facts.append(detail)
    return message + " " + " ".join(facts) if facts else message


def native_wire_schema(node):
    # 0.170's provider serializer omits numeric/string/array bounds. Types,
    # required fields, enums and descriptions must still match the Host protocol.
    if isinstance(node, dict):
        return {k: native_wire_schema(v) for k,v in node.items()
                if k not in {"minimum", "maximum", "maxLength", "maxItems"}}
    if isinstance(node, list):
        return [native_wire_schema(x) for x in node]
    return node


def check_wire(request, specs):
    wanted = {s["name"]: s for s in specs if s["name"] in WEB_NAMES}
    found = [s for s in request.get("tools", []) if s.get("name") in WEB_NAMES]
    if len(found) != len(wanted) or {s["name"] for s in found} != wanted.keys():
        raise ValueError("Daily web capability mismatch on outgoing request")
    for tool in found:
        native = wanted[tool["name"]]
        if (tool.get("parameters") not in (native["inputSchema"], native_wire_schema(native["inputSchema"])) or
                tool.get("description") != native["description"]):
            raise ValueError("Daily web schema mismatch on outgoing request")
