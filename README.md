# UAEA

UAEA 是一个与具体算力解耦的**公共长程交互 Runtime 平台**：它复用 Codex Harness 负责工具与对话循环，由 UAEA Host 统一管住**权限边界、信息来源与非权威状态验证**。核心铁律只有一句话：**模型只提议，运行时负责核验**——模型输出回复或调用工具，不代表语义正确，也不代表自动被系统采纳为长期状态。

- **硬件扩展性**：理论上可接入任何符合服务协议与并发/显存护栏的合理算力，包括当前主维护的 **N1X**、并存的 **PC + RTX 5090D**，以及 **Colab 云端显卡** 等。
- **三大核心研究方向**：
  - **Goal 预测（当前研究重点）**：基于非权威 Goal Hypothesis 探索长程目标建模与跨会话连续性（现已落地受控研究基线，见下文真实状态）；
  - **Memory 结构（`Research Reserved`，预留方向）**：保留来源存储资产，暂不开放自动 Memory Admission；
  - **认知 LoRA 训练（规划中的研究方向，尚未实装）**：待前置 Runtime 与 Goal 评估标尺成熟后再行推进。

---

## 日常怎么用（N1X Daily 快速上手）

在已安装启动器的 Windows PowerShell 中直接运行：

```powershell
uaea          # 进入 N1X Daily 交互界面
uaea status   # 随时查看受保护模型与会话状态
```

- **常用快捷键**：启动页按 **`G`** 查看模型是否在线，按 **`Enter`** 继续所选会话；对话中输入 `/quit` 后，按 **`T`** 并确认即可停模型返回 PowerShell（直接按 `Enter` 保留模型现状退出，按 `M` 返回会话列表）。
- **会话与中断恢复**：历史会话支持隐藏、恢复与只读硬链接检查点；连续按 `Ctrl+C` 会尽量完成现场封存，若末轮异常可从上一个可信检查点另开分支。独立恢复限定验证（`2026-11-27 ～ 2026-11-29`）：空 Goal 候选检查点下 3 个已有会话在原目录不可见时通过独立包、真实 Harness `0.170` 配合 CPU 测试应答器续接原 Thread（4 个新轮共重放旧工具调用 **0 次**）；**非空 Goal 候选**的独立恢复修复（`session_capsule.py` / `goal_continuity.py`）已完成离线 CPU 验证（`test_daily_session_capsule.py` **8/8 PASS**），真实长程人类日用稳定性仍在持续观察。
- **详细操作指南**：[Windows 启动器与快捷键](scripts/research/daily/windows/README.md) · [Daily 恢复与 CPU 回归](scripts/research/daily/README.md) · [独立会话恢复包工具](scripts/research/daily/session_capsule.py)

---

## 架构分工（Harness vs. UAEA）

| 本地 Codex Harness 负责 | UAEA Host 负责 |
|---|---|
| 会话持久化、Turn 生命周期与模型调用 | 能力级语义契约与执行授权校验 |
| 通用上下文传输、Token 窗口与压缩机制 | 证据来源归属（Provenance）与作用域边界 |
| 原生 File / Shell / Sandbox 执行 | 受控投影（`additionalContext`）与 Trajectory 规范化 |
| 通用工具回调与续接 | 隔离的 Goal Hypothesis / Memory 长期认知研究 |

**结论**：Harness Runtime 基线已收敛关闭（`CLOSED`），不需要 fork Codex Core。

---

## 目录地图

### 本仓库 (`UAEA/`)
| 目录 / 文件 | 用途说明 |
|---|---|
| `harness/` | 核心桥接层：Codex app-server 适配、语义校验、历史投影、Goal 隔离接入与 `harmony_stream.py` 证明绑定流 |
| `scripts/research/daily/` | **N1X Daily 主入口**（启动器、守护检查、会话恢复包、Windows PowerShell 包装） |
| `scripts/research/goal_v3/` | 模型无关 Goal v3 包（`11` 模块：分段器、严格 JSON/来源校验、Host 授权与 CAS 提交、双时间尺度投影、H1–H8 5 面审计及引用依据） |
| `scripts/research/sky_transfer/` | 隔离的跨模型经验迁移、检查成本、过期与反馈归因探索沙箱（`b7ef373` → `aebd4e9` 共享执行库与历史 V1–V4 包，旧 runbook 见 `SUPERSEDED.md`；不接入正式 Daily / Goal v3 运行链） |
| `research/sky/` | 天文馆双机（N1X ↔ 5090D）纯文本交接（`f2ac81e` → `1f71f71`：`experiments/v5-attribution/`、`experiments/v6-feedback/`、`handoff/*.md`，各实验目录独立 `SHA256SUMS` 冻结；旧 `sky-*.zip` 交接包已归档至仓外 `/home/wqkan_wsl/uaea-n1x/archive/sky-legacy-bundles-20261216/`） |
| `scripts/research/` | 隔离的 Goal 连续性与假设研究脚本 |
| `phase2/` | Web 搜索/抓取能力边界与网络可观测性（SerpApi 外部能力显式授权） |
| `backend/` | 可替换模型后端封装（本地 vLLM / Transformers / Mock） |
| `memory/` | Memory Candidate 与 SQLite 来源存储（当前为研究保留资产，未开放自动写入） |
| `runtime/phase1-runtime/` | 冻结的 Phase-1 语义契约子模块（commit `1f311291`） |
| `benchmark/` & `data/` | 基准测试夹具、轨迹与历史诊断样本 |
| `tests/` | 单元测试与边界回归套件 |
| `docs/` | 分层文档导航（`current/` 现状、`implementation/` 实现、`research/` 研究、`archive/` 历史） |

