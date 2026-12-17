# Current Baselines

Status: CURRENT
Role: 当前基线导航；无独立新 contract


## 最新进度：2026-12-15 ～ 2026-12-17（Goal v3 `161b078` → `f82698c` → `002d441` → Phase-A PASS `e5f1f4e`；隔离探索 `b7ef373` → `1f71f71`）

- **Goal v3 Phase-A 实机合规收口（`e5f1f4e155bd2c8fef853fcf94757203601a51ae`，External Audit PASS）**：在 N1X Bolt-74B Path B1 实机完成 R3–R5 连续冒烟（R5 `v3-live-compliance-smoke-20261216-r5/` `5/5` 表面零泄漏、只读 `chmod 0444/0555` 复核通过，目录聚合指纹 `28556e717880f97428f598c7c7b7d8f48cd156fce6139c339b8b035e73fd873f`）；代码闭环 `P0-1`（`sidecar_v3.py` 默认 `require_echoed_metadata=True` 强制 7 字段元数据与全生命周期 `response_id` 绑定，拒绝 `A3`/`B_OFF` 剥离回放与伪造 `response_id`）及 `P1-2`（Bolt 与 5090D Harmony 逐字节原始 HTTP SSE 采集，严格区分 `verbatim_http_bytes` 与 `synthesized_from_events`）；`139/139` CPU 单测全绿，全部冻结锁与 `study.py`/`harmony_stream.py`/`rtx5090d_repl.py` 100% 未动。
- **隔离跨模型探索分支（`b7ef373` → `1f71f71`，零改动正式 Runtime）**：独立新增 `scripts/research/sky_transfer/`（天文馆 V1–V4 经验迁移/连续性/反馈分离、成本与过期/重开/跨通道 CPU 仿真及 5090D→N1X 交接脚本，旧 runbook 见 `SUPERSEDED.md`）与 `research/sky/` 纯文本双机交接（`experiments/v5-attribution/`、`experiments/v6-feedback/`、`handoff/*.md`；旧 `sky-*.zip` 交接包已归档至仓外 `/home/wqkan_wsl/uaea-n1x/archive/sky-legacy-bundles-20261216/`）（仅用于隔离研究与跨机复现，不接入正式 Daily / Goal v3，不改变诚实评级 **`Gate 2 = FAIL`、`M3: PARTIAL`、`M4: UNKNOWN`、`M5: UNKNOWN`、`Memory: Research Reserved`**，正式 `M5 = 0/8`）。

### 前序 Goal v3 阶段（`161b078` → `f82698c` → `002d441`）

- **模型无关 Goal v3 基线（`161b0781dab0d27652a7d332e4156a7bfd1e8a7a`）**：落地 `scripts/research/goal_v3/` 核心模块（`uaea.seg.v3.3` 分段器、严格 RFC 8259 JSON / 100%-extractive 来源证明、Host 授权票据与 CAS 提交、双时间尺度投影、冻结历史谱系校验及 H1–H8 5 面零泄漏审计），获 External Audit R13 **`8/8 PASS`**；冻结的 `daily_cf3_projection.py`（`bc353d06...`）、`daily_goal_sidecar.py`（`56692d7a...`）及 `v3-sealed-lineage-20261214/` 双清单保持 100% 未动。
- **N1X Bolt-74B 实机合规冒烟 R1/R2 与 `f82698c` 线协议修复**：R1（`research-records/v3-live-compliance-smoke-20261215/`，未改代码、零伪造）在 Path B1 `8 GiB KV` 实机上捕获 vLLM `ResponsesRequest` 拒绝整型 `metadata.protocol_version=3`（4/4 HTTP 400）；`f82698c` 改为严格 `dict[str, str]`（`"protocol_version": "3"`）并补齐 Surface-4 与 CPU vLLM schema 回归校验。R2（`research-records/v3-live-compliance-smoke-20261215-r2/`，`manual-20261215T085853Z-52f10e2e`）实测 **`8/8` HTTP 200 OK**，Bolt 74B `v3` sidecar **`3/4` 通过严格校验并提交**（`a2` 双 canary 准确提取并标注 `session_only`、`a3`/`b1` 精确 `noop`，`B_OFF` 确认 `0 B` 投影），仅 `a1`（中文 3 意图）在字符 259 触发 `INVALID_JSON_SYNTAX` 闭环拒绝，因而诚实跳过 Session B `B_ON` 与 5 面审计（零伪造、安全停机 `PORT_8003_OPEN=False`）。
- **5090D 兼容性与三组 30 轮实验合入（`002d441306c3065db97fcb328c7d9a11bccf8af2`）**：合入 `73fed9f` / `bb86518`（新增 `scripts/research/goal_v3/grounding.py`、`harness/harmony_stream.py` 及 5090D `gpt-oss-20b` + Harness `0.177.0` 三组 30 轮单工作流实验报告 [goal-evolution-30x3-20261215.md](../research/goal-evolution-30x3-20261215.md)），并与字符串元数据契约对齐；诚实研究评级与正式 `M5` 分母（`0/8`，`m5_p01_a` 永久排除）严格不变。

