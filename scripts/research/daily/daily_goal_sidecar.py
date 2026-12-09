"""Route B post-turn Goal sidecar proposer, strict Runtime validator, and bounded projection.

Non-Engine contract (Stage 2, Pure Deterministic Runtime Validation):
- Zero speculative Bayesian/hazard/memory engines, zero semantic similarity, zero silent fallbacks.
- Isolated post-turn `/v1/responses` proposer (`tools=[]`, `max_output_tokens=384`,
  `enable_thinking=False` default with explicit configurable flag, ~2.5K tok max input).
- Mechanical Runtime validator enforces exact verbatim substring quotes from the current
  `user_request`, strict enum/field/parent checks, and logs EVERY violation loudly into a
  structured rejection receipt (`RESEARCH_GOAL_REJECTED` + `goal-sidecar-audit.jsonl`).
- Persists validated proposals through existing `RESEARCH_GOAL_VERSION` / `goal_lifecycle` /
  `goal_hypothesis` invariants with `active_goal_id=""` (`Retention != Adoption`).
- Deterministic `horizon="turn(t)"` auto-expiry at `t+1`, max `2` active candidate heads +
  max `2` recently shelved `X` heads, and `<uaea.goal_projection>` strictly `<= 1,600 B`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

_DAILY_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _DAILY_DIR.parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_SCRIPTS_DIR), str(_DAILY_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.goal_integration import digest
from research.goal_hypothesis import TOOL as GOAL_TOOL_NAME
from research.goal_lifecycle import normalize_horizon
from runtime.context_manager import GoalHypothesisRecord
from runtime.runtime_objects import RuntimeObjectRecord

GOAL_PROJECTION_KEY = "uaea.goal_projection"
GOAL_PROJECTION_TAG = "uaea.goal_projection"
GOAL_PROJECTION_MAX_BYTES = 1600
MAX_ACTIVE_PROJECTED_HEADS = 2
MAX_SHELVED_PROJECTED_HEADS = 2

SIDECAR_OPERATIONS: tuple[str, ...] = ("establish", "refine", "branch", "shelve", "noop")
SIDECAR_HORIZONS: tuple[str, ...] = ("open", "turn(t)", "artifact(t-1)")
SIDECAR_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "operation",
        "candidate_id",
        "parent_id",
        "horizon",
        "summary",
        "verbatim_quote",
        "shelved_topic",
        "standing_constraint",
    }
)
SIDECAR_REQUIRED_KEYS: frozenset[str] = SIDECAR_ALLOWED_KEYS

SIDECAR_DEFAULT_MAX_OUTPUT_TOKENS = 512
SIDECAR_MAX_USER_CHARS = 2400
SIDECAR_MAX_ASSISTANT_EXCERPT_CHARS = 900
SIDECAR_MAX_INPUT_CHARS = 6200  # Conservative bound keeping mixed CJK/EN input <= ~2.5K tokens.
SIDECAR_DEFAULT_TIMEOUT_SECONDS = 30.0

SIDECAR_STATIC_CONTRACT = (
    "You are UAEA's isolated post-turn Goal Hypothesis sidecar (non-authoritative; Retention != Adoption).\n"
    "Judge ONLY whether the USER's current message (user_request) changes the multi-turn goal state; use assistant_final_excerpt ONLY as disambiguating context. NEVER emit refine/establish merely to summarize what the assistant replied or found.\n"
    "Output STRICTLY ONE valid JSON object (no markdown fences, no commentary) with EXACT keys:\n"
    '{"operation":"establish|refine|branch|shelve|noop","candidate_id":null|"<exact_id>","parent_id":null|"<exact_id>",'
    '"horizon":"open|turn(t)|artifact(t-1)","summary":"<concise <=140 chars user direction, or empty for noop>",'
    '"verbatim_quote":"<EXACT verbatim substring copied from user_request, or empty for noop>",'
    '"shelved_topic":null|"<dropped/postponed sub-topic>","standing_constraint":null|"<new/changed standing rule>"}\n'
    "Strict Rules:\n"
    "1. OPENING TURN (active_heads == []): When active_heads is empty and user_request states a substantive research task, objective, or standing rule, emit operation=\"establish\" (candidate_id=null, parent_id=null, horizon=\"open\"), NOT noop. Copy a short verbatim_quote character-for-character from user_request without editing punctuation, casing, or whitespace. NEVER emit refine or shelve when active_heads is empty, and NEVER invent a candidate_id not listed in active_heads.\n"
    "2. DEFAULT TO NOOP (USER-TURN DELTA ONLY): Emit operation=\"noop\" (candidate_id=null, parent_id=null, summary=\"\", verbatim_quote=\"\") whenever user_request merely continues or drills down inside the already-active scope, grants execution permission, asks routine follow-up or clarifying questions under existing constraints, asks for next steps/more details on the existing track, or questions/fact-checks/verifies/challenges claims/data in the assistant's previous answer without changing the enduring goal or adding a new standing constraint.\n"
    "3. REFINE (horizon MUST stay \"open\"): When active_heads is non-empty, emit refine (candidate_id=<exact_id_from_active_heads>, parent_id=null, horizon=\"open\") ONLY when user_request explicitly shifts/expands/narrows the multi-turn direction or methodology, adds/changes an explicit standing output-format or session-wide constraint (set standing_constraint and keep the existing research topic in summary), OR drops/postpones one sub-dimension while keeping the main track active (set shelved_topic to the dropped dimension and keep the remaining active direction in summary). NEVER emit refine with horizon=\"turn(t)\" on an open head.\n"
    "4. SHELVE: Emit shelve (candidate_id=<exact_id_from_active_heads>, parent_id=null, horizon=\"open\", shelved_topic=<topic>) ONLY when user_request explicitly abandons/postpones the ENTIRE active head. If only one sub-dimension is dropped while continuing the main track, use refine with shelved_topic instead.\n"
    "5. BRANCH: Emit branch (candidate_id=null, parent_id=<optional_id>) with horizon=\"turn(t)\" ONLY for an explicit single-turn side detour/probe (it coexists with the open main head and auto-expires next turn without deleting the open head), or horizon=\"open\" for a genuinely distinct second persistent track.\n"
    "6. EXACT KEYS & QUOTES: Output ONLY the 8 exact schema keys above (use singular \"standing_constraint\", NEVER plural \"standing_constraints\" or \"existing_constraints\"). Keep summary <= 140 chars describing user intent only. For every non-noop operation, verbatim_quote MUST be an EXACT non-empty character-for-character substring of user_request."
)

_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)

_CONTENT_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_CONTENT_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_CLAUSE_SPLIT_RE = re.compile(r"[。！？；;!?，,：:\n]+")

# Strictly domain-agnostic presentation / output-format / meta-wrapper phrasing (zero research domain terms).
_META_FORMAT_CJK_TOKENS: tuple[str, ...] = (
    "输出展示范围", "呈现约束", "输出格式", "格式约束", "输出约束", "展示范围", "表现形式", "表达方式",
    "通俗化语言", "中间数值", "中间步骤", "中间过程", "中间结果", "中间值", "计算公式",
    "计算过程", "推理过程", "推导过程", "建模过程", "分析过程", "处理过程",
    "研究方向", "研究主线", "继续研究", "继续分析", "继续推进", "推进研究", "证据线细化",
    "原有框架", "原有目标", "原有约束", "输出范围", "跨语言", "交叉验证",
    "用户要求", "用户追加", "用户新增", "用户明确", "用户希望", "用户规定", "用户指定",
    "方法论", "证据线", "未改变", "不改变", "不展示", "不显示", "不提供", "不展开",
    "不列出", "不输出", "不呈现", "不附带", "不需要", "不要", "不用", "不用列", "不列",
    "不带", "只呈现", "只展示", "只输出", "只列出", "只列", "只给出", "只给", "只看", "只要", "只需", "只需要",
    "仅呈现", "仅展示", "仅输出", "仅列出", "仅列", "仅给出", "仅给", "仅看", "仅要", "仅需", "仅需要",
    "略去", "省略", "省去", "免去", "跳过", "隐藏", "精简", "简化", "概括", "直接给出", "直接给", "直接看", "用户",
    "最后合成", "最终合成", "最终结果", "最后结果", "最终结论", "最后结论", "最终答案", "最后答案",
    "对应结果", "推理结果", "估算结果", "模型结果", "简略结果", "结论要点", "要点",
    "以后所有", "后续所有", "以后", "后续", "每次", "所有", "全部", "每轮", "之后",
    "新增", "追加", "保持", "维持", "继续", "延续", "扩展", "改变", "调整", "修改", "同意",
    "属于", "这是", "新的", "原有", "主轨", "主线", "细化", "约束", "规则", "要求", "条件",
    "回复", "回答", "对话", "语言", "中文", "英文", "文字", "表达", "解读", "说明", "解释", "呈现", "展示", "输出",
    "格式", "风格", "形式", "范围", "方式", "简洁", "简略", "简短", "直接", "通俗化", "通俗",
    "公式", "算法", "推导", "推理", "过程", "步骤", "细节", "明细", "代码", "框架", "计算", "建模",
    "结论", "结果", "答案", "摘要", "总结", "概览", "概况",
    "数据安全", "防污染", "脏数据", "错误数据", "可靠验证", "验证可靠", "再搜索", "检查", "数据", "资料", "信息", "收集", "搜索",
    "并且", "而且", "同时", "以及", "或者", "但是", "不过", "两条", "一条", "三条", "几条",
    "改研究", "转向研究", "改看", "转向",
    "的", "了", "着", "和", "与", "或", "及", "并", "且", "把", "将", "用", "按", "对", "在", "为", "是", "以", "从", "向", "给", "看", "列", "写", "说", "做", "不", "无", "仅", "只", "后", "前", "中", "内", "外", "等", "也", "都", "再", "仍", "已", "去", "来", "上", "下",
)
_META_FORMAT_CJK_RE = re.compile("|".join(sorted(_META_FORMAT_CJK_TOKENS, key=len, reverse=True)))
_META_FORMAT_ASCII_WORDS: frozenset[str] = frozenset(
    {
        "user", "wants", "want", "asks", "ask", "requests", "request", "requires", "require",
        "adds", "add", "updates", "update", "sets", "set", "continues", "continue", "keeps", "keep",
        "standing", "constraint", "constraints", "rule", "rules", "format", "formatting", "style",
        "presentation", "output", "outputs", "reply", "replies", "response", "responses",
        "answer", "answers", "result", "results", "conclusion", "conclusions", "summary", "summaries",
        "bullet", "bullets", "point", "points", "concise", "brief", "short", "plain", "direct",
        "only", "just", "without", "skip", "omit", "hide", "show", "display", "list", "give",
        "no", "not", "do", "dont", "never", "avoid", "step", "steps", "process", "intermediate",
        "value", "values", "calculation", "calculations", "derivation", "derivations",
        "formula", "formulas", "math", "code", "framework", "detail", "details",
        "future", "all", "every", "final", "last", "language", "chinese", "english",
        "existing", "prior", "current", "main", "track", "scope", "research", "new", "two", "three",
        "switch", "focus", "instead", "change", "topic",
        "and", "or", "with", "for", "the", "to", "in", "of", "on", "as", "by", "from", "that", "this", "is", "are",
    }
)


def _extract_structural_content_units(text: str) -> set[str]:
    """Domain-agnostic structural content units (ASCII word tokens + CJK bigrams)."""
    lowered = (text or "").lower()
    units: set[str] = set(_CONTENT_ASCII_TOKEN_RE.findall(lowered))
    for run in _CONTENT_CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            units.add(run)
        else:
            for idx in range(len(run) - 1):
                units.add(run[idx : idx + 2])
    return units


def _extract_non_format_residual_units(
    clause: str,
    constraint_units: set[str],
) -> set[str]:
    """Return substantive non-format / non-constraint multi-char units remaining in `clause`."""
    cleaned = (clause or "").lower()
    cjk_stripped = _META_FORMAT_CJK_RE.sub(" ", cleaned)
    residual: set[str] = set()
    for run in _CONTENT_CJK_RUN_RE.findall(cjk_stripped):
        if len(run) >= 2:
            for idx in range(len(run) - 1):
                bg = run[idx : idx + 2]
                if bg not in constraint_units:
                    residual.add(bg)
    for tok in _CONTENT_ASCII_TOKEN_RE.findall(cleaned):
        if tok not in _META_FORMAT_ASCII_WORDS and tok not in constraint_units:
            residual.add(tok)
    return residual


def resolve_refined_summary(
    *,
    prior_summary: str,
    proposed_summary: str,
    standing_constraint: str | None,
    user_request: str = "",
) -> tuple[str, bool]:
    """Preserve prior active research topic on constraint-only refines under ONE unified fail-closed grounding gate.

    Unified grounding rule (strictly domain-agnostic; zero research/domain terms; zero bypass paths):
    - Triggers whenever `prior_summary` and `standing_constraint` are non-empty and `proposed_summary != prior_summary`.
    - When `user_request` is non-empty, EVERY case passes through ONE single fail-closed check (NO
      `distinctive_prior` bypass, NO `prior_retention` bypass, NO cross-script `u_user = None` bypass):
      * Decompose `proposed_summary` by clause and extract substantive multi-char units outside
        `standing_constraint`, outside generic presentation/format/continuation wrappers, and
        absent from `prior_summary`, then strictly intersect with `user_request` units.
      * Allow replacing `prior_summary` (`summary_preserved_prior=False`) IF AND ONLY IF >= 1
        substantive new-topic unit is grounded in `user_request`.
      * Otherwise (0 grounded new-topic units — including cross-script mismatch or a constraint
        repeating the entire `prior_summary`) ALWAYS fail closed and return `(prior_clean, True)`.
    - When `user_request` is empty (legacy synthetic unit calls only), falls back to retention/clause check.
    """
    prior_clean = (prior_summary or "").strip()
    proposed_clean = (proposed_summary or "").strip()
    constraint_clean = standing_constraint.strip() if isinstance(standing_constraint, str) else ""
    user_clean = (user_request or "").strip()
    if not prior_clean or not constraint_clean:
        return proposed_summary, False
    if proposed_clean == prior_clean:
        return proposed_summary, False
    if not proposed_clean or proposed_clean == constraint_clean:
        return prior_clean, True

    u_prior = _extract_structural_content_units(prior_clean)
    u_proposed = _extract_structural_content_units(proposed_clean)
    u_constraint = _extract_structural_content_units(constraint_clean)
    if not u_proposed or not u_constraint:
        return prior_clean, True

    if not user_clean:
        distinctive_prior = u_prior - u_constraint
        if distinctive_prior:
            prior_retention = len((u_proposed - u_constraint) & distinctive_prior) / len(distinctive_prior)
            if prior_retention >= 0.25:
                return proposed_summary, False

    u_user = _extract_structural_content_units(user_clean) if user_clean else None
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(proposed_clean) if c.strip()]
    if not clauses:
        return prior_clean, True

    grounded_new_units: set[str] = set()
    for cl in clauses:
        if cl in constraint_clean:
            continue
        cl_res = _extract_non_format_residual_units(cl, u_constraint)
        cl_new = {u for u in cl_res if u not in u_prior}
        if u_user is not None:
            cl_new = {u for u in cl_new if u in u_user}
        if cl_new:
            grounded_new_units.update(cl_new)

    if grounded_new_units:
        return proposed_summary, False
    return prior_clean, True


def _utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _envelope_wire_bytes(text: str) -> int:
    """Exact UTF-8 byte count of the rendered role='user' Responses item."""
    item = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
    }
    return len(json.dumps(item, ensure_ascii=False).encode("utf-8"))


def bound_assistant_excerpt(text: str, *, max_chars: int = SIDECAR_MAX_ASSISTANT_EXCERPT_CHARS) -> str:
    """Return deterministic head+tail bounded excerpt of assistant final answer."""
    if not isinstance(text, str):
        return ""
    s = text.strip()
    if len(s) <= max_chars:
        return s
    head_n = int(max_chars * 0.6)
    tail_n = max(0, max_chars - head_n - 15)
    return s[:head_n].rstrip() + "\n...[trimmed]...\n" + (s[-tail_n:].lstrip() if tail_n else "")


def bound_user_request_for_prompt(text: str, *, max_chars: int = SIDECAR_MAX_USER_CHARS) -> str:
    """Bound absurdly long user requests without altering normal requests."""
    if not isinstance(text, str):
        return ""
    if len(text) <= max_chars:
        return text
    head_n = int(max_chars * 0.7)
    tail_n = max(0, max_chars - head_n - 15)
    return text[:head_n] + "\n...[trimmed]...\n" + (text[-tail_n:] if tail_n else "")


def _normalize_sidecar_horizon_display(horizon: str) -> str:
    norm = normalize_horizon(horizon)
    if norm == "turn":
        return "turn(t)"
    if norm == "artifact":
        return "artifact(t-1)"
    return "open"


@dataclass
class SidecarHead:
    candidate_id: str
    summary: str
    verbatim_quote: str
    horizon: str  # "open" | "turn(t)" | "artifact(t-1)"
    status: str  # "active_candidate" | "shelved_do_not_resume" | "expired_turn" | "artifact_excluded"
    created_turn: int
    last_updated_turn: int
    created_compactions: int
    last_updated_compactions: int
    parent_id: str | None = None
    shelved_topic: str | None = None
    standing_constraints: list[str] = field(default_factory=list)
    operation: str = "establish"
    source_turn_id: str | None = None

    def to_projection_entry(self, *, current_turn: int, current_compactions: int) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "candidate_id": self.candidate_id,
            "status": self.status,
            "horizon": self.horizon,
            "summary": self.summary,
            "verbatim_quote": self.verbatim_quote,
            "age_turns": max(0, current_turn - self.last_updated_turn),
            "compactions_crossed": max(0, current_compactions - self.last_updated_compactions),
        }
        if self.standing_constraints:
            entry["standing_constraints"] = list(self.standing_constraints)
        if self.shelved_topic:
            entry["shelved_topic"] = self.shelved_topic
        return entry


@dataclass
class SidecarValidationResult:
    valid: bool
    operation: str | None = None
    proposal: dict[str, Any] | None = None
    error_code: str | None = None
    reason: str | None = None
    fabricated_quote: bool = False
    raw_text: str = ""

    def to_receipt(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "operation": self.operation,
            "proposal": copy.deepcopy(self.proposal),
            "error_code": self.error_code,
            "reason": self.reason,
            "fabricated_quote": self.fabricated_quote,
            "raw_text_sha256": hashlib.sha256(self.raw_text.encode("utf-8")).hexdigest(),
            "raw_text_chars": len(self.raw_text),
        }


class SidecarGoalState:
    """Deterministic non-authoritative Goal candidate state for Route B sidecar.

    Invariants:
    - `active_goal_id` is ALWAYS `""` (`Retention != Adoption`).
    - `horizon="turn(t)"` expires deterministically at `t+1` (`current_turn > last_updated_turn`).
    - `horizon="artifact(t-1)"` is excluded from active multi-turn projection at `t+1`.
    - Projected multiplicity is deterministically capped at `<= 2` active + `<= 2` shelved heads.
    """

    def __init__(self, *, thread_id: str = "offline-replay") -> None:
        self.thread_id = thread_id
        self.active_goal_id = ""
        self.current_turn = 0
        self.compactions_total = 0
        self._seq = 0
        self._heads: dict[str, SidecarHead] = {}
        self.audit_log: list[dict[str, Any]] = []

    def advance_turn(self) -> int:
        self.current_turn += 1
        self._expire_ephemeral_heads()
        return self.current_turn

    def record_compaction(self) -> int:
        self.compactions_total += 1
        return self.compactions_total

    def _expire_ephemeral_heads(self) -> None:
        for h in self._heads.values():
            if h.status != "active_candidate":
                continue
            if h.horizon == "turn(t)" and self.current_turn > h.last_updated_turn:
                h.status = "expired_turn"
            elif h.horizon == "artifact(t-1)" and self.current_turn > h.last_updated_turn:
                h.status = "artifact_excluded"

    def active_heads(self, *, limit: int | None = MAX_ACTIVE_PROJECTED_HEADS) -> list[SidecarHead]:
        self._expire_ephemeral_heads()
        rows = [h for h in self._heads.values() if h.status == "active_candidate"]
        rows.sort(key=lambda h: (h.last_updated_turn, h.created_turn, h.candidate_id), reverse=True)
        return rows[:limit] if limit is not None else rows

    def shelved_heads(self, *, limit: int | None = MAX_SHELVED_PROJECTED_HEADS) -> list[SidecarHead]:
        rows = [h for h in self._heads.values() if h.status == "shelved_do_not_resume"]
        rows.sort(key=lambda h: (h.last_updated_turn, h.created_turn, h.candidate_id), reverse=True)
        return rows[:limit] if limit is not None else rows

    def all_active_ids(self) -> set[str]:
        return {h.candidate_id for h in self.active_heads(limit=None)}

    def all_known_ids(self) -> set[str]:
        return set(self._heads.keys())

    def _next_candidate_id(self, *, turn_id: str | None = None, seed: str = "") -> str:
        self._seq += 1
        raw = f"{self.thread_id}:{turn_id or self.current_turn}:{self._seq}:{seed}"
        return "goal-candidate:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def apply_validated_proposal(
        self,
        proposal: dict[str, Any],
        *,
        turn_id: str | None = None,
        candidate_id_override: str | None = None,
        user_request: str = "",
    ) -> dict[str, Any]:
        """Apply an ALREADY-VALIDATED sidecar proposal deterministically."""
        assert self.active_goal_id == "", "Retention != Adoption violated"
        op = proposal["operation"]
        if op == "noop":
            rec = {"applied": True, "operation": "noop", "candidate_id": None, "active_goal_id": ""}
            self.audit_log.append(rec)
            return rec

        horizon = proposal["horizon"]
        summary = proposal["summary"]
        quote = proposal["verbatim_quote"]
        constraint = proposal.get("standing_constraint")
        shelved_topic = proposal.get("shelved_topic")

        if op in ("establish", "branch"):
            cid = candidate_id_override or self._next_candidate_id(turn_id=turn_id, seed=f"{op}:{summary}")
            constraints = [constraint] if isinstance(constraint, str) and constraint.strip() else []
            head = SidecarHead(
                candidate_id=cid,
                summary=summary,
                verbatim_quote=quote,
                horizon=horizon,
                status="active_candidate",
                created_turn=self.current_turn,
                last_updated_turn=self.current_turn,
                created_compactions=self.compactions_total,
                last_updated_compactions=self.compactions_total,
                parent_id=proposal.get("parent_id"),
                standing_constraints=constraints,
                operation=op,
                source_turn_id=turn_id,
            )
            self._heads[cid] = head
            rec = {
                "applied": True,
                "operation": op,
                "candidate_id": cid,
                "status": head.status,
                "horizon": head.horizon,
                "active_goal_id": "",
            }
            self.audit_log.append(rec)
            return rec

        if op == "refine":
            target_id = proposal["candidate_id"]
            if target_id not in self._heads or self._heads[target_id].status != "active_candidate":
                raise ValueError(f"ILLEGAL_REFINE_TARGET:{target_id}")
            old = self._heads[target_id]
            new_cid = candidate_id_override or self._next_candidate_id(turn_id=turn_id, seed=f"refine:{target_id}")
            constraints = list(old.standing_constraints)
            if isinstance(constraint, str) and constraint.strip() and constraint.strip() not in constraints:
                constraints.append(constraint.strip())
            # Keep bounded recent constraints (max 4)
            constraints = constraints[-4:]
            effective_summary, summary_preserved_prior = resolve_refined_summary(
                prior_summary=old.summary,
                proposed_summary=summary,
                standing_constraint=constraint,
                user_request=user_request,
            )
            # Mark superseded old record cleanly while preserving immutability of IDs
            old.status = "superseded"
            new_head = SidecarHead(
                candidate_id=new_cid,
                summary=effective_summary,
                verbatim_quote=quote,
                horizon=horizon,
                status="active_candidate",
                created_turn=old.created_turn,
                last_updated_turn=self.current_turn,
                created_compactions=old.created_compactions,
                last_updated_compactions=self.compactions_total,
                parent_id=target_id,
                standing_constraints=constraints,
                operation="refine",
                source_turn_id=turn_id,
            )
            self._heads[new_cid] = new_head
            shelved_cid = None
            topic = shelved_topic.strip() if isinstance(shelved_topic, str) and shelved_topic.strip() else None
            if topic:
                shelved_cid = self._next_candidate_id(turn_id=turn_id, seed=f"refine_shelve:{target_id}:{topic}")
                self._heads[shelved_cid] = SidecarHead(
                    candidate_id=shelved_cid,
                    summary=f"Shelved: {topic}",
                    verbatim_quote=quote,
                    horizon="open",
                    status="shelved_do_not_resume",
                    created_turn=self.current_turn,
                    last_updated_turn=self.current_turn,
                    created_compactions=self.compactions_total,
                    last_updated_compactions=self.compactions_total,
                    parent_id=target_id,
                    shelved_topic=topic,
                    standing_constraints=[],
                    operation="shelve",
                    source_turn_id=turn_id,
                )
            rec = {
                "applied": True,
                "operation": "refine",
                "candidate_id": new_cid,
                "previous_candidate_id": target_id,
                "status": new_head.status,
                "horizon": new_head.horizon,
                "active_goal_id": "",
                "summary_preserved_prior": summary_preserved_prior,
            }
            if topic:
                rec["shelved_topic"] = topic
                rec["shelved_candidate_id"] = shelved_cid
            self.audit_log.append(rec)
            return rec

        if op == "shelve":
            target_id = proposal["candidate_id"]
            if target_id not in self._heads or self._heads[target_id].status != "active_candidate":
                raise ValueError(f"ILLEGAL_SHELVE_TARGET:{target_id}")
            old = self._heads[target_id]
            new_cid = candidate_id_override or self._next_candidate_id(turn_id=turn_id, seed=f"shelve:{target_id}")
            old.status = "superseded"
            topic = (shelved_topic.strip() if isinstance(shelved_topic, str) and shelved_topic.strip() else summary)
            shelved = SidecarHead(
                candidate_id=new_cid,
                summary=summary,
                verbatim_quote=quote,
                horizon=horizon,
                status="shelved_do_not_resume",
                created_turn=old.created_turn,
                last_updated_turn=self.current_turn,
                created_compactions=old.created_compactions,
                last_updated_compactions=self.compactions_total,
                parent_id=target_id,
                shelved_topic=topic,
                standing_constraints=[],
                operation="shelve",
                source_turn_id=turn_id,
            )
            self._heads[new_cid] = shelved
            rec = {
                "applied": True,
                "operation": "shelve",
                "candidate_id": new_cid,
                "previous_candidate_id": target_id,
                "shelved_topic": topic,
                "status": shelved.status,
                "active_goal_id": "",
            }
            self.audit_log.append(rec)
            return rec

        raise ValueError(f"UNSUPPORTED_SIDECAR_OPERATION:{op}")

    def build_projection_payload(self, *, max_bytes: int = GOAL_PROJECTION_MAX_BYTES) -> dict[str, Any] | None:
        """Build bounded `<uaea.goal_projection>` payload (returns None if 0 active & 0 shelved heads)."""
        all_active = self.active_heads(limit=None)
        all_shelved = self.shelved_heads(limit=None)
        active = all_active[:MAX_ACTIVE_PROJECTED_HEADS]
        shelved = all_shelved[:MAX_SHELVED_PROJECTED_HEADS]
        if not active and not shelved:
            return None
        return build_goal_projection_payload(
            active_heads=[
                h.to_projection_entry(current_turn=self.current_turn, current_compactions=self.compactions_total)
                for h in active
            ],
            shelved_heads=[
                h.to_projection_entry(current_turn=self.current_turn, current_compactions=self.compactions_total)
                for h in shelved
            ],
            omitted_active_heads=max(0, len(all_active) - len(active)),
            omitted_shelved_heads=max(0, len(all_shelved) - len(shelved)),
            max_bytes=max_bytes,
        )


def build_sidecar_prompt(
    *,
    user_request: str,
    assistant_final_text: str,
    active_heads: list[dict[str, Any]],
    shelved_heads: list[dict[str, Any]],
) -> tuple[str, str]:
    """Return `(developer_contract, user_payload)` strictly bounded to ~2.5K tok max input."""
    bounded_user = bound_user_request_for_prompt(user_request, max_chars=SIDECAR_MAX_USER_CHARS)
    bounded_asst = bound_assistant_excerpt(assistant_final_text, max_chars=SIDECAR_MAX_ASSISTANT_EXCERPT_CHARS)
    compact_active = [
        {
            "candidate_id": h.get("candidate_id"),
            "horizon": h.get("horizon", "open"),
            "summary": str(h.get("summary", ""))[:220],
            "verbatim_quote": str(h.get("verbatim_quote", ""))[:160],
            "existing_constraints": [str(c)[:120] for c in (h.get("standing_constraints") or [])[:3]],
            "age_turns": h.get("age_turns", 0),
            "compactions_crossed": h.get("compactions_crossed", 0),
        }
        for h in active_heads[:MAX_ACTIVE_PROJECTED_HEADS]
    ]
    compact_shelved = [
        {
            "candidate_id": h.get("candidate_id"),
            "shelved_topic": str(h.get("shelved_topic") or h.get("summary") or "")[:160],
            "verbatim_quote": str(h.get("verbatim_quote", ""))[:140],
            "age_turns": h.get("age_turns", 0),
            "compactions_crossed": h.get("compactions_crossed", 0),
        }
        for h in shelved_heads[:MAX_SHELVED_PROJECTED_HEADS]
    ]
    payload = {
        "active_heads": compact_active,
        "shelved_heads": compact_shelved,
        "user_request": bounded_user,
        "assistant_final_excerpt": bounded_asst,
    }
    user_json = json.dumps(payload, ensure_ascii=False)
    # Deterministic hard cap ensuring total sidecar input stays <= SIDECAR_MAX_INPUT_CHARS (~2.5K tokens)
    total_budget = SIDECAR_MAX_INPUT_CHARS - len(SIDECAR_STATIC_CONTRACT)
    if len(user_json) > total_budget:
        payload["assistant_final_excerpt"] = bound_assistant_excerpt(assistant_final_text, max_chars=360)
        user_json = json.dumps(payload, ensure_ascii=False)
    if len(user_json) > total_budget:
        payload["assistant_final_excerpt"] = ""
        user_json = json.dumps(payload, ensure_ascii=False)
    if len(user_json) > total_budget:
        allowed_u = max(400, total_budget - len(json.dumps({**payload, "user_request": ""}, ensure_ascii=False)) - 32)
        payload["user_request"] = bound_user_request_for_prompt(user_request, max_chars=allowed_u)
        user_json = json.dumps(payload, ensure_ascii=False)
    return SIDECAR_STATIC_CONTRACT, user_json


def build_sidecar_request(
    *,
    model: str,
    user_request: str,
    assistant_final_text: str,
    active_heads: list[dict[str, Any]],
    shelved_heads: list[dict[str, Any]],
    max_output_tokens: int = SIDECAR_DEFAULT_MAX_OUTPUT_TOKENS,
    enable_thinking: bool = False,
    temperature: float = 0.0,
) -> dict[str, Any]:
    """Build isolated `/v1/responses` payload for Route B post-turn Goal sidecar."""
    if not isinstance(model, str) or not model.strip():
        raise ValueError("SIDECAR_MODEL_REQUIRED")
    if type(enable_thinking) is not bool:
        raise ValueError("SIDECAR_ENABLE_THINKING_MUST_BE_BOOL")
    if type(max_output_tokens) is not int or not (64 <= max_output_tokens <= 1024):
        raise ValueError("SIDECAR_MAX_OUTPUT_TOKENS_OUT_OF_RANGE")
    contract, user_json = build_sidecar_prompt(
        user_request=user_request,
        assistant_final_text=assistant_final_text,
        active_heads=active_heads,
        shelved_heads=shelved_heads,
    )
    return {
        "model": model,
        "tools": [],
        "max_output_tokens": max_output_tokens,
        "temperature": float(temperature),
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": enable_thinking},
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": contract}],
            },
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": user_json}],
            },
        ],
    }


def verify_sidecar_response_terminal_status(response_obj: Any) -> tuple[bool, str | None, str]:
    """Fail-closed verification of a `/v1/responses` response's terminal completion state.

    Requires:
    - dict payload with explicit `status == "completed"`;
    - empty/null `incomplete_details` and empty/null `error`;
    - if SSE events are present (`_sse_terminal_events`, `sse_events`, `events`),
      requires `response.completed` and ZERO contradictory/non-completed terminal events;
    - zero output items explicitly marked `incomplete` / `failed` / `cancelled`.
    """
    if not isinstance(response_obj, dict):
        return (
            False,
            "SIDECAR_MISSING_TERMINAL_STATUS",
            f"Sidecar response must be a dict with terminal status='completed', got {type(response_obj).__name__}.",
        )

    err = response_obj.get("error")
    if err is not None and err != {} and err != "":
        return (
            False,
            "SIDECAR_RESPONSE_ERROR",
            f"Sidecar response carries non-empty error: {err!r}",
        )

    raw_status = response_obj.get("status")
    status_str = raw_status.strip().lower() if isinstance(raw_status, str) and raw_status.strip() else None

    sse_terminal_events = (
        response_obj.get("_sse_terminal_events")
        if isinstance(response_obj.get("_sse_terminal_events"), list)
        else response_obj.get("sse_events")
        if isinstance(response_obj.get("sse_events"), list)
        else response_obj.get("events")
        if isinstance(response_obj.get("events"), list)
        else None
    )
    sse_event_rids = (
        response_obj.get("_sse_event_response_ids")
        if isinstance(response_obj.get("_sse_event_response_ids"), list)
        else None
    )
    sse_observed_rids = (
        response_obj.get("_sse_observed_response_ids")
        if isinstance(response_obj.get("_sse_observed_response_ids"), list)
        else None
    )

    # Edge Case 2: Strict single-response_id identity binding across all SSE events
    is_sse_response = (
        sse_terminal_events is not None
        or sse_event_rids is not None
        or sse_observed_rids is not None
    )
    if is_sse_response:
        unique_rids: list[str] = []
        def _note_rid(val: Any) -> None:
            if isinstance(val, str) and val.strip():
                s = val.strip()
                if s not in unique_rids:
                    unique_rids.append(s)

        _note_rid(response_obj.get("id"))
        for rid in (sse_observed_rids or []):
            _note_rid(rid)
        missing_lifecycle_rid_events: list[str] = []
        lifecycle_id_required_types = {
            "response.created",
            "response.completed",
            "response.incomplete",
            "response.failed",
            "response.cancelled",
            "response.canceled",
        }
        intra_event_conflicts: list[str] = []
        for ev in (sse_event_rids or []):
            if not isinstance(ev, dict):
                continue
            ev_t = str(ev.get("type") or "").strip().lower()
            ev_rids_list = [
                r.strip()
                for r in (ev.get("response_ids") or [])
                if isinstance(r, str) and r.strip()
            ]
            ev_rid = ev.get("response_id")
            if isinstance(ev_rid, str) and ev_rid.strip() and ev_rid.strip() not in ev_rids_list:
                ev_rids_list.append(ev_rid.strip())
            for r in ev_rids_list:
                _note_rid(r)
            if len(ev_rids_list) > 1:
                intra_event_conflicts.append(f"{ev_t}:{ev_rids_list}")
            elif not ev_rids_list and ev_t in lifecycle_id_required_types:
                missing_lifecycle_rid_events.append(ev_t)
        for ev in (sse_terminal_events or []):
            if not isinstance(ev, dict):
                continue
            ev_t = str(ev.get("type") or "").strip().lower()
            ev_resp = ev.get("response") if isinstance(ev.get("response"), dict) else {}
            ev_rids_list = [
                r.strip()
                for r in (ev.get("response_ids") or [])
                if isinstance(r, str) and r.strip()
            ]
            for cand in (ev.get("response_id"), ev_resp.get("id"), ev_resp.get("response_id")):
                if isinstance(cand, str) and cand.strip() and cand.strip() not in ev_rids_list:
                    ev_rids_list.append(cand.strip())
            for r in ev_rids_list:
                _note_rid(r)
            if len(ev_rids_list) > 1:
                intra_event_conflicts.append(f"{ev_t}:{ev_rids_list}")
            elif not ev_rids_list and ev_t in lifecycle_id_required_types and sse_event_rids is not None:
                missing_lifecycle_rid_events.append(ev_t)

        if intra_event_conflicts:
            return (
                False,
                "SIDECAR_SSE_RESPONSE_ID_MISMATCH",
                f"Intra-event conflicting SSE response_ids detected: {intra_event_conflicts} (observed={unique_rids}).",
            )

        if len(unique_rids) > 1:
            return (
                False,
                "SIDECAR_SSE_RESPONSE_ID_MISMATCH",
                f"SSE stream mixed multiple response_ids across events: {unique_rids}.",
            )
        if missing_lifecycle_rid_events:
            return (
                False,
                "SIDECAR_SSE_RESPONSE_ID_MISMATCH",
                f"SSE lifecycle event(s) missing required response_id: {missing_lifecycle_rid_events}.",
            )
        if sse_event_rids is not None and not unique_rids:
            return (
                False,
                "SIDECAR_SSE_RESPONSE_ID_MISMATCH",
                "SSE stream contained no verifiable response_id.",
            )

    if sse_terminal_events is not None:
        non_completed_ev_types = {
            "response.incomplete",
            "response.failed",
            "response.cancelled",
            "response.canceled",
            "error",
        }
        saw_completed = False
        saw_bad: list[str] = []
        for ev in sse_terminal_events:
            if not isinstance(ev, dict):
                continue
            ev_type = str(ev.get("type") or "").strip().lower()
            ev_resp = ev.get("response") if isinstance(ev.get("response"), dict) else {}
            ev_status_raw = ev.get("status") if ev.get("status") is not None else ev_resp.get("status")
            ev_status = (
                ev_status_raw.strip().lower()
                if isinstance(ev_status_raw, str) and ev_status_raw.strip()
                else None
            )
            if ev_type in non_completed_ev_types:
                saw_bad.append(f"{ev_type}(status={ev_status})")
            elif ev_type == "response.completed":
                if ev_status is not None and ev_status != "completed":
                    saw_bad.append(f"response.completed(status={ev_status})")
                else:
                    saw_completed = True
            elif ev_status is not None and ev_status != "completed":
                saw_bad.append(f"{ev_type or 'event'}(status={ev_status})")
        if saw_bad:
            code = (
                "SIDECAR_TERMINAL_STATE_CONTRADICTORY"
                if (status_str == "completed" or saw_completed)
                else "SIDECAR_RESPONSE_INCOMPLETE"
                if any("incomplete" in b for b in saw_bad)
                else "SIDECAR_NON_COMPLETED_STATUS"
            )
            return (
                False,
                code,
                f"Sidecar SSE terminal events indicate non-completed/contradictory state: {saw_bad} (body status={status_str!r}).",
            )
        if sse_terminal_events and not saw_completed:
            return (
                False,
                "SIDECAR_MISSING_TERMINAL_STATUS",
                f"Sidecar SSE stream lacked a response.completed terminal event (body status={status_str!r}).",
            )

    if status_str is None:
        return (
            False,
            "SIDECAR_MISSING_TERMINAL_STATUS",
            "Sidecar response is missing explicit terminal status='completed'.",
        )
    if status_str == "incomplete":
        return (
            False,
            "SIDECAR_RESPONSE_INCOMPLETE",
            f"Sidecar response status='incomplete' (incomplete_details={response_obj.get('incomplete_details')!r}).",
        )
    if status_str != "completed":
        return (
            False,
            "SIDECAR_NON_COMPLETED_STATUS",
            f"Sidecar response status={status_str!r}; expected 'completed'.",
        )

    inc_details = response_obj.get("incomplete_details")
    if inc_details is not None and inc_details != {} and inc_details != "":
        return (
            False,
            "SIDECAR_RESPONSE_INCOMPLETE",
            f"Sidecar response carries non-empty incomplete_details despite status='completed': {inc_details!r}",
        )

    for item in response_obj.get("output") or []:
        if isinstance(item, dict):
            it_status = item.get("status")
            if isinstance(it_status, str) and it_status.strip().lower() in ("incomplete", "failed", "cancelled", "canceled"):
                return (
                    False,
                    "SIDECAR_TERMINAL_STATE_CONTRADICTORY",
                    f"Sidecar output item has non-completed status={it_status!r} inside status='completed' response.",
                )

    return True, None, "completed"


def extract_response_text(response_obj: Any) -> str:
    """Extract assistant output text from a `/v1/responses` JSON response or plain string."""
    if isinstance(response_obj, str):
        return response_obj
    if not isinstance(response_obj, dict):
        return ""
    if isinstance(response_obj.get("output_text"), str) and response_obj["output_text"].strip():
        return response_obj["output_text"]
    parts: list[str] = []
    for item in response_obj.get("output") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message" and item.get("role") == "assistant":
            for c in item.get("content") or []:
                if isinstance(c, dict) and c.get("type") in ("output_text", "text") and isinstance(c.get("text"), str):
                    parts.append(c["text"])
        elif item.get("type") in ("output_text", "text") and isinstance(item.get("text"), str):
            parts.append(item["text"])
    if parts:
        return "".join(parts)
    # Fallback for chat-completion-like mock responses
    choices = response_obj.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            return msg["content"]
    return ""


def validate_sidecar_proposal(
    raw_output: str | dict[str, Any],
    *,
    user_request: str,
    active_candidate_ids: set[str] | frozenset[str],
    known_candidate_ids: set[str] | frozenset[str] | None = None,
    active_head_horizons: dict[str, str] | None = None,
) -> SidecarValidationResult:
    """Strictly validate raw sidecar JSON output with ZERO silent fallbacks.

    Every malformed payload, invalid enum, illegal transition, or fabricated quote
    produces `SidecarValidationResult(valid=False, error_code=..., reason=...)`.
    """
    raw_text = raw_output if isinstance(raw_output, str) else json.dumps(raw_output, ensure_ascii=False)
    if not isinstance(user_request, str) or not user_request:
        return SidecarValidationResult(
            valid=False,
            error_code="EMPTY_USER_REQUEST",
            reason="Cannot validate verbatim_quote against an empty user_request.",
            raw_text=raw_text,
        )
    if isinstance(raw_output, dict):
        parsed = raw_output
    else:
        stripped = raw_text.strip()
        if not stripped:
            return SidecarValidationResult(
                valid=False,
                error_code="EMPTY_SIDECAR_OUTPUT",
                reason="Sidecar returned empty text.",
                raw_text=raw_text,
            )
        m = _JSON_FENCE_RE.match(stripped)
        candidate_json = m.group(1).strip() if m else stripped
        try:
            parsed = json.loads(candidate_json)
        except ValueError as exc:
            return SidecarValidationResult(
                valid=False,
                error_code="MALFORMED_JSON",
                reason=f"Sidecar output is not valid JSON: {exc}",
                raw_text=raw_text,
            )

    if not isinstance(parsed, dict):
        return SidecarValidationResult(
            valid=False,
            error_code="JSON_NOT_OBJECT",
            reason=f"Expected JSON object, got {type(parsed).__name__}.",
            raw_text=raw_text,
        )

    unknown_keys = sorted(set(parsed.keys()) - SIDECAR_ALLOWED_KEYS)
    if unknown_keys:
        return SidecarValidationResult(
            valid=False,
            error_code="UNEXPECTED_KEYS",
            reason=f"Unexpected proposal keys: {unknown_keys}",
            raw_text=raw_text,
        )

    missing_keys = sorted(SIDECAR_REQUIRED_KEYS - set(parsed.keys()))
    if missing_keys:
        return SidecarValidationResult(
            valid=False,
            error_code="MISSING_KEYS",
            reason=f"Missing required exact-8-key proposal fields: {missing_keys}",
            raw_text=raw_text,
        )

    operation = parsed.get("operation")
    if not isinstance(operation, str) or operation not in SIDECAR_OPERATIONS:
        return SidecarValidationResult(
            valid=False,
            error_code="INVALID_OPERATION",
            reason=f"Invalid operation {operation!r}; expected one of {SIDECAR_OPERATIONS}.",
            raw_text=raw_text,
        )

    candidate_id = parsed.get("candidate_id")
    if candidate_id is not None and (not isinstance(candidate_id, str) or not candidate_id.strip()):
        return SidecarValidationResult(
            valid=False,
            operation=operation,
            error_code="INVALID_CANDIDATE_ID",
            reason="candidate_id must be null or a non-empty string.",
            raw_text=raw_text,
        )

    parent_id = parsed.get("parent_id")
    if parent_id is not None and (not isinstance(parent_id, str) or not parent_id.strip()):
        return SidecarValidationResult(
            valid=False,
            operation=operation,
            error_code="INVALID_PARENT_ID",
            reason="parent_id must be null or a non-empty string.",
            raw_text=raw_text,
        )

    horizon = parsed.get("horizon")
    if not isinstance(horizon, str) or horizon not in SIDECAR_HORIZONS:
        return SidecarValidationResult(
            valid=False,
            operation=operation,
            error_code="INVALID_HORIZON",
            reason=f"Invalid horizon {horizon!r}; expected one of {SIDECAR_HORIZONS}.",
            raw_text=raw_text,
        )

    summary = parsed.get("summary")
    if not isinstance(summary, str) or len(summary) > 300:
        return SidecarValidationResult(
            valid=False,
            operation=operation,
            error_code="INVALID_SUMMARY",
            reason="summary must be a string <= 300 chars.",
            raw_text=raw_text,
        )

    verbatim_quote = parsed.get("verbatim_quote")
    if not isinstance(verbatim_quote, str) or len(verbatim_quote) > 300:
        return SidecarValidationResult(
            valid=False,
            operation=operation,
            error_code="INVALID_QUOTE_TYPE",
            reason="verbatim_quote must be a string <= 300 chars.",
            raw_text=raw_text,
        )

    shelved_topic = parsed.get("shelved_topic")
    if shelved_topic is not None and (not isinstance(shelved_topic, str) or len(shelved_topic) > 160):
        return SidecarValidationResult(
            valid=False,
            operation=operation,
            error_code="INVALID_SHELVED_TOPIC",
            reason="shelved_topic must be null or a string <= 160 chars.",
            raw_text=raw_text,
        )

    standing_constraint = parsed.get("standing_constraint")
    if standing_constraint is not None and (not isinstance(standing_constraint, str) or len(standing_constraint) > 240):
        return SidecarValidationResult(
            valid=False,
            operation=operation,
            error_code="INVALID_STANDING_CONSTRAINT",
            reason="standing_constraint must be null or a string <= 240 chars.",
            raw_text=raw_text,
        )

    known_ids = set(known_candidate_ids) if known_candidate_ids is not None else set(active_candidate_ids)

    # Strict verbatim quote invariant: ZERO fabricated quotes admitted.
    if operation == "noop":
        if verbatim_quote and verbatim_quote not in user_request:
            return SidecarValidationResult(
                valid=False,
                operation=operation,
                error_code="FABRICATED_QUOTE",
                reason="Non-empty verbatim_quote on noop is not an exact substring of user_request.",
                fabricated_quote=True,
                raw_text=raw_text,
            )
        if candidate_id is not None or parent_id is not None:
            return SidecarValidationResult(
                valid=False,
                operation=operation,
                error_code="ILLEGAL_TRANSITION",
                reason="noop requires candidate_id=null and parent_id=null.",
                raw_text=raw_text,
            )
    else:
        if not verbatim_quote.strip():
            return SidecarValidationResult(
                valid=False,
                operation=operation,
                error_code="MISSING_VERBATIM_QUOTE",
                reason=f"{operation} requires a non-empty verbatim_quote from current user_request.",
                fabricated_quote=True,
                raw_text=raw_text,
            )
        if verbatim_quote not in user_request:
            return SidecarValidationResult(
                valid=False,
                operation=operation,
                error_code="FABRICATED_QUOTE",
                reason="verbatim_quote is not an exact verbatim substring of current user_request.",
                fabricated_quote=True,
                raw_text=raw_text,
            )
        if not summary.strip():
            return SidecarValidationResult(
                valid=False,
                operation=operation,
                error_code="EMPTY_SUMMARY",
                reason=f"{operation} requires a non-empty summary.",
                raw_text=raw_text,
            )

    if operation == "establish":
        if candidate_id is not None or parent_id is not None:
            return SidecarValidationResult(
                valid=False,
                operation=operation,
                error_code="ILLEGAL_TRANSITION",
                reason="establish requires candidate_id=null and parent_id=null.",
                raw_text=raw_text,
            )
        if horizon != "open":
            return SidecarValidationResult(
                valid=False,
                operation=operation,
                error_code="ILLEGAL_HORIZON_FOR_ESTABLISH",
                reason=f"establish creates a persistent open head and requires horizon='open'; got {horizon!r}.",
                raw_text=raw_text,
            )
    elif operation == "branch":
        if candidate_id is not None:
            return SidecarValidationResult(
                valid=False,
                operation=operation,
                error_code="ILLEGAL_TRANSITION",
                reason="branch requires candidate_id=null (use parent_id to link origin).",
                raw_text=raw_text,
            )
        if parent_id is not None and parent_id not in known_ids:
            return SidecarValidationResult(
                valid=False,
                operation=operation,
                error_code="UNKNOWN_PARENT_ID",
                reason=f"branch parent_id {parent_id!r} not found in known candidates.",
                raw_text=raw_text,
            )
    elif operation in ("refine", "shelve"):
        if candidate_id is None or candidate_id not in active_candidate_ids:
            return SidecarValidationResult(
                valid=False,
                operation=operation,
                error_code="UNKNOWN_OR_INACTIVE_CANDIDATE",
                reason=f"{operation} requires an active non-shelved candidate_id; got {candidate_id!r}.",
                raw_text=raw_text,
            )
        if parent_id is not None and parent_id not in known_ids:
            return SidecarValidationResult(
                valid=False,
                operation=operation,
                error_code="UNKNOWN_PARENT_ID",
                reason=f"{operation} parent_id {parent_id!r} not found in known candidates.",
                raw_text=raw_text,
            )
        if operation == "refine":
            existing_hz = (active_head_horizons or {}).get(candidate_id, "open")
            if existing_hz == "open" and horizon != "open":
                return SidecarValidationResult(
                    valid=False,
                    operation=operation,
                    error_code="ILLEGAL_HORIZON_DOWNGRADE",
                    reason=(
                        f"refine on an open head must keep horizon='open' to prevent main-track self-expiry; "
                        f"got {horizon!r} (use branch with horizon='turn(t)' for single-turn detours)."
                    ),
                    raw_text=raw_text,
                )

    normalized = {
        "operation": operation,
        "candidate_id": candidate_id,
        "parent_id": parent_id,
        "horizon": horizon,
        "summary": summary.strip(),
        "verbatim_quote": verbatim_quote,
        "shelved_topic": shelved_topic.strip() if isinstance(shelved_topic, str) and shelved_topic.strip() else None,
        "standing_constraint": (
            standing_constraint.strip() if isinstance(standing_constraint, str) and standing_constraint.strip() else None
        ),
    }
    return SidecarValidationResult(valid=True, operation=operation, proposal=normalized, raw_text=raw_text)


def render_goal_projection_envelope(payload: dict[str, Any]) -> str:
    """Render `<uaea.goal_projection>...</uaea.goal_projection>` deterministically."""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"<{GOAL_PROJECTION_TAG}>\n{body}\n</{GOAL_PROJECTION_TAG}>"


def measure_goal_projection_bytes(payload: dict[str, Any]) -> int:
    """Measure exact wire bytes of the rendered `<uaea.goal_projection>` user message item."""
    return _envelope_wire_bytes(render_goal_projection_envelope(payload))


def trim_goal_projection_step(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Perform ONE deterministic Tier-2 trim step on `<uaea.goal_projection>`.

    Priority:
      1. Drop oldest shelved head in `shelved_heads` (tail element, since newest-first).
      2. Drop oldest active head in `active_heads` (tail element, since newest-first).
      3. Drop entire `<uaea.goal_projection>` block when empty.
    Returns `(new_payload_or_None, trim_receipt_token_or_None)`.
    """
    p = copy.deepcopy(payload)
    shelved = p.get("shelved_heads")
    if isinstance(shelved, list) and shelved:
        dropped = shelved.pop()
        p["omitted_shelved_heads"] = int(p.get("omitted_shelved_heads", 0)) + 1
        p["trimmed_for_budget"] = True
        cid = dropped.get("candidate_id", "unknown") if isinstance(dropped, dict) else "unknown"
        return p, f"uaea.goal_projection.shelved:{cid}"

    active = p.get("active_heads")
    if isinstance(active, list) and active:
        dropped = active.pop()
        p["omitted_active_heads"] = int(p.get("omitted_active_heads", 0)) + 1
        p["trimmed_for_budget"] = True
        cid = dropped.get("candidate_id", "unknown") if isinstance(dropped, dict) else "unknown"
        if not active and not (isinstance(shelved, list) and shelved):
            return None, f"uaea.goal_projection.active:{cid}"
        return p, f"uaea.goal_projection.active:{cid}"

    return None, "uaea.goal_projection"


