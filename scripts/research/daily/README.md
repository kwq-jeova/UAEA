# N1X Daily

Daily 由这个目录的 pilot.py 启动，使用主仓库的 Harness Bridge、Goal Continuity 和恢复校验。原机上的 Harness 0.170 二进制、终端编辑依赖、受保护的 Bolt 环境以及操作员自己的联网配置仍是运行依赖。实时模型使用 64K Context、1 GiB KV 和单并发。

在 N1X 的 WSL 中，从本目录分两个终端运行。

```bash
# 终端一。已有受保护的服务运行时可直接使用它。
bash bolt-64k-launch/start.sh

# 终端二。列出已有会话，按实际名称启动或恢复。
bash start_runtime.sh --list
bash start_runtime.sh daily_cont_v6
```

输入 `/quit` 退出。再次使用同名 profile 会核验并恢复原 Thread。`/web 搜索主题` 开放单轮联网，`/web on` 开放当前窗口，`/web off` 关闭。恢复和分支只使用操作员自己信任的本地检查点。

Daily 的唯一源码入口是本仓的 `scripts/research/daily/`。在仓库根执行 `cd scripts/research/daily` 即可使用上面的命令。本机私有的 `daily.local.json` 指定既有数据根、已验证的 Harness 二进制、可选终端依赖和适配器。过去实验目录中的同名脚本保留为历史快照。恢复旧 profile 时使用原有数据根，封存的绝对路径保持有效。

新检出需要先取得仓库记录版本的 `runtime/phase1-runtime` 子模块。

新安装按 `daily.local.json.example` 填写；备用安装可通过 `UAEA_DAILY_CONFIG` 指定配置。`UAEA_RUNTIME_BASE` 和 `UAEA_HARNESS_BIN` 可分别覆盖存储位置和 Harness 可执行文件。没有本地配置时，通用配置使用 `~/.local/share/uaea/daily`；运行前必须提供已核验的 Harness。交互终端还需安装 `prompt_toolkit` 及其依赖，或指定独立的 `terminal_packages`。配置无效会报错。

Bolt 启动包读取 `bolt-64k-launch/isolated-launch/` 下的本地 `config.json` 与 `bolt-serve-args.json`。Git 只跟踪同名的 `.example` 模板。将模板复制为对应文件并填入已验证的模型、环境、适配器、容量和安全参数后，用 `bash bolt-64k-launch/start.sh --print-args` 离线核对。现有 N1X 已有匹配配置。

```bash
# 只校验指定旧会话能否作为新分支的起点
bash start_runtime.sh new_work --from daily_cont_v6 --dry-run

# 回归使用本机 Harness、CPU 测试响应和临时目录
UAEA_RUNTIME_BASE="$(mktemp -d)" python3 -B daily_acceptance.py cpu

# 仅核查 Guard 启动条件
bash bolt-64k-launch/start.sh --check
```

隔离 CPU 运行会跳过需要本机 daily_cont_v4、v5 原件的两项只读回放。这两项可在原数据目录下按各自的测试方法单独运行。

本机选用 `bolt-74b` 适配，它为普通请求设 8 个名额，另给压缩 1 个专用名额，普通输出上限 6144 tokens。软预算为 300 秒，硬上限为 3600 秒。网络授权、Guard 和 Host 照常独立校验。Daily 对纯工具调用文字、未执行的检索预告、阶段性答复和真实工具回执分别记录。技术层的完整答复仍需要另行判断内容是否对用户有用。

通用流程负责授权、传输失败的有限重试、回执投影、预算和可信检查点。`generic` 使用 6 个普通请求，收尾说明用 developer 角色；`bolt-74b` 在出站副本上改用 user 角色，并在禁用工具时附加对应模型的停止序列。两者都保留 Host 检查与注册输入。预算实现统一在 `../budget_policy.py`。校验旧轮时，缺少压缩配额字段等同于当时的零配额。

对既有 CPU 检查点可运行 `python3 -B verify_entry_outcome.py /path/to/cpu-turn`。默认只读，显式传入 `--output` 才另写结果。
