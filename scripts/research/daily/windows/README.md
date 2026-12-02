# UAEA PowerShell 启动器

本机已安装。打开 Windows PowerShell，运行 `uaea`。直接读取状态可以运行 `uaea list`、`uaea status` 或 `uaea storage`。中文输入沿用 Daily 的终端。

## 安装或更新

在 Windows PowerShell 5.1 中，通过 WSL 共享路径进入 UAEA 仓库根目录后运行整段。安装器从本地临时文件执行，将菜单和命令模块部署到当前用户的 WindowsPowerShell 模块目录。它会检查命令名冲突，重复安装可更新已有部署。

```powershell
$src = (Resolve-Path -LiteralPath 'scripts/research/daily/windows').ProviderPath
$installer = Join-Path $env:TEMP ("uaea-install-" + [guid]::NewGuid() + ".ps1")
Copy-Item -LiteralPath (Join-Path $src 'install-uaea.ps1') -Destination $installer
try { & $installer -SourceDirectory $src } finally { Remove-Item -LiteralPath $installer }
uaea
```

## 继续对话

↑↓ 选会话，Enter 会运行 Daily 的恢复核验。N 新建独立会话。X 隐藏，R 打开已移除列表，再按 R 可恢复。Esc 返回上一层或退出。G 实时查看模型是否在线，并显示 Guard 的核验结果；按任意键回到列表。V 显示已核实的会话占用。进入对话时，服务已停会调用现有受保护启动脚本。按 S 提前启动后可以继续浏览会话。加载期间列表每两秒自动查询 Guard，就绪后显示「已就绪，可以开始对话」。启动中断或无法核验时，列表显示实际状态和原因。用 `/quit` 离开对话后，Enter 或 Esc 直接回到 PowerShell 并保持模型现状，M 才返回会话列表。T 可在会话列表或退出选项中使用，输入 Y 确认后请求 Guard 停机。收到停机回执就直接回到 PowerShell。Guard 状态、监听端口或资源读数无法核实时，界面会报告阻断原因。F5 刷新。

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
