# UAEA PowerShell 启动器

本机已安装。打开 Windows PowerShell，运行 `uaea`。直接读取状态可以运行 `uaea list`、`uaea status` 或 `uaea storage`。中文输入沿用 Daily 的终端。

## 安装或更新

**RTX 5090 D v2（交互 REPL 与 Daily 研究入口）**：在本机 Windows
PowerShell 5.1、已配置好模型的仓库根目录注册一次：

```powershell
$src = (Resolve-Path scripts/research/daily/windows).Path
& (Join-Path $src 'install-uaea.ps1') -SourceDirectory $src -WslDistro Ubuntu-24.04 -LauncherProfile 5090d
```

之后在新 PowerShell 输入 `uaea`，进入与 N1X 共用的 Daily 会话菜单。
按 `N` 新建，方向键选择历史会话后按 Enter 续接，空格或 F1 打开操作列表。
`M` 选择 Goal 研究模式：1 关闭、2 只记录、3 受控投影。重新打开启动器默认关闭。
`uaea list`、`uaea storage`、`uaea removed` 只访问 5090D 的会话目录。

浏览菜单不加载模型。进入会话才启动本次会话拥有的
`127.0.0.1:8000` 服务（gpt-oss-20b，32768）。输入 `/quit` 停止服务，
再按 M 回到会话列表，或按 Enter 退出。没有 N1X 缓存档位或独立服务启停选项。
模型、WSL vLLM、x86 Harness 和 `~/.local/share/uaea/harmony-encodings/o200k_base.tiktoken`
须已就位；不会下载词表、接管其他服务或切换到 Bolt。

5090D 的菜单固定使用 0.177。普通 REPL 用 `uaea h170`（对照组）或 `uaea h177`，输入 `exit` 停止。
两个 x86_64 Linux 安装包独立解压，路径和校验值见 `harness/versions.json` 的
`rtx5090d_releases`。vLLM 0.26 Harmony 不接受 0.177 的 `message_user` 命名空间，
因此 5090D 的 0.177 仅通过普通对话澄清，不会将提问转换为授权。

研究入口复用 Daily pilot、检查点和 Goal Sidecar，输入 `/quit` 停止托管服务：

* `uaea research`：0.177、`guarded_projection`。候选通过门控才会进入模型上下文，不授予执行权。
* `uaea shadow`：0.177、`shadow_capture`。独立对照会话，记录候选但不投影。
* `uaea rehearsal`：每次启动独立的受控演练，不写入上面两个用户档案。

前两者各自续接同名档案。数据位于 WSL 的
`~/.local/share/uaea/daily-5090d/0.177.0/{real-user,rehearsal-profiles}/<profile>/`。
本地阅读材料放在该档案的 `workspace/`，不是代码仓库。启动日志目录的 `daily.json`
记录实际档案路径。核查每轮的 `runs/*/{entry-outcome.json,goal-sidecar-audit.jsonl,goal-projection-exposure.jsonl}`；
旁路请求成功不等于形成候选或实际投影。5090D 由本机启动器管理 32K 服务，不使用 N1X 的 Bolt 热控与固定 KV 配置。

5090D Daily 的主请求与无工具旁路均使用 Harmony 低推理档。工具不公开可选字段
`_uaea_interpretation`，越界提案在执行前留下拒绝回执。vLLM 0.26 重新生成终态消息 ID 时，
仅在同一响应、唯一助手消息、原生流 ID、输出位置和除 ID 外完整消息均匹配时接受，
依据见 `result.json` 的 `delivery_validation.harmony_id_binding`。不会改写原始事件。

2026-12-13 对照：同组口述史十轮，普通 0.170（072512）、普通 0.177（074038）、
Daily 0.177 演练（075032）都完成了第 6 轮真实读取、第 8 轮拒绝和后续对话。
Daily 第 2 轮建立候选；反复修订使前十轮没有达到投影门槛。另加两轮只读问题后，
第 12 轮有 1314 字节非权威投影。第 6、11 轮旁路的无效 horizon 未获采纳。
旧语义快照的 topic 和 new_task 仍有偏差。以上证明了传输和续接，不能证明投影改善了回答。

以下未指定 `-LauncherProfile` 的安装方式仍对应 Daily。