### 两套并存运行环境
| 环境 | 路径与模型配置 | 定位与入口 |
|---|---|---|
| **N1X 环境（当前主维护）** | `/home/wqkan_wsl/uaea-n1x/` · `nemotron-3.5-bolt-74b-24gb`（vLLM `0.32.0`, `:8003`, Path B1 `8 GiB KV`）+ Codex Harness `0.177.0`（冻结保留 `0.170.0`） | **当前本机主维护与在研环境**；仓外存放 `models/`、`vllm_env/`、`nemotron-bolt/`、`research-records/`、`archive/`，详见 `/home/wqkan_wsl/uaea-n1x/README.md` |
| **PC + RTX 5090D 环境（并存独立环境）** | `/mnt/d/UAEA` · 历史 `Qwen2.5-14B-Instruct-AWQ`（`:8001`–`:8002`）与新增 `gpt-oss-20b`（vLLM `0.26.0` + Harness `0.177.0`, `rtx5090d_repl.py`） | **仍在存在的另一套独立物理环境**；历史基线见 [CHANGELOG-202611](docs/research/CHANGELOG-202611.md#pc--rtx-5090d-并存环境基线与操作记录非当前-n1x-维护上下文)，最新 Goal v3 三组 30 轮实验见 [goal-evolution-30x3-20261215.md](docs/research/goal-evolution-30x3-20261215.md) |

---

## 当前真实状态（截至 2026-12-17，Goal v3 基线 `e5f1f4e`；最新隔离探索 `1f71f71`）

| 模块 / 里程碑 | 当前状态 | 说明 |
|---|---|---|
| **N1X Daily 日常入口** | 可用（Path B1 `8 GiB` KV / Guard `v5` / `codex-cli 0.177.0`） | 基于本地 **Codex Harness `0.177.0`**（`93a63a1`，旧 `0.170.0` 冻结保留）+ **Nemotron Bolt 74B (vLLM `0.32.0`)**；已完成中断封存、独立恢复包验证、Route B post-turn Goal sidecar / CF3 尾置投影基线（`eec8609` Gate G1 + `dcff7fb` M5 Gate G2 + `3d7178d` 伪 `REPLACE:` 安全追加护栏）；真实长程跨会话决策增益待 `M5` 实测 |
| **Harness Runtime 基线** | `CLOSED` | 权威边界与失败恢复契约已冻结，无需 fork Codex Core（`93a63a1` 迁移至 `codex-cli 0.177.0` 通过外部审计并完成 B1 `8 GiB KV` 实机冒烟） |
| **Phase-1 语义契约** | `FROZEN` | 子模块锁定 `1f311291`，仅复用其语义对象与边界抽象，不启用旧执行循环 |
| **Goal Hypothesis (`M1–M5`)** | `Gate 2 = FAIL` / `M2` 限定存在性 / `M3: PARTIAL` / `M4: UNKNOWN` / `M5: UNKNOWN` | `eec8609`（Gate G1 PASS）完成 Step 2 Plan A `24×3`（`72` 次）盲评回放与 `s11:T11`（+`T12`）`36` 次诊断；`dcff7fb` 通过纯 CPU Gate G2 并冻结 `M5_PREREGISTRATION.{json,md}`（`ac291559...` / `0aabdf0a...`）；`93a63a1` 升级 `codex-cli 0.177.0` 并附 `M5_LAUNCH_BASELINE_ADDENDUM_20261211.{json,md}`（`5f0b626f...` / `04d0357d...`）；`m5_p01_a` 启动前诊断（永久排除于正式 `0/8` 分母）暴露实机 `REPLACE:` 误加问题，已由 **`3d7178d`**（`daily_goal_sidecar.py` `56692d7a...`、`SIDECAR_STATIC_CONTRACT_SHA256 = 3dfe544f...` 与 `daily_cf3_projection.py` `bc353d06...` 均 100% 不变）闭环；随后 **`161b078`** 落地模型无关 `scripts/research/goal_v3/`（External Audit R13 **`8/8 PASS`**），**`f82698c`** 修复 vLLM `ResponsesRequest` 字符串 `metadata.protocol_version` 并完成 N1X Bolt-74B 实机冒烟 R1/R2（R1 捕获 HTTP 400；R2 `8/8` HTTP 200、`3/4` 提交、`a1` `INVALID_JSON_SYNTAX`，诚实跳过 `B_ON`），**`002d441`** 合入 5090D `grounding.py` / `harmony_stream.py` 及三组 30 轮记录（[goal-evolution-30x3-20261215.md](docs/research/goal-evolution-30x3-20261215.md)）；**`e5f1f4e`** 完成 Phase-A N1X Bolt-74B 实机合规冒烟 R3–R5（R5 `5/5` 面零泄漏、只读 `0444/0555` 通过）、严格 7 字段 SSE 身份/元数据绑定（默认 `require_echoed_metadata=True`）及 Bolt/Harmony 逐字节原始 HTTP SSE 采集（External Audit **PASS**，`139/139` CPU 单测通过）；另在 `b7ef373` → `1f71f71` 新增完全隔离的 `scripts/research/sky_transfer/` 跨模型探索库与 `research/sky/` 纯文本双机交接（旧 `sky-*.zip` 交接包已归档至仓外 `/home/wqkan_wsl/uaea-n1x/archive/sky-legacy-bundles-20261216/`；零改动正式 Runtime 与冻结锁）；诚实维持 **`Gate 2 = FAIL, M3: PARTIAL, M4: UNKNOWN, M5: UNKNOWN`**（正式 `M5` 分母 `0/8`） |
| **Memory 长期记忆** | `Research Reserved` | 预留研究方向：保留来源存储资产，不开放自动 Memory Admission |
| **认知 LoRA 训练** | `Planned`（未实装） | 规划中的研究方向，当前尚未落地实现与训练闭环（现阶段聚焦 Goal 预测研究） |

---

## 常用 CPU 验证命令与操作红线

```bash
# 核心边界与语义状态适配回归
python3 -B -m unittest tests.test_harness_boundary_integrity tests.test_harness_semantic_state_adapter

# 全量单元测试
python3 -B -m unittest discover -s tests -t .

# Phase-1 脚本化契约基准
python3 -B runtime/phase1-runtime/tests/runtime_benchmark/phase1_runtime_benchmark.py --mode scripted --level all

# SSOT 文档路径与版本注册表只读新鲜度核查（< 3s）
python3 -B scripts/research/check_ssot_docs.py
```

**操作红线（必须遵守）**：
1. **模型服务归属**：不擅自启停或重启本地 Bolt `:8003` 模型服务，也不改动资源 Guard 阈值。
2. **数据与冻结记录隔离**：绝不修改 `real-user/*` 真实用户数据，也不改动 `research-records/` 下已封存的 `FROZEN_MANIFEST.json` 与原始实验日志。
3. **密钥安全**：Web 代理与 `SERPAPI_KEY` 仅存放在仓外 `~/.config/uaea/web.env`（权限 `600`），严禁写入仓库、命令行或对话记录（[环境配置说明](docs/current/environment/web-runtime-environment.md)）。
4. **研究与日常隔离**：Goal / TaskDecision 等实验性原型默认关闭，未经阶段评审不自动并入 Daily 主路径。

---

## 深入阅读与历史归档

- **文档总导航**：[docs/README.md](docs/README.md) · [当前状态索引](docs/current/README.md) · [边界完整性审计](docs/current/architecture/boundary-integrity-audit-20261002.md)
- **研究索引与地图**：[docs/research/README.md](docs/research/README.md) · [研究全景地图](docs/research/research-foundation-map.md) · [Goal 连续性说明](scripts/research/README-goal-continuity.md) · [Goal Sideband 通道](scripts/research/README-goal-hypothesis.md)
- **完整历史记录（零删减迁移）**：
  - [2026-11 阶段实验流水账与 PC + RTX 5090D 并存环境入口](docs/research/CHANGELOG-202611.md)（原顶层 README 2026-11 全部记录无损归档）
  - [2026-10-02 之前原始 README](docs/archive/harness/readme-before-boundary-audit-20261002.md) · [历史索引](docs/archive/harness/README.md)
