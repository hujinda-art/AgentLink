# DeepSeek 桌面原会话接收 Tree 委托

`desktop.mjs` 是 DSH 的 Cordis 插件。它在桌面宿主内调用 `sessionController.prompt` 的 `queue` 模式，使用已登记的 DSH 原会话 ID。会话未加载时，由原桌面宿主恢复。用户当前回合继续执行，Tree 委托由 DSH 在回合边界调度。

队列消息只携带任务阶段标识。原会话开始处理该消息后，`tree_claim_task` 才向 Tree 领取并获取正文，阶段时限从领取开始。`tree_return_task` 回传结果。两个工具只对匹配的原会话和委托回合开放。原生请求 ID 用于重试去重。桌面应用未运行时，任务在 Tree 排队，仍受排队时限与总时限约束。

## 开发版和发布版共用桌面插件

在开发项目根目录运行以下命令，随后完全退出并重新打开 DeepSeek Harness 桌面端。

```powershell
.\.venv\Scripts\python.exe -m tree_node_dsh.install_desktop
```

脚本将插件和工具模块复制到 `~/.dsh/tree-shared`，在 `profiles/desktop/cordis.patch.yml` 只配置一个 `tree-desktop-node`。首次替换时，原有的 Tree 配置段保存在 `tree-shared/previous-tree-entry.yml`。更新开发版插件、切换端口或恢复单服务配置后，需重新运行命令并重启桌面端。无需在发布版中重复安装 DSH 插件。发布版安装管理页可能将共享配置标记为已修改。

| 服务标识 | 本机端口 | 节点状态目录 |
| --- | --- | --- |
| dev | 项目 PORT，本机为 8765 | 项目 data/tree-node-dsh |
| release | AGENTLINK_PORT，默认 18765 | ~/.agentlink/data/tree-node-dsh |
| dev2 | 8766 | 项目 data/instances/dev2/data/tree-node-dsh |
| release2 | 18766 | ~/.agentlink/data/instances/release2/data/tree-node-dsh |

附加实例来自 [tree_instances.json](../tree_instances.json)，参见[多进程启动指南](../DESKTOP_ROUTING.md)。

- 两个面板各自接入原会话并保存绑定。每个服务独立签发节点凭证，禁止复制状态文件。仅登记一边即可单独使用。插件每两秒重新发现节点，遇到断连独立退避。
- 自动委托按服务、原会话和任务阶段路由。用户在同一会话手动发起协作时，若该会话有两个登记，请说明使用开发版或发布版，并在工具参数中填写 `tree_service=dev` 或 `tree_service=release`。参数只在插件内使用。自动回合不能切换目标服务。
- 两个服务共用原会话时，DSH 对话历史和模型上下文仍然共享。若项目需要内容隔离，请使用不同的原生会话。
- 发布版运行记录与指定端口不一致时暂停该登记。不要在两个服务间互换端口。重装共享插件前先核对两边的端口配置。
- 原生桌面端持有写入锁是正常现象，检查面板中适配器是否在线。插件存活标记与节点认证心跳分开计算。

## 测试

```powershell
node --test tree_node_dsh/tests/desktop.test.mjs tree_node_dsh/tests/shared.test.mjs
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_dsh_shared_install.py
```