在 Windows PowerShell 5.1 中，通过 WSL 共享路径进入 UAEA 仓库根目录后运行整段。安装器先对仓库脚本执行 PowerShell 5.1 语法校验，再从本地临时文件原子部署 `launcher.ps1`、`UAEA.psm1`（shim v2）与 `install-meta.json`（记录 commit、SHA-256 与来源路径）。它会检查命令名冲突，重复安装可安全更新已有部署。

```powershell
$src = (Resolve-Path -LiteralPath 'scripts/research/daily/windows').ProviderPath
$installer = Join-Path $env:TEMP ("uaea-install-" + [guid]::NewGuid() + ".ps1")
Copy-Item -LiteralPath (Join-Path $src 'install-uaea.ps1') -Destination $installer
try { & $installer -SourceDirectory $src } finally { Remove-Item -LiteralPath $installer }
Import-Module UAEA -Force
uaea
```

安装完成后，启动器标题栏会显示当前版本标记（如 `v:bd99bc4`），并在启动与 `F5` 刷新时按 SHA-256 比对本机与仓库源码：
- 若仓库已有新提交或未提交改动，交互启动时会自动弹出更新提示，按 **U / Enter** 可先校验语法再一键更新并原地重启，**S** 跳过本次，**Esc** 取消；空闲菜单内也可按 **U** 手动检查并一键更新。
- 若 WSL 共享不可达，标题栏会显式提示 `[?] 未校验同步`，不会静默伪装为最新。
- 只读命令（`uaea list` / `status` / `storage`）发现过期时只输出一行黄色提示，不阻塞脚本与管道。

## 选择运行档位

在会话列表按 **空格 → 运行设置 → 模型缓存档位**（快捷键 **K**），用 ↑↓、Enter 确认或直接按数字。标题显示下次启动档位，服务状态行显示已核实的运行档位。切换后启动器会重新查询状态；服务启停仍需单独操作。首次运行 `uaea` 使用 1 GiB 标准档。菜单中按数字选定后，当前 Windows 用户下次直接输入 `uaea` 会沿用上次选择；Esc 取消会保留原记录。显式传入 `-LaunchMode` 只覆盖本次启动。

| 启动命令 | KV | SSM / 保留间隔 | 适用场景 |
|---|---:|---|---|
| `uaea -LaunchMode standard` | 1 GiB | bfloat16 / 2112 | 标准档，延续 s11 等旧会话 |
| `uaea -LaunchMode b1-a` | 8 GiB | bfloat16 / 2112 | Path B1 方案 A，推荐 |
| `uaea -LaunchMode b1-b` | 8 GiB | float32 / 4160 | Path B1 方案 B，显式选择 |

上述命令在更新安装器后可用。也可以用 `uaea status -LaunchMode b1-b` 查看该档位的完整设置和 Guard 回执。两个 B1 档都会向服务与 Daily Host 显式传入 `UAEA_LAUNCH_BUNDLE=bolt-64k-b1-launch`，并分别设置 `UAEA_B1_MAMBA_SSM_DTYPE=bfloat16` 或 `float32`。每个子进程会清除继承的保留间隔覆盖值。标准档显式选择 `bolt-64k-launch` 并清除 B1 dtype 覆盖值。

例如，正在跑 1 GiB 模型时想试 B1 A，请先用标准档的 **T** 停止服务并退出，再运行 `uaea -LaunchMode b1-a`，启动服务并新建会话。已有会话按原缓存档位续接。如果菜单所选档位与已运行的服务不同，启动器会只读核验其他档位。找到唯一已就绪的服务后，顶部显示其运行档位。按 **T** 可核对实际档位和运行编号，按 **Y** 通过原 Guard 停机；这不会改变保存的档位。若绑定被拒，可按 **G** 查看完整原因；Daily 的错误会直接显示在终端。

## 选择 Goal 模式

在会话列表按 **空格 → 运行设置 → Goal 研究模式**（快捷键 **M**），用 ↑↓、Enter 确认或直接按数字。顶部显示所选模式。Esc 保留当前选择。选择适用于此启动器窗口随后新建、继续或从检查点分出的 Daily 会话。下次打开 `uaea` 时默认回到「关闭」。

| 按键 | 模式 | Daily 收到的参数 |
|---|---|---|
| 1 | 关闭 · 传统基线 | 无额外参数，旁路关闭 |
| 2 | Step 2 OFF · 后台记录 | `--goal-sidecar --goal-projection-mode shadow_capture` |
| 3 | Step 2 ON · 后台记录并开启受控尾部投影 | `--goal-sidecar --goal-projection-mode guarded_projection` |

