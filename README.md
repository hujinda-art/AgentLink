# AgentLink 开发版 · Tree、Graph 与 Hybrid

本分支提供开发版源码和 Strict 协作黑板。需要安装发行版时请参阅 [main 分支](https://github.com/hujinda-art/AgentLink/tree/main)。两个版本的目录布局不同，请在独立目录运行，并使用不同的数据库和端口。

## 开发版快速配置

适用于 Windows PowerShell 和 Python 3.11。只想体验面板可先跳过客户端安装。已有桌面会话沿用各自客户端的模型和额度，启动面板无需填写模型密钥。

### 下载与启动

已下载开发版 ZIP 的用户，请解压并进入含有 `agent_harness` 和 `requirements-mcp.txt` 的目录，从第二个命令块开始。保留发行版时，请用两个独立目录。

```powershell
git clone --branch codex/development --single-branch https://github.com/hujinda-art/AgentLink.git AgentLink-dev
Set-Location AgentLink-dev
```

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-mcp.txt
.\.venv\Scripts\python.exe -m agent_harness.instances start dev --open
```

下次使用只运行最后一行。若系统只有 `python` 命令，可用 `python -m venv .venv` 创建环境。开发版默认打开 [本机面板](http://127.0.0.1:8000/tree-panel)，实际端口以终端输出为准。若需要换端口，请先停止实例，在开发版根目录的 `.env` 中设置 `PORT`，然后再配置客户端。

### 让桌面会话接入

先安装并登录需要协作的客户端。下面的脚本会修改当前用户的客户端配置，按需执行。已经使用共享路由的用户，请避免在发行版管理页重复接管同一配置。

| 客户端 | 在开发版根目录执行 |
| --- | --- |
| Codex 和 OpenCode | `.\.venv\Scripts\python.exe install_router.py` |
| DeepSeek Harness 桌面端 | `.\.venv\Scripts\python.exe -m tree_node_dsh.install_desktop` |

第一条脚本会**同时配置 Codex 和 OpenCode**，需要已有的 `%USERPROFILE%\.codex\config.toml`（设置了 `CODEX_HOME` 时以该目录为准）。仅使用 OpenCode 且没有 Codex 配置时，请按 [OpenCode 独立接入说明](tree_node_opencode/README.md) 操作。使用 Codex 时还需支持 App Server 的 Codex CLI。

完全退出并重新打开已配置的客户端，打开对应工作区。点击「添加历史会话」，将两条对话加入侧栏并勾选，选择「Tree · 层级」和主会话，点击「保存绑定」。在主会话要求把 `17 × 23` 委托给子会话，检查「任务与回包」里的执行者、完成状态和结果 `391`。如果同一会话绑定了多个服务，明确指定 `tree_service=dev`。

![开发版协作面板，示例组含一个主会话和两个子会话](docs/panel.png)

### 切换进程与版本

从发行版 `0.5.0b3` 起，可以在发行版目录运行 `.\.venv\Scripts\python.exe -m agentlink link-dev "E:\AI\AgentLink-dev"`，将示例路径换成你信任的开发版仓库根目录。该目录需要包含 `.venv` 和 `agent_harness/release_bridge.py`。刷新发行版页面，在「＋ 新建进程」中选择「开发版」。开发版面板也会列出独立发行版已登记的进程。两版使用同名发行版实例时，以发行版登记的端口为准。

在开发版根目录运行以下命令。每个实例独立保存绑定、任务和数据库。多实例同时写入时，请使用不同的工作目录和原生对话。

```powershell
.\.venv\Scripts\python.exe -m agent_harness.instances status
.\.venv\Scripts\python.exe -m agent_harness.instances start dev dev2 --open
```

也可双击 `启动 Tree 多进程.cmd`。在页顶「进程」切换实例，用「＋ 新建进程」创建独立实例。「进程管理」可启动离线实例，也可停止或重启当前实例。普通重启等待任务完成，强制重启可能中断任务。

![新建通信进程窗口](docs/instances.png)

**同时运行发行版**时，先按 [main 安装说明](https://github.com/hujinda-art/AgentLink/tree/main) 在同级目录 `AgentLink` 安装发行版 Python 包。等任务完成后停止单独启动的发行版服务，再在开发版目录执行以下命令。若发行版目录名称不同，请替换第一行的相对路径。

```powershell
$env:AGENTLINK_PYTHON = (Resolve-Path '..\AgentLink\.venv\Scripts\python.exe').Path
.\.venv\Scripts\python.exe -m agent_harness.instances start dev release --open
```

该环境变量只在当前 PowerShell 及子进程中生效。直接双击发行版多进程脚本时，启动器默认查找开发版根目录下的 `AgentLink-release/.venv/Scripts/python.exe`。详见[多进程与桌面路由](DESKTOP_ROUTING.md)。

### 协作黑板与拓扑

开发版可按已保存的协作组启用 [Strict 协作黑板](STRICT_BOARD.md)。在面板选择本机管理密钥，按需开放 L2 临时讨论区、L3 名单区域与决策区、L4 公告、匿名求助和任务计数。普通广播在 Strict 下关闭，任务与私信按授权取回正文。独立页面 `/tree-panel/blackboard` 可查看方向权限矩阵、审批申请和管理记录，也可分别开启管理员审核、匿名求助和区域问题调度。

会话可使用 [统一协作 Skill](.agents/skills/agent-collaboration/SKILL.md)，先用 `get_collaboration_context` 确认身份与授权，按方向用 `dispatch_task` 异步派发。见[实验 8–10 首轮报告](experiments/communication_lab/实验8-10首轮报告.md)。

默认由单个 agent 回答。内置问答服务使用 Python 标准库，支持 Tree 和 Graph 两种多 Agent 流程。已有的 Codex、DeepSeek、OpenCode 和 Python 会话可以通过同一本机服务组成独立协作组，各组可分别选择拓扑。原生客户端需相应的适配器或 MCP。

**使用现有会话建图** 请打开 [协作面板](http://127.0.0.1:8000/tree-panel)，选「Graph · 平级」。详见 [Graph 操作指南与协议](GRAPH.md)。

## Hybrid 混合拓扑

在[协作面板](http://127.0.0.1:8000/tree-panel/)选择「Hybrid · 混合」。添加 2 至 32 个会话，选择连接方式，再依次点选两个节点。橙色箭头从上级指向下级，绿色双箭头连接平级伙伴。再次连接同一对节点会替换关系。可选一个管理员，保存后生效。建议先用新协作组试验。切换模式会重建路由，旧路由上未领取的任务会被取消，已领取的任务要先处理完。

例如 A→B、A→C、B→D、C↔D。B 可以给 D 派单，D 可以向 C 求助，也能给上级 B 发消息。D 无权向 B 派单。允许多个根，每个节点至多一个上级，禁止层级环及祖先与后代之间的平级边。管理员仅负责改图。直接发起者处理回包、续时或接管。活动话题内形成依赖环的派单会被拒绝，普通消息可以双向传递。空闲时需主动读取普通消息，需唤醒对方时使用协作请求。

- 使用[混合协作 Skill](.agents/skills/hybrid-session-collaboration/SKILL.md)。更新宿主后重新加载各客户端插件和 MCP。保存绑定后，Codex 默认在原会话队列领取任务。
- 复用 Graph 会话接口。通过 `get_graph` 查询，`topology=hybrid`。可派单对象都在 `peers` 中，`relation` 为 `child` 或 `peer`。使用 `request_collaboration` 按 `peer_id` 向两类目标派单，`message_only` 中的上级仅可收消息。正在执行委托时关联 `upstream`。未开启 Strict 时，广播包含上级。
- 创建组用 `POST /sessions/graph/create`，指定 `topology=hybrid`、`template=custom` 和成员凭据。管理员使用 `configure_graph` 时带当前 `graph_id` 和 `revision`。两种操作都应完整传入 `links`（parent_id、child_id）及 `edges`（source_id、target_id），无对应边时传空数组。图 ID 为不透明标识。第一位成员只用于存储定位。
- Hybrid 用于已登记会话。内置 `/ask` 仍使用 Tree 或 Graph 预配置流程。

## 配置每个节点的角色

保存绑定后，在协作面板点击「节点配置」，选择主会话、下级或平级成员。填写角色名称和长期角色提示词，点击「保存配置」。Strict 组须先用本机管理密钥解锁。切换成员前先保存。要恢复默认行为，点击「清空角色」后保存。侧栏「改名」只改变本机节点显示名。

例如给复核节点设置「数据复核员」，提示词写「检查数据来源、单位和计算过程。列出不一致项，标明哪些结论仍需核实。」具体问题和本次交付要求仍由用户或派单者给出。

角色按本地会话 ID 保存在本版数据库，重启和调整拓扑后保留。每版单独设置。下一次协作 Skill 加载或领取任务时生效，不改变已经在运行的阶段、原生系统提示词或访问权限。没有加载协作工具的普通对话不会自动收到角色。提示词会交给执行节点及其模型，不要填写凭据。自定义客户端不请求 Skill 时，应将领取结果中的 `node_role` 作为本节点职责传给模型。

## 当前能力与范围

- `POST /ask` 同步返回最终回答。Tree 模式下，`analyst` 起草提纲时，`researcher` 同时整理资料，`reviewer` 检查问题约束。提纲和两个子结果齐备后，`analyst` 修订并汇总，再由 `main` 生成回答。
- Graph 会话组支持全连接、环形和自定义双向边。直连邻居可以互发消息、广播或并行请求协作。协作请求可以继续分工并逐个处理回包。
- 内置问答的中间消息和结果在每次请求的内存中交接。SQLite 保存用户问题、状态、最终答案或失败原因，数据库默认位于 `data/harness.db`。
- `GET /agents` 可查看预配置问答的角色与父节点或邻居。历史消息仍可通过 `GET /conversations/{id}/messages` 读取。
- 支持无需外部服务的演示后端，以及 OpenAI 兼容的 Chat Completions 接口。

演示模式返回占位文字，配置真实模型后可生成实际回答。Tree 的执行依赖当前进程的内存，服务重启时会将上次中断的运行标记为失败，用户可重新提交。服务面向可信的本机开发环境，默认监听 `127.0.0.1`。

## 内置问答服务（可选）

以下参数控制 `/ask` 的内置问答流程。只用已有桌面会话时，无需切换 `AGENT_MODE` 或重复启动服务。

需要 Python 3.10 或更高版本，Windows PowerShell 和 Linux/macOS 均可使用。进入项目目录后：

```powershell
python -m agent_harness.server
```

如果 Windows 的 Python 启动器可用，也可以用 `py -m agent_harness.server`。服务默认监听 `http://127.0.0.1:8000`。

### 切换单 / 多 agent 模式

默认 `AGENT_MODE=single`，每次问答仅调用主 agent 一次。要启用多 agent，在启动服务前设置：

```powershell
$env:AGENT_MODE = "multi"
python -m agent_harness.server
```

Linux / macOS 可使用 `AGENT_MODE=multi python -m agent_harness.server`。设置 `AGENT_MODE=single` 可切回单 agent。模式在服务启动时读取，修改后需重启；其他值会导致启动失败。`GET /health` 可查看当前 `agent_mode`。

### 选择通信拓扑

`AGENT_COMMUNICATION_TOPOLOGY` 可配置为 `tree`（树型，多级主从）或 `graph`（图型，agent 平级），默认值为 `tree`。例如：

```powershell
$env:AGENT_MODE = "multi"
$env:AGENT_COMMUNICATION_TOPOLOGY = "tree"
python -m agent_harness.server
```

该配置在服务启动时读取，修改后需重启；无效值会导致启动失败。它与单 / 多 agent 模式相互独立，`GET /health` 返回已配置的 `configured_communication_topology`。

`tree`、`graph` 均可用于 `AGENT_MODE=multi` 下的 `POST /ask`。Graph 问答中，`researcher`、`analyst`、`reviewer` 并行起草，把三份初稿发给所有成员复核，再由 `analyst` 基于三份修订意见生成最终答复。完整流程共 7 次模型调用，单 Agent 模式仍为 1 次。

该选项只影响内置问答。面板上的协作组随保存生效，可在使用单 Agent 问答的同时，保留一个 Tree 组和另一个 Graph 组。已有会话的协作请求走 `/sessions/graph/request` 或 MCP，`/ask` 不会唤醒桌面对话。

### 在其他 Harness 里复用 Tree

宿主提供一个同步的 `generate(role_prompt, task_prompt) -> str` 回调即可运行默认问答树：

```python
from agent_tree import create_question_tree

with create_question_tree(generate, max_workers=3) as tree:
    answer = tree.run("请解释什么是黑板架构")
```

长驻宿主可以复用同一个 `TreeWorkflow` 实例，共享模型调用的线程池，并在关闭时调用 `close()`。回调需要支持被多个线程调用。自定义协作树使用 `TreeWorkflow` 和 `AgentSpec`，分别配置角色提示词、任务指令和直属下级。每次调用时，工作流把用户问题、当前节点的任务指令和直属下级的结果组成本次任务提示词，与角色提示词分开传入回调。

构建默认 Tree 时，运行时从 `tree-node-skills/tree-<节点名>/SKILL.md` 的开头元数据读取 `name` 和 `description`，与一句简短的节点身份组成系统提示词。根节点 `main` 的系统提示词还包含子任务派生规则。用户问题和各阶段的具体任务通过本次任务提示词传入。修改 Skill 描述后，重启服务或重新创建默认 Tree 即可加载。

使用支持函数调用的模型接口时，默认首次请求会提供 `load_skill` 工具。节点只能调用自己的 Skill，例如 `load_skill({"name":"tree-analyst"})`。运行时读取对应的 `SKILL.md` 正文，把它加入系统提示词，并带着同一个阶段输入再次调用模型。加载后的正文供该节点在本次问答中的后续阶段复用。每个节点首次加载时会多调用模型一次。若模型服务不接收 `tools` 参数，可设置 `AGENT_SKILL_TOOL_MODE=text`，使用 JSON 文本动作，例如 `{"load_skill":"tree-analyst"}`。只提供文本回调的外部宿主也使用这种方式。

树内 `main` 当前只有最终回答阶段，在 `analyst` 交付汇总后开始。父子任务分派、等待和回传由 Tree 调度器执行。

每个 Tree 阶段从提交到线程池起最多运行 90 秒，可用 `AGENT_TREE_STAGE_TIMEOUT_SECONDS` 配置。Skill 加载、父节点补充和子节点重试共享这个预算。超时的 `POST /ask` 返回 HTTP 504，带 `agent_id`、从 0 开始的 `stage_index` 和会话编号。正在运行的线程可能在网络请求返回前继续占用执行槽位，迟到结果会被丢弃。

节点缺少必需信息时可返回 `{"status":"needs_clarification","question":"需要补充的具体问题"}`。调度器请直属父节点依据现有材料补充，并让子节点重试一次。若仍需用户提供信息，`POST /ask` 返回 HTTP 200、`status=needs_clarification`，并在 `answer` 中给出澄清问题。补充后，将原问题和新增信息作为一次新请求提交。

可通过 `AgentSpec.stages` 给节点添加前置阶段。每个 `AgentStage` 有自己的任务指令，并可用 `wait_for` 指定这个阶段依赖的直属下级。前置阶段依次运行，每次模型调用开始前读取该节点前面阶段的输出和已到达的直属下级结果。调用期间到达的结果会进入下一阶段的输入。等待依赖时无需占用工作线程。节点的最终阶段使用 `AgentSpec.task_instruction`，在前置阶段及所有直属下级完成后运行。

### 配置真实模型

服务启动时读取项目根目录的 `.env`。首次配置可以在 PowerShell 中从模板复制：

```powershell
Copy-Item .env.example .env
```

编辑 `.env`，填写模型服务提供的地址、模型名称和密钥：

```dotenv
AGENT_MODEL_BACKEND=openai_compatible
MODEL_BASE_URL=https://api.openai.com/v1
MODEL_NAME=你的模型名称
MODEL_API_KEY=你的密钥
```

保存后运行 `python -m agent_harness.server`。也可以在同一文件中设置 `AGENT_MODE=multi` 和 `AGENT_COMMUNICATION_TOPOLOGY=tree`。修改后需要重启。终端中已设置的同名环境变量优先于 `.env`，没有设置的配置继续使用程序默认值。`.env` 支持 UTF-8 的逐行 `KEY=VALUE`、注释和单引号或双引号包裹的值，值按字面读取。`.env` 已加入 Git 忽略规则。

模型地址可填写任意提供 `/chat/completions` 兼容接口的服务。单 agent 模式每次问答调用模型一次，默认 Tree 问答调用五次，其中提纲、资料整理和约束检查可以同时运行。`HOST`、`PORT` 和 `AGENT_DB_PATH` 可覆盖默认监听地址、端口和数据库路径。

## API 示例

在另一个 PowerShell 终端调用：

```powershell
$body = @{ question = '请解释什么是黑板架构' } | ConvertTo-Json
$result = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/ask' -Method Post -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($body))
$result | ConvertTo-Json -Depth 8
```

返回 `conversation_id`、`answer` 和为接口兼容保留的空对象 `agent_results`。Tree 成员由服务端配置，问答请求仅需传入 `question`。提供 `agents` 字段会返回 400。

```powershell
Invoke-RestMethod "http://127.0.0.1:8000/conversations/$($result.conversation_id)"
Invoke-RestMethod "http://127.0.0.1:8000/conversations/$($result.conversation_id)/messages"
Invoke-RestMethod 'http://127.0.0.1:8000/agents'
Invoke-RestMethod 'http://127.0.0.1:8000/health'
```

Tree 的通信由运行器在内存中完成，向 `POST /messages` 手动写入消息会返回 409。旧会话的消息查询仍可使用。

## 跨 Harness 共享协作 Skill

独立会话使用两份规范，按拓扑选择 [Tree](.agents/skills/tree-session-collaboration/SKILL.md) 或 [Graph](.agents/skills/graph-session-collaboration/SKILL.md)。协作行为只在这些文件维护。插件负责原生唤醒、工具名和参数转换。内置问答 `/ask` 的角色 Skill 仍独立使用。

| 客户端 | 正文加载时机 |
| --- | --- |
| Codex | 自动领取消息附带对应 Skill 的名称和路径。手工回合可用 `$tree-session-collaboration` 或 `$graph-session-collaboration`。 |
| 独立 Python 会话 | 通过 `load_skill` 读取当前拓扑的规范。 |
| DSH 和 OpenCode 桌面插件 | 用户主动协作时调用无参数的 `tree_load_skill`。自动唤醒回合直接调用 `tree_claim_task`，按 `task.skill.body` 和 `task.skill.native_tools` 执行。空任务没有正文。 |
| DSH 的 ACP 模式 | 已领取后组装任务提示词时从相同文件读取规范，由适配器代为提交结果。 |

首次升级先重新启动宿主，再重载两个桌面插件。之后编辑正文，新领取的阶段或下一次主动加载会读到新版本。重复领取同一阶段复用原结果。插件不会把正文常驻到普通对话的系统提示词中。Skill 文件属于受信任的本地配置，正文会发送给执行协作的模型，请勿写入凭据。

适配新客户端时，使用本会话凭据请求 `POST /sessions/load-skill`，请求体为 `{}`，返回当前拓扑的 `name`、`description` 和 `body`。在 `POST /sessions/claim` 中同时传入 `include_skill=true` 和原有阶段标识 `expected`，即可在成功领取时取得该任务的规范。宿主根据任务记录选择拓扑，不接受客户端指定文件路径。缺失或损坏的文档会阻止此次领取，修复后再试。省略该标记时沿用原接口。

## 让两个已开的会话协作

启动本地服务后，在两个 PowerShell 窗口分别运行以下命令。两个会话可以先各自提问，聊天历史保存在各自的客户端进程中。

```powershell
python -m agent_sessions chat A
python -m agent_sessions chat B
```

额度暂停由服务自动管理。Codex 使用 App Server 的 `account/rateLimits/read`，同一轮只读一次本机账号状态。DeepSeek 和 OpenCode 使用原生额度错误携带的重置时间或重试间隔。服务按 Unix 秒保存计划，重启后继续。已知重置时间时到点复查，若仍明确受限则继续等待。没有可用状态时等待 60 秒，再用下一项真实工作验证（`trial`），再次限额则依次等待 120、240、480、960 秒，最多 1800 秒。不会为测试生成空对话。已接管的任务不会重新派发。

直属上级或同组 Hybrid 管理员可以调用 `request_recovery_probe(session_id=目标会话ID)`（桌面插件为 `tree_request_recovery_probe`，HTTP 为 `POST /sessions/quota-probe`）。检查返回的 `presence.quota_probe`，其中 `reset_at` 是原生重置时间，`next_probe_at` 是宿主计划时间。Codex 有明确重置时间时可以请求提前只读复查，每节点至少间隔 60 秒。其他请求合并到已有计划。请求不会强制解除暂停，手动解除仍只允许本节点或面板用户。节点自行报告限额时使用 `control_node(action="suspend", reason="usage_limit_exceeded")`。

在第三个窗口运行 `python -m agent_sessions bind A B`。随后在 A 窗口用自然语言要求模型委托，例如「请让子会话核对这份方案，再汇总结果」。A 通过 `delegate` 委托后可以继续处理其他输入。B 在后台领取任务，收到 `submit_result`、`request_clarification` 和 `decline_task` 工具。回包到达后，A 在当前阶段结束时按任务编号续跑原问题。澄清有可靠信息时 A 可自动补充，也可由用户输入 `/clarify 任务ID 补充信息`。`/inbox` 可查看事件，`/step` 可手动推进，`/delegate B 任务` 可手动下发任务并自行查看结果。配置 `AGENT_SKILL_TOOL_MODE=text` 时使用文本动作。改用其它本机服务端口时，在子命令前加 `--port 端口`。

后台客户端每 0.5 秒检查一次收件箱。主会话允许最多 8 条尚未处理确认的子任务回包，可在服务端用 `AGENT_SESSION_INBOX_CAPACITY` 调整。回包包括产物、澄清、拒绝和失败说明。容量用尽时，宿主代表收件会话报告 `busy`。子会话可以结束已开始的阶段，把完工结果暂存在自身进程内，暂停领取下一项任务。主会话在阶段边界处理并确认回包，腾出空位后宿主报告 `ready`。子会话先补发缓存，再领取任务。超时、取消等控制事件继续传递。缓存默认最多等候 300 秒，超时会产生 `delivery_timeout`。排队中的任务仍遵守独立的排队时限。

独立会话的任务指令、检查点、任务消息、回包和宿主接管的 FIFO 正文会以明文写入本机 SQLite。保护数据库、日志及备份，避免传递密钥。发起者的未确认回包不按时间删除。处理后通过任务或批次的 `acknowledge=true`、确认事件或推进已读游标释放收件位。同步汇总和结束上游阶段也会自动确认所属的依赖回包。确认后的正文默认保留 60 秒，普通未读消息默认 900 秒，活跃任务依赖和批次保护优先。对应配置为 `AGENT_SESSION_CONSUMED_PAYLOAD_TTL_SECONDS` 和 `AGENT_SESSION_UNREAD_PAYLOAD_TTL_SECONDS`。清理后任务记录仍在，`result` 为 `null`。长期不确认会占用收件位及存储空间。

### 暂停、恢复与接管

适用于独立会话 Tree 和 Graph。HTTP 路径均以 `/sessions/` 开头，携带当前会话 Bearer 凭据。Codex MCP 使用下表工具，DeepSeek 和 OpenCode 桌面工具增加 `tree_` 前缀。

| 调用者 | MCP 工具与 HTTP 路径 | 操作 |
|---|---|---|
| 本会话 | `control_node` / `node-control` | `action=suspend` 同时给出 `reason`，暂停本节点待领取、运行和等待下游的任务，拒绝新委派。可用后 `action=resume`，也可在面板点“恢复节点”。 |
| 直接发起者 | `control_task` / `task-control` | 携带 `task_id`。用 `suspend` 和 `reason` 暂停单项，`resume` 恢复。节点级暂停要先恢复节点。 |
| 直接发起者 | 同上 | 对已暂停的任务执行 `takeover`，再用 `inspect` 读取下一级回包，直到 `can_finish=true`。用 `finish` 和 `output` 提交汇总，结果标记 `taken_over_by`。 |

例如 X 委托 C，C 再委托 A、B。C 暂停期间 A、B 仍受各自时限约束。X 可接管 C 这一项的汇总，重复查看会释放已读下游回包的收件位。接管后 C 无法再提交或恢复此任务。原绑定、工作目录和其他会话权限保持不变。若下游还需要澄清、续时或恢复，优先恢复 C 处理。接管只负责汇总，不自动改派。暂停前应确认旧回合停止写入，宿主不能强制终止外部命令。恢复会沿用任务 ID 和 attempt，在重新领取时进入下一 stage，先检查已有产物、检查点和回包，避免重复执行。

有心跳的执行节点失联时自动暂停，心跳恢复后自动重新排队。明确的额度错误或手动暂停不会被心跳解除。适配器未提供可识别错误时，普通超时规则仍然适用。暂停冻结该任务的总预算，恢复时重新计算阶段时限。若上游运行或等待时到达硬截止且仍依赖暂停或被接管的分支，上游也会暂停，原因是 `downstream_paused`，由直接发起者显式恢复并取得一份默认任务预算。可通过收件箱的 `paused_tasks` 或任务状态查询。

如果 A 有两个已绑定的直属子会话，可对 A 说「让 B 核算成本，C 独立复核，然后汇总」。A 可以用 `delegate_many` 一次派发。两项共享一个批次 ID，各自领取及回包。内置客户端自动确认已到达的回包，等整组任务结束后汇总一次。有分支超时、拒绝或失败时，最终回包的 `missing` 字段列出影响交付的节点和状态。中间节点也能批量派发，宿主在各子任务有产物、终止状态或待澄清问题后恢复原委托。

批次中的回包确认后立即释放收件位。正文至少保留到整批结束后 15 分钟，可用服务端的 `AGENT_SESSION_BATCH_RESULT_TTL_SECONDS` 调整汇总保留期。自动处理澄清失败时，内置客户端最多尝试三次，期间可继续确认其他回包。三次均失败时，终端显示原始澄清问题和手动补充命令。

要使用三层动态 Tree，启动 A、B、C 后分别运行 `python -m agent_sessions bind A B` 和 `python -m agent_sessions bind B C`。B 执行 A 的委托时可用 `delegate` 向 C 下发一项子任务。宿主把 B 的原委托置为等待状态并释放其执行槽，B 可以继续处理其他输入或委托。C 回包后，B 在原任务的新阶段收到 `task.subtask_results`，可以澄清、继续派发下一项子任务，或向 A 交付。每个阶段有独立执行时限，等待子任务的时间由该子任务自己的队列、执行和送达时限管理。

### 执行软超时与硬截止

独立会话 Tree 和 Graph 共用宿主时钟。单次问答 `/ask` 和适配器内部的网络请求仍按各自时限处理。每次领取返回阶段、总预算和硬截止的时间戳及剩余秒数。以 `get_task_status` 的最新结果为准。

| 时点 | 默认值 | 处理 |
|---|---|---|
| 阶段提醒 | 领取后 90 秒 | 进入 `overdue`，维持执行资格和工作区占用。可回包、沟通或申请续时，不重复派发。 |
| 总预算提醒 | 首次派发后 600 秒 | `alert=budget_exhausted`，通知上级，不再允许发起新分工。执行者可继续提交结果。 |
| 硬截止 | 总预算结束后 120 秒 | 到达 `hard_deadline_at` 即拒绝该阶段的迟到结果，通常以 `overall_timeout` 结束。直接发起人可通过任务状态或 `control_task(action="inspect")` 只读提取已完成的直属下游成果，确认前保留。 |

`AGENT_SESSION_TASK_TIMEOUT_SECONDS` 和 `AGENT_SESSION_HARD_GRACE_SECONDS` 分别配置总预算与执行宽限期。总预算包括排队、等待和执行时间，任务可单独设置更短预算，下级受上游限制。宽限期随任务写入数据库，重启不会重置计时。未领取、待重新领取、待审批、待澄清及客户端自行缓冲仍有各自的超时条件，可能更早终止。暂停和接管的保护规则见上节。

直接发起者可向 `control_task` 传入 `action="extend"`、`task_id`、最新 `alert_seq` 和 `seconds`，从现在起重设当前阶段预算，必要时一并推迟总截止，受总上限及上游约束。网页中可为软超时的顶层任务续时 120 秒。重复使用旧提醒会被拒绝。执行方主动申请加时则沿用审批流程，交回本阶段后重新领取。总预算耗尽后，审批必须一并补足总时限。已启动的外部请求可能有独立超时，宿主无法强制它继续或停止执行。

`overdue` 只说明时间到达。参考 `last_child_message_at` 以及最新进度，必要时核对原生回合。适配器的 `worker_presence` 仅表示连接。匹配到原回合的明确额度错误时暂停并记录 `usage_limit_exceeded`，心跳丢失则记录 `worker_offline`。二者都不应仅凭沉默推断。

额度暂停由服务自动管理。Codex 使用 App Server 的 `account/rateLimits/read`，同一轮只读一次本机账号状态。DeepSeek 和 OpenCode 使用原生额度错误携带的重置时间或重试间隔。服务按 Unix 秒保存计划，重启后继续。已知重置时间时到点复查，若仍明确受限则继续等待。没有可用状态时等待 60 秒，再用下一项真实工作验证（`trial`），再次限额则依次等待 120、240、480、960 秒，最多 1800 秒。不会为测试生成空对话。已接管的任务不会重新派发。

直属上级或同组 Hybrid 管理员可以调用 `request_recovery_probe(session_id=目标会话ID)`（桌面插件为 `tree_request_recovery_probe`，HTTP 为 `POST /sessions/quota-probe`）。检查返回的 `presence.quota_probe`，其中 `reset_at` 是原生重置时间，`next_probe_at` 是宿主计划时间。Codex 有明确重置时间时可以请求提前只读复查，每节点至少间隔 60 秒。其他请求合并到已有计划。请求不会强制解除暂停，手动解除仍只允许本节点或面板用户。节点自行报告限额时使用 `control_node(action="suspend", reason="usage_limit_exceeded")`。

在第三个窗口运行 `python -m agent_sessions unbind A B` 会取消未领取的任务。已领取任务的结果仍回到记录里的父会话。领取由服务原子处理，同一子会话同时最多运行一个已领取的委托。任务默认排队或等待澄清各最多 300 秒，领取后使用 `AGENT_TREE_STAGE_TIMEOUT_SECONDS`。服务重启后恢复持久化的任务、暂停状态、确认游标和暂存队列。正常任务的截止时间不会因重启自动顺延。升级前没有正文的未完任务会标为 `interrupted`。终端客户端的会话凭据保存在 Git 忽略的 `data/agent-sessions/`。

动态会话的系统提示包含会话角色、协作 Skill 的描述和当次可用工具。进入委托阶段后，节点先调用 `load_skill`，客户端把正文作为工具结果交给节点，再提供执行工具。文本模式下正文放入同一阶段的 `skill_result` 任务字段。

会话启动时，客户端登记所用的模型后端和型号，并给真实模型一次调用 `publish_profile` 的机会。模型根据本次系统角色声明角色、能力、特质、交付物及局限。可用 `python -m agent_sessions chat B --role "约束审核员，负责检查输出格式"` 指定本次启动的角色。A 的 `children` 会携带已绑定下级的档案，委托权限仍按绑定校验。

用 `python -m agent_sessions catalog A` 或在 A 窗口输入 `/catalog` 查看本地公开档案。用 `chat B --private` 将 B 从目录隐藏，已绑定父会话仍能看到 B 的档案。`--discoverable` 可重新公开，省略时保持已有设置。`--no-profile` 可跳过模型自我介绍，未发布的档案显示为空，仍可聊天和绑定。

目录和直属节点快照分别提供模型自述的 `profile`、本机运行时登记的 `host_capabilities` 和在线状态 `presence`。知识库只登记运行时实际挂载的名称、适用范围和查库工具。登记的信任范围是注册会话的本机运行时。工作进程每 5 秒续约，租约为 30 秒，正常退出会主动撤销。宿主拒绝向已知离线节点派发新任务。尚未发送过心跳的旧客户端显示为 `unknown`，仍可领取委托。

### 用模板或自定义树管理协作组

各会话启动后，在终端创建协作组。第一个会话是组的根节点，宿主只给它开放调整拓扑的工具。

```powershell
python -m agent_sessions tree create A B C D --template star
python -m agent_sessions tree show A
```

此后使用真实模型时，可在 A 的窗口说「换成链型，按 A、B、C、D 排列」「设置为 A 管 B 和 C，B 管 D」或「把 D 从 B 移到 C」。每次修改都按当前版本校验并一次性应用。`/tree` 显示实际关系。星型可沿用当前接入树的成员，链型须明确顺序；自定义树可让部分成员待命，后续仍可把它们挂回树。组的根和成员在创建时选择。只有组内已登记的会话能被挂接。

终端也可直接修改，适合演示模式或脚本。

```powershell
python -m agent_sessions tree set A chain --order A B C D
python -m agent_sessions tree set A custom --edge A:B --edge A:C --edge B:D
python -m agent_sessions tree move A D C
```

组内绑定由根节点统一修改，未入组的会话仍可用原有 `bind` 和 `unbind`。创建协作组时可接管成员之间已存在的绑定，有组外绑定的成员需要先解除外部关系。切换树时，已领取任务沿用原回传路径，其续跑和回包依照原接收者的收件状态。被移除的绑定上的未领取委托会取消。内置 Agent 若用过期的拓扑派发任务，会刷新当前直属节点并重新决定一次。

外部客户端可以接入同一组本机接口：

| 接口 | 用法 |
| --- | --- |
| `POST /sessions` | 提交 `label`，获得 `session_id` 和 `token`。后续请求通过 `Authorization: Bearer <token>` 识别会话。 |
| `POST /sessions/runtime` | 本机运行时登记 `backend`、`model_name`、可选的 `discoverable` 和已挂载知识库 `knowledge_bases`。 |
| `POST /sessions/presence` | 工作进程用 `lease` 和 `active` 注册、续约或撤销在线状态。 |
| `POST /sessions/profile` | 发布当前会话的 `role`、`capabilities`、`traits`、`deliverables` 与 `limitations`，除角色外其余字段均为文本数组。 |
| `GET /sessions/catalog` | 使用本地会话凭据查看公开会话的配置和能力档案。 |
| `POST /sessions/bind`、`POST /sessions/unbind` | 使用父会话凭据，JSON 携带 `child_token`。 |
| `POST /sessions/tree/create` | 以根会话凭据创建协作组，附其余会话凭据 `member_tokens`，以及 `star` 或 `chain` 模板。 |
| `GET /sessions/tree` | 读取当前会话所在协作组的成员、绑定和版本。 |
| `POST /sessions/tree` | 根会话提交 `template`、`revision`，星型或链型可附成员 `order`，自定义树附 `{parent_id, child_id}` 的 `links` 列表。 |
| `POST /sessions/tree/move` | 根会话提交 `child_id`、`parent_id` 和 `revision`，移动一个节点。空 `parent_id` 可将叶节点移到待命状态。 |
| `POST /sessions/delegate` | 使用父会话凭据，提交 `child_id`、`instruction` 和可选的 `context`。可带 `request_id` 用于重试，带 `topology_revision` 和 `binding_id` 校验派发依据，旧版本或绑定返回 `409 topology_changed`。从正在执行的委托中再派发时，携带 `upstream` 对象 `{task_id, attempt, stage}`。 |
| `POST /sessions/delegate-many` | 提交包含不同直属子会话的 `tasks` 数组，可带 `topology_revision`、`upstream` 和整批共用的 `request_id`。整批原子派发，返回 `batch_id` 和各任务 ID。 |
| `POST /sessions/batch-status` | 发起会话用 `batch_id` 查询各项状态，`finished` 表示整批已结束。`acknowledge=true` 确认当次读到的回包。 |
| `GET /sessions/inbox?after=序号` | 查看直属关系和本会话的新事件，下一次使用返回的 `next_cursor`。 |
| `POST /sessions/flow` | 空 JSON 启用按回包确认的容量控制。`after` 确认截至该位置的事件，`event_seq` 单独确认一条回包。响应返回当前 `busy` 或 `ready`。 |
| `POST /sessions/claim` | 使用子会话凭据领取下一任务，返回总截止时间、整项委托剩余秒数和本阶段剩余秒数。 |
| `POST /sessions/task-status` | 任务双方以 `task_id` 查询状态和当前回包。发起会话可指定 `acknowledge=true` 确认该回包。 |
| `POST /sessions/result-slot` | 子会话用 `task_id`、`attempt`、`stage` 检查回传时机。收到 `busy` 后在本地缓存，服务端记录等待送达的状态。 |
| `POST /sessions/result` | 使用子会话凭据，以 `task_id`、`attempt`、`stage`、`status` 和 `content` 提交。第一阶段可省略 `stage`。 |
| `POST /sessions/clarify` | 使用父会话凭据提交 `task_id` 和 `context`，允许子会话重新领取一次。可传 `event_seq` 校验要回复的澄清事件。对子任务澄清时附当前上级委托的 `upstream` 对象。 |

## 通过 MCP 接入外部客户端

适配器使用本机 stdio，继续通过项目的本机 HTTP 服务处理任务。项目自带客户端可使用原接口。MCP 依赖可装在独立的 Python 3.11 或更新版本环境中。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-mcp.txt
```

先启动本机 Harness。使用预配置多 Agent 流程时启用 `AGENT_MODE=multi` 和 `AGENT_COMMUNICATION_TOPOLOGY=tree`。支持 `mcpServers` 配置的客户端可以使用以下示例，将路径和端口换成实际值。

```json
{
  "mcpServers": {
    "agent-collaboration": {
      "command": "C:/path/to/project/.venv/Scripts/python.exe",
      "args": ["C:/path/to/project/agent_mcp.py", "--port", "8000"]
    }
  }
}
```

默认的 `--harness python` 模式提供预配置问答工具 `run_tree` 和 `run_graph`，按宿主问答模式选用。接入独立会话时，为每个 MCP 实例指定自己的 `--session`，或通过进程环境变量 `AGENT_MCP_SESSION_TOKEN` 提供已注册会话的凭据。Codex 桌面端的共享 MCP 从本轮线程元数据解析调用者。Tree 用 [Tree 会话 Skill](.agents/skills/tree-session-collaboration/SKILL.md)，Graph 用 [Graph 会话 Skill](.agents/skills/graph-session-collaboration/SKILL.md)。

已有会话通过 `get_tree` 查直属关系，通过 `delegate` 和 `delegate_many` 派发，通过任务或批次状态工具读取和确认回包。子会话可用 `claim_task` 领取，用 `return_task` 交付、询问澄清或说明无法完成的原因。改树时，根会话传入 `get_tree` 返回的版本。

一次向多个已绑定会话分工时用 `delegate_many`，再用 `get_batch_status(…, acknowledge=true)` 确认逐步到达的回包。`status="finished"` 表示整批已结束，汇总时仍需逐项检查 `status` 和 `result`。

中间节点派发时携带当前阶段的 `upstream`。默认同步等待，宿主逐份收集同步分支的结果并释放收件位，等齐后再唤醒中间节点。设置 `background=true` 时，中间节点可以继续工作，处理下级澄清或加时后，回执中的 `upstream_status=running` 表示当前阶段仍可使用。用 `read_task_updates` 读取更新，处理后传入返回的 `next_after` 作为下一次的 `after`。无独立工作时用 `wait_task_updates` 等待第一条更新。

上游结束、超时或正式请求澄清时，宿主取消该次尝试仍未完成的关联下级，阻止旧任务继续领取和回传。需要保留分工时可用 `send_task_message` 提问。取消无法撤销此前已经发生的外部操作。

Codex、DeepSeek Harness 和 OpenCode 回传时，`buffered` 且 `auto_retry=true` 表示宿主已接管结果，适配器停止重传。三个来源共用按接收会话划分的独立 FIFO，按首次成功暂存的顺序补传。确认或清理释放收件位后，只补传该接收者当前能容纳的数量。重复提交不会改变队列位置，宿主已接收的暂存正文持久化到 SQLite，重启后可继续按容量补送。显式取消或上游终结仍会移除相关暂存项。未返回自动补传标记的客户端仍需自行缓存和重传。

### 共享工作区

#### 文件级声明

可在单次委派、批量委派每一项或 Graph 每项请求内填写文件清单。网页直接派发时展开「指定文件」，一行一个文件。路径相对于**执行者**登记的工作目录，例如

```json
{
  "workspace_access": "write",
  "write_files": ["src/main.py", "tests/test_main.py"],
  "read_files": ["settings.json"]
}
```

- 可写文件也允许读取。同名文件的两个读者可以同时工作，有写入时互斥。不同写文件可以并行，即使共享只读依赖。纯读取用 `workspace_access=read` 和 `read_files`。重命名需包含原路径和新路径。
- 每份清单最多 64 项，每项最多 512 字符。支持尚未创建的文件。拒绝绝对路径、目录、通配符、路径跳转和解析后越过工作目录的链接。路径在派发和领取时校验，工作目录或解析目标改变时显示 `workspace_changed`，原时限继续计时。
- 两份清单都为空时保留整目录保护。写入范围不明确或命令可能生成未列出的缓存、构建产物时，请用整目录模式。文件声明用于调度，不能阻止执行者违反声明，也不能隔离原生用户消息和宿主外进程。

#### 目录级声明

Tree 和 Graph 在同一宿主内按实际登记的绝对工作目录协调执行。单项和批量委派的每个任务均可设置 `workspace_access`，网页直接委派时也可选择。默认 `write` 独占重叠的目录，`read` 只允许无写入的工作，可与其他只读任务同时运行。子目录与父目录互斥，同级独立目录仍可并行。正在排队的冲突任务显示 `workspace_busy`，排队和总时限继续计时。

工作区占用和任务的 running 阶段同时生效。等待、回传、超时、取消都会让出工作区，续跑时重新检查。异步派发收到 `workspace_notice` 后，在完成当前写入并停止后台写入进程后用 `wait_task_updates` 或 `tree_wait_updates` 交出阶段。只读任务的下游也必须声明只读。

这是委托调度约束。无有效目录时 `workspace_guarded=false`。直接用户回合、独立进程、工作区外的共享文件或端口以及超时后仍存活的进程不受控制。只读要求由执行者遵守，仍需独立目录或系统权限来强制隔离。

同一宿主可协调多个独立会话，各会话能并行执行，单个会话同时最多有一个运行中或等待回传的委托。SQLite 事务和进程内锁用于短时状态更新。一个数据库只运行一个通信宿主实例，避免多个进程各自维护不一致的消息正文、收件游标及暂存队列。

### 重试与容量

派发前用 `get_tree` 或 `get_graph` 查看接收者的能力范围、限制、`queued` 和 `busy`。优先核对宿主登记的知识库，再参考节点自述。每增加一个接收者就增加一项任务和一次回包，排队和模型开销另计。已满足要求时停止查询，按需保留独立复核和冲突仲裁。

`query_context.recent_queries` 仅列出本会话在当前有效绑定下最近 12 项外发任务，附状态、关联上游和最多 120 字的原指令预览。预览沿用正文保留规则，过期后为空。复用前需核实原任务、上下文、时效及结果。系统不会凭文字相似自动合并任务。详见[通信实验说明](experiments/communication_lab/README.md)。

- Tree 面板会阻止移出仍需续跑的成员。先等任务完成或明确取消。Codex 和 DeepSeek 桌面适配器确认唤醒回合结束且任务仍未领取后，每阶段最多补唤醒两次。Codex 无法核实回合时会提示检查，请在原对话核对待办并领取，排队时限仍然有效。
- 同一任务、尝试和阶段的正式回包丢失响应时，可原样重试。已接收的相同状态和正文只生成一次事件，修改内容会冲突。任务内消息可传 `request_id`，同一次发送的重试沿用原值，新消息使用新值。
- 每项任务按发送方向分别限 64 条消息、128 KiB UTF-8 正文。进度消息在该方向累计达到 56 条或 96 KiB 后停止接收，为问答和补充留出容量。超过限额时会明确拒绝，仍可提交正式回包。
- Tree 的 `/sessions/delegate-many` 和 Graph 的 `/sessions/graph/request` 允许整批 1 MiB UTF-8 JSON，其他会话请求上限为 64 KiB。单字段限制仍适用。超限整批拒绝，调用方可压缩材料或自行拆批。

父节点可以在 `delegate` 或 `delegate_many` 的各子任务上设置 `stage_timeout_seconds` 和 `task_timeout_seconds`。缺省阶段预算为 90 秒，根委托总预算为 600 秒。阶段从领取开始计时，总预算从派发开始计时。`AGENT_SESSION_MAX_TASK_TIMEOUT_SECONDS` 限制可申请的预算（默认 1800 秒），下级仍受上级剩余总时限约束。子节点可从领取结果读取阶段和总剩余时间。

子节点可在阶段截止前提交加时请求和已取得的进展。父节点可在 MCP 中使用 `decide_time_extension`，也可在 Tree 面板的任务卡上批准或拒绝。获批后沿用原任务 ID 并进入新阶段。审批和重新排队仍占用总预算。

HTTP 和 MCP 客户端可以给每次新派发传唯一的 `request_id`。派发结果未知时，保留原 ID 和原参数重试。宿主返回同一会话在首次派发时获得的任务或批次 ID，并在接到重放时沿用原派发。相同 ID 用于不同参数时返回 `409 request_id_conflict`。内置客户端和 MCP 适配器在一次调用内自动复用同一个 ID 重试，查询实时状态使用任务或批次状态接口。

### 在浏览器中组织已有的 Codex 对话

在开发版根目录运行 `.\.venv\Scripts\python.exe -m agent_harness.instances start dev --open` 可启动或复用开发版服务。快捷入口启动的服务日志位于 `data/tree-launch.log`。

在项目根目录启动本机服务后，打开 [Tree 协作面板](http://127.0.0.1:8000/tree-panel)。面板通过本机安装的 Codex CLI 获取已保存的会话列表。它会保留所选 Codex 原线程的身份，即使重启 Python 服务也可以重新打开已保存的协作组。

在侧栏点击「添加历史会话」，选择 Codex、DeepSeek 或 OpenCode，再搜索会话并点击「加入侧栏」。侧栏选择保存在当前浏览器，当前协作组的成员也会自动显示。「取消常用」只移除侧栏收藏。勾选会话或点击「接入」并保存后，才建立绑定。安装 OpenCode 插件后，勾选会话并保存绑定即可登记原会话。安装步骤见 [OpenCode 适配说明](tree_node_opencode/README.md#从-tree-面板接入多条原会话)。

1. 新建 Tree 组时，选中至少两个会话。任一已接入的会话都可以设为主会话，支持全部由外部节点组成的树。选择星型、链型或自定义关系后保存。链型把根放在第一位，其他成员按选取顺序排列。已保存的 Tree 保持原根，换根前先处理未完成任务，再解除绑定并重新建组。
2. 对于 DeepSeek 和 OpenCode，重载原生插件后直接在原会话要求分工。插件通过 `tree_load_skill` 读取共享规则，通过 `tree_list_children` 核对身份和直属下级。单项和多项均用 `tree_delegate_many`，返回任务 ID 时用 `graph_task_status`，返回批次 ID 时用 `graph_batch_status`。这两个查询工具在 Tree 和 Graph 中通用。仅根节点可按用户要求调用 `tree_configure` 或 `tree_move_node`。
3. 用户直接向中间节点提出独立任务时，它可以调用自己的直属下级，回包由该节点处理并回复用户。执行上级委托期间的分工须关联当前领取阶段，沿用上级预算。独立任务不进入根节点的任务列表。

如果组中包含 Codex 会话，还需配置这些会话的运行位置。

1. 选择「Codex 桌面端」后保存。新协作组默认选择桌面端，旧组可以打开后切换并保存。
2. 启动新版 Tree 服务，并重新打开 Codex 桌面应用以加载项目的 `.codex/config.toml`。在 Codex 会话的 `/mcp` 中确认出现 `tree_desktop`。该 MCP 按 Codex 提供的当前线程身份查找已保存的会话绑定。
3. 将「Codex 下级运行位置」选为「Codex 桌面端」并保存。确认项目的 `tree_desktop` MCP 已加载。然后在 Codex 会话用 `$tree-session-collaboration` 委托并查询回包，也可在面板查看结果。面板代管模式仍可用于由 Tree 恢复的后台会话。已有协作组保留原运行位置，切换后需保存绑定。

Windows 桌面模式下，任务或黑板提醒在原生队首等待 15 秒后，若会话状态为空闲或未加载，Tree 会通过 `codex://threads/<线程 ID>` 尝试打开原对话。这可能切换当前窗口。每条队列提交最多尝试一次，服务重启也不会反复打开。桌面端仍负责启动回合，Tree 不抢写入权或跳过排在前面的消息。请求打开后 30 秒仍停留在队首时，面板提示手动检查。在 `.env` 设置 `AGENT_CODEX_DESKTOP_ACTIVATE=0` 并重启服务可关闭自动打开，保留原队列投递。

桌面模式下，Tree 把领取消息加入原会话的 Codex 原生队列。由桌面 App Server 在会话空闲时执行该回合。直接在桌面输入的普通消息使用「设置 → 通用 → 后续消息行为 → 排队」。从 Tree 面板发普通消息时，在执行入口选择「发用户消息到原会话」下的目标，消息也进入同一个队列。原对话未加载时，消息可以留在队列等桌面打开，Tree 委托仍受排队和总时限约束。

非 DeepSeek 的外部 Harness 由对应适配器向同一个 Tree 服务登记并开放发现，再从「外部 Harness 节点」选择并保存。外部适配器自行领取任务，Codex 保存绑定后默认领取任务。

OpenCode 原会话使用 `tree_node_opencode/` 的服务端插件接入。先用 `python -m tree_node_opencode --list-sessions` 选定一条已有会话并登记；插件在原 OpenCode 服务内把 Tree 唤醒消息以 `delivery: "queue"` 排入同一会话，原会话回合开始后才领取 Tree 任务，回包只取该委托的显式结果。完整配置、Windows 启停和实测记录见 [tree_node_opencode/README.md](tree_node_opencode/README.md)。

DeepSeek 桌面对话优先显示本机保存的对话标题，标题缺失时显示首条用户消息摘要。解析 Zstandard 会话记录需要本机 Node.js 的 Zstandard 解压功能。

「DeepSeek 桌面对话」列出本机桌面目录中已保存、未归档的原对话。点击「接入」并保存绑定后，面板启动对应适配器。Windows 版 DeepSeek Harness 0.2.2-rc.5 的会话写入锁可只读查询，命中已占用的锁时列表显示 BUSY。显示 BUSY 的对话也能绑定和接收委托，适配器取得写入权后才领取，阶段时限从领取开始。等待过久会按 Tree 的排队或总时限结束。桌面回合结束后，桌面端可能仍保留写入锁。

已绑定的 DeepSeek 原会话离线时，在对话卡片点「启动适配器」。需要移出协作组时，在同一张卡片点「移出」并保存绑定。状态文件和启动日志分别保存在 data/tree-node-dsh/ 和该目录的 launch-logs/。

面板可代表根节点直接向指定直属下级发出 Tree 委托。「由主会话决定分工」的网页消息入口仅支持 Codex 主会话，其他主会话请在各自原窗口接收用户指令。

本版使用面板管理的 Codex App Server 连接。请避免同时用另一个 App Server 在同一条原线程上发起工作。启用后只为组内委托、领取和回传配置工具审批，其余操作沿用 Codex 权限。任务仍按 Tree 的排队、阶段及总时限执行。

若面板显示「等待释放」，另一 Codex 客户端还持有原对话的写入权，空闲时也可能继续持有。等正在执行的回合结束后，退出占用该对话的 Codex 桌面应用或终端会话，保留浏览器面板和 Python 服务。面板会继续尝试接入，已保存的绑定可以直接使用。

### 通过终端接入已有的 Codex 对话

把协作身份分别交给各个 Codex 对话。以下示例在项目根目录运行，假设本地 Harness 已启动且使用默认端口 8000。

```powershell
.\.venv\Scripts\python.exe -m agent_sessions register A
.\.venv\Scripts\python.exe -m agent_sessions register B
.\.venv\Scripts\python.exe -m agent_sessions register C
.\.venv\Scripts\python.exe -m agent_sessions tree create A B C --template star
```

在各自的终端用 `codex resume` 继续原对话，并传入该对话的本地协作身份。下面是 A 的例子，B 和 C 分别换成自己的名称和线程 ID。省略最后的线程 ID 会打开会话选择器。避免在两个客户端同时操作同一个原线程。

```powershell
$treeRepo = (Get-Location).Path.Replace('\', '/')
$treeName = 'A'
$treeThread = '<A 的 Codex 线程 ID>'
codex resume -C $treeRepo --ask-for-approval on-request `
  -c "mcp_servers.tree_sessions.command='$treeRepo/.venv/Scripts/python.exe'" `
  -c "mcp_servers.tree_sessions.args=['$treeRepo/agent_mcp.py','--harness','codex','--session','$treeName']" `
  -c "mcp_servers.tree_sessions.default_tools_approval_mode='writes'" `
  $treeThread
```

本仓库的 [已有会话协作 Skill](.agents/skills/tree-session-collaboration/SKILL.md) 由 Codex 发现。先在每个对话里请它用 `get_tree` 核对自己的会话 ID 和角色，然后依次完成一次收发：

1. 在 A 输入「`$tree-session-collaboration` 向 B 委派一次成本核算，向 C 委派一次独立复核，并给我批次 ID。」
2. 在 B 和 C 分别输入「`$tree-session-collaboration` 领取我的待办委托，处理并回传结果。」
3. 回到 A 输入「`$tree-session-collaboration` 检查刚才的批次并汇总已有回包。」

Codex 首版通过对话回合领取和回传。若 Codex 提示审批 MCP 写操作，在对应对话中确认本次任务。MCP 连接会续约在线状态，在线表示工具可达。已有会话的任务仍按首层委托总时限排队及执行。

## 测试

### 十题 Tree 通信测试

在项目根目录运行 `python -m experiments.tree_smoke.run`。题目和参考答案位于 `experiments/tree_smoke/questions.json`。默认使用模拟模型验证调度和记录方式，结果用于检查通信。配置好真实模型后，可以加 `--live` 记录真实通信：

```powershell
python -m experiments.tree_smoke.run --live
```

每次开始测试都会清空上一轮的 `data/tree-smoke/trace.jsonl`。文件按事件实时写入，包含每个节点的阶段任务、接收到的直属子结果、输出与回传对象、阶段耗时和错误类型。可在测试期间用 `Get-Content -Encoding utf8 -Wait data/tree-smoke/trace.jsonl` 查看新事件。同一阶段只有 `stage_started` 时，表示该阶段尚未记录完成或失败。测试目录在 Git 忽略范围内。

五题分析集可用 `python -m experiments.tree_smoke.run --suite analysis --live` 运行，独立写入 `data/tree-smoke/analysis-trace.jsonl`。两组日志的 `task_dispatched` 事件都记录下发的父子节点、原问题和阶段指令。`source=configured_tree` 表示任务由调度器按预配置下发。

### 本地自动测试

```powershell
python -m unittest discover -s tests -v
```

测试使用本地伪模型，覆盖叶子并发、逐级交接、提示词分离、SQLite 会话持久化、树结构校验和模型失败状态。便携版 Python 可以使用：

```powershell
& "$env:TEMP\agent-harness-python-3.13.7\python.exe" -c "import sys, unittest; sys.path.insert(0, '.'); unittest.main(module=None, argv=['unittest', 'discover', '-s', 'tests', '-v'])"
```
