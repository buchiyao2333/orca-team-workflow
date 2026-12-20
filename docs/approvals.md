# 审批与三天回收

[首页](../README.md) · [English](../README.en.md)

## 前提

批准记录需有批准人、范围、时间、版本及依赖。高风险、扩大范围、合并和发布分别明确批准，不得沿用旧批准。回收登记只列临时件和无用文件的确切路径、归属、原因和生成时间，成品、代码、备份和个人文件不在候选内。离线演练只用合成夹具和虚拟时钟，不配置真实提醒，也不移动真实文件。

## 步骤

流程状态按 `draft → awaiting_approval → approved → implementing → frozen → independently_verified → accepted`。拒绝回 `draft`，测试或审查未通过进 `rework`，返工后回 `frozen` 并重新独立复验；阻塞进 `paused` 并保留原状态和可恢复条件。项目结项登记候选后，由项目经理按真实审批在 Orca 配置结项后三天提醒，提醒只展示候选清单。

## 示例

`python scripts/offline_demo.py approvals --scenario recycle-due-no-confirm` 演示到期提醒：先 `register`，第 3 天输出 `reminder_due`、`retain` 和原因 `confirmation_missing`，零回收动作。将场景换成 `recycle-not-due`（未到期等待）、`recycle-confirmed`（明确确认）、`recycle-changed`（路径或内容变化）和 `recycle-protected`（成品保护）可查看其余分支。

## 验收

到期先核对路径、归属和内容未变，再等待明确确认；只有确认后仍相符的候选才模拟进入 Windows 回收站。离线结果：`recycle-due-no-confirm` 退出 3，有提醒与待确认且无 `simulated_recycle`；`recycle-not-due` 退出 0 且无到期提醒；`recycle-confirmed` 退出 0 且恰好一次 `simulated_recycle`；`recycle-changed` 和 `recycle-protected` 均退出 3、只保留候选并记录原因。

## 排错

拒绝、缺确认、文件变化、路径越界或回收失败均保留文件并记录，不得强行删除或移出回收站方案。候选路径不在登记清单、归属不明或内容改变时重新登记并请示。真实回收失败停报，不重试成强制删除。

## 恢复

真实回收后如需恢复，打开 Windows 回收站，核对原位置和名称后选择“还原”；若原位置已有同名文件，先请示并保留两份，禁止覆盖。离线模拟回收不是实际回收，未配置真实提醒，也不产生可还原的系统记录。
