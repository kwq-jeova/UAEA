# V4 环境实测与自身行动的分离实验

从 V3 的重复提前 3 秒现象出发。本包探查外部历史如何影响长期行动，不改变正式 Runtime，不把重复行为当作参数学习。设计、已知边界见 PROTOCOL.md，结论见 RESULTS.md，逐场误差见 timeline.svg。

## 解压后的离线检查

在压缩包根目录运行（Python 3.12 标准库）。若从完整仓库运行，仅跳过压缩包清单校验。

    sha256sum --quiet -c MANIFEST.sha256
    d=scripts/research/sky_transfer/feedback_v4
    python3 -B "$d/test_v4.py"
    python3 -B "$d/analysis_v4.py" "$d/rtx-card.json"

按固定计划逐条用之前的模型原答、按键和模拟设备结果重新生成模型材料，核对 399 个输入摘要、唯一身份、参数一致性并重新评分。summary.json 是同一统计，timeline.svg 是主路径图。用 timeline.py 输入卡路径、全新 SVG 路径可重绘。离线检查不等于重新验证上游原始传输。卡片仅包含合成任务答案、耗时、模型、统计及去标识摘要；完整 SSE、Host 和服务日志留在运行机器。

## 给 N1X 上的实验执行者

仅在机主授权、本地完整且干净的 UAEA 仓库内运行。离线 ZIP 不是安装包。先检查上游同步状态、Phase-1 子模块和已完成批次。若已有本批完整结果仅 audit。保持原有 Bolt 74B、Daily 0.177.0、Path B1 64K、8GiB KV、温控 Guard。确认本机有足够的受管运行时间、空间和健康监控来完成 399 次独立交付。若没有正在运行的合规服务，在原机按现有流程从另一终端启动 bash scripts/research/daily/bolt-64k-b1-launch/start.sh，使用唯一健康的服务，不改温控、超时或服务策略。条件不满足就报告阻断，不换后端、强停或绕过 Guard。

    d=scripts/research/sky_transfer/feedback_v4
    out="$HOME/sky-results/bolt-feedback-v4-$(date -u +%Y%m%dT%H%M%SZ)"
    python3 -B "$d/test_v4.py"
    python3 -B "$d/run.py" run "$out" bolt
    python3 -B "$d/run.py" audit "$out" bolt
    python3 -B "$d/analysis_v4.py" "$out/card.json"

只在上一条成功时继续。每一场由 Bolt 自己的真实输出推进；不要复制 GPT-OSS 历史或将结果卡作为提示。失败时保留现场，不重采错题或将截断的批次计入完整结果。回传 card.json 和机器版本、Guard 核验摘要；禁止上传原始流或凭据。按相同任务分布比较信息效用，不假定历史相同。本轮 N1X 入口只做软件检查，不能代替 Bolt 真机验证。

## 5090D

原批次无需重跑。原机干净 checkout 使用同版脚本执行 python3 -B "$d/run.py" audit "$HOME/sky-results/feedback-v4-20261216" rtx。独立复现实验应有新目录、空闲 5090D、原有 32K 离线 Harmony 与完整安装，使用 run 替代 audit，交由原 H3 启停服务。后续更改研究包以外的运行代码会触发固定基准检查。

## 统计约定

analysis_v4.py 输出每个阶段、每个世界全程和末段的可配对统计。gain 正数表示箭头右侧比左侧减少的每路绝对误差秒数，better/worse/equal 是逐场三路总误差的方向计数，fix/break 则要求三路完全正确状态发生变化。shadows 中 mask_self->both 表示在实测可见时加回自身列；mask_sensor->both 表示在自身可见时加回实测列。conflicts 只作路径内部描述，按单个通道统计；own/env 是输出数值匹配，不是读心或因果归因。focus_fixed 是共同物理窗口；focus_after_observation 只对有实测的路径有定义。共同首场不重复纳入任何一组。
