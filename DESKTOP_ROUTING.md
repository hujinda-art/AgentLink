# 多进程启动与桌面协作

双击工作区的 `启动 Tree 多进程.cmd`，启动 dev 和 dev2，浏览器只开一个标签页。重复点击会复用已启动的服务。首次切到 dev2 后，选择另一批原生会话，设置 Tree、Graph 或 Hybrid 并保存。原来的 `启动 Tree.cmd` 仍只启动默认开发服务。双击 `启动 AgentLink 发行版多进程.cmd` 可启动 release 和 release2。

### 在网页中切换进程

在页顶的「进程」下拉框选择目标，点旁边的 ↻ 可重新检查状态。列表来自本机配置，显示版本、实例名、端口和可用状态。已启动的两版可以互相切换。离线的实例可从「＋ 新建进程」窗口点击对应的「启动」按钮。若显示「未确认」，请检查端口占用及服务身份。

### 启动、停止与重启

「启动」列出已登记的离线进程。展开页顶「进程管理」可使用启动、停止、重启等操作。停止和重启只作用于当前下拉框选中的进程。重启后自动重连，停止后页面尝试转到另一个在线进程。最后一个进程停止后，需要通过启动脚本重新打开面板。

普通停止和重启会暂停新的顶层委托和问答，等已登记的活跃任务和运行中的问答结束。已有任务仍可提交回包、处理澄清和派发带 upstream 的子任务。暂停、排队、等待澄清的任务也计入等待，可用「取消等待」恢复接单。关闭页面不会取消等待。宿主无法判断未登记的桌面回合或外部程序是否完成。

「强制重启」需要连续确认两次，第二次确认在 60 秒内有效。它跳过等待，未提交的结果可能丢失。服务重新启动后按原有规则恢复可恢复的任务，不保证所有外部操作都可续跑。

### 在网页中新建进程

点「＋ 新建进程」，选择开发版或发行版。可使用建议名称，也可输入如 `dev-research`、`release-docs` 的名称。点「创建并进入」后，宿主分配本机端口、保存登记并进入新面板。新进程没有已有绑定，需要选择会话并保存协作组。旧任务继续在原进程执行。

登记保存在项目的 `data/panel-instances.json`，只含名称和端口，无需改动版本库中的 `tree_instances.json`。数据保存在对应版本根目录下的 `data/instances/<实例名>/data`。下次启动多进程脚本只启动原定的两个服务，额外实例可以从网页按需恢复。创建后如果启动未确认，先刷新，再从离线列表重试同一个名称。也能用下方命令行按名称管理。

首次升级到支持网页新建的适配器后，重启 Codex、DeepSeek 和 OpenCode 客户端一次。此后适配器会读取新增登记，通常几秒内即可发现新会话，无需逐个重新安装。网页不会替用户重启客户端。切换到不同进程后仍应使用不同原生会话和工作目录。

切换只改变当前标签页访问的服务。原进程中的任务继续运行，已保存的协作组、队列和黑板留在原实例。切换前先保存编辑。开发版之间保留黑板页面，发行版之间保留 Harness 管理页面，跨版本回到协作面板。组 ID、黑板密钥和未发送的任务不会带到目标页。桌面会话的绑定和路由不随浏览器切换。

启动器优先打开新版进程。已运行的旧开发服务没有进程清单，从新版切过去后可点「返回进程选择」或用浏览器后退。原启动端关闭旧服务并再用多进程脚本启动后，两边均有下拉框。发行版的切换入口由本仓库的启动器在进程内加载，不改动发行包。独立启动的原版 AgentLink 需先从原入口正常停止，再用发行版多进程脚本启动才能显示下拉框。

| 实例名 | 端口 | 数据目录 |
|---|---:|---|
| dev | 项目 .env 的 PORT，本机 8765 | 项目 data |
| dev2 | 8766 | 项目 data/instances/dev2/data |
| release | 发行版 AGENTLINK_PORT，默认 18765 | ~/.agentlink/data |
| release2 | 18766 | ~/.agentlink/data/instances/release2/data |

默认发行版根目录可以通过 AGENTLINK_HOME 改变。附加实例在 [tree_instances.json](tree_instances.json) 中登记，名称以 dev 或 release 开头，后接 1 至 24 个小写字母、数字、短横线或下划线。添加实例或改端口前先停止相关服务，更新清单后重新安装路由并重启对应客户端。端口必须各不相同。重命名相当于切换数据目录。开发实例共用项目模型配置，使用各自数据库旁的 harness.board.key 管理 Strict。发行实例使用各自的 AGENTLINK_HOME，功能以安装的发行版为准。

