# 协作实验

本分支提供实验代码与合成测试题。原生会话、原始通信内容和本地运行结果未上传。

在仓库根目录运行离线测试。

```powershell
python -m unittest discover -s tests
python -m unittest experiments.topology_lab.test_lateral experiments.topology_lab.test_pilot
```

- [黑板对照实验](实验8-10首轮报告.md)比较不同的信息获取方式。
- [无黑板拓扑实验](../topology_lab/README.md)比较单入口派发和多入口独立交付。
- `scale.py` 观察知识复用人数与轮次对通信量的影响。
- `faults.py`、`pressure.py` 检查重试、超时、队列和恢复。

真实模型和原生会话实验会使用本机配置、产生新消息并可能消耗额度。请先在隔离环境中检查脚本的端口、客户端和数据目录。涉及发行版的测试需另备对应发行版环境。