### 前序基线：2026-12-12（`eec8609` → `dcff7fb` → `codex-cli 0.177.0` `93a63a1` → `m5_p01_a` 诊断 → `3d7178d`）

- **Gate G1（`eec8609d627128fd932a41c552849e276bcfac2f`）与 Step 2 Plan A 配对盲评收口**：在 `5` 场正式 `v5` 留出会话（`step2_s02..s06`，`24` 检查点）上完成 `24×3`（`72` 次）配对回放与双盲评审（`Dir` 一致率 `98.61%`, $\kappa=0.7931$；`Y` 一致率 `100.0%`, $\kappa=1.0$）：`OFF` 已达同会话天花板（`Dir 24/24`, `Y 23/24`），`ON-actual` 为 `Dir 23/24, Y 22/24`，勘误归档于 `m4_replay_erratum_20261210.json`（`fa4feb6d...`）。
- **`s11:T11`（+ `T12`）`36` 次诊断与勘误闭环**：于 `eec8609` 实测搁置边界控制，`S1_ON_fixed` 复燃 `0/5`（对比 `S1_OFF` `4/5`），并锁定单请求 `max_requests=1` 边界与风格负例 `S11B-001`；勘误 `s11_t11_erratum_20261211.json`（`9cfc6c24...`）获外部独立审计 **PASS & CLOSED**。
- **`M5` 跨会话 Gate G2（`dcff7fb`）与 Harness `codex-cli 0.177.0` 迁移（`93a63a1`）**：`dcff7fb78cb8f0e459551580448002f75a33bf71` 通过纯 CPU Gate G2 并冻结 `M5_PREREGISTRATION.{json,md}`（`ac291559...` / `0aabdf0a...`，保持 100% 未动）；`93a63a12da948c7e38317d97c2610d8daa138c03`（`13` 文件，外部审计 PASS）升级 N1X Daily 至官方 `codex-cli 0.177.0`（`c103dc24...`，旧 `0.170.0` `6a95492c...` 冻结保留），在 Path B1 `8 GiB KV` + Thermal Policy `v5` 下通过实机冒烟（`SMOKE_SUMMARY.json` `0bffc22e...`）并登记 `M5_LAUNCH_BASELINE_ADDENDUM_20261211.{json,md}`（`5f0b626f...` / `04d0357d...`）。
- **`m5_p01_a` 启动前诊断与 `3d7178d` 伪 `REPLACE:` 修复**：`m5_p01_a`（3 轮完成，未启 Session B，**永久排除于正式 `0/8` 分母**）暴露实机 Bolt `enable_thinking=False` 在新约束轮次误加 `REPLACE:` 前缀。`3d7178dc022c9734467a5788574593cd2da78fdc`（精确 `3` 文件：`daily_goal_sidecar.py` `56692d7a...`、`test_daily_goal_sidecar.py` `cf450c5d...`、`test_daily_m5_cross_session.py` `87e7063d...`；`SIDECAR_STATIC_CONTRACT_SHA256 = 3dfe544f...` 与 `daily_cf3_projection.py = bc353d06...` 100% 不变）通过 R1–R9 审计收敛与 `PRE-FLIGHT PASS`（`443/443` 正式 A→B 反例、`40/40` 旧 A7 1:1 回归、`4/4` 冻结隔离回放、`402/402` Daily、`824` repo、双 `validate.py` PASS）。