在项目根目录运行。发行版使用 AgentLink-release/.venv/Scripts/python.exe，可用 AGENTLINK_PYTHON 指向另一个已安装 agentlink 的 Python。

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m agent_harness.instances status
& $py -m agent_harness.instances start dev dev2 --open
& $py -m agent_harness.instances start release release2 --open
& $py -m agent_harness.instances stop dev2
```

每个实例有独立进程、数据库、凭证、日志、适配器状态与工作区锁。主动停止前先让该实例的任务完成。旧开发版进程显示 legacy，可复用已有面板，首次关闭仍从原启动端操作。新版进程在恢复任务前取得数据库独占锁。请勿用多个旧进程共用数据库。

单实例也可以保存多组不同会话。若两组都写同一目录，优先用单实例和明确的文件资源声明，让宿主协调冲突。多进程适用于不同任务独立启停的场景，跨实例没有共享文件锁，同一原生线程仍只有一份对话历史和执行队列。

开发版与发行版各自启动、保存绑定和签发凭证。共享入口只在本机选择服务。两端同一原生会话的历史和工作目录仍会共享，敏感项目请使用不同会话。

## 日常使用

- 手动协作可直接说「用开发版让已绑定的下级检查 README」。仅绑定一端时可省略版本。多处绑定时传完整的 tree_service，例如 `tree_service=dev2`。查询结果无法确认唯一服务时请先选定来源。
- Codex 入口为 `$agent-collaboration`，普通回合先用 `load_collaboration_skill`。OpenCode 用 `tree_load_skill`。正文由选定宿主按当前拓扑返回。工具注册表保留两版的并集，以服务返回的可用工具为准。
- 自动领取按任务来源处理，直接使用回包里的 `task.skill`。禁止在另一个服务中重派失败请求。Codex 同时存在冲突阶段时会拒绝自动选择。OpenCode 通过原生队列的投递事件识别服务。
- 新版发行版与开发版均支持统一上下文和派单、按可用性派发、跨级交付策略和普通消息唤醒。发行版不提供 Strict 黑板和专用监听接口。客户端安装管理页可能把共享配置标为外部配置。避免在单个版本中覆盖安装。
- 同一会话在两边的绑定、权限、预算和资源锁各自独立。跨服务并发写同一工作区时需自行约定分工。

## 安装与更新

在开发版根目录使用 Python 3.11 及安装了 MCP 依赖的虚拟环境，运行 `.\.venv\Scripts\python.exe install_router.py`。首次安装会备份原有客户端配置和指向本项目的全局 Skill 链接，路径为 `~/.agentlink-router`。此目录包含本机配置，请勿上传。切换端口、移动项目或更新 OpenCode 插件后重新运行安装脚本，随后重启客户端。Codex 的共享入口使用开发版项目中的 Python 环境和路由代码，开发目录应保持可用。

开发版读取项目 .env 的 PORT 和 AGENT_DB_PATH。发行版读取 AGENTLINK_HOME（默认 ~/.agentlink）下 .env 的 AGENTLINK_PORT 和 AGENT_DB_PATH。所有实例需要独立的固定端口和数据库。OpenCode 按原始工作目录匹配节点，状态目录为各自的 data/tree-node-opencode。DeepSeek 使用[独立的共享插件安装脚本](tree_node_dsh/desktop-plugin.md)。

## 开发版适配器

在开发版源码根目录安装依赖。已有共享入口且插件已更新的用户可以跳过后两条安装命令。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-mcp.txt
.\.venv\Scripts\python.exe install_router.py
.\.venv\Scripts\python.exe -m tree_node_dsh.install_desktop
```

Codex 和 OpenCode 使用第一条安装脚本，DeepSeek 桌面端使用第二条。重启更新过的客户端和开发版服务。保留每个实例独立的凭据、数据目录及端口。

其它 Harness 可从开发版面板的「第三方适配器」下载开发包，按 [ALAP 文档](agent_harness/adapter_kit/README.md) 接入。导入 adapter.json 后，需在目标客户端运行插件。声明支持会话发现的适配器上报目录后，即可从历史会话选择原会话。旧版适配器默认只收正式任务，普通消息与黑板提醒需显式启用。
