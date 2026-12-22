# 贡献指南

从 [首页](README.md) 开始，用虚构数据提 Issue，说明需求、允许范围、验收命令和风险。参照 [GitHub 协作](docs/github.md)，先申请本轮范围，使用独立目录。

提交前运行 Python unittest、doctor 和相关离线演练，记录版本、命令、退出码与未测项。独立测试和审查使用不同会话及同一冻结版。保持中英入口相互链接，并在手册中更新命令和故障恢复。请勿提交个人配置、缓存、历史备份、输出日志或凭据。

验收命令：
```sh
python -B -m unittest discover -s tests -v
python -B scripts/doctor.py --root . --format json
python -B scripts/offline_demo.py github --scenario full-cycle
```


Additional v2.1.0 synthetic checks (no real receipts or project ledgers):

~~~sh
python -B -m unittest discover -s tools/dispatch_usage -p test_usage.py -v
python -B tools/dispatch_usage/demo.py
python -B extras/offline_contract_test.py
python -B -m unittest discover -s extras/orca_gate_v1 -p test_demo.py -v
python -B extras/orca_gate_v1/demo.py
git diff --check
~~~

See [usage and simulation limits](docs/dispatch-usage.md). Keep generated data, locks,
receipts and private reports outside commits. Preserve default production-disable switches.
