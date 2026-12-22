# 离线门禁示例

## 前提

需要 Python 3.10+，且 SQLite 支持 STRICT 表（3.37+）。只用标准库，无需安装依赖。
本例的保证等级为 `PATH_ONLY`，策略固定为 `production_enabled: false`。
它展示受控调用路径，不提供操作系统权限隔离，也不授予执行、关闭工作或发布权限。

生产接入前仍有 8 项未实测边界；本例结果不能替代这些实测：

1. 独立隔离启动及解释器、模块和 DLL 全链信任锚。
2. 真实 Orca 全新独立派发及原生盲评回执。
3. 真实目标条件写、去重与迟到拒绝。
4. 原生 Git 跨仓发布窗口和完整历史采集。
5. 数据库恢复时独立可信的外部高水位核对。
6. 真实网关断线、超时与占用不明时保留连接。
7. 物理掉电、磁盘缓存丢失与写乱序。
8. 同权限进程绕过路径封装的边界与更强权限隔离。

每项均需另行批准，并由独立测试、独立审查对同一版本复验。生产入口持续禁用。

## 步骤

在仓库根目录手动运行：

~~~text
python -B extras/orca_gate_v1/demo.py
python -B -m unittest discover -s extras/orca_gate_v1 -p test_demo.py -v
~~~

初始化只复制这些文件，不自动执行示例。示例仅建立内存库，退出后数据消失。
`gate/scope.py` 保留累计范围、改名三方、拟合并树复算与角色义务并集；
`gate/store.py` 演示显式 BEGIN IMMEDIATE、短事务回滚、请求去重和有界忙重试。
重试回调只能做本地 SQL，不得包含任何外部副作用。
DDL 是冻结账本的脱敏结构参考，包含本例不执行的表；JSON Schema 也仅作接口参考。
公开字段以 work_id、subwork_id、evidence_id 命名，与完整接口不保证兼容。
本例不提供 Schema 校验器、可信采集器、生产适配器或证据验收实现。

## 示例

合成的 old.md 改名为 new.md 后，输出 required_roles 包含 developer、tester、reviewer。
同一请求再次执行返回 replayed=true、same_result=true；同 ID 不同内容则拒绝。
拟合并树重复路径使 tree_verified=false，并保留测试角色义务。
输入均为合成夹具；history_complete 等声明本身不能证明真实 Git 历史完整。

## 验收

两条命令均退出 0；测试无失败、无跳过。demo 输出保证等级 PATH_ONLY、生产禁用。
另外在根目录运行：

~~~text
python -B scripts/doctor.py --root . --format json
python -B -m unittest discover -s tests -v
~~~

doctor 应返回 findings=[]、errors=0；原有测试仍须全部通过。

## 排错

STRICT 语法错误：检查 SQLite 版本。导入失败：在根目录按上述脚本路径运行。
同 ID 不同内容：核对合成请求，不要覆盖既有记录或换 ID 规避冲突。
树冲突或历史不完整：保留三方义务，重新收集完整树；不要手工改成通过。
事务失败：检查异常和回滚结果。忙重试耗尽或回滚不确定时停止，不扩展重试预算。
内存测试不验证磁盘持久性、并发恢复、掉电或真实网关行为。

## 恢复

本例无持久库、后台服务或自动启用开关，结束进程即可丢弃内存夹具。
撤回仓库改动时，在保留个人改动后运行 `git revert <示例提交号>`，核对差异并重新运行验收。
初始化目标的恢复继续按 [快速开始](quickstart.md) 操作；不要手工删除不明文件。
