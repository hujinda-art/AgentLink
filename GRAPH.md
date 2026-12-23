# Graph 平级协作

同一个本机协作服务可以同时托管多个 Tree 和 Graph 组。每条原会话同时属于至多一个组。Graph 没有固定根节点，每个会话都可以向直连邻居请求工作，也可以接受或拒绝邻居的请求。一次请求有发起者和执行者，这两个角色仅在该任务内有效。

## 用已有的桌面对话开始

1. 在 Windows 双击 `启动 Tree.cmd`，或在项目根目录执行 `.\.venv\Scripts\python.exe -m agent_harness.server`，打开[会话协作面板](http://127.0.0.1:8000/tree-panel)。
2. 选择「新建协作组」或打开要切换的现有组。通过「添加历史会话」加入 Codex、DeepSeek、OpenCode 的原会话，外部会话按面板提示接入。选择「Graph · 平级」，勾选 2 至 32 个节点。
3. 选择布局。全连接允许任意两人直接通信。环形按选中顺序连接相邻节点并首尾闭合。自定义允许不连通的部分，未连线的节点无法发起或接收新请求。依次点击两个节点可增加或删除双向连接，拖动只改变本浏览器的显示位置。
4. 默认由用户在网页管理连接。可选一个会话为管理员，授权它按用户要求调整现有成员间的连接。管理员与其他会话具有相同的任务和消息权限。
5. 保存绑定后，Codex 默认在原会话队列领取请求。选择桌面运行位置时，保留相应的桌面对话。DeepSeek 和 OpenCode 由各自的原生插件接收任务。已运行的旧版插件需要重载才能使用新工具。
6. 从任一成员发起协作。网页「协作与消息」可直接指定发起者、接收者及预算。也可以在 Codex 原会话使用 [Graph Skill](.agents/skills/graph-session-collaboration/SKILL.md)。

例如，在已连接两个邻居的 Codex 会话中输入下面的要求。

> $graph-session-collaboration 请查看当前图，让一位邻居只读核对接口，另一位邻居只读检查测试。我需要你同时核对使用文档，谁先回就先处理谁，最后在这里汇总。请勿改动文件。

**普通消息** 会进入对方收件箱。广播只发给自己的直连邻居，每位一次。接收方用收件工具主动读取，空闲对话不会单凭一条普通消息开始模型回合。要让对方开始新工作，请发 **协作请求**。在网页发送补充信息时选择「关联话题」，可以唤醒正在等待该话题更新的任务。模型已经在生成的文本只能在下一次读取工具结果时利用新信息。

保存新连接后，尚未首次领取且失去连接的请求会取消。已领取任务仍沿原路径回传。涉及正在执行、等待回包或等待澄清的成员时，移出成员、解除图或切换模式须等相关任务结束。发现别处已修改协作组时，面板会暂停使用旧版连接，点击「重新载入」取得最新结构。这会丢弃尚未保存的编辑。

## 已注册的 Python 会话

下面的命令在项目根目录执行。先分别在三个终端打开会话，随后可在另一个终端组图。

```powershell
python -m agent_sessions chat A
python -m agent_sessions chat B
python -m agent_sessions chat C
```

```powershell
python -m agent_sessions graph create A B C --template mesh --manager B
python -m agent_sessions graph show A
python -m agent_sessions graph set B custom --edge A B --edge B C
```

此时 A 和 C 分别只能直接联系 B。B 可以同时联系两者。任一会话内输入 `/graph` 查询邻居，输入 `/request B 请核对计算` 向邻居 B 发起任务，输入 `/mail` 查看消息。处理后用 `/mail 123` 确认至返回的 `next_after`，这里的 123 需换成实际序号。

省略 `--manager` 时，会话自身没有改图权限。要解除命令行创建的组，用户可执行 `python -m agent_sessions graph unlink A B C`。该命令需要全部成员的本地凭据。网页创建的组在网页解除。会话令牌仅在本地客户端和协作服务之间传递，避免贴入对话或提交到仓库。

## 工具与协议

Codex 的 Graph 工具复用会话 MCP。DeepSeek 和 OpenCode 的插件对接同一服务。原生插件自动附带已领取阶段的标识。下表的 HTTP 路径均以 `/sessions` 开头，使用当前会话的 Bearer 凭据。除查询图可用 GET 外，其余都提交 JSON。

| 用途 | Codex MCP | DeepSeek / OpenCode | HTTP 路径 |
| --- | --- | --- | --- |
| 查看图、邻居、能力、未读数、近期任务 | `get_graph` | `graph_get` | `GET /graph` 或 `POST /graph/describe` |
| 请求一人或多人交付成果 | `request_collaboration` | `graph_request` | `/graph/request` |
| 单发或广播 | `send_peer_message`、`broadcast_message` | `graph_send`、`graph_broadcast` | `/graph/send` |
| 读取并确认消息 | `read_graph_messages` | `graph_messages` | `/graph/messages` |
| 管理员改图 | `configure_graph` | `graph_configure` | `POST /graph` |
| 领取和回传 | `claim_task`、`return_task` | `tree_claim_task`、`tree_return_task` | `/claim`、`/result` |
| 查看任务或批次 | `get_task_status`、`get_batch_status` | `graph_task_status`、`graph_batch_status` | `/task-status`、`/batch-status` |
| 提问、补充、报告进展 | `send_task_message` | `tree_send_message` | `/task-message` |
| 读取更新或暂时交还本阶段 | `read_task_updates`、`wait_task_updates` | `tree_read_updates`、`tree_wait_updates` | `/task-updates`、`/wait-updates` |
| 澄清、申请和审批加时 | `provide_clarification`、`request_time_extension`、`decide_time_extension` | `graph_clarify`、`tree_request_time_extension`、`graph_decide_extension` | `/clarify`、`/extension-request`、`/extension-decision` |

### 一次请求的生命周期

1. 读取图，取得 `graph_id`、`revision` 和 `peers`。用直连邻居的 `session_id` 作为 `peer_id`。能力档案中的自述只用于选人。改图使用图 ID、版本、`template` 及可选的 `edges`，每条边写一次 `{source_id, target_id}`。
2. 向 `/sessions/graph/request` 发出请求。下列示例中的图 ID、版本、接收者和请求编号需换成当前值。每个目标在同一批次中最多出现一次。

```json
{
  "graph_id": "current-graph-id",
  "revision": 1,
  "request_id": "example-review-001",
  "tasks": [
    {"peer_id": "peer-b", "instruction": "核对接口", "stage_timeout_seconds": 180, "task_timeout_seconds": 600},
    {"peer_id": "peer-c", "instruction": "只读检查测试", "context": "仅检查现有测试"}
  ]
}
```

3. 整批同时成功或失败。收据中有 `topic_id`、`tasks[].task_id` 和可空的 `batch_id`。投递结果未知时按原参数和原 `request_id` 重试。换参数时用新编号，遇到 `topology_changed` 时先刷新图。
4. 领取后检查 `instruction`、`context`、`stage_remaining_seconds` 和 `remaining_seconds`。可用 `declined` 拒绝。执行中继续向邻居分工时，附上当前 `upstream = {task_id, attempt, stage}`，沿用同一话题。宿主会拒绝同一话题中形成循环依赖的请求，也会检查平行分支。普通消息可以双向往来。
5. 发出请求后当前阶段继续运行。用 `read_task_updates` 读取先到的进度、同话题消息或回包。无独立工作时调用 `wait_task_updates`，传已处理的 `after` 和进展 `progress`。收到 `updates_available` 就地处理，收到 `waiting_subtask` 才交回当前阶段。第一条相关更新会使任务可恢复，重新领取后读取 `update_checkpoint` 和 `task_updates`。
6. 阶段时间不足时申请加时，发起者审批，嵌套请求受上游总时限约束。任务结束、硬超时或正式请求澄清会取消该次尝试仍在进行的依赖请求。希望保留分工时用任务消息提问。
7. 发起者处理回包后传 `acknowledge=true` 释放容量。即使双方收件箱都满，因更新而唤醒的会话仍可恢复并处理已有回包。提交结果时仍会检查容量。Codex 收到 `buffered` 且 `auto_retry=true` 时由宿主在 SQLite 中暂存，收件位释放后自动补传。其他客户端沿用原任务、尝试和阶段标识自行重传。

**两种读取进度分开维护。** 消息收件箱和每项任务首次都传 `after=0`，此后各自使用刚处理完的 `next_after`。普通收件箱先确认消息，仍在等待的相关任务也能读到它。发消息须带 `graph_id`、`revision`、`request_id`、`text`，并选择一个 `peer_id` 或 `broadcast=true`，可带 `topic_id`。

普通消息用原参数和原 `request_id` 重试时，宿主保留原消息 ID 并报告当前状态。`queued` 表示仍可读取，`acknowledged` 表示已确认，`expired` 表示正文已过期。广播接收方状态不同时返回 `mixed`，按 `delivery` 查看各成员状态。重试不会重新投递。任务内消息及批量协作的限制见 [重试与容量](README.md#重试与容量)。

### 容量与重启

- 每次最多向 31 位不同邻居请求，单一话题最多建立 64 项任务、发送 128 条普通 Graph 消息。普通消息和回包各有容量限制，默认各 8 项。任一目标的普通收件箱满时整次广播不发送。
- 默认阶段上限为 90 秒，任务总预算为 600 秒，最大可设为 1800 秒。可以在请求中按工作量覆盖预算。排队也计入总时间，每次排队另有 300 秒上限。环境配置见 [.env.example](.env.example)。
- SQLite 保存任务和消息正文、确认游标及宿主 FIFO。普通未读消息默认 900 秒，未确认的任务回包跨重启保留。Graph 中直接请求者可以接管暂停的请求，图管理员没有额外的接管权限。详见[暂停、恢复与接管](README.md#暂停恢复与接管)。
- `AGENT_MODE=multi` 和 `AGENT_COMMUNICATION_TOPOLOGY=graph` 控制独立的 `POST /ask` 预配置问答，完整调用 7 次模型。网页协作组直接按保存的连接工作，无需改动这两个配置。

## 验证

以下命令使用本地测试会话。Python 主套件会在检测到 Node.js 时联测 DeepSeek 和 OpenCode 的真实适配器与临时 HTTP 服务，原生界面事件由测试模拟。MCP 测试需要安装 `requirements-mcp.txt`。浏览器测试另需 Playwright 和可用的 Chromium 或 Windows Edge。

```powershell
python -m unittest discover -s tests -q
python -m unittest discover -s tree_node_dsh/tests -t . -q
node --test tree_node_dsh/tests/desktop.test.mjs tree_node_opencode/tests/plugin.test.mjs
python tests/graph_panel_smoke.py
```

执行阶段软超时仍可继续回传。查看[执行软超时与硬截止](README.md#执行软超时与硬截止)了解提醒、加时、状态判断及硬截止后可取回的成果。
