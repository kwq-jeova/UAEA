# 已被取代的旧交接 runbook（仅作历史）

自 2026-12-17 起，N1X ↔ 5090D 双机交接改用纯文本目录 [`research/sky/`](../../../research/sky/README.md)：入口为 `handoff/STATUS.md`、`handoff/TO_N1X.md`、`handoff/TO_5090D.md`，实验位于 `experiments/v5-attribution/`、`experiments/v6-feedback/`。

本目录以下文件保留原位，仅用于历史复现，不再作为新任务入口：

- `PROMPT_5090D.md`、`START_5090D.md`、`RUN_ALL_5090D.sh`、`suite/`
- `verification_cost/PROMPT_5090D.md`、`verification_cost/expiry/PROMPT_5090D.md`、`verification_cost/reopening/PROMPT_5090D.md`
- `handoff_20261216/`（见其中 `ARCHIVED.md`）

不要移动或修改上述文件。它们被 `SHA256SUMS`、`SUITE.sha256` 及各子目录清单逐字节锁定，`RUN_ALL_5090D.sh cpu|audit` 仍依赖 `suite/`。`research/sky/` 的驱动继续把本目录的 `experiment.py`、`receipt.py`、`rtx.py`、`stage.py` 及 `feedback_v4/`、`continuity_v3/` 作为共享执行库。

原 `docs/research/checkpoints/sky-*.zip` 四个交接包已移出 Git 工作树，存放于仓外 `/home/wqkan_wsl/uaea-n1x/archive/sky-legacy-bundles-20261216/`（附 `SHA256SUMS` 与 `MOVE_MANIFEST.json`），并仍保留在 Git 历史中。

本文件不在任何清单中，新增它不影响 `sha256sum -c`。研究评级不变：`Gate 2 = FAIL`、`M3: PARTIAL`、`M4: UNKNOWN`、`M5: UNKNOWN`，正式 `M5 = 0/8`。
