# V5 · 同一实测，换旧操作和署名

[设计](design.md) · [N1X 报告](n1x/报告.md) · [逐条数据](n1x/bolt.json) · [5090D 任务](../../handoff/TO_5090D.md)。用浏览器打开 n1x/index.html 查看交互表。复算 V4 归因和 V3/V4 学习规则时，在同步后的仓库根目录运行以下命令。无需模型或解压。

```bash
set -euo pipefail
D="$PWD/research/sky/experiments/v5-attribution"
(cd "$D" && sha256sum -c SHA256SUMS)
T=$(mktemp -d)
python3 -B "$D/recheck/attribution.py" "$T" | diff - "$D/recheck/attribution.json"
python3 -B "$D/recheck/matched.py" "$T" | diff - "$D/recheck/matched.txt"
python3 -B "$D/recheck/replay_rules.py" "$T" | diff - "$D/recheck/rules.txt"
cmp "$T/rules.json" "$D/recheck/rules.json"
python3 -B "$D/recheck/learn.py" | diff - "$D/recheck/learn.txt"
python3 -B "$D/compare.py" "$D/n1x/bolt.json" | diff - "$D/n1x/comparison.txt"
```

历史复算使用 aebd4e9 对应的 sky_transfer 代码与卡片。临时 conflicts.json 各列为世界、场、通道、旧动作、最近实测、两列组动作、无两列组动作、仅实测组动作、冲突类型。训练、合成压力测试及单步反事实均不计 GPU 样本。实机复测另用 e6896c5，见交接说明。