| 里程碑 / 门控 | 当前状态 | 诚实边界说明 |
|---|---|---|
| `Gate 2` (49 轮离线 Sidecar) | `FAIL` | 维持 `C∪R` 误触率超阈值的原始诚实判定，未修改历史语料或回放门控 |
| `M1` / `M2` | `PARTIAL` / 限定存在性 | 沿用既有受反馈修订存在性证据，非正式采纳 |
| `M3` | `PARTIAL` | 跨会话导出/单目标绑定/按项撤销纯 CPU Gate G2 已过，真实长程在线效用未升级 |
| `M4` | `UNKNOWN` | Step 2 Plan A 显示同会话 `OFF` 天花板，未证明同会话自主维护增益 |
| `M5` | `UNKNOWN` | `m5_p01_a` 诊断永久排除；正式 `N=8` 配对分母仍为 `0/8`，尚待实机 GPU 配对实验 |
| `Memory` | `Research Reserved` | 无自动 Memory Admission；不触及 `ActiveGoal` 与工具授权 |

*(以下历史日期段原样保留，仅作历史截面参考，不覆盖上述最新状态。)*

## 历史进度：2026-11-15（已有记录同步）

[Goal、镜子与交接证据近况](../research/goal-evidence-handoff-status-20261115.md)：Mirror已收尾；候选权限核对与一次真实方向修订成立；临时例外在交接后可能被错误延续；三供应商任务执行完成但早期证据、进度和最终表仍会失真。
最新交付提醒B改善熟题覆盖/回查对象，但AMD资产缺口误报未解决、最终3072输出上限截断；A摘要异常，迁移点上一问已完成，不计合格迁移成功。实际请求与Goal状态核对保留，未获新独立审计通过。

| 里程碑 | 当前范围 |
|---|---|
| M1 | PARTIAL；目的、临时安排、资料边界仍会混写 |
| M2 | 真实受反馈修订的限定存在性成立；不要求用户另说“保存” |
| M3 | PARTIAL；存储/恢复成立不等于长期证据正确使用 |
| M4 | UNKNOWN；自主忠实维护未证明稳定 |
| M5 | UNKNOWN；未证明结构化Goal或镜子的稳定决策增益 |
| Memory | Research Reserved；无Admission |

[本地历史报告目录](../archive/local-reports-20261115/README.md)保留原路径/体积，原件未动，由用户决定保留。此次授权Git同步不改变正式权限/Schema，不启动新实验。以下旧日期段保留当时记录，不按旧“下一步”自动执行。

## 2026-11-14：Multi-Handoff Cognitive Continuity（历史补证）

[大阶段报告](../research/multi-handoff-cognitive-continuity-20261114.md)，批次multi-handoff-20261114T011921Z，总体 **PARTIAL**，限定研究已完成并停止，等待外部独立Audit AI和Architect决定下一阶段。

从真实B3继续主链6个新用户轮，经历3次受控压缩和Harness进程恢复；同一末端独立ON/OFF各1轮，合计8新轮、16完整响应、9真实读取，不能拼成一条连续10轮。原始版本/来源恢复限定VERIFIED；期间错配跨摘要进入实际计算，进度误报与摘要遗漏、旧open_questions共同出现，各因果贡献UNKNOWN。U8理解新目的但零Goal调用，旧head诚实保留；单次stale Goal View配对无增益证明、ON有来源错配反例。

研究入口独立compact改绑Input的CPU反例已用隔离路由规避，正式adapter未改；恢复器v1跨Input绑定缺口在新增v2离线补验，实际B3/s1/s2均通过。原失败、Journal、Native及工作树修改保留。M2既有存在性不变，M3沿用PARTIAL且本批没有新修订head使用成功，M4/M5 UNKNOWN，Memory Research Reserved。Commit最低缓冲0.709GiB，未越线但不支持扩负载；无权限/配置扩大、Commit或Push。


## 最新状态：2026-11-13

