# N1X Daily

Daily 由这个目录的 pilot.py 启动，使用主仓库的 Harness Bridge、Goal Continuity 和恢复校验。原机上的 **Harness `0.177.0`** 二进制（`93a63a1`，由本机 `daily.local.json` 指定；旧版 `0.170.0` 原位冻结保留）、终端编辑依赖、受保护的 Bolt 环境以及操作员自己的联网配置仍是运行依赖。当前默认实时模型配置为 **Path B1 `8 GiB KV`**（`bolt-64k-b1-launch/`，64K Context、单并发、Guard Thermal Policy `v5`；原 `1 GiB KV` 启动包 `bolt-64k-launch/` 冻结保留作历史对照）。

### Windows PowerShell 日常入口

在此机 Windows PowerShell 输入 `uaea` 打开菜单。用 ↑↓ 选会话，Enter 继续，N 新建，X 从日常列表移除。按 R 或 Tab 打开已移除列表，再按 R 恢复。Esc 返回或退出。G 实时查看模型服务状态，S 启动后列表自动提示就绪，T 通过 Guard 停机，V 查看会话存储；`uaea status`、`uaea list`、`uaea storage` 可以单独运行。浏览不加载模型。用 `/quit` 离开对话后，Enter 或 Esc 回到 PowerShell 并保持模型现状，T 停止模型并退出，M 返回会话列表。停机需输入 Y 确认。

列表的轮数包含中断的运行。「有完成记录」表示存在历史完成标记。Enter 时 Daily 重新核验现场；最新一轮不能续接而较早检查点完整时，可另取新名从该点分支。移除与恢复只改列表可见性。永久删除在已移除列表中按 P，先预览依赖和预计释放量，获准后再输入完整会话名。历史档案只允许逻辑移除。磁盘数字统计 Linux 已分配块，包括已核实归属的封存副本；硬链接跨会话共享时，其空间在最后一个引用释放后才可回收。

新安装与审计记录的使用见 [PowerShell 启动器说明](windows/README.md)。

在 N1X 的 WSL 中，从本目录分两个终端运行。

```bash
# 终端一。当前默认 Path B1 8 GiB KV 启动（已有受保护服务运行时可直接使用；历史 1 GiB 对照为 bolt-64k-launch/start.sh）。
bash bolt-64k-b1-launch/start.sh

# 终端二。列出已有会话，按实际名称启动或恢复。
bash start_runtime.sh --list
bash start_runtime.sh daily_cont_v6
```

输入 `/quit` 退出。再次使用同名 profile 会核验并恢复原 Thread。`/web 搜索主题` 开放单轮联网，`/web on` 开放当前窗口，`/web off` 关闭。恢复和分支只使用操作员自己信任的本地检查点。

Daily 的唯一源码入口是本仓的 `scripts/research/daily/`。在仓库根执行 `cd scripts/research/daily` 即可使用上面的命令。本机私有的 `daily.local.json` 指定既有数据根、已验证的 Harness 二进制、可选终端依赖和适配器。过去实验目录中的同名脚本保留为历史快照。恢复旧 profile 时使用原有数据根，封存的绝对路径保持有效。

新检出需要先取得仓库记录版本的 `runtime/phase1-runtime` 子模块。

新安装按 `daily.local.json.example` 填写；备用安装可通过 `UAEA_DAILY_CONFIG` 指定配置。`UAEA_RUNTIME_BASE` 和 `UAEA_HARNESS_BIN` 可分别覆盖存储位置和 Harness 可执行文件。没有本地配置时，通用配置使用 `~/.local/share/uaea/daily`；运行前必须提供已核验的 Harness。交互终端还需安装 `prompt_toolkit` 及其依赖，或指定独立的 `terminal_packages`。配置无效会报错。

当前默认 Path B1 `8 GiB KV` 启动包读取 `bolt-64k-b1-launch/isolated-launch/` 下的本地 `config.json` 与 `bolt-serve-args.json`（历史 `1 GiB KV` 对照读取 `bolt-64k-launch/isolated-launch/`）。Git 只跟踪同名的 `.example` 模板。将模板复制为对应文件并填入已验证的模型、环境、适配器、容量和安全参数后，用 `bash bolt-64k-b1-launch/start.sh --print-args` 与 `isolated-launch/validate.py` 离线核对。现有 N1X 已有匹配配置。

