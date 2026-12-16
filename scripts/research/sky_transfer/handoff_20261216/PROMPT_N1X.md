# 给 N1X Coder：2026-12-16 5090D 全日研究交接

请先完整阅读本文件。机主明确委托执行后，在 N1X 本机使用已验证的 Bolt 74B 真实 GPU 推理，接续 5090D 全日研究；不把本文直接发给被测模型。禁止改题、看答案选题、以程序策略替代推理、重采错题、跨模型混用历史、关闭 Guard、上传原始流或私有配置。不要将 5090D 结论作为 Bolt 上下文。离线检查不计 GPU 成绩。

## 先核清范围

5090D 当日 9 个模型服务批次合计 5842 次 HTTP 200，详细日志指纹见包根 inventory.json。不是 5842 轮 Daily，也不是全部需要 Bolt 重跑。

|项目|5090D 真实请求|N1X 任务|
|---|---:|---|
|原天文馆 V1|51|已有 Bolt 封存，复用，不重复。archive/paired51.zip 为纠正逐轮历史后的权威对照，41 格附加上下文相同，10 格按各自历史分叉。|
|V1 自己草稿补测|2|仅因 GPT-OSS 自己的 r07 草稿与冻结 Bolt 不同。Bolt 原题已是自己的草稿，不虚增两轮。|
|Goal v3 合成 Phase A|8|独立 4 轮主请求和 4 次 sidecar，非正式 R1/R2/R5。见 archive/planetarium.zip 内 goal/、phase_a_analog.py。只核对已有原机档案，缺失则报缺，不拿 5090D 入口替代。|
|额外盲排及试演|270|140 条历史、130 条同题试演，见 extension/。需要新跑。|
|逐夜受限选择|4704|50 条完整 90/96 夜、每场景首种子，14784 个动作选择。独立直连 vLLM 实验，不是 Daily。见下方兼容限制。|
|V2 经验表示和用法|96|8 块 × 3 模式 × 4 材料。|
|V3 连续经历主组|264|三组各 32 场，分支共享前缀不重复计分。|
|V3 追加检查点|48|必须用 Bolt 自己的 V3 结果，冻结前缀，不回灌。|
|V4 反馈与自身行动|399|375 次主路径加 24 次同前缀遮蔽。优先运行。|

可直接对照的新增 Daily 共 1077 次（V4、V3 主及追加、V2、270）。逐组完成并复核，不要求一次服务跑完所有组。除上表外，archive/planetarium.zip 收录 CPU 复算、负面反例及 Goal 组合测试 119 项（104 通过、10 失败、5 报错）。CPU 不记模型分。旧包中的启动建议不覆盖此文件。

## 准备

1. 在完整 UAEA 仓库确认分支、上游、工作树与远端，只有干净且可快进的 main 才同步；不覆盖本机修改。取得 docs/research/checkpoints/sky-all-5090d-20261216.zip，解压到全新目录，不覆盖仓库。将 PACK 设为含 MANIFEST.sha256 的解压绝对路径。在该目录执行 sha256sum --quiet -c MANIFEST.sha256。先检查既往批次、模型卡和未完成现场；已有完整同批只 audit，部分完成时保留并报告，不重新生成。
2. **必须区分驱动目录和执行根。** 原 rtx.check_baseline 要求 e5f1f4e 后仅 sky_transfer 内变化。最新 main 还含交付 ZIP，不能直接用它作执行根。5090D 实际使用干净基准 e6896c53592fc54ac6bebba6b69ec18857e6dbd5。请复用或从本机可信仓库独立克隆到全新 WSL 目录并独立检出该提交；不要切换原工作区。按原方式初始化 runtime/phase1-runtime，核验 1f311291df027baceca40779643e5107b9eb6fb3。不要修改源码、基准函数或清单。只在基准根下运行，脚本通过 PACK 的绝对路径引用。ZIP 不是完整运行仓库。
3. 确认基准目录的 Daily 本机配置、原有 B1 私有配置和模型位置有效，使用原机已验证的独立配置引用，不展示或提交私有内容。不具备依赖则报告。要求 WSL ARM64、Python 3.12、nemotron-bolt-n1x、Harness 0.177.0、64K B1 8 GiB KV、Plan A、原温控 Guard。不要使用 5090D launcher 或改变设备参数。先做离线检查：

    set -euo pipefail
    umask 077
    : "${PACK:?set PACK to the extracted folder}"
    d="$PACK/scripts/research/sky_transfer"
    test "$(git rev-parse HEAD)" = e6896c53592fc54ac6bebba6b69ec18857e6dbd5
    test "$(git -C runtime/phase1-runtime rev-parse HEAD)" = 1f311291df027baceca40779643e5107b9eb6fb3
    python3 -B "$d/feedback_v4/test_v4.py"
    python3 -B "$d/continuity_v3/test_growth.py"
    python3 -B "$d/transfer_v2/test_transfer_v2.py"
    python3 -B "$d/handoff_20261216/bolt270.py" check "$PACK/extension" "$HOME/sky-results/bolt270-check"
    bash scripts/research/daily/bolt-64k-b1-launch/start.sh --check

