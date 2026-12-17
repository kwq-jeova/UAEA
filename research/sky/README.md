# 天文馆双机交接

先看 [进度](handoff/STATUS.md)，再看本机任务 [5090D](handoff/TO_5090D.md) 或 [N1X](handoff/TO_N1X.md)。在干净 main 上用 git pull --ff-only 同步。交接目录和模型执行树分开，避免改动运行基线。

- [V5 旧动作、署名和中点](experiments/v5-attribution/) 有题目、驱动、逐条成绩和离线复算。共享执行链仍用 [sky_transfer](../../scripts/research/sky_transfer/)，不复制运行环境。
- 每轮一个 experiments/<编号-主题>/。开跑前冻结题目、脚本、计分和顺序。首发 SHA256SUMS 只覆盖当时文件。对端的成绩放独立子目录，附独立校验清单，禁止重写旧轮成绩。旧包只留作历史。
- 发起方写给对方的 TO 文件及本机进度，保留失败、未完成与零增益。仅提交文本、脱敏卡片和必要代码。原始 HTTP/SSE、Native、会话、凭据、机器配置、缓存和输出目录留在原机。先检查 git diff --cached，再按授权推送。
- [V6 印刷排班](experiments/v6-feedback/) 测免费回执对付费核实的影响，含部分交付记录与 CPU 敏感性分析。
