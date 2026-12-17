# UAEA Documentation Guide

Status: CURRENT
Role: 文档树唯一总导航
Governance reviewed: 2026-10-02
Status updated: 2026-12-17（同步至 Goal v3 Phase-A PASS `e5f1f4e`、隔离探索 `b7ef373` → `1f71f71`（`research/sky/` 双机交接）、`codex-cli 0.177.0`、Path B1 `8 GiB KV` 与 Wave 3/3b；不改变冻结契约）

## 五分钟阅读路径

1. [项目 README](../README.md)：当前目标、物理边界、主入口与 ownership。
2. [Harness Runtime Baseline](current/runtime/harness-runtime-baseline-20260926.md)：generic runtime 已 CLOSED；不需要 Core fork。
3. [当前进度](current/README.md)与[研究索引](research/README.md)：最新研究等级（`Gate 2 = FAIL`, `M3: PARTIAL`, `M4: UNKNOWN`, `M5: UNKNOWN`, `Memory: Research Reserved`）、反例和停止点；[信息边界 Checkpoint](current/architecture/cognition-boundary-checkpoint-20261005.md)与[Goal三场景报告](research/goal-continuity-three-scenarios-20261113.md)保留冻结契约和历史阶段验证。
4. [Web 私有环境](current/environment/web-runtime-environment.md)：当前启动命令、proxy/credential isolation。
5. [Research Foundation Map](research/research-foundation-map.md)：Goal/Memory/Episode/Context 思想血缘与缺失证据。

这条路径足以分清：已冻结的执行基线、已接入的有限 semantic bridge、隔离 Goal 研究与未证实的长期认知收益。
不把某篇文档的 Phase、日期、标题里的 baseline 或旧测试 PASS 当作现行 architecture authority。

## Current Architecture

Harness owns thread/turn lifecycle、model invocation、context transport/compaction、native File/Shell/Sandbox 和 generic tool lifecycle。
UAEA owns capability contracts、semantic ownership/scope/effective state、bounded projection/validation 与 evidence/provenance。

最新研究状态见[2026-11-13联合研究](research/goal-continuity-three-scenarios-20261113.md)；正式信息边界仍参考[2026-10-05 checkpoint](current/architecture/cognition-boundary-checkpoint-20261005.md)，其旧待验项不是本轮进度。
[2026-10-02 Boundary Audit](current/architecture/boundary-integrity-audit-20261002.md) 保留此前具体缺陷、修复和仍有效的 contract，后续状态由 checkpoint 更新。
有限 relation/extraction 不等于长期 Goal inference；Goal Sideband 与 Continuity 仅为非权威研究入口，ActiveGoal 不自动采纳。
本轮只归档已有修复、研究与证据，不增加架构决定，不恢复旧 Agent execution loop。

## Runtime Baseline

- **现役 N1X Daily 运行基线（`2026-12-17`，Goal v3 基线 `e5f1f4e` / 隔离探索 `1f71f71`）**：Bolt-74B (`vLLM 0.32.0`, `:8003`) + **Path B1 `8 GiB KV`** (`scripts/research/daily/bolt-64k-b1-launch/`, `65,536` ctx / 单并发 / `FULL_DECODE_ONLY [1]` / `align` `2112` / Guard Thermal Policy `v5`) + **`codex-cli 0.177.0`**（`93a63a1`，原 `0.170.0` 冻结保留；注册于 `harness/versions.json` `n1x_daily_releases`）；日常入口见 [N1X Daily 说明](../scripts/research/daily/README.md)。
- [2026-10-22 Harness 版本升级](current/runtime/harness-upgrade-20261022.md)：历史 H3/glibc 基线 `v0.163.0`（保留 `v0.154.0`），仍由 `harness/versions.json` `active_version` 与旧 H3 脚本保持向后兼容。
- [Harness baseline](current/runtime/harness-runtime-baseline-20260926.md)：本地 app-server、native sandbox、事件/hook、trajectory contract。
- [当前环境与人工入口](current/environment/web-runtime-environment.md)：私有 env 与统一 wrapper。
- [失败 attempt 隔离与恢复](implementation/harness/failed-attempt-recovery-20261003.md)：原始 history 保留，provider-facing 副本投影；同 thread 重启恢复证据。
- 并存 5090D 入口：RTX 5090 D v2 / 24GB / Qwen2.5-14B-AWQ；保留原配置（详见 [CHANGELOG-202611](research/CHANGELOG-202611.md)）。
- frozen `8001` 不改；既有 `8002` 人工 profile 为 32768 / 0.75 / Hermes。旧 DS14B、16384、8192 的文档是实验记录，不替代此入口。

## Semantic Control Plane