当目标会话名以 `step2` 开头（忽略大小写），且仍选着默认 baseline，新建、续接或开分支都会在**创建目录及启动模型之前**弹出黄色核验框。按 **2** 开启 OFF 影子记录，按 **3** 开启 ON；选择在当前启动器窗口内沿用。**B** 仅确认本次按 baseline 进入，**Esc / Enter** 取消（不会留下空目录或触发模型启动）。进入 Daily 前会打印一行目标会话、Goal 模式与缓存档位摘要。

两个 Step 2 档均使用非思考旁路。做对照时请用独立会话，例如 `step2_s01`。正式 `step1a_*` 和带 `.step1a-shadow-lock` 的真实会话锁定 `shadow_capture`。若向这类会话请求 ON，Host 会在终端说明拒绝并继续使用锁定模式，该会话不能计作 ON。启动器保留 Host 原始输出和退出码提示，不会自动换档重试。

## 继续对话

列表把会话名放在第一列，按最近活动排序；窄窗口只列名称，所选会话的轮数、时间与占用在下方查看。宽终端底部直接展示常用单键（`N` 新建、`M` Goal、`K` 档位、`S` 启动、`Tab` 在日常与已移除列表间切换、`U` 更新），选好会话后按 **空格**（或 F1）可打开分组操作菜单。若底部状态栏因长度截断了完整错误，按 **E** 查看全文。原有单键快捷方式均可在会话列表直接使用。

↑↓ 选会话。光标停稳后，列表会显示当前会话能直接继续、仅能从哪个检查点开分支，或为什么受阻。Enter 会重新核验后再进入。N 新建独立会话（非法名称会原地提示重输，不会白刷 WSL 列表）。X 移出列表；R 或 Tab 打开已移除列表，再按 R 恢复。操作结果就地显示会话名。

按 S 会先检查模型。离线时按 Enter 确认启动，Esc 取消；若已经就绪则直接提示。等待时可继续浏览，状态栏显示等待时间和 Guard 最近的回执，就绪后留在列表。G 在原位核实状态，F5 并行刷新会话与模型状态并尽量保留选中的会话。V 查看存储。进入会话时仍沿用原有的受保护启动流程。

用 `/quit` 离开对话后，Enter 或 Esc 回到 PowerShell 并保持模型现状，M 返回会话列表（Menu）。T 停止模型并退出，输入 Y 确认后等待 Guard 的停机回执。

会话显示的占用含自身目录和已验明归属的封存目录；合计按文件系统及 inode 去重。目录中未能判定归属的封存单列为警示。永久清理计划另外计算删除后可回收的 Linux 文件系统块数。Windows 上 WSL 虚拟磁盘文件的大小可能暂时不变。

## 永久清理与审计

在已移除列表按 P 或 Delete 查看预计可释放空间和依赖分支。对启动器创建的普通会话，检查通过后输入完整会话名即可永久删除，无需审计文件。预览覆盖已登记的依赖；仓外文档中未登记的引用，由使用者在确认时自行判断。收到删除回执后条目会从列表消失。取消、名字输错或检查受阻时，会话留在原列表。

有 Daily 正在使用同一数据根、会话仍被分支引用、归属或依赖检查异常时，永久清理会被挡住。确认后清单发生变化，需要重新预览。中断的清理通过 P 继续。历史档案（没有匹配的启动器创建记录）继续只支持隐藏和恢复。

研究人员可以在 WSL 仓库根目录执行 `python3 -B scripts/research/daily/session_manager.py hold 会话名`，将一个普通会话标为审计留档。已留档或已登记过外部核准的会话，只有在 I 导入的核准与当前清单及外部证明均相符时才可删除。

给审核人员：在已移除列表选中会话按 I 可查看当前目录指纹。核查外部审计、归档及恢复流程对该会话的引用，将核查依据存到目标会话和待清理的封存目录以外。独立记录使用以下 JSON 格式；示例中的占位符需由审核人员填写。I 接收记录的 WSL 绝对路径。数据变化会使原核准失效。文件摘要验证用于关联核查依据，审核结论由提供记录的人负责。

```json
{
  "schema": "uaea.session-audit-release.v1",
  "profile": "<会话名>",
  "fingerprint": "<本次清单指纹>",
  "reviewer": "<审核人>",
  "external_dependencies": [],
  "evidence_file": "/absolute/path/to/review.txt",
  "evidence_sha256": "<review.txt 的 SHA256>"
}
```
