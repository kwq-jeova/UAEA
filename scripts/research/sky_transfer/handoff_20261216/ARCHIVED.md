# 交接包已归档

`PROMPT_N1X.md` 第 1 步要求的 `docs/research/checkpoints/sky-all-5090d-20261216.zip`（2,532,755 B，SHA-256 `fb33b165d9b03e6092afe2fc156b4eee4c56fc51d2c43e53906fe00ca4ae7fc5`）已于 2026-12-17 移出 Git 工作树。取回方式任选其一：

- 仓外副本：`/home/wqkan_wsl/uaea-n1x/archive/sky-legacy-bundles-20261216/sky-all-5090d-20261216.zip`，用同目录 `SHA256SUMS` 校验，来源记录见 `MOVE_MANIFEST.json`。
- Git 历史：`git show aebd4e9:docs/research/checkpoints/sky-all-5090d-20261216.zip > sky-all-5090d-20261216.zip`（blob `4c7139c6b238583b1e07203cd0c34f69ed9a43bf`）。

取回后仍按 `PROMPT_N1X.md` 解压到全新目录，设置 `PACK`，执行 `sha256sum --quiet -c MANIFEST.sha256`，其余步骤不变。`bolt270.py` 所需的 `extension/daily/plan.json` 只在该包内。

据 [`research/sky/handoff/TO_N1X.md`](../../../../research/sky/handoff/TO_N1X.md)，`PROMPT_N1X.md` 的 1077 条 Bolt 复刻尚未完成，不得与新实验混报。新任务以 [`research/sky/`](../../../../research/sky/README.md) 为准。本文件不在任何清单中。
