# 快速开始

[首页](../README.md) · [English](../README.en.md)

## 前提

从 ZIP 解压，进入顶层 `orca-team-workflow/`。需要 Python 3.10+ 和一个现存、可写的沙箱父目录。脚本入口在 PowerShell 7+ 和 Git Bash 下通过验收；Windows PowerShell 5.1 未纳入验收，本仓库不改策略也不提供绕过，请改用 PowerShell 7+ 或 Git Bash。

## 步骤

解压后在顶层目录执行 `python --version`。PowerShell 7+ 先看预览：`./init.ps1 --target '../试验 一' --preview`，确认后执行 `./init.ps1 --target '../试验 一' --apply --format json`。Git Bash 用 `bash ./init.sh --target '../试验 一' --preview` 和 `bash ./init.sh --target '../试验 一' --apply --format json`。目标相对路径按调用者当前目录解析；也可直接运行 `python scripts/init_workspace.py --target '../试验 一' --preview`。预览是默认模式，不会创建目标、父目录、锁或日志。想先试 v2 离线门禁，可在临时根上运行 `python -B extras/orca_gate_v1/day1.py --root <临时根> preflight`，再依次跑 `self-check` 与 `shadow`；默认 `PATH_ONLY`、生产禁用，退出码与状态见 [离线门禁](orca-gate.md)。

## 示例

首次应用返回 `result=ok`、`mode=apply` 和 32 位十六进制 `run_id`；受管文件写入目标目录，事务日志与备份在目标的 `.orca-workflow/run-<run_id>.json`。随后运行 `python scripts/doctor.py --root '../试验 一' --format json`，无命中时输出 `{"findings":[],"summary":{"errors":0,"exit_code":0}}`。省略 `--format json` 时输出人类可读文本。

## 验收

同命令再次执行 apply 应退出 0，文件全为 `unchanged`，`run_id` 为 `null`，且不新增运行历史。预览退出 0 且目标前后快照一致。应用成功退出 0；冲突、遗留锁、待恢复事务退出 3；参数或路径非法退出 2；I/O 失败退出 4 并提示已回滚或待恢复及下一条 `--restore` 命令。

## 排错

退出 2 检查相对/绝对路径、盘根、用户配置目录、保留名、路径穿越、符号链接或重解析点；退出 3 查看冲突相对路径或 `--restore <run_id>` 提示；退出 4 检查权限、磁盘和路径占用。既有同名不同内容不会被覆盖，先人工归并或换新目标并重新预览。已管理文件被改动时应用会整批停止且不改动任何文件。遗留锁须核实原进程已退出后由操作者处理，禁止按超时猜测强行删除。

## 恢复

在原入口以同一目标把 `--apply` 换成 `--restore` 并附首次返回的 run_id，例如 `./init.ps1 --target '../试验 一' --restore <run_id> --format json`（Git Bash 用 `bash ./init.sh`）。恢复先校验备份、事务归属和当前摘要：相符才反序还原旧文件、移除本次创建且未修改的文件及空目录；当前摘要不符会整批阻断并保留文件和日志，人工修正后再试。同一 ID 再次恢复退出 0 且无变化。完整手册见 [Orca 角色](orca.md) 与 [GitHub 协作](github.md)。