def build_goal_projection_payload(
    *,
    active_heads: list[dict[str, Any]],
    shelved_heads: list[dict[str, Any]],
    omitted_active_heads: int = 0,
    omitted_shelved_heads: int = 0,
    max_bytes: int = GOAL_PROJECTION_MAX_BYTES,
) -> dict[str, Any] | None:
    """Build `<uaea.goal_projection>` payload guaranteed strictly `<= max_bytes` (default 1,600 B)."""
    capped_active = copy.deepcopy(active_heads[:MAX_ACTIVE_PROJECTED_HEADS])
    capped_shelved = copy.deepcopy(shelved_heads[:MAX_SHELVED_PROJECTED_HEADS])
    if not capped_active and not capped_shelved:
        return None

    payload: dict[str, Any] = {
        "schema": "uaea.goal_projection.v1",
        "authority": "candidate_non_adopted",
        "active_goal_id": "",
        "adoption_eligible": False,
        "goal_is_not_authorization": True,
        "is_source_evidence": False,
        "active_heads": capped_active,
        "shelved_heads": capped_shelved,
        "omitted_active_heads": max(0, int(omitted_active_heads) + max(0, len(active_heads) - len(capped_active))),
        "omitted_shelved_heads": max(0, int(omitted_shelved_heads) + max(0, len(shelved_heads) - len(capped_shelved))),
    }

    # First deterministically shrink verbose fields if needed while keeping heads & verbatim quote prefixes intact
    if measure_goal_projection_bytes(payload) > max_bytes:
        for group in (payload["active_heads"], payload["shelved_heads"]):
            for entry in group:
                if isinstance(entry.get("summary"), str) and len(entry["summary"]) > 140:
                    entry["summary"] = entry["summary"][:137] + "..."
                if isinstance(entry.get("verbatim_quote"), str) and len(entry["verbatim_quote"]) > 100:
                    entry["verbatim_quote"] = entry["verbatim_quote"][:100]
                if isinstance(entry.get("standing_constraints"), list):
                    entry["standing_constraints"] = [str(c)[:80] for c in entry["standing_constraints"][-2:]]
                if isinstance(entry.get("shelved_topic"), str) and len(entry["shelved_topic"]) > 80:
                    entry["shelved_topic"] = entry["shelved_topic"][:80]

    def _truncate_utf8_safe(text: str, limit_bytes: int, suffix: str = "") -> str:
        raw = text.encode("utf-8")
        if len(raw) <= limit_bytes:
            return text
        suf_bytes = suffix.encode("utf-8")
        keep = max(0, limit_bytes - len(suf_bytes))
        return raw[:keep].decode("utf-8", errors="ignore") + suffix

    # Next trim shelved heads then extra active heads deterministically while > 1 head remains overall
    # (preserves a sole remaining active_head OR sole remaining shelved_head for UTF-8 tightening first)
    while (
        payload is not None
        and measure_goal_projection_bytes(payload) > max_bytes
        and (len(payload.get("active_heads") or []) + len(payload.get("shelved_heads") or [])) > 1
    ):
        payload, _ = trim_goal_projection_step(payload)

    # If a single multi-byte (e.g. CJK UTF-8) head still exceeds max_bytes, tighten fields on clean UTF-8 boundaries
    if payload is not None and measure_goal_projection_bytes(payload) > max_bytes:
        for group in (payload["active_heads"], payload["shelved_heads"]):
            for entry in group:
                if isinstance(entry.get("verbatim_quote"), str):
                    entry["verbatim_quote"] = _truncate_utf8_safe(entry["verbatim_quote"], 180)
                if isinstance(entry.get("standing_constraints"), list):
                    entry["standing_constraints"] = [
                        _truncate_utf8_safe(str(c), 180) for c in entry["standing_constraints"][-2:]
                    ]
                if isinstance(entry.get("summary"), str):
                    entry["summary"] = _truncate_utf8_safe(entry["summary"], 300, "...")
                if isinstance(entry.get("shelved_topic"), str):
                    entry["shelved_topic"] = _truncate_utf8_safe(entry["shelved_topic"], 150)
        payload["trimmed_for_budget"] = True
        if measure_goal_projection_bytes(payload) > max_bytes:
            for group in (payload["active_heads"], payload["shelved_heads"]):
                for entry in group:
                    if isinstance(entry.get("verbatim_quote"), str):
                        entry["verbatim_quote"] = _truncate_utf8_safe(entry["verbatim_quote"], 90)
                    if isinstance(entry.get("standing_constraints"), list):
                        entry["standing_constraints"] = [
                            _truncate_utf8_safe(str(c), 120) for c in entry["standing_constraints"][-1:]
                        ]
                    if isinstance(entry.get("summary"), str):
                        entry["summary"] = _truncate_utf8_safe(entry["summary"], 180, "...")
                    if isinstance(entry.get("shelved_topic"), str):
                        entry["shelved_topic"] = _truncate_utf8_safe(entry["shelved_topic"], 90)

    # Final deterministic backstop if budget is still exceeded
    while payload is not None and measure_goal_projection_bytes(payload) > max_bytes:
        payload, _ = trim_goal_projection_step(payload)

    if payload is not None and not payload.get("active_heads") and not payload.get("shelved_heads"):
        return None
    return payload