4. 使用唯一健康的 B1 Guard 受管服务。若已有服务则不重启；若已获机主授权且没有服务，在单独终端从基准根按原机流程运行 bash scripts/research/daily/bolt-64k-b1-launch/start.sh。先确认空间、温控和运行时限可覆盖当前完整组。当前无自动断点续跑，时限不足则报告，不改保护策略。不要停止他人正在使用的服务。

## 分批执行

以下仅针对未运行的新批次。用同一 Bash 终端，逐组确认上一批回执及 Guard 健康再运行下一批；任一异常立即停止并保留现场。已有批次的 audit 使用其原路径和原 checkout。主卡之外禁止向外发送原始流。

    prefix="$HOME/sky-results/bolt-day-$(date -u +%Y%m%dT%H%M%SZ)"
    v4="$prefix-v4"
    python3 -B "$d/feedback_v4/run.py" run "$v4" bolt
    python3 -B "$d/feedback_v4/run.py" audit "$v4" bolt
    python3 -B "$d/feedback_v4/analysis_v4.py" "$v4/card.json"
    python3 -B "$d/feedback_v4/timeline.py" "$v4/card.json" "$v4/timeline.svg"

    v3="$prefix-v3"
    python3 -B "$d/continuity_v3/bolt.py" run "$v3"
    python3 -B "$d/continuity_v3/bolt.py" audit "$v3"
    python3 -B "$d/continuity_v3/analyze_growth.py" "$v3/card.json"
    python3 -B "$d/continuity_v3/adaptation.py" "$v3/card.json"

    python3 -B "$d/continuity_v3/bolt.py" run "$v3-checks" "$v3/card.json"
    python3 -B "$d/continuity_v3/bolt.py" audit "$v3-checks" "$v3/card.json"
    python3 -B "$d/continuity_v3/checkpoints.py" report "$v3/card.json" "$v3-checks/card.json"

    v2="$prefix-v2"
    python3 -B "$d/transfer_v2/run_bolt.py" run "$v2"
    python3 -B "$d/transfer_v2/run_bolt.py" audit "$v2"
    python3 -B "$d/transfer_v2/analyze.py" "$d/transfer_v2/rtx-card.json" "$v2/card.json"

    extra="$prefix-270"
    python3 -B "$d/handoff_20261216/bolt270.py" run "$PACK/extension" "$extra"
    python3 -B "$d/handoff_20261216/bolt270.py" audit "$PACK/extension" "$extra"

## 非等价组和报告

逐夜组在 extension/nights.py、nights/ 中。不要在 Bolt 直接运行原程序：它锁定 GPT-OSS Harmony、token ID、端口和 5090D 进程管理。先评估 Bolt 原生模板、A–E 单 token、受限解码、logprobs、逐夜可见反馈、额度、计分区间及 Guard 能否等价。未经确认不运行、不把不同协议合并。明确报告是否需要独立适配，不因此阻断前述 Daily 组。不要运行 extension/verify_package.py 作为总包校验，原扩展包已拆分，统一用顶层清单。

逐组报告模型版本、实际请求、独立线程、HTTP/SSE、Guard 回执、拒收及缺失、设备差异和反例。V4 看各阶段每路误差、冲突与遮蔽；V3 看适应和恢复、范围中点；V2 看经验误用；270 题按 label 配对，镜像单列，正确排程和正确无解分开。不要混合版本得出综合正确率。只打包脱敏卡片、统计、图、结论和 SHA256，保留本机原始证据。完成交接后停止，不修改正式 Runtime，不自动发布或启动下一阶段。