[M3连续行为与限定M4](../research/goal-m3-continuity-behavior-20261113.md)总体PARTIAL：真实A76fe跨会话/跨Task供给和相容行动有证据，结构化视图净收益仍UNKNOWN；M4理解长期替代但两轮零提交、未虚称保存。主ON输出上限CENSORED保留；独立审计完成，M2存在性沿用，M3总体PARTIAL、M4/M5 UNKNOWN。下一步按用户选择转向有真实资料的金融/股票研究问题，非个人投资意图确认；Memory Research Reserved、正式采纳关闭。

随后按用户选择进行了[真实金融来源案例](../research/goal-real-finance-case-20261113.md)：OFF自然local form/revise存在，但两组最终金融比较因正文供给及4请求预算CENSORED。已独立CPU验证139段资料可达性，未重跑GPU；不能由保存成功或源文件正确升级M4/M5。

N1X隔离研究为56/72、64K、1GiB、单并发、util0.65；原保护与32K回退保留。详见[本次Git检查点](../implementation/checkpoints/goal-research-checkpoint-20261113.md)。下方按日期保留当时状态；旧“待修/未运行”不覆盖最新结果，冻结契约与研究成熟度分开。

| 正文 | 当前有效范围 | 不应推断 |
| --- | --- | --- |
| [2026-10-05 信息边界 Checkpoint](architecture/cognition-boundary-checkpoint-20261005.md) | 最新阶段状态、有限 authority contract、验证等级与停止点 | 最新 authority 人工 NOT TESTED；不是 Goal/Memory baseline |
| [Boundary Integrity Audit](architecture/boundary-integrity-audit-20261002.md) | semantic state/authority/result/evidence/bounded identity | 不保证模型开放行为或长期 cognition 已验收 |
| [Harness Runtime Baseline](runtime/harness-runtime-baseline-20260926.md) | generic execution/runtime CLOSED | 不恢复 Phase-1 generic runtime；末尾为历史 |
| [2026-10-22 Harness 双版本升级](runtime/harness-upgrade-20261022.md) | 默认 v0.163.0、保留 v0.154.0，构建/回归/回退 | 不代表模型行为或 cognition 已闭环 |
| [Web 私有环境](environment/web-runtime-environment.md) | 当前 proxy/secret/startup | smoke 不等于 model-mediated acceptance |
| [SQLite Source/Evidence closure](evidence/sqlite-source-evidence-closure.md) | source history/EvidenceReference | 非 Memory Store，旧测试数量和 next slice 属 checkpoint |

[总入口](../README.md) · [研究基础](../research/README.md) · [历史证据](../historical/README.md)


## 2026-11-12 独立研究进度导航

Goal研究最新进度见[研究阶段索引](../research/README.md)与[研究地图](../research/research-foundation-map.md)。
历史恢复仅案例限定PASS；Step–Observation绑定缺口待修，M2尚待独立读回/纠正验证，M3未闭环，M4/M5 UNKNOWN。
这不是正式Goal/Memory采纳或Runtime架构升级，原有冻结职责与授权边界保持。

## 2026-11-12 研究进度补证（不变更正式契约）

[Goal恢复绑定与M2分支阶段报告](../research/goal-m2-branches-20261112.md)：恢复限定PASS；准确全文读回单样本PASS、归属PARTIAL；明确纠正6次拒绝且虚称保存，M2-B FAIL；M3未运行，M4/M5 UNKNOWN。批次 goal-m2-branches-20261112T073526Z。详细范围及下一步提交架构评审。

## 2026-11-12 Goal M2 研究补证（正式契约不变）

[M2真实修订/语义门](../research/goal-m2-current-correction-20261112.md)与[失败反馈配对](../research/goal-m2-failure-feedback-20261112.md)：真实2次接受和准确保存报告VERIFIED，语义外推未解决，M2 PARTIAL；M3未运行、M4/M5 UNKNOWN。保留旧失败、未Commit/Push，提交评审。

## 2026-11-12 P1/P2限定研究补证（正式契约不变）

[P1/M3准入](../research/goal-p1-faithfulness-20261112.md)：3独立输入无合格新候选，M3未运行。[P2状态报告](../research/goal-p2-state-report-20261112.md)：原反馈有事件错配，明确反馈只改善部分结果字段，提交正文关联仍缺失/补填。M1/M2语义及P2仍PARTIAL，M4/M5 UNKNOWN。保留失败，未Commit/Push，提交评审。


## 2026-11-12 Goal 失败历史工程补证（正式契约不变）