```bash
# 只校验指定旧会话能否作为新分支的起点
bash start_runtime.sh new_work --from daily_cont_v6 --dry-run

# 回归使用本机 Harness、CPU 测试响应和临时目录
UAEA_RUNTIME_BASE="$(mktemp -d)" python3 -B daily_acceptance.py cpu

# 仅核查 Path B1 8 GiB KV Guard 启动条件（零 GPU 分配）
bash bolt-64k-b1-launch/start.sh --check
```

隔离 CPU 运行会跳过需要本机 daily_cont_v4、v5 原件的两项只读回放。这两项可在原数据目录下按各自的测试方法单独运行。

本机选用 `bolt-74b` 适配，它为普通请求设 8 个名额，另给压缩 1 个专用名额，普通输出上限 `12,288` tokens（`e2b52a2` 起，由 vLLM 在 64K 窗口内自动夹紧）。软预算为 300 秒，硬上限为 3600 秒。网络授权、Guard 和 Host 照常独立校验。Daily 对纯工具调用文字、未执行的检索预告、阶段性答复和真实工具回执分别记录。技术层的完整答复仍需要另行判断内容是否对用户有用。

通用流程负责授权、传输失败的有限重试、回执投影、预算和可信检查点。`generic` 使用 6 个普通请求，收尾说明用 developer 角色；`bolt-74b` 在出站副本上改用 user 角色，并在禁用工具时附加对应模型的停止序列。两者都保留 Host 检查与注册输入。预算实现统一在 `../budget_policy.py`。校验旧轮时，缺少压缩配额字段等同于当时的零配额。

对既有 CPU 检查点可运行 `python3 -B verify_entry_outcome.py /path/to/cpu-turn`。默认只读，显式传入 `--output` 才另写结果。

### 从独立恢复包继续

保留一份可信的本地恢复包后，可以在原会话目录不可见时从选定轮继续。以下命令在本目录的 WSL 终端运行。`pack` 指向已有包，`data` 是原数据根和包目录之外的新活动目录。以后继续这个分支时，沿用同一个包、活动目录和会话名。

```bash
python3 -B session_capsule.py verify "$pack"
python3 -B session_capsule.py continue "$pack" --data "$data" --profile my_session
```

交互前按平常方式启动受 Guard 保护的模型。恢复工具在私有 Linux 命名空间中按历史路径核验来源。普通会话继续使用启动器原入口；研究包的制作参数可用 `python3 -B session_capsule.py build --help` 查看。

### 跨会话 `M5` Goal 导出与单目标导入（`dcff7fb` Gate G2 → `93a63a1` `0.177.0` → `3d7178d`）

自 `dcff7fb`（`dcff7fb78cb8f0e459551580448002f75a33bf71`，基于 `eec8609` Gate G1）经 `93a63a1`（`codex-cli 0.177.0` + `M5_LAUNCH_BASELINE_ADDENDUM_20261211`）至 `3d7178d`（`daily_goal_sidecar.py` `56692d7a...` 伪 `REPLACE:` 前缀安全追加修复，`SIDECAR_STATIC_CONTRACT_SHA256 = 3dfe544f...` 与 `daily_cf3_projection.py` `bc353d06...` 100% 未动），`pilot.py` 与 `goal_continuity.py` 支持纯 CPU 跨会话 Goal 导出与单目标隔离导入（严格非权威：`active_goal_id == ""`、`adoption_eligible == False`、`<= 1,600 B`、`developer = 0 B`）：

```bash
# 1. 纯 CPU 从已封存的 Session A profile 导出带按项作用域标签的不可变 Goal 包（不启模型）
python3 -B pilot.py --profile session_a --export-goal-bundle /path/to/session_a_bundle.json \
  --session-only-ids "<optional_comma_separated_ids>"

# 2. 在全新严格空 profile 启动 Session B 并绑定唯一目标 Thread（必须同时开启 --goal-sidecar，
#    与 --branch-from 及任何非空目录/既有 workspace 文件互斥，失败即闭环拒绝）
python3 -B pilot.py --profile session_b_on \
  --goal-projection-mode guarded_projection --goal-sidecar \
  --import-goal-bundle /path/to/session_a_bundle.json
```

