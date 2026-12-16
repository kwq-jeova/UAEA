# UAEA · 换掉模型，彩排经验还能用吗？

独立包。只带虚拟天文馆两次彩排的题目、Bolt 指令和模拟观众时点。无真人历史、私有环境或模型文件。目标仓库版本 e5f1f4e155bd2c8fef853fcf94757203601a51ae。每题独立 rehearsal，不恢复旧线程。从 UAEA 仓库根使用 scripts/research/sky_transfer。允许基准之后仅改变实验包目录的提交。完整操作见 [5090D AGI 执行指令](PROMPT_5090D.md)。

## 零 GPU 检查

    cd scripts/research/sky_transfer
    sha256sum -c SHA256SUMS
    python3 -B -m unittest discover -v

## 5090D 实机，仅在该机器的 WSL 中运行

原机 5090D Daily 必须可用。复用其 Python 环境、Harmony 词表、codex-cli 0.177.0 和本机 gpt-oss-20b。退出已运行的 5090D 会话后，在对应 UAEA 仓库根执行。此命令将实际加载 5090D 本地模型，正常收尾后由 H3 停服务。不会启动 Bolt。

    out="$HOME/sky-results/$(date -u +%Y%m%dT%H%M%SZ)"
    python3 -B "scripts/research/sky_transfer/rtx.py" --out "$out"

路径必须是全新目录。脚本拒绝错误基线、有已跟踪改动的工作树、已有结果目录、仓库内部和 real-user 路径。禁止用已有会话续跑。缺失、错误或不完整的请求保留现场，不能算行为失败或通过。estimator 只接触过去，不读取当前目标。答错不重试。复核已完成批次不启动模型：

    python3 -B "scripts/research/sky_transfer/evaluate.py" "$out"

## 如何判断

12 题，各格一次。相同目标，两个世界，手动与自动，各给无历史、完整彩排、从同一回执计算的三路实测差三种材料。世界 0 为真实模型历史加模拟器响应，世界 1 只改模拟器产生的实测数，属于合成反事实。无历史的两个世界输入相同，不能要求模型猜对设备。自动时不应重复补偿。主要结果按组看两道手动和两道自动能否同时三路准时。另记未解析、待改数、误差与输入消耗。保留原始流，不跨设备拼接统计。模型与服务栈共同变化，比较各机器内部材料的效果，不能单独归因于模型。

delta 是脚本基于同一已知设备两条可观察回执作差，要求两次一致。当前问题没有包含正确按键答案。经验作为额外 developer 片段提供。不是正式 Goal v3 存储或模型自主提炼，不测试真实用户偏好。Harmony 目前为合成协议回归，若实机协议差异导致拒收，应检查原始证据后再定性。

完成后结果目录中 comparison.md 的两列分别为 Bolt 和 GPT-OSS。gpt-oss.json 仅含派发方案指纹、模型、指令数字、请求摘要、输入量与组分数，可用于两地传递。其余原始资料在结果目录保留。bolt.json 取自 N1X 同一方案的模型运行，供结果核对，未送入模型。世界编号、组名、参考答案也不注入模型。测试不会接入正式用户会话。不要用 CPU mock 成绩代替实机交付。

## 事后 CPU 诊断

    python3 -B forecast.py bolt.json
    python3 -B forecast.py "$out/gpt-oss.json"

仅凭传入的设备模式、目标、指令和过往观测推算效果。经验缺失或冲突时 abstain (unknown)。这一步模拟执行前核查，只输出诊断和可选草案，不替用户派发。限定假设是各世界中同一手动设备各通道延时固定，自动时已完全补偿。模式与目标由程序从实验设计提供，非自然语言抽取。只作事后探索，不计入模型成绩。
