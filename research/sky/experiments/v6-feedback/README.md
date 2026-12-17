# V6 · 免费回执何时到，值得提前查吗？

[冻结设计](design.md) · [题目](plan.json) · [N1X 结果](n1x/README.md) · [复测入口](../../handoff/TO_5090D.md)

与 V5 分开。模拟印刷四批，检查一次即可知道固定偏差。每台设备 4 种条件。只给题目和上次记录，模型没有看到评分或其他回答。按题目给定概率枚举两个状态，最小化未来四批的期望总费用。未收到回执前用同一个已知最优固定动作继续，收到后可无损调整。独立枚举所有尚未反馈的后续动作序列，确认确实是相同下界。额外费用不含模型计算成本。

从同步后的 main 仓库根复算，无需 GPU。脚本复核脱敏成绩单和打分；逐字节 HTTP/SSE 复验需要原机原件。n1x/local-prereg.txt 是开跑前的本机登记，含两份仅用于原机的运行包装代码哈希。replicate.py 是交接时新增的 5090D 驱动。

```bash
set -euo pipefail
D="$PWD/research/sky/experiments/v6-feedback"
(cd "$D" && sha256sum -c SHA256SUMS)
python3 -B "$D/experiment_v6.py" | cmp - "$D/plan.json"
python3 -B "$D/signal.py" | diff - "$D/signal.txt"
python3 -B "$D/check_partial.py"
```
