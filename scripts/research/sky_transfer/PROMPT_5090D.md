# 给 5090D 上 AGI 的执行指令 · UAEA《潮汐》

请在这台 5090D 的 WSL 环境实际运行一次跨模型接手实验。目标是看另一套 UAEA 能否根据过去的演出结果调整下一次行动。只运行已冻结的 12 个独立研究线程，不改题目、提示、模型设置、评分或正式代码。所有素材均为模拟任务，不能当成用户偏好。

## 准备

找到这台机器现有的 UAEA 仓库，在其根目录使用原有 5090D Daily Python 环境。确认当前任务已经获得机主在该机启动一次 5090D 本地研究模型的授权。如未授权，只做 CPU 步骤并报告。不要启动 Bolt、使用外部模型、访问真人会话、提交或推送。不要强制停止已有服务。缺少设备、环境、私有依赖、Harness 或模型时，报告阻断和保留的证据，不临时换后端。

如果本地尚未同步，请先检查分支、远端、工作树。只在工作树干净、位于跟踪 origin/main 的 main 且能快进时，用本机已配置的 Git 凭据正常拉取。禁止重置、强推或覆盖改动。实验包基准 e5f1f4e155bd2c8fef853fcf94757203601a51ae 之后只允许包内变化。若主线已有其他变化，停止并报告 SHA，不放宽校验。

## CPU 预检

在同一个 Bash 终端执行以下各段。任何检查失败即停，保留输出。命令中的 pkg 路径相对 UAEA 仓库根。

```bash
set -euo pipefail
pkg=scripts/research/sky_transfer
git status --short --branch
git rev-parse HEAD
test -z "$(git status --porcelain --untracked-files=no)"
(cd "$pkg" && sha256sum -c SHA256SUMS && python3 -B -m unittest discover -v)
PYTHONPATH="$pkg" python3 -B -c 'from rtx import check_baseline; from experiment import HEAD; check_baseline(HEAD)'
```

## 实机执行

这一步会加载本机 gpt-oss-20b。复用 5090D 的 managed 服务、离线词表、32K、codex-cli 0.177.0 和 Daily rehearsal。确认原有 5090D 会话已经退出、资源可用。不要手动另开 vLLM。不要续跑旧目录。等待命令自然结束，遇安全停止、绑定失败、异常、截断或协议差异，保留全部已生成原件，不为成绩补跑。结束后检查本批受管服务是否已退出，不要干预其他进程。

```bash
umask 077
out="$HOME/sky-results/tide-$(date -u +%Y%m%dT%H%M%SZ)"
echo "$out"
python3 -B "$pkg/rtx.py" --out "$out"
python3 -B "$pkg/evaluate.py" "$out"
python3 -B "$pkg/forecast.py" "$out/gpt-oss.json"
sha256sum "$out/comparison.md" "$out/gpt-oss.json"
git status --short --branch
```

## 交付

核对 Host、模型请求、SSE、线程隔离和输出完整性。逐组给出手动和自动各自的准时数、偏差、要改的数字、无法解析数、输入成本。说明两个世界里手动指令是否随经历改变，自动模式是否错误重复补偿。无历史不能区分两台设备。不要用自动模式成功证明学会了，不能把预测程序的事后建议当成模型成绩。每格仅一次，避免宣称模型优劣或长期成长。

向机主回报本机完整 Commit、运行目录、CPU 计数、实机实际完成数、异常和结论。成功时交付 comparison.md、gpt-oss.json 及其 SHA-256 给机主带回 N1X。保留其余原始记录在本地，勿上传。遇失败保留可核查的最后一轮及具体原因，将未观测部分标为 UNKNOWN。到此停步。