def build_goal_projection_block(
    *,
    active_heads: list[dict[str, Any]],
    shelved_heads: list[dict[str, Any]],
    omitted_active_heads: int = 0,
    omitted_shelved_heads: int = 0,
    max_bytes: int = GOAL_PROJECTION_MAX_BYTES,
) -> tuple[str | None, dict[str, Any] | None]:
    """Render `<uaea.goal_projection>` envelope string strictly `<= 1,600 B` alongside its payload."""
    payload = build_goal_projection_payload(
        active_heads=active_heads,
        shelved_heads=shelved_heads,
        omitted_active_heads=omitted_active_heads,
        omitted_shelved_heads=omitted_shelved_heads,
        max_bytes=max_bytes,
    )
    if payload is None:
        return None, None
    text = render_goal_projection_envelope(payload)
    assert _envelope_wire_bytes(text) <= max_bytes, "GOAL_PROJECTION_EXCEEDED_MAX_BYTES"
    return text, payload


_GOAL_PROJECTION_ENVELOPE_RE = re.compile(
    r"<uaea\.goal_projection>\s*(.*?)\s*</uaea\.goal_projection>",
    re.S,
)


def inspect_outbound_goal_projection(
    request_payload: dict[str, Any],
    *,
    host_owned_indices: set[int] | frozenset[int] | None = None,
    native_index: Any = None,
) -> dict[str, Any]:
    """Audit the FINAL serialized outbound wire request for Host-injected `<uaea.goal_projection>` blocks.

    Provenance invariant (Edge Case 1):
    - When `host_owned_indices` is supplied (from CF3 / Capture._restore), ONLY inspects
      items at Host-owned indices, `role == "developer"` items, or items explicitly proven
      Host-origin via `native_index.xml_source(item, "uaea.goal_projection") == "host"`.
      User-authored messages quoting `<uaea.goal_projection>` are NEVER misclassified as
      Host-injected Goal projection blocks.
    - When `host_owned_indices` is None (standalone inspection), excludes items proven
      user-authored via `native_index` and counts only full `<uaea.goal_projection>...</uaea.goal_projection>`
      envelopes (or developer-role tag occurrences).
    """
    block_count = 0
    total_bytes = 0
    dev_bytes = 0
    active_ids: list[str] = []
    shelved_ids: list[str] = []
    all_ids: list[str] = []
    host_goal_indices: list[int] = []
    parse_errors: list[str] = []

    items = request_payload.get("input") if isinstance(request_payload, dict) else None
    if not isinstance(items, list):
        items = []

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        src_kind = (
            native_index.xml_source(item, GOAL_PROJECTION_KEY)
            if native_index is not None and hasattr(native_index, "xml_source")
            else None
        )
        if host_owned_indices is not None:
            is_host_item = (idx in host_owned_indices) or (role == "developer") or (src_kind == "host")
            if not is_host_item:
                continue
        elif src_kind == "user":
            continue

        parts: list[str] = []
        content = item.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and isinstance(c.get("text"), str):
                    parts.append(c["text"])

        # Inspect EACH content part individually so a <uaea.goal_projection> block in part k
        # can NEVER hide behind an unrelated outer tag in part 0 (e.g. <context>...</context>).
        item_flagged = False
        for p_idx, part_txt in enumerate(parts):
            if "<uaea.goal_projection>" not in part_txt and "</uaea.goal_projection>" not in part_txt:
                continue
            m_outer = re.match(r"^\s*<([a-zA-Z0-9_.-]+)>", part_txt)
            outer_tag = m_outer.group(1) if m_outer else None
            matches = list(_GOAL_PROJECTION_ENVELOPE_RE.finditer(part_txt))

            if role == "developer":
                # Developer items are NEVER user-authored; flag ANY part that carries a genuine
                # <uaea.goal_projection>...</uaea.goal_projection> block OR has outer_tag == goal_projection
                # OR contains a raw tag outside a known non-goal static Host/skills envelope.
                if not matches and outer_tag is not None and outer_tag != GOAL_PROJECTION_KEY:
                    if outer_tag.startswith("uaea.") or outer_tag in ("skills_instructions", "permissions"):
                        continue
            else:
                # Host-owned non-developer part: never confuse another Host envelope
                # (e.g., <external_uaea.current_user_request> or <uaea.semantic_state_projection>
                # quoting user prompt text inside JSON) with a Host-injected <uaea.goal_projection>.
                if outer_tag is not None and outer_tag != GOAL_PROJECTION_KEY:
                    continue
                if outer_tag != GOAL_PROJECTION_KEY and not matches:
                    continue

            item_flagged = True
            if not matches:
                block_count += 1
                parse_errors.append(f"item[{idx}].part[{p_idx}]:unclosed_or_malformed_goal_projection_tag")
                continue
            block_count += len(matches)
            for m in matches:
                raw_body = m.group(1).strip()
                try:
                    parsed = json.loads(raw_body)
                except ValueError as exc:
                    parse_errors.append(f"item[{idx}].part[{p_idx}]:invalid_json:{exc}")
                    continue
                if not isinstance(parsed, dict):
                    parse_errors.append(f"item[{idx}].part[{p_idx}]:non_dict_payload")
                    continue
                for h in parsed.get("active_heads") or []:
                    if isinstance(h, dict) and isinstance(h.get("candidate_id"), str):
                        cid = h["candidate_id"]
                        if cid not in active_ids:
                            active_ids.append(cid)
                        if cid not in all_ids:
                            all_ids.append(cid)
                for h in parsed.get("shelved_heads") or []:
                    if isinstance(h, dict) and isinstance(h.get("candidate_id"), str):
                        cid = h["candidate_id"]
                        if cid not in shelved_ids:
                            shelved_ids.append(cid)
                        if cid not in all_ids:
                            all_ids.append(cid)

        if item_flagged:
            item_bytes = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
            host_goal_indices.append(idx)
            total_bytes += item_bytes
            if role == "developer":
                dev_bytes += item_bytes

    return {
        "goal_projection_block_count": block_count,
        "projected_goal_bytes": total_bytes,
        "developer_goal_projection_bytes": dev_bytes,
        "projected_active_candidate_ids": active_ids,
        "projected_shelved_candidate_ids": shelved_ids,
        "projected_goal_candidate_ids": all_ids,
        "host_goal_item_indices": host_goal_indices,
        "parse_errors": parse_errors,
    }


