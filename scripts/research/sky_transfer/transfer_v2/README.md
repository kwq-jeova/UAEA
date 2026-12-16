# 天文馆 V2：从历史回执到新行动

**研究问题**：在同样的新任务和旧观测下，把观测整理成结构化差值，和单独说明如何应用差值，分别能否帮助模型？这些材料是否会导致在自动模式下仍重复补偿？动机来自 V1 的便笺失真与迁移失败。不是 V1 复跑，也不测试长期记忆。

## 已冻结设计

固定种子 716120。8 个独立场景块，每块有两台设备、各两条模拟旧回执及一个新目标。各路稳定延迟在 1 至 6 秒，两台对应各路均不同。新时刻与彩排时刻不重合。上场设备在块间平衡。每块各测同台手动、换台手动、同台自动，交叉四种材料：

|材料|历史|通用用法|
|---|---|---|
|raw|原始按键与实测|无|
|delta|两条一致回执求差|无|
|raw_rule|原始按键与实测|有|
|delta_rule|两条一致回执求差|有|

共 96 个独立 Daily rehearsal，固定乱序，各一次。只送 message 和 context，不暴露本场答案；所有 arm 的历史都包括两台设备。换台测试的是适用对象选择，而非推断从未见过的设备。规则包含通用逆运算及自动模式不扣减，不含代算的本场指令。差值同时改变了信息形式与长度，不是纯 token 等量对照。模型只作答；程序模拟执行、评分，不能补答。以三路全部正确为准。非格式答案单列仍计入分母。照抄目标、减错设备、自动又减等只是可观察输出相等关系，不证明内部原因。

只比较同一块同一模式下的成对变化；8 块不支持总体能力排名。V1 Bolt 不得代替 V2 实测。用于研究的整理不写入正式 Runtime，也不产生执行权限。

## 离线复核

在 UAEA 仓库根，或校验包解压根执行（Python 3.12）：

    d=scripts/research/sky_transfer/transfer_v2
    python3 -B "$d/test_transfer_v2.py"
    python3 -B "$d/analyze.py" "$d/rtx-card.json"

离线复核检查计划、输入标识、线程唯一性并重算原答成绩，不能代替本机原始 HTTP/SSE 审计。详情见 RESULTS.md。

## 给 N1X 的执行指令

仅在 N1X 机主授权且有原始完整 UAEA 仓库的环境运行。不要在离线包直接启动服务。先同步本实验提交，确认干净工作区、原 Phase-1 子模块、Daily 0.177.0、Bolt 74B B1 64K 与 8 GiB KV、温控 Guard、私有路径已由原机配置。检查是否已有本批结果；已有则只 audit。原机尚无服务时按原流程在独立终端启动 bash scripts/research/daily/bolt-64k-b1-launch/start.sh。仅使用唯一健康的受管服务，不主动停用他人服务。预留 96 轮时间；触发 Guard 时停止、保留现场，不能放宽门禁或只重跑错题。

    d=scripts/research/sky_transfer/transfer_v2
    out="$HOME/sky-results/bolt-v2-$(date -u +%Y%m%dT%H%M%SZ)"
    python3 -B "$d/test_transfer_v2.py"
    python3 -B "$d/run_bolt.py" run "$out"
    python3 -B "$d/run_bolt.py" audit "$out"
    python3 -B "$d/analyze.py" "$d/rtx-card.json" "$out/card.json"

逐条核查服务身份、HTTP、原始上下游 SSE、Host、Guard 和交付，异常不计模型失败。保留原始记录在本机；仅带回 card.json 和版本/Guard 摘要。不要上传原始流和配置。N1X 入口在 5090D 仅做静态检查，不声称已通过真机验证。

5090D 已运行。原机在当时 checkout 使用 run5090.py audit 原目录；新机仅在独立复现实验授权后以 run5090.py run 全新目录启动，脚本管理本地 GPU 服务。两端都不修改正式 Daily。