- **安全边界**：导入包在导出端登记权威文件摘要（`<source_journal_parent>/cross-session-bundles/<bundle_id>.export.json`），首次导入时以 `O_CREAT|O_EXCL` + 全量写入/`fsync`/回读校验原子认领唯一目标绑定（`<bundle_id>.binding.json`，跨副本生效，禁止 `"global"` 绑定），并硬禁用跨会话来源的 `native_fallback`。
- **专项回归入口（v2 冻结基线）**：`test_daily_m5_cross_session.py`（`15/15`，覆盖 `G2-01..G2-10` 与全部 5 项外部审计边界用例）。`m5_p01_a` 启动前诊断永久排除，正式 `M5` 分母 `0/8`；研究里程碑诚实保持 `Gate 2 = FAIL`、`M3: PARTIAL`、`M4: UNKNOWN`、`M5: UNKNOWN`、`Memory: Research Reserved`。

#### Goal v3 隔离研究入口（`161b078` → `f82698c` → `002d441` → Phase-A PASS `e5f1f4e`）

- `pilot.py` 已支持模型无关 **Goal v3** 隔离协议开关（`scripts/research/goal_v3/`，R13 `8/8 PASS` + `e5f1f4e` Phase-A External Audit **PASS**，与冻结 `v2` `daily_goal_sidecar.py` / `daily_cf3_projection.py` 完全隔离）：`--goal-protocol 3`、`--working-memory-mode {off,open_hypotheses}`、`--m5-arm {B_ON,B_OFF}`、`--v3-control-root <dir>`、`--v3-import-bundle <path>`，以及对话内预 LLM 操作员命令 `/goal`（`pin` / `confirm` / `approve` / `revoke` / `export` / `wm-mode` / `status`）；`sidecar_v3.py` 默认强制 `require_echoed_metadata=True` 校验 7 字段回显元数据与 `response_id` 绑定，并逐字节保存 Bolt/Harmony 原始 HTTP SSE。
- **v3 专项 CPU 回归入口（`139/139` PASS）**：`test_goal_v3_core.py`（`50/50`，支持直接与 `python3 -I` 隔离运行）、`test_goal_v3_runtime_e2e.py`（`45/45`，含 5 面零泄漏、只读 `0444/0555` 与 Harmony 原字节审计）、`test_daily_m5_cross_session.py`（`15/15`），以及全仓 `tests/test_goal_v3_grounding.py`（`5/5`）、`tests/test_harmony_v3.py`（`6/6`）、`tests/test_rtx5090d_harness.py`（`11/11`）与 `tests/test_check_ssot_docs.py`（`7/7`）。
- **隔离探索包说明**：`scripts/research/sky_transfer/`（`b7ef373` → `aebd4e9` 共享执行库，旧 runbook 见 `SUPERSEDED.md`）与 `research/sky/`（`f2ac81e` → `1f71f71` 纯文本双机交接）为独立沙箱研究包，不介入 Daily 主路径与 Goal v3 冻结基线；旧 `sky-*.zip` 交接包已归档至仓外 `/home/wqkan_wsl/uaea-n1x/archive/sky-legacy-bundles-20261216/`。

### 检查点存储和测试入口

Daily 把每一代检查点的五份状态文件按原字节计算 SHA-256。同一轮内，同名且逐字节相同的快照共享只读硬链接。每一代仍有独立目录、清单和事件游标，最后发布恢复指针。活跃 Journal、日志、下一轮的工作副本分别写入。复制检查点到其他介质时，普通复制也能恢复相同的文件内容，但可能占用更多空间。若文件系统明确不支持硬链接，清单的 `storage_copy_fallbacks` 记录哪些文件作了完整复制。数据损坏或 I/O 错误会中止发布。

| 层次 | 何时运行 | 入口 |
|---|---|---|
| L1 日常回归 | 交付前核查核心契约和 Daily | 仓库根目录用 `PYTHONPATH=.:runtime/phase1-runtime:scripts:scripts/research python3 -B -m unittest discover -s tests`，另运行上文的隔离 Daily CPU 验收 |
| L2 当前专项 | 改动涉及存储、恢复或 Goal | `test_daily_checkpoint_storage.py` 已纳入 Daily 自动发现。预算和 Goal 的专项用例在 `benchmark/longitudinal_dialogue/` |
| L3 历史审计 | 复核已归档的具体判断 | 从批次清单或项目研究地图定位冻结输入、代码版本及原始回执。复现时将新结果写入独立运行目录 |

同一批测试使用仓库的 plan 和工具定义，工作区只创建测试需要改写的资料。新审计可引用该批共同的源码和只读 Fixture，同时保留各分支自己的请求、回执和失败现场。需要长期复现的未提交源码，应随批保留可还原的差异与新文件正文。
