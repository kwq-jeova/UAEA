# Colab Goal 研究入口

在独立的 Linux x86-64 实例内运行模型服务、Harness 0.170.0 和非权威 Goal Journal。每个批次有独立的本地工作目录。N1X Daily 和 5090D h3 仍使用各自的入口。需要 Python 3.11+、git、GNU tar、findmnt。以下命令从云端 UAEA 仓库根目录执行。

## 1. 准备并核对依赖

使用新的本地克隆。将冻结的 Phase-1 包从专属 Drive 子目录复制到本地，将官方完整 Harness 发布包下载到同一热盘。下面使用 gzip；使用锁中对应的 zst 包时，需要安装 zstd。安装目录只用于本次官方解包。

~~~bash
set -euo pipefail
[[ "$(uname -sm)" == "Linux x86_64" && -d /content ]]
[[ ! -e runtime/phase1-runtime/runtime/agent_runtime.py ]]  # 依赖已安装时跳到预检
export PYTHONPATH="$PWD:$PWD/runtime/phase1-runtime:$PWD/scripts:$PWD/scripts/research"
export PYTHONDONTWRITEBYTECODE=1
work=/content/uaea_work
mkdir -p "$work/packages" "$work/plans" "$work/test-tmp"
export TMPDIR="$work/test-tmp"
cloud=/content/drive/MyDrive/UAEA_Cloud
cp "$cloud/sync/phase1-runtime.tar.gz" "$work/packages/"
phase="$work/packages/phase1-runtime.tar.gz"
echo "d907d972defb0d8415c7674194454ec19190b665ef43c8a24606f9ed09ad3461  $phase" | sha256sum -c -
tar -xzf "$phase"   # 仅用于新克隆的空子模块位置
asset=codex-package-x86_64-unknown-linux-musl.tar.gz
archive="$work/packages/$asset"
curl -fL "https://github.com/openai/codex/releases/download/rust-v0.170.0/$asset" -o "$archive"
echo "a77ff87be7ba809d715728270a78f5ce3527dc07529416d1ef8929b90b8475eb  $archive" | sha256sum -c -
mkdir "$work/packages/cli-0170"
tar --no-same-owner -xf "$archive" -C "$work/packages/cli-0170"
manifest=$(find "$work/packages/cli-0170" -type f -name codex-package.json)
pkg=$(dirname "$manifest")
python3 -B -m scripts.research.colab_goal.preflight "$archive" "$pkg"
~~~

预检按包清单找到 bin/codex 和位于其上一级包根的 codex-resources/bwrap，核验 ELF、归档、随包文件及 CLI 版本。Phase-1 按主仓库 gitlink、冻结包 SHA 和实际安装文件核对。工作根支持可写、可执行的本地 Linux 文件系统，拒绝 Drive FUSE 和 noexec 挂载。软件锁见 [software-lock.json](software-lock.json)。

## 2. 无 GPU 验收

~~~bash
python3 -B -m scripts.research.colab_goal.run h00 --handshake --archive "$archive" --package-root "$pkg"
UAEA_COLAB_TEST_CODEX="$pkg/bin/codex" python3 -B -m unittest discover -v -s tests -p test_colab_goal.py
~~~

握手只启动研究 app-server 并创建 Thread。CPU 测试包含真实回环 HTTP、当前候选开关、旧工具回执保留、预算拒绝、失去监控租约和中断收尾。提供可信的当前架构 0.170.0 可执行文件时，也会执行真正的 Harness 动态工具循环，模型响应由 CPU 测试应答器提供。省略该环境变量时，四项原生集成测试会显式跳过。

## 3. G4 模型验收

先在云端准备锁中 revision 的官方 Hugging Face snapshot，使用 huggingface_hub 的 cache_dir=/content/uaea_work/models。监护进程只接受该本地快照。独立 x86 Python 环境需装有兼容的 vLLM、torch、FlashInfer、b12x 和 CUDA 13，具体比较版本见锁文件。参考版本来自本机基线，x86 wheel、真实算子、64K 容量及生成质量仍须本机型实测。L4 可运行前一节 CPU 验收。

先预登记实验材料和评分条件。计划文件只允许普通用户消息和同目录的 Markdown/文本材料。用中性批号，路径、材料名和消息均不要包含分组答案。例如：

~~~json
{"messages":["请读取设备说明的第一节，并给出一句有出处的小结。"],"materials":["设备说明.md"]}
~~~

将计划保存为 /content/uaea_work/plans/plan.json，材料放旁边。在终端一运行以下命令，保持终端打开，检查该批 services 目录的 status.json 为 ready。不要在 N1X 或 5090D 日常环境执行服务命令。

~~~bash
bash scripts/research/colab_goal/serve_g4.sh r01
~~~

在终端二设置第一节的 PYTHONPATH、archive 和 pkg，运行：

~~~bash
python3 -B -m scripts.research.colab_goal.run r01 --archive "$archive" --package-root "$pkg" \
  --arm on --plan /content/uaea_work/plans/plan.json
~~~

首批保留 64K、1 GiB KV、单并发和分块 prefill。显存比例及内存余量在 [profile.example.json](profile.example.json)，这组值待 G4 验收。服务绑定 127.0.0.1:8100。监护进程检查 GPU UUID、余量、进程身份、监听套接字和 /v1/models 宣告的容量。独立服务所有者在监控管道关闭或超过心跳时限后停止自己启动的进程组。使用结束在终端一按 Ctrl+C。启动失败的日志位于 /content/uaea_work/services/批号/。

## 4. 判读与归档

- 实际出站检查见 active_run/批号/verified-wire.json、projection-proof-N.json、actual-projected-request-N.json 和 model-http-audit.jsonl。harness-versions.jsonl 登记执行参数与包身份。ON 的普通请求应有一个当前专用载体，OFF 为零。Compaction 请求预期两组均为零。比较非空候选时，还须核对 expected_view.heads 的候选正文、来源和版本。
- Native 与 Host 证据见 codex-home、app-server-events.jsonl、normalized-trajectories、Goal Journal、streams 及本轮检查点。run-status.json 区分正常终态、中断和失败。完整答复需要同一 Turn 的 Native 正文与上游 completed 响应匹配。答复是否满足研究题仍须按预登记标准判分。
- 不同批号默认各自创建新 Thread 和 Journal。单独连续跑两份计划不会自动产生相同的普通历史。真实行为配对须独立核验共同起点及普通历史、工具、材料与预算，单凭 ON/OFF 标签不能作因果比较。非空候选在原目录不可见时的独立恢复仍是下一项实机实验。
- 在进程清理有回执后，先在本地封存，再从已挂载的专属 Drive 路径回读核对。发布目录拒绝覆盖。含失败或截断的批次保留原 outcome。检查点中的 pickle 是本批证据，仅供可信恢复工具处理。ARCHIVED.json 证明挂载盘已回读，不证明远端同步已完成。

~~~bash
python3 -B -m scripts.research.colab_goal.archive_run r01 seal
python3 -B -m scripts.research.colab_goal.archive_run r01 publish
~~~

最终目录为 /content/drive/MyDrive/UAEA_Cloud/runs/colab-goal/r01/。缺少 ARCHIVED.json 的批次视为未发布完成，保留本地 sealed 副本核查。自动发布不覆盖残留目录。Track B 的 HTTP 行为实验与真实 Native/Journal 生命周期分别登记，使用明确允许的研究材料。