[Boundary Matrix](current/architecture/boundary-integrity-audit-20261002.md#boundary-matrix) 和
[ownership freeze](current/runtime/harness-runtime-baseline-20260926.md#ownership-freeze) 是现行边界。
语义提取、task owner、scope、effective state、ProjectionRecord、Execution/SemanticObservation、授权校验已有薄 bridge；
shadow audit/terminal snapshot 已经人工补验；独立 promotion basis 与 interpretation/constraint 分离已实现，尚未人工验收。
当前 authority surface 只覆盖既有 Web directive contract；source preference 不再自动进入 authoritative constraints。
以上人工待验为历史记录；Goal Hypothesis 有隔离研究实现，不代表自动采纳或 Memory/Episode 已接入。

## Current Capability Baselines

- Web：Google 通过 SerpApi backend 已实现；provider/fallback、execution/evidence 和 bounded identity 见 [当前 audit](current/architecture/boundary-integrity-audit-20261002.md)。
- Web baseline 仍 PARTIAL：已有真实 Google search / fetch 成功证据，但自然查询、拒绝恢复、相关度及最终回答遵循事实不能统一宣称 CLOSED；最新 authority 下行为尚待人工验收。
- [SQLite Source/Evidence closure](current/evidence/sqlite-source-evidence-closure.md)：source identity/graph、EvidenceReference 已有；SQLite 不是 Memory Store。
- 网络故障维护见 [observability note](implementation/web/web-network-observability-phase1.md)，不是新的 provider 设计。

## Research Foundations

[研究索引](research/README.md) 与 [Foundation Map](research/research-foundation-map.md) 按思想问题组织，优先保留：
context != memory、object/state/facet、candidate/provenance/policy、association/validity、failure experience、长期证据权重。
研究草案有旧 runtime 假设，读取概念不能直接恢复其 implementation wiring。
Goal Hypothesis 已有隔离 Sideband/Continuity、Route B post-turn sidecar（`eec8609` -> `dcff7fb` -> `93a63a1` -> `3d7178d`）、模型无关 Goal v3 包 `scripts/research/goal_v3/`（`161b078` External Audit R13 `8/8 PASS` -> `f82698c` vLLM 字符串元数据与 Bolt-74B 实机冒烟 R1/R2 -> `002d441` 5090D `grounding.py` / `harmony_stream.py` 及 [goal-evolution-30x3-20261215.md](research/goal-evolution-30x3-20261215.md) -> `e5f1f4e` Phase-A N1X 实机合规冒烟 R3–R5、严格 SSE 身份/元数据绑定与原字节采集 External Audit **PASS**）及 M2 限定证据；另于 `b7ef373` → `1f71f71` 隔离存放 `scripts/research/sky_transfer/` 跨模型探索库与 `research/sky/` 纯文本双机交接（旧 `sky-*.zip` 交接包已归档至仓外 `/home/wqkan_wsl/uaea-n1x/archive/sky-legacy-bundles-20261216/`；零改动正式 Runtime 与冻结锁）；研究评级诚实维持 **`Gate 2 = FAIL`、`M3: PARTIAL`、`M4: UNKNOWN`、`M5: UNKNOWN`、`Memory: Research Reserved`**（正式 `M5` 配对分母 `0/8`，`m5_p01_a` 诊断永久排除）。

## Historical Architecture

[历史索引](historical/README.md) 串联 Phase-1 freeze、Phase-2A artifact/LMF/vLLM 试验、Phase-2B 概念、H2/H3 与 Web backend 接入。
同一 Phase 可以同时有 CURRENT、RESEARCH、HISTORICAL 和 SUPERSEDED 文件；phase identity 与 document validity 分离。
历史失败假设、测试计数、旧环境版本、当时下一步均保留，不自动成为当前待办。

## Implementation Notes

[维护索引](implementation/README.md)：inference trace、stdlib SQLite 环境、实际 Web 请求诊断。
接口说明只覆盖各自层；不能将旧 ModelBackend trace 与 App Server trajectory 合并成一个权威数据源。

## Archived Material

[归档索引](archive/README.md)：原 probe/失败证据/README snapshot 与被替代设计。
archive 表示不处于当前实施主线，不表示内容全部错误；研究地图可直接引用归档中的有效思想。
不删除证据，当前无人授权按“过期”丢弃独有正文。

## 文档状态与来源规则

| 类别 | 含义 |
| --- | --- |
| CURRENT_BASELINE | 决定当前 architecture/runtime/capability contract；历史段落另标 |
| RESEARCH_FOUNDATION | 后续认知研究基础；不以“未实现”归档 |
| HISTORICAL_EVIDENCE | 某时点实验/决定发生了什么；不指导当前启动 |
| SUPERSEDED_DESIGN | 实施方案被替代；顶部给 current reference，全文保留 |
| IMPLEMENTATION_NOTE | 局部维护/接口/命令，不提升为 architecture authority |
| DUPLICATE / MERGE_CANDIDATE | 需先确认独有证据；本轮无此判定 |
| OBSOLETE / SAFE_TO_ARCHIVE | 需满足无独有证据/研究价值等条件；本轮无此判定 |
| REDIRECT | 原路径兼容页，不是第二份正文或第二个 authority |

顶层旧文件和 `phase2b-memory/` 入口只做 redirect，canonical 正文在分类目录。
完整逐份分类、迁移清单、conflicts 和 unresolved research 见 [治理审计](document-governance-audit-20261002.md)。
治理日期不等于重新验证全部历史模型、环境、外链或运行 artifact。

N1X历史正式32K配置见[32K + Hermes运行基线](current/runtime/n1x-runtime-baseline-20261027.md)；当前64K隔离研究与56/72资源证据见[Phase1报告](research/phase1-finance64-continuity-20261112.md)。未统一修改正式默认配置。


## 2026-12-17 SSOT 导航同步（Goal v3 `e5f1f4e` / `HEAD = 1f71f71`）

- 最新研究与基线状态统一收敛于 [项目 README](../README.md)、[当前基线导航](current/README.md)、[研究导航](research/README.md)、[N1X Daily 说明](../scripts/research/daily/README.md) 及仓外 `/home/wqkan_wsl/uaea-n1x/research-records/INDEX.md`。
- 文档路径、版本注册表（`harness/versions.json`）与诚实评级一致性可通过只读脚本 `python3 -B scripts/research/check_ssot_docs.py`（`< 3s`）随时核查。

## 2026-11-13 Git阶段同步（历史截面）

[检查点及可复核证据摘要](implementation/checkpoints/goal-research-checkpoint-20261113.md)记录当时归档范围和CPU回归。Commit/Push仅同步已有成果，不授权新模型实验、正式采纳或配置切换。
