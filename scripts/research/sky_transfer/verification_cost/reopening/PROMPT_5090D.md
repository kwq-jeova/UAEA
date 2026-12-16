# 5090D AGI · 含重新开工实验的总入口

请在本机 UAEA 仓库根核对分支、上游和工作树。仅干净的 main 跟踪 origin/main 且可快进时用本机 Git 凭据 git pull --ff-only。遇冲突或本机改动先报告，不覆盖。不要提交、推送、接触真人会话、启停 N1X 服务或改实验参数。

在 WSL、Python 3.10+ 运行下面两套 CPU 复现，保留输出目录。预期 26+6+6+7 项和六份结果比较通过。任一失败保留现场、报告差异，不覆盖期望。

    set -euo pipefail
    git status --short --branch
    git rev-parse HEAD
    pkg=scripts/research/sky_transfer
    PYTHONPATH="$pkg" python3 -B -c 'from rtx import check_baseline; from experiment import HEAD; check_baseline(HEAD)'
    bash "$pkg/verification_cost/expiry/verify.sh"
    bash "$pkg/verification_cost/reopening/verify.sh"

之后仅在机主已授权本机 GPU 时按 scripts/research/sky_transfer/PROMPT_5090D.md 的冻结指令执行一次 12 题跨模型试验。若已有批次先复核，勿重复加载或为分数补跑；缺少前提就报告。不要把 CPU 新策略注入模型。回报 Git SHA、CPU 复现、reopening.html、实机请求和原件路径、comparison.md 与 gpt-oss.json、退出状态。分别报告程序复算与真正模型表现。
