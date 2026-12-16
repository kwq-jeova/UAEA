请在已有 UAEA 的 WSL 仓库根做以下独立 CPU 复核。无需模型、密钥、GPU 或本地历史，不要启停服务。使用 Python 3.10+，结果写入新临时目录。不会改变上层 sky_transfer 的跨模型实机题。

    set -eu
    cd scripts/research/sky_transfer/verification_cost
    sha256sum -c SHA256SUMS
    python3 -B -m unittest discover -v
    out=$(mktemp -d)
    python3 -B run.py "$out/main"
    python3 -B scarcity.py "$out/scarce"
    cmp main-results.json "$out/main/summary.json"
    cmp scarce-results.json "$out/scarce/summary.json"
    echo "$out"

请回报 Git HEAD、Python 版本、测试数、两份比较结果，解释稳定组新增错播与新增成功交付的取舍。检查 trace.csv 中同一晚的概率是否只来自以往回执。差异保留原件，不要重写期望结果。此处验证两地程序能否复算相同决定，不能宣称 5090D 上的模型已经学会权衡。