[失败提案投影收敛](../research/goal-failed-proposal-history-20261112.md)：Call→实际参数/正文→同Call结果完整关联；64项CPU及真实Codex无模型出站核验通过，独立工程审计限定PASS。未加载GPU或重跑M2/M3；模型失败状态理解仍需重验，M3 NOT RUN，M4/M5 UNKNOWN。原先的投影缺口不再作为模型能力不足的单独证据；Goal/Memory/执行权限不变。


## 2026-11-12 Goal 历史事实真实读回（正式契约不变）

[投影后P2/M2研究](../research/goal-postprojection-state-correction-20261112.md)：字段复核更正：hypothesis 4/6，2/6把quote误填正文；target/committed分别正确不等于完整绑定正确。P2改为PARTIAL，撤销原完整绑定PASS；原实验不重跑。一次独立纠正产生目的忠实refine草案但CURRENT引用错误，Host拒绝且无新版本；M3未运行，M4/M5 UNKNOWN。研究驱动误拦只读工具的原试验保留并单列，不计为认知失败；无正式Runtime或授权变更。


## 2026-11-12 Goal 字段评分更正与限定验证

[新A/B及M2进度](../research/goal-field-understanding-correction-20261112.md)：旧hypothesis4/6已更正并保留旧评审；新A quote4/6，其余三字段6/6，仅单次读回样本。B实际revise仍误选历史quote，Host拒绝、未保存；当前与历史依据用途选择仍未闭环。拒绝后的模型报告CENSORED，M3未开展，M4/M5 UNKNOWN。无正式Runtime/Schema/授权改变，不Commit/Push。


## 2026-11-13 M2 合法忠实纠正样本与M3后续行动

[历史失败明细消融](../research/goal-history-ablation-m2-m3-20261113.md)：一个显式反馈下的Goal修订完成合法保存、真实新head投影及后续跨公司读取。M2仅限定存在性通过；M3总体PARTIAL，新head的因果作用和M5仍UNKNOWN。消融有额外ID/时间/条件路径差异，不宣称严格因果。无正式采纳、Memory或权限扩大，原评分器问题已归档。


## 2026-11-13 Goal当前视图增量研究（正式契约不变）

[相同纠正checkpoint的ON/OFF配对](../research/goal-view-increment-20261113.md)：当前结构化视图相对普通历史/回执的增量仍UNKNOWN。两组保留长期方向但各有缺陷：OFF返回Intel且优先级论证不足，ON暂停Intel却未落实当前核验并误报完成。Host未提升正式状态；总体PARTIAL，M3未升级、M4/M5 UNKNOWN。保留现有Sideband，不依据一对样本建设维护层或改变架构。

独立Audit Agent已复核本批次：总体PARTIAL，可归档限定研究；没有证明当前视图增量决策收益，不支持新增正式机制。


## 2026-11-13 Goal连续性研究（非正式Runtime基线）

[本地Journal与跨会话恢复](../research/goal-continuity-20261113.md)：隔离研究工程限定PASS，真实新Thread准确读回；后续讨论过度弃答，整体PARTIAL，M3未升级、M4/M5 UNKNOWN。未把历史候选自动采纳、旧Workflow恢复或Memory开放。正式人工入口/Schema/执行权限不变。长期研究使用方法见scripts/research/README-goal-continuity.md；本轮完成后暂停。


## 2026-11-13 Goal连续性三场景（研究，不是正式运行基线）

[跨会话纠正/保持/行动选择](../research/goal-continuity-three-scenarios-20261113.md)：A一次真实忠实核心revise保存/新head送达，B结束Intel局部Task而保持global；六分支独立、不拼接认知链。C两对当前结构化视图ON/OFF仍混合并有金融/日期错误及一个删失，M5 UNKNOWN；12响应完整不等于任务正确。M2限定存在性、M3 PARTIAL、M4 UNKNOWN；无正式采纳/权限/Runtime变更。32候选版本是Thread可见集合上限，非Profile总上限。资源安全正常停止，无Commit/Push，提交评审。


## 2026-11-13 M3后续再关联及M4限定探测完成

