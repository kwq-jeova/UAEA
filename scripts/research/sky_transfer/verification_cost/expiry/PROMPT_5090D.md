# 5090D AGI · 三套实验的总入口

请在 5090D 的 WSL 上找到 UAEA 仓库。先核对 main、上游、工作树及本地未推送提交。仅在干净且跟踪 origin/main 可快进时使用本机 Git 凭据执行 git pull --ff-only。存在冲突或本机变更就保留现场并报告。不要改代码、提交或推送。仓库根执行下面的 CPU 步骤，Python 3.10+。不接触真人会话和 N1X 服务。

    set -euo pipefail
    git status --short --branch
    git rev-parse HEAD
    pkg=scripts/research/sky_transfer
    PYTHONPATH="$pkg" python3 -B -c 'from rtx import check_baseline; from experiment import HEAD; check_baseline(HEAD)'
    bash "$pkg/verification_cost/expiry/verify.sh"

预期三组测试 26、6、6 项，以及检查成本、限额、经验失效和新种子混合预测的四份结果逐字节一致。回报临时目录，保留失败，不改期望。若历史版本已在本机跑过模型，优先从上层指令复核原有完整批次，避免重复加载。

CPU 通过后，按仓库 scripts/research/sky_transfer/PROMPT_5090D.md 中原冻结方案执行唯一的 12 题跨模型研究。只有机主已授权本机 GPU 才可加载模型。资源或前置条件不满足则停止并说明。不要把下面两套仅 CPU 的方案接进这批模型请求。已有部分样本也保留，不为改善成绩重跑。回报版本、CPU 复现、实机请求与交付、负例、服务收尾，以及 comparison.md 和 gpt-oss.json 的路径。明确区分跨模型行为和程序复算。
