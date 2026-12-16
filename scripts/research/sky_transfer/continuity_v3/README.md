# V3：连续经历、变化与恢复

从仓库根运行。V3 是独立研究驱动，不改变 Daily、Guard、模型、Web、执行权限或正式认知状态。研究设计见 PROTOCOL.md，5090D 结果见 RESULTS.md 和 trend.svg。脚本仅在虚拟天文馆中计分；真实模型每场只输出三个数字，无工具。旧题数据不作为本批输入。

## 离线复算

在 UAEA 根或解压后的目录根（Python 3.12 标准库）：

    d=scripts/research/sky_transfer/continuity_v3
    python3 -B "$d/test_growth.py"
    python3 -B "$d/analyze_growth.py" "$d/rtx-series.json"
    python3 -B "$d/adaptation.py" "$d/rtx-series.json"
    python3 -B "$d/checkpoints.py" report "$d/rtx-series.json" "$d/rtx-checkpoints.json"

卡片包含每次模型原答和去标识回执。离线从空白历史逐场重放、核验输入和成绩，不等于上游 HTTP、SSE 和 Host 的实机复核。可用 trend.py 输入卡片和全新 SVG 文件路径绘制趋势。线条为尾随四场三路平均绝对误差；点的横坐标是窗口最后一场，窗口会跨越阶段，不能据此读出突变当场的误差。

## 追加探索（不是预先指定的主指标）

第一组出现重复减 3 秒后增加。每组第 8 场取共享前缀，第 16、24、32 场取 shift 已真实发生的轨迹；共 12 个检查点，各自冻结行动前可见信息。重新独立请求四格：（范围 0–6 或 0–8）×（原始历史或追加最近可见的一次实测减按键）。两种范围均覆盖所有物理真值，但会改变先验；不提供当前解。无回执可用就停止，不填造历史。每格只作答一次，不将其回灌到主实验。原题重测可估计单次波动。此前的轨迹只用于生成已经发生的前缀，不以未来正确率选择样本。改变范围可能改变合理的不确定性决策，不能把所有中点答案都判作推理缺陷。

## 给 N1X 的执行说明

先确保同一提交的完整 UAEA、原 Phase-1、Daily、Harness 0.177.0、原 Bolt B1 64K 与 8 GiB KV 以及监控就绪。不可用离线包替代仓库运行 GPU。授权后在单独终端按原机流程运行 bash scripts/research/daily/bolt-64k-b1-launch/start.sh，已有唯一健康服务则直接使用。检查 Guard 和时间余量能否覆盖完整批次，不调整温控、超时和服务权限。没有足够运行时间就报告，不将不完整轨迹混入完整结果。先确认本机没有同批有效结果；已有则仅 audit。不要用 5090D 的模型答案生成 Bolt 经历。

    d=scripts/research/sky_transfer/continuity_v3
    out="$HOME/sky-results/bolt-growth-$(date -u +%Y%m%dT%H%M%SZ)"
    python3 -B "$d/test_growth.py"
    python3 -B "$d/bolt.py" run "$out"
    python3 -B "$d/bolt.py" audit "$out"
    python3 -B "$d/analyze_growth.py" "$out/card.json"
    python3 -B "$d/adaptation.py" "$out/card.json"

仅在主批次完整且原机 Guard 状态允许时继续独立追加组：

    python3 -B "$d/bolt.py" run "$out-checks" "$out/card.json"
    python3 -B "$d/bolt.py" audit "$out-checks" "$out/card.json"
    python3 -B "$d/checkpoints.py" report "$out/card.json" "$out-checks/card.json"

保留两个 card.json、提交号和服务核验摘要。原始流只在本机保留。不同机器按相同隐藏世界和目标对照，不假定模型看到相同历史。N1X 脚本在 5090D 只做静态验证，未执行 Bolt。

## 5090D 复核

原机在原干净 checkout 用 live.py audit 主批次目录，以及 checkpoints.py audit 主卡路径 追加批次目录。新独立实验需新目录、空闲设备、原有完整安装和本机授权，run 替代 audit。仅当主批次完整才做追加试验。两次服务由原有 H3 入口管理，失败保留现场，不用重试填补原始试验。