[联合报告](../research/goal-m3-continuity-behavior-20261113.md)：主M3从A76fe真实继续，自适应两Turn仍从同A独立起步；两组都跨便签回到研究。ON返回字段较忠实但多一次原生提问参数拒绝/成本，OFF单位和UNKNOWN处理错误，净视图收益UNKNOWN。主ON输出2048上限CENSORED保留，不追加救援。再从自适应ON真实60,900B状态做M4两轮：理解长期方向替代、按新方向检查，但零Goal调用/新版本；没有虚称保存，旧head仍76fe。Apple政策相关会计事实被过强否定及旧金融模板惯性保留。三批分别冻结/独立审计PARTIAL，8用户Turn、11完整传输而仅10完整生成，1509有效服务采样；没有正式Task切换、自动采纳或架构变更。M3连续性限定证据、整体PARTIAL，M4/M5 UNKNOWN。用户选择金融/股票作为后续研究领域，不视为个人投资Goal；转向真实资料可检验问题，不重复合成提示追PASS。未Commit/Push。


## 2026-11-13 用户选择金融领域后的真实资料案例

[真实NVDA/AMD来源限定研究](../research/goal-real-finance-case-20261113.md)：与M3三批分开，一次新ON/OFF各4请求，两组最终任务均预算CENSORED。本地502根因由first-exception精确识别为第5次restore超过4次预算，不是公网故障。OFF自然form97cc→revise668c真实local保存2版，global76fe未变；受委托局部目的不机械判污染，但候选混入未供证据的日期/不重叠等事实，语义仍PARTIAL。form回执进入q4，最终revise后无成功请求，不报新head已送达。新官方文件正确却整段过大，既有12K回执fallback仅供800字符头部，关键财务正文未送达，两组无可比成品；不归为“正确数据已供给后误用”。独立CPU机械139段、同预算、真实Harness出站日期可达，未重跑GPU。M3总体PARTIAL，M4/M5 UNKNOWN，正式Runtime/Schema/权限不变，Memory Research Reserved，未Commit/Push。


## 2026-11-13 资料可达性与Context联合评估（最新）

[资料投影、Token核账与限定模型验证](../research/evidence-context-accessibility-20261113.md)：原800字符fallback、Native UTF-8二次截断及研究恢复回执兼容已局部修复；同源结构化目录/原表保持日期/单位/hash，A真实自主定位两完整income章节送达。A最终因研究hook错判Compaction CENSORED，原失败保留；CPU路由修正不等于真实压缩语义通过。B明确缺失场景合理UNKNOWN；首次C ON/OFF均完成但有科目/利润率与“完整阅读”误报，净Goal收益UNKNOWN。两次独立加载共11完整模型响应，3/4 Native Turn完成；最新108项CPU通过。六个A/B请求由Host事实及hash重建，真实API Token闭合；64K、12K回执、24KB恢复块、6请求/3072输出上限分别统计。M3 PARTIAL、M4/M5 UNKNOWN，不新增Engine/Memory/采纳；原保护不变、未Commit/Push。

独立Audit Agent已完成本轮联合终审，总体PARTIAL；11/11实际请求字节/Token核账闭合，C模型负面结论保留。原保护/正式采纳边界不变，本轮限定测试结束。


## 2026-11-13 长期Context与可信证据大阶段（已停止，待外部Audit AI）

[受控真实Compaction与续行报告](../research/context-continuity-trusted-evidence-20261113.md)：工程闭环存在性限定VERIFIED，总体PARTIAL。编号/目录预算局部修复、114项CPU通过，三名Subagent分工/交叉核验；原AC0启动拒绝保留。T1完整但原整章门false，必要摘要表已真实送达、四项单位换算错误；同真实Thread+78817B Journal闭包续行，不重跑T1，原false不改。真实summary完整后Host重供head76fe/Scope/原纠正，后续5读取、两项经营率66.2%/21.2%有证据；附加日期/单位和“未读=不存在”仍错。两次模型加载、累计7完整请求145627/3421 Tokens精确核账，650有效service样本，参数/门限/正式权限未变。M3总体PARTIAL、M4/M5 UNKNOWN；受控压缩非自然高水位/长期稳定，全部请求≤31271输入。内部子审不代替外部Audit AI；报告后不再新模型/新阶段，Memory Research Reserved，未Commit/Push。
