# Gemini 回环研究入口

首版只处理独立的非敏感样本。Harness 0.170、现有 Provider Bridge 和 Host 负责工具执行。本入口仅将实际开放的 `read_section` 与 `goal_hypothesis` 转为原生 Gemini 工具。真实运行会把当轮用户输入、投影、历史和工具回执发送给 Google。模型固定为 `gemini-3.8-flash`。

## 零费用验收

在 UAEA 仓库根目录执行：

```bash
PYTHONPATH=.:scripts:runtime/phase1-runtime python3 -B -m unittest discover -v -s tests -p test_gemini_responses_gateway.py
```

测试使用临时目录、模拟 Google SSE 和本机真实 Harness。可用 `UAEA_HARNESS_BIN` 指定已安装的 0.170 二进制。缺少该二进制时，真实 Harness 用例显示跳过。默认 Daily 命令仍走本地入口，`--provider gemini` 必须置于首位。

## 密钥配置

在 WSL 执行以下命令，再在本机编辑文件。已有配置会保留。

```bash
cd ~/uaea-n1x/UAEA
mkdir -p ~/.config/uaea
test -e ~/.config/uaea/gemini.env || install -m 600 scripts/research/gemini_gateway/gemini.env.example ~/.config/uaea/gemini.env
chmod 600 ~/.config/uaea/gemini.env
nano ~/.config/uaea/gemini.env
```

网关子进程从该文件读取 Key，使用 HTTPS 请求头传给固定 Google 主机。代理可在同一模板中按需配置。仅支持文本，日期和预算周期使用 UTC。

## 付费冒烟（单独授权后）

```bash
bash scripts/research/daily/start_runtime.sh --provider gemini --paid-smoke \
  --session first-smoke --harness-bin /完整路径/到/0.170/bin/codex
```

首版为新建会话。独立运行根为 `~/.local/share/uaea/gemini-gateway/`。跨后端恢复、导入本地检查点和复用已有会话目录均拒绝。运行目录含 Host/Native 事件、HTTP 与 SSE、签名 Part 索引、Goal Journal、`deliveries.jsonl` 和 `smoke-result.json`。模拟使用系统临时目录下的独立根。当前真实 Harness 的自定义 Provider 通过 `/v1/responses` 进行手动压缩；`/v1/responses/compact` 的独立 HTTP 回归另计。

冒烟使用固定批次身份。从 Host 读取随机样本编号，第二次请求应据此交付。最多向 Google 发出两次请求，输出上限每次 512 tokens；两次发包前最坏预估之和上限 $0.05。Harness 和上游客户端均关闭自动重试。若首次直接作答，程序记录实际交付并结束。源码中的简短研究助手说明仅用于这一独立入口，保留实际 Host 投影和工具定义。

研究根中的 `billing.sqlite` 为所有付费会话共用账本。发包前持久预留，输入按原生序列化字节数加余量预估，输出按上限全额预留。最终用量完整时，未缓存输入、缓存输入及输出含思考分别结算；流断、取消、缺少或矛盾的用量保留预留。进程被杀后未结预留仍全额计入。$38 熔断默认统计滚动 31 天的已结算费用，或使用显式配置的权益周期；两种模式均计入所有仍未结的预留。批次计数跨进程、跨会话名有效。请保留账本，删除它会丢失本地限额历史。该账本覆盖经此入口的消费，Google 最终账单及其他客户端用量需单独核对。

锁定的是截至 2026-12-31 的标准文本价格，每百万 token 的未缓存输入、缓存输入、输出含思考分别为 $0.75、$0.075、$3.75。价格到期暂停付费发包，等待复核。[Google 官方定价](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.8-flash)