def _journal_candidate_sources_verified(
    store: Any,
    rec: dict[str, Any],
    *,
    native_fallback: Path | None = None,
) -> bool:
    """Fail-closed source verification matching `goal_lifecycle.evaluate_lifecycle()`."""
    meta = rec.get("metadata") or {}
    primary_iid = meta.get("input_id")
    if not isinstance(primary_iid, str) or not primary_iid:
        return False
    req_inputs = [primary_iid] + list(meta.get("asserted_support_input_ids") or [])
    for iid in dict.fromkeys(req_inputs):
        if store.source_status(iid, native_fallback=native_fallback) != "original_native_prefix_verified":
            return False
    return True


def _extract_journal_sidecar_heads(
    store: Any,
    thread_id: str,
    *,
    current_turn: int | None = None,
    current_compactions: int | None = None,
    for_next_turn: bool = True,
    allowed_active_candidate_ids: set[str] | frozenset[str] | None = None,
    allowed_shelved_candidate_ids: set[str] | frozenset[str] | None = None,
    native_fallback: Path | None = None,
    verify_sources: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Project current active and recently shelved heads directly from ContinuityJournal.

    When `allowed_active_candidate_ids` is provided (from `goal_lifecycle.guarded_view`),
    strictly filters active heads to ONLY explicitly lifecycle-approved candidate IDs and
    verifies source provenance fail-closed on shelved notices as well.
    """
    base_turn = store.current_turn_index(thread_id) if current_turn is None else int(current_turn)
    comp_idx = store.current_compaction_count(thread_id) if current_compactions is None else int(current_compactions)
    enforce_sources = bool(verify_sources or allowed_active_candidate_ids is not None)

    raw_heads = list(reversed(store.heads(thread_id)))  # newest first
    active: list[dict[str, Any]] = []
    shelved: list[dict[str, Any]] = []

    for rec in raw_heads:
        cid = rec["object_id"]
        meta = rec.get("metadata") or {}
        is_post_turn_sidecar = meta.get("sidecar_channel") == "route_b_post_turn_sidecar"
        eff_turn = (base_turn + 1) if (for_next_turn and is_post_turn_sidecar) else base_turn
        life = store.candidate_lifecycle_meta(cid, current_turn=eff_turn, current_compactions=comp_idx)
        horizon_norm = life["horizon"]
        horizon_disp = _normalize_sidecar_horizon_display(horizon_norm)
        op_status = life["operator_status"]
        sidecar_op = meta.get("sidecar_operation")
        quote = (meta.get("proposal") or {}).get("quote") or (meta.get("submitted_proposal") or {}).get("quote") or ""
        summary = (meta.get("hypothesis") or {}).get("hypothesis") or ""
        constraints = list(meta.get("standing_constraints") or [])
        if meta.get("standing_constraint") and meta["standing_constraint"] not in constraints:
            constraints.append(meta["standing_constraint"])

        if rec.get("status") == "withdrawn" or op_status == "withdrawn" or sidecar_op == "shelve":
            if enforce_sources and not _journal_candidate_sources_verified(store, rec, native_fallback=native_fallback):
                continue
            if allowed_shelved_candidate_ids is not None and cid not in allowed_shelved_candidate_ids:
                continue
            shelved_topic = meta.get("shelved_topic") or meta.get("shelve_summary") or summary
            shelved.append(
                {
                    "candidate_id": cid,
                    "status": "shelved_do_not_resume",
                    "horizon": horizon_disp,
                    "shelved_topic": shelved_topic,
                    "summary": meta.get("shelve_summary") or summary,
                    "verbatim_quote": quote,
                    "age_turns": life["age_turns"],
                    "compactions_crossed": life["compactions_crossed"],
                }
            )
            continue

        if op_status == "paused":
            if enforce_sources and not _journal_candidate_sources_verified(store, rec, native_fallback=native_fallback):
                continue
            if allowed_shelved_candidate_ids is not None and cid not in allowed_shelved_candidate_ids:
                continue
            shelved.append(
                {
                    "candidate_id": cid,
                    "status": "shelved_do_not_resume",
                    "horizon": horizon_disp,
                    "shelved_topic": summary,
                    "summary": summary,
                    "verbatim_quote": quote,
                    "age_turns": life["age_turns"],
                    "compactions_crossed": life["compactions_crossed"],
                }
            )
            continue

        # Strict lifecycle filter: NEVER admit any active head not explicitly approved by lifecycle
        if allowed_active_candidate_ids is not None and cid not in allowed_active_candidate_ids:
            continue
        if enforce_sources and not _journal_candidate_sources_verified(store, rec, native_fallback=native_fallback):
            continue

        # Deterministic horizon expiry: turn(t) expires at t+1; artifact(t-1) excluded after turn
        if horizon_norm == "turn" and eff_turn > life["last_reaffirmed_turn"]:
            continue
        if horizon_norm == "artifact" and eff_turn > life["last_reaffirmed_turn"]:
            continue

        entry: dict[str, Any] = {
            "candidate_id": cid,
            "status": "active_candidate",
            "horizon": horizon_disp,
            "summary": summary,
            "verbatim_quote": quote,
            "age_turns": life["age_turns"],
            "compactions_crossed": life["compactions_crossed"],
        }
        if constraints:
            entry["standing_constraints"] = constraints[-4:]
        active.append(entry)

    # Also collect shelved_do_not_resume notices recorded via refine+shelved_topic across thread history
    seen_shelved_topics = {s.get("shelved_topic") for s in shelved if s.get("shelved_topic")}
    for rec in reversed(store.visible(thread_id)):
        meta = rec.get("metadata") or {}
        if meta.get("sidecar_operation") != "refine":
            continue
        st_topic = meta.get("shelved_topic")
        if not isinstance(st_topic, str) or not st_topic.strip() or st_topic in seen_shelved_topics:
            continue
        if enforce_sources and not _journal_candidate_sources_verified(store, rec, native_fallback=native_fallback):
            continue
        cid = rec["object_id"]
        shelved_cid = f"{cid}:shelved"
        if (
            allowed_shelved_candidate_ids is not None
            and cid not in allowed_shelved_candidate_ids
            and shelved_cid not in allowed_shelved_candidate_ids
        ):
            continue
        is_post_turn_sidecar = meta.get("sidecar_channel") == "route_b_post_turn_sidecar"
        eff_turn = (base_turn + 1) if (for_next_turn and is_post_turn_sidecar) else base_turn
        life = store.candidate_lifecycle_meta(cid, current_turn=eff_turn, current_compactions=comp_idx)
        quote = (meta.get("proposal") or {}).get("quote") or ""
        shelved.append(
            {
                "candidate_id": shelved_cid,
                "status": "shelved_do_not_resume",
                "horizon": "open",
                "shelved_topic": st_topic.strip(),
                "summary": f"Shelved: {st_topic.strip()}",
                "verbatim_quote": quote,
                "age_turns": life["age_turns"],
                "compactions_crossed": life["compactions_crossed"],
            }
        )
        seen_shelved_topics.add(st_topic)

    return active, shelved


def build_goal_projection_from_journal(
    store: Any,
    thread_id: str,
    *,
    max_bytes: int = GOAL_PROJECTION_MAX_BYTES,
    current_turn: int | None = None,
    current_compactions: int | None = None,
    for_next_turn: bool = True,
    allowed_active_candidate_ids: set[str] | frozenset[str] | None = None,
    allowed_shelved_candidate_ids: set[str] | frozenset[str] | None = None,
    native_fallback: Path | None = None,
    verify_sources: bool = False,
    require_active: bool = False,
) -> dict[str, Any] | None:
    """Build bounded `<uaea.goal_projection>` payload from a live `ContinuityJournal`."""
    active, shelved = _extract_journal_sidecar_heads(
        store,
        thread_id,
        current_turn=current_turn,
        current_compactions=current_compactions,
        for_next_turn=for_next_turn,
        allowed_active_candidate_ids=allowed_active_candidate_ids,
        allowed_shelved_candidate_ids=allowed_shelved_candidate_ids,
        native_fallback=native_fallback,
        verify_sources=verify_sources,
    )
    if require_active and not active:
        return None
    return build_goal_projection_payload(
        active_heads=active,
        shelved_heads=shelved,
        max_bytes=max_bytes,
    )


def call_responses_endpoint(
    base_url: str,
    request_payload: dict[str, Any],
    *,
    timeout_seconds: float = SIDECAR_DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Execute one isolated `/v1/responses` POST against a local/configured endpoint."""
    url = base_url.rstrip("/")
    if not url.endswith("/responses"):
        url = url + ("/responses" if url.endswith("/v1") else "/v1/responses")
    body = json.dumps(request_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise RuntimeError(f"SIDECAR_HTTP_ERROR:{exc.code}:{err_body[:400]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"SIDECAR_TRANSPORT_ERROR:{exc.reason}") from exc

    stripped = raw.strip()
    if stripped.startswith("data:") or stripped.startswith("event:"):
        return parse_responses_sse_stream(stripped)
    return json.loads(stripped)


def parse_responses_sse_stream(raw_sse: str) -> dict[str, Any]:
    """Parse a `/v1/responses` SSE stream faithfully with full `response_id` identity tracking.

    Records every observed `response_id` across `response.created`, `response.in_progress`,
    output delta/item events, and terminal events (`response.completed`, `response.incomplete`,
    `response.failed`, `response.cancelled`, `error`) without fabricating `status="completed"`.
    """
    terminal_resp: dict[str, Any] | None = None
    output_items: list[dict[str, Any]] = []
    deltas: list[str] = []
    sse_terminal_events: list[dict[str, Any]] = []
    sse_event_response_ids: list[dict[str, Any]] = []
    observed_response_ids: list[str] = []
    terminal_event_types = {
        "response.completed",
        "response.incomplete",
        "response.failed",
        "response.cancelled",
        "response.canceled",
        "error",
    }

    def _extract_event_rids(ev: dict[str, Any]) -> list[str]:
        """Collect ALL distinct explicit response_ids across every field in ONE SSE event."""
        found: list[str] = []

        def _add(val: Any) -> None:
            if isinstance(val, str) and val.strip():
                s = val.strip()
                if s not in found:
                    found.append(s)

        resp_obj = ev.get("response") if isinstance(ev.get("response"), dict) else {}
        it_obj = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        delta_obj = ev.get("delta") if isinstance(ev.get("delta"), dict) else {}
        part_obj = ev.get("part") if isinstance(ev.get("part"), dict) else {}
        cpart_obj = ev.get("content_part") if isinstance(ev.get("content_part"), dict) else {}

        for cand in (
            ev.get("response_id"),
            resp_obj.get("id"),
            resp_obj.get("response_id"),
            it_obj.get("response_id"),
            delta_obj.get("response_id"),
            part_obj.get("response_id"),
            cpart_obj.get("response_id"),
        ):
            _add(cand)

        for c in (it_obj.get("content") or []):
            if isinstance(c, dict):
                _add(c.get("response_id"))
        for out_it in (resp_obj.get("output") or []):
            if isinstance(out_it, dict):
                _add(out_it.get("response_id"))
        return found

    for line in raw_sse.splitlines():
        if not line.startswith("data:"):
            continue
        chunk = line[5:].strip()
        if not chunk or chunk == "[DONE]":
            continue
        try:
            ev = json.loads(chunk)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "")
        ev_rids = _extract_event_rids(ev)
        for rid in ev_rids:
            if rid not in observed_response_ids:
                observed_response_ids.append(rid)
        ev_single_rid = ev_rids[0] if len(ev_rids) == 1 else None
        if ev_type:
            sse_event_response_ids.append(
                {
                    "type": ev_type,
                    "response_id": ev_single_rid,
                    "response_ids": list(ev_rids),
                }
            )

        if ev_type == "response.output_text.delta" and isinstance(ev.get("delta"), str):
            deltas.append(ev["delta"])
        elif ev_type == "response.output_item.done":
            it = ev.get("item") or {}
            if isinstance(it, dict) and it.get("type") == "message" and it.get("role") == "assistant":
                output_items.append(it)
        elif ev_type in terminal_event_types:
            resp_obj = ev.get("response") if isinstance(ev.get("response"), dict) else None
            sse_terminal_events.append(
                {
                    "type": ev_type,
                    "status": (resp_obj.get("status") if resp_obj else ev.get("status")),
                    "response_id": ev_single_rid,
                    "response_ids": list(ev_rids),
                }
            )
            if resp_obj is not None:
                terminal_resp = dict(resp_obj)
            elif ev_type == "error":
                terminal_resp = {"status": "failed", "error": ev.get("error") or ev}

    result: dict[str, Any] = dict(terminal_resp) if terminal_resp is not None else {}
    if not result.get("id") and len(observed_response_ids) == 1:
        result["id"] = observed_response_ids[0]
    if not result.get("output") and output_items:
        result["output"] = output_items
    if not result.get("output_text") and deltas and not result.get("output"):
        result["output_text"] = "".join(deltas)
    result["_sse_terminal_events"] = sse_terminal_events
    result["_sse_event_response_ids"] = sse_event_response_ids
    result["_sse_observed_response_ids"] = observed_response_ids
    return result


def _find_turn_input_record(store: Any, thread_id: str, turn_id: str, user_request: str) -> dict[str, Any] | None:
    """Locate the verified registered user input record for `(thread_id, turn_id)` in `store.inputs`."""
    req_sha = hashlib.sha256(user_request.encode("utf-8")).hexdigest()
    matches = []
    for rec in store.inputs.values():
        m = rec.get("metadata") or {}
        prov = m.get("provenance") or {}
        if (
            prov.get("thread_id") == thread_id
            and prov.get("turn_id") == turn_id
            and m.get("text") == user_request
            and m.get("raw_text_sha256") == req_sha
        ):
            matches.append(rec)
    return matches[-1] if matches else None


def persist_sidecar_validation_to_journal(
    *,
    store: Any,
    thread_id: str,
    turn_id: str,
    user_request: str,
    validation: SidecarValidationResult,
    call_id: str | None = None,
    input_record: dict[str, Any] | None = None,
    input_origin: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist validated Route B sidecar decision (or loud rejection) into `ContinuityJournal`.

    Guarantees:
    - 100% compatible with `ContinuityJournal._reduce()` and `record_binding()`.
    - `active_goal_id == ""` (`Retention != Adoption`).
    - Rejected proposals write a loud `RESEARCH_GOAL_REJECTED` event (zero silent drops).
    """
    sidecar_call_id = call_id or (
        "sidecar-" + hashlib.sha256(f"{thread_id}:{turn_id}:{time.time_ns()}".encode("utf-8")).hexdigest()[:20]
    )

    extra_inputs: list[dict[str, Any]] = []
    extra_origins: dict[str, dict[str, Any]] = {}
    src_rec = _find_turn_input_record(store, thread_id, turn_id, user_request)
    if src_rec is None and input_record is not None:
        src_rec = copy.deepcopy(input_record)
        extra_inputs.append(src_rec)
        if input_origin is not None:
            extra_origins[src_rec["object_id"]] = copy.deepcopy(input_origin)

    if not validation.valid:
        rej_args = {
            "sidecar_raw_sha256": hashlib.sha256(validation.raw_text.encode("utf-8")).hexdigest(),
            "error_code": validation.error_code or "VALIDATION_FAILED",
            "fabricated_quote": bool(validation.fabricated_quote),
        }
        call = {
            "threadId": thread_id,
            "turnId": turn_id,
            "callId": sidecar_call_id,
            "tool": GOAL_TOOL_NAME,
            "arguments": rej_args,
        }
        event_row = {
            "schema": "uaea.goal_integration.v1",
            "event": "RESEARCH_GOAL_REJECTED",
            "thread_id": thread_id,
            "mode": "shadow",
            "projection": "optional",
            "payload": {
                "call_id": sidecar_call_id,
                "turn_id": turn_id,
                "payload_sha256": digest(rej_args),
                "reason": f"{validation.error_code}: {validation.reason}",
                "error_code": validation.error_code,
                "fabricated_quote": bool(validation.fabricated_quote),
                "source_channel": "route_b_post_turn_sidecar",
                "committed": False,
                "active_goal_changed": False,
            },
            "changes_tool_authorization": False,
            "completes_workflow": False,
            "writes_memory": False,
        }
        store.append(
            "EVENT",
            {
                "event": event_row,
                "call": call,
                "inputs": extra_inputs,
                "observations": {},
                "observation_bindings": {},
                "origins": extra_origins,
            },
        )
        return {
            "persisted": False,
            "rejection_recorded": True,
            "event": "RESEARCH_GOAL_REJECTED",
            "call_id": sidecar_call_id,
            "error_code": validation.error_code,
            "reason": validation.reason,
            "fabricated_quote": bool(validation.fabricated_quote),
            "active_goal_id": "",
        }

    prop = validation.proposal or {}
    op = prop["operation"]
    if op == "noop":
        return {
            "persisted": False,
            "event": "SIDECAR_NOOP",
            "call_id": sidecar_call_id,
            "operation": "noop",
            "active_goal_id": "",
        }

    if src_rec is None:
        raise ValueError("SIDECAR_JOURNAL_MISSING_REGISTERED_INPUT")

    input_id = src_rec["object_id"]
    owner = src_rec["owner"]
    req_sha = src_rec["metadata"]["raw_text_sha256"]

    # Map Route B sidecar operations strictly onto canonical goal_hypothesis operations
    summary_preserved_prior = False
    if op in ("establish", "branch"):
        mapped_op = "form"
        target_cid = None
        raw_hyp = prop["summary"]
        effective_hyp = prop["summary"]
    elif op == "refine":
        mapped_op = "refine"
        target_cid = prop["candidate_id"]
        prior_hyp = ""
        if target_cid and target_cid in store.versions:
            prior_hyp = str(
                (store.versions[target_cid].get("metadata") or {}).get("hypothesis", {}).get("hypothesis") or ""
            )
        effective_user_request = (
            user_request
            if isinstance(user_request, str) and user_request.strip()
            else str((src_rec.get("metadata") or {}).get("text") or "")
        )
        effective_hyp, summary_preserved_prior = resolve_refined_summary(
            prior_summary=prior_hyp,
            proposed_summary=prop["summary"],
            standing_constraint=prop.get("standing_constraint"),
            user_request=effective_user_request,
        )
        raw_hyp = effective_hyp
    elif op == "shelve":
        mapped_op = "withdraw"
        target_cid = prop["candidate_id"]
        parent_rec = store.versions[target_cid]
        raw_hyp = ""
        effective_hyp = parent_rec["metadata"]["hypothesis"]["hypothesis"]
    else:
        raise ValueError(f"UNSUPPORTED_SIDECAR_OP:{op}")

    mapped_args = {
        "operation": mapped_op,
        "candidate_id": target_cid,
        "hypothesis": raw_hyp,
        "quote": prop["verbatim_quote"],
        "input_ids": [],
        "evidence_ids": [],
    }
    call = {
        "threadId": thread_id,
        "turnId": turn_id,
        "callId": sidecar_call_id,
        "tool": GOAL_TOOL_NAME,
        "arguments": mapped_args,
    }
    candidate_id = "goal-candidate:" + hashlib.sha256(
        ":".join((thread_id, turn_id, sidecar_call_id)).encode("utf-8")
    ).hexdigest()[:24]

    inherited_constraints: list[str] = []
    if target_cid and target_cid in store.versions:
        inherited_constraints = list(store.versions[target_cid].get("metadata", {}).get("standing_constraints") or [])
    if prop.get("standing_constraint") and prop["standing_constraint"] not in inherited_constraints:
        inherited_constraints.append(prop["standing_constraint"])
    inherited_constraints = inherited_constraints[-4:]

    record = RuntimeObjectRecord(
        object_id=candidate_id,
        object_type="goal_hypothesis_candidate",
        owner=owner,
        status="withdrawn" if mapped_op == "withdraw" else "candidate",
        source_object_ids=list(dict.fromkeys([input_id] + ([target_cid] if target_cid else []))),
        source_event_ids=[sidecar_call_id],
        metadata={
            "research_only": True,
            "thread_id": thread_id,
            "operation": mapped_op,
            "previous_candidate_id": target_cid,
            "hypothesis": asdict(GoalHypothesisRecord(effective_hyp, "unassessed", "inferred")),
            "submitted_proposal": copy.deepcopy(mapped_args),
            "proposal": {
                "summary": effective_hyp,
                "relation": mapped_op,
                "target_goal_id": None,
                "quote": prop["verbatim_quote"],
                "evidence_ids": [],
            },
            "input_id": input_id,
            "turn_id": turn_id,
            "request_sha256": req_sha,
            "basis_input_versions": {},
            "basis_input_status_at_proposal": {},
            "asserted_support_input_ids": [],
            "evidence_ids": [],
            "source_kind": "model_semantic_tool_proposal",
            "authority_level": "interpretation",
            "semantic_correctness": "not_established",
            "quote_verified": True,
            "reference_validation": {"valid": True, "source_link_is_not_content_support": True},
            "new_independent_external_evidence": False,
            "adoption_eligible": False,
            # Route B sidecar metadata (strictly non-authoritative)
            "horizon": prop["horizon"],
            "sidecar_channel": "route_b_post_turn_sidecar",
            "sidecar_operation": op,
            "sidecar_parent_id": prop.get("parent_id"),
            "shelved_topic": prop.get("shelved_topic"),
            "shelve_summary": prop["summary"] if op == "shelve" else None,
            "standing_constraint": prop.get("standing_constraint"),
            "standing_constraints": inherited_constraints,
            "summary_preserved_prior": summary_preserved_prior,
            "raw_proposed_summary": prop["summary"],
            "effective_summary": effective_hyp,
        },
    )
    record_dict = record.to_dict()
    receipt = {
        "kind": "goal_hypothesis_receipt",
        "ok": True,
        "candidate_id": candidate_id,
        "operation": mapped_op,
        "status": record.status,
        "payload_sha256": digest(mapped_args),
        "committed": True,
        "candidate_sha256": digest(record_dict),
        "semantic_correctness": "not_established",
        "is_execution_observation": False,
        "authorizes_action": False,
        "active_goal_changed": False,
    }
    event_row = {
        "schema": "uaea.goal_integration.v1",
        "event": "RESEARCH_GOAL_VERSION",
        "thread_id": thread_id,
        "mode": "shadow",
        "projection": "optional",
        "payload": {
            "record": record_dict,
            "receipt": receipt,
            "call_id": sidecar_call_id,
            "turn_id": turn_id,
            "committed_at_utc": time.time(),
        },
        "changes_tool_authorization": False,
        "completes_workflow": False,
        "writes_memory": False,
    }
    store.append(
        "EVENT",
        {
            "event": event_row,
            "call": call,
            "inputs": extra_inputs,
            "observations": {},
            "observation_bindings": {},
            "origins": extra_origins,
        },
    )
    return {
        "persisted": True,
        "event": "RESEARCH_GOAL_VERSION",
        "call_id": sidecar_call_id,
        "candidate_id": candidate_id,
        "sidecar_operation": op,
        "mapped_operation": mapped_op,
        "horizon": prop["horizon"],
        "status": record.status,
        "active_goal_id": "",
        "summary_preserved_prior": summary_preserved_prior,
        "raw_proposed_summary": prop["summary"],
        "effective_summary": effective_hyp,
    }


def run_post_turn_sidecar_for_journal(
    *,
    store: Any,
    thread_id: str,
    turn_id: str,
    user_request: str,
    assistant_final_text: str,
    out_dir: Path | None,
    base_url: str,
    model: str,
    enable_thinking: bool = False,
    max_output_tokens: int = SIDECAR_DEFAULT_MAX_OUTPUT_TOKENS,
    timeout_seconds: float = SIDECAR_DEFAULT_TIMEOUT_SECONDS,
    client: Callable[[dict[str, Any]], Any] | None = None,
    projection_mode: str = "shadow_capture",
    input_record: dict[str, Any] | None = None,
    input_origin: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one symmetric post-turn Route B sidecar call and persist to ContinuityJournal.

    Runs strictly after `delivery_complete == True` in BOTH `shadow_capture` (OFF) and
    `guarded_projection` (ON). Never runs on incomplete turns or compaction calls.
    """
    active_heads, shelved_heads = _extract_journal_sidecar_heads(store, thread_id)
    req_payload = build_sidecar_request(
        model=model,
        user_request=user_request,
        assistant_final_text=assistant_final_text,
        active_heads=active_heads,
        shelved_heads=shelved_heads,
        max_output_tokens=max_output_tokens,
        enable_thinking=enable_thinking,
    )
    t0 = time.monotonic()
    transport_error: str | None = None
    resp: Any = None
    raw_text = ""
    try:
        resp = client(req_payload) if client is not None else call_responses_endpoint(
            base_url, req_payload, timeout_seconds=timeout_seconds
        )
        raw_text = extract_response_text(resp)
    except Exception as exc:
        transport_error = f"{type(exc).__name__}: {exc}"
    latency_s = round(time.monotonic() - t0, 4)

    response_terminal_ok = False
    response_terminal_status = resp.get("status") if isinstance(resp, dict) else None
    raw_response_id = resp.get("id") if isinstance(resp, dict) and isinstance(resp.get("id"), str) and resp.get("id").strip() else None
    if transport_error is not None:
        validation = SidecarValidationResult(
            valid=False,
            error_code="SIDECAR_CALL_FAILED",
            reason=transport_error,
            raw_text="",
        )
    else:
        term_ok, term_err, term_reason = verify_sidecar_response_terminal_status(resp)
        response_terminal_ok = term_ok
        if not term_ok:
            validation = SidecarValidationResult(
                valid=False,
                error_code=term_err or "SIDECAR_NON_COMPLETED_STATUS",
                reason=term_reason,
                raw_text=raw_text,
            )
        else:
            validation = validate_sidecar_proposal(
                raw_text,
                user_request=user_request,
                active_candidate_ids={h["candidate_id"] for h in active_heads},
                known_candidate_ids=set(store.versions.keys()),
                active_head_horizons={h["candidate_id"]: h.get("horizon", "open") for h in active_heads},
            )

    journal_result = persist_sidecar_validation_to_journal(
        store=store,
        thread_id=thread_id,
        turn_id=turn_id,
        user_request=user_request,
        validation=validation,
        input_record=input_record,
        input_origin=input_origin,
    )

    audit_entry = {
        "schema": "uaea.goal_sidecar_receipt.v1",
        "thread_id": thread_id,
        "turn_id": turn_id,
        "projection_mode": projection_mode,
        "model": model,
        "enable_thinking": enable_thinking,
        "max_output_tokens": max_output_tokens,
        "request_bytes": len(json.dumps(req_payload, ensure_ascii=False).encode("utf-8")),
        "latency_s": latency_s,
        "response_id": raw_response_id if response_terminal_ok else None,
        "observed_response_ids": list(resp.get("_sse_observed_response_ids") or ([raw_response_id] if raw_response_id else [])) if isinstance(resp, dict) else [],
        "response_terminal_status": response_terminal_status,
        "response_terminal_ok": response_terminal_ok,
        "validation": validation.to_receipt(),
        "journal": journal_result,
        "active_goal_id": "",
        "adoption_eligible": False,
        "utc": time.time(),
    }
    if out_dir is not None:
        audit_path = Path(out_dir) / "goal-sidecar-audit.jsonl"
        with audit_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(audit_entry, ensure_ascii=False) + "\n")
            f.flush()
    return audit_entry
