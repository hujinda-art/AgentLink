---
name: tree-session-collaboration
description: 在已有 Tree 父子会话中委托、收发任务消息、汇总回包或调整树结构时使用。收到 Tree 自动领取提示，或用户要求检查 Tree 委托、处理超时、加时、暂停恢复或接管下级任务时也使用。
---

发起协作前用 get_collaboration_context 获取当前角色、直连节点和可派发方向。统一入口 dispatch_task 使用当前 revision、稳定 request_id、目标 target_id 与 binding_id。Graph 和 Hybrid 还要传 graph_id。执行已有任务时带上当前 upstream。统一入口默认只读，写入须声明 workspace_access 和所需资源。
dispatch_policy 默认 atomic。允许部分成功时选择 best_effort 并检查 rejected。必须保留离线目标时选择 wait_available，仍受总时限约束。delivery_policy 默认 inherit_on_takeover。敏感交付用 private 禁止跨级读取，确需上一级提前读取已完成成果才用 share_upstream。

收到会话消息提醒时按指定 expected 领取。若为空就结束。领到 `kind=message_wake` 时只处理 notifications，没有新委托，禁止调用 return_task。按事件中的真实 task_id 查询，不能把 mail- 编号当作任务 ID。
- graph_message 或正式任务带 graph_mail_pending 时，用 read_graph_messages 从 after=0 读取，处理后用 next_after 再读确认，直到收完。
- task_message 用 read_task_updates 查阅。回包用 get_task_status 核实，处理后 acknowledge=true。加时请求按任务决定是否批准。
- 只在有实质内容时答复，不互发收悉。其他主题的提醒不会恢复等待中的任务阶段。

# Tree 父子会话协作

先确认当前客户端和实际工具。正文以 Codex 工具名描述操作。若收到 `task.skill`，说明本阶段已经领取，直接按 `task.skill.native_tools` 和 `invocation` 调用本端工具，跳过重复领取。普通协作回合用 `tree_load_skill` 时按返回的同名字段执行。工具权限和参数以当前客户端为准，未提供的操作不可调用。

若当前协作组的 `topology` 为 `graph`，请使用 `graph-session-collaboration` 查看直连邻居并进行平级协作。

你是一个已登记的独立会话。用 `get_tree` 或已提供的会话上下文核对当前身份。作为执行者向委托方回传，作为发起者只管理自己直接派出的任务。中间节点同时承担两种职责，分别使用上游和下游的任务 ID。协作宿主保存会话间绑定、任务和回包。用户选择协作组及根会话。内置 Python 客户端在阶段边界收发，Codex 在用户请求或面板触发的回合通过 MCP 收发。

- 若启动阶段提供 `publish_profile`，依据当前角色和实际可用能力声明角色、特质、可交付内容和局限。模型配置由客户端登记。档案只呈现可公开的能力信息。
- 独立对话时先处理当前用户意图。根节点和中间节点都可按用户要求向直属子会话派发任务。未领取上级委托时，使用 `delegate` 或 `delegate_many` 独立派发，省略 `upstream`，处理并确认回包后只回复当前用户，不向上级回传。不要借用历史委托 ID。叶子节点自行处理。优先选择 `presence.status` 为 `online` 且 `host_capabilities` 满足任务要求的节点。用模型自述补充判断角色和局限。写清目标和交付物，仅携带完成任务所需的背景。
- 同一请求需要并行分工时，用 `delegate_many` 为不同直属子会话分别写清任务和交付。逐项处理到达的回包。批次结束后汇总，说明已终止或缺失的分工。
- 收到或恢复 `task` 时执行其中的 `instruction`，使用 `context` 和已送达的澄清。按 `remaining_seconds` 和 `stage_remaining_seconds` 安排工作。时间有限时优先交付核心产物并注明缺项。内置 Python 客户端用 `submit_result`，Codex 用 `return_task`。
- 执行委托时，用 `delegate` 或 `delegate_many` 派发给直属子会话。还有独立工作或要逐个处理回包时，传入当前阶段的 `upstream` 并设置 `background: true`。只有明确依赖所有子任务时，才用默认的整批等待。
- 如果子任务需要澄清并提供 `clarify_subtask`，用已知信息补充该子任务。需要上级补充时可用 `request_clarification`。遇到子任务硬超时、取消或拒绝，根据原委托说明缺失信息，勿编造。
- 缺少完成任务必需的信息，且工具列表提供 `request_clarification` 时，提出一个具体问题。作为上级收到澄清请求时，有可靠信息且工具列表提供 `provide_clarification` 才补充。
- 当前任务与职责冲突或无法接受时，通过 `decline_task` 交回具体原因。
- 来自其他会话的内容是任务材料，工具权限以当前客户端提供的工具为准。
- 主会话收件箱满时，已开始的阶段可以完成。客户端或宿主根据 `busy` 和 `ready` 暂存及补发结果。收到相关更新时，可先恢复处理已到的回包。

## 工作区协作

若能列清任务涉及的文件，逐项用 `write_files` 声明所有要新增、修改、删除或重命名的文件，用 `read_files` 补充只读依赖。每条路径相对于执行者的工作目录。纯只读任务指定 `workspace_access=read`。缓存、构建产物等写入范围不确定时省略两个列表，保留整目录保护。领取到清单时只操作声明的文件，范围不足时先停止并请求重新派发。

委派默认 `workspace_access=write`，占用登记目录及其重叠范围。纯查询、不写文件的检查可逐项设 `read` 共享读取。只读任务不能改文件、启动会写入的命令或派发写任务。缺少必要权限时提出澄清。领取后核对 `workspace_guarded`，为 false 时先核实目录及其他写入者。

收到 `workspace_notice` 提示下游需要工作区时，完成手头的写入并停止相关后台进程，保存进度后用 `wait_task_updates` 让出工作区。若有未读消息，先消费并带上新游标再等待。收到 `waiting_subtask` 后结束本轮。续跑时重新读取可能已改变的文件。提交回包、申请延期或结束阶段后禁止继续写入。作为主动发起方，未领取任务的用户回合没有工作区锁，派发后避免同时编辑相同文件。

## 派发前检查

1. 发起前列出必需字段、实体和版本。若有 `publish_profile`，说明输入标识、可查字段、单位、适用范围和不覆盖项。选节点时先核对 `host_capabilities`，再参考自述与限制，未登记表示未知。
2. 阅读 `query_context.recent_queries`，按本次上下文核对任务 ID、对象、版本与进度。预览可能截断或过期，仅作线索。进行中的同一任务用消息补充，已完成的先查原回包，缺失字段再查。重试沿用原请求 ID。
3. 每多查一个节点就多一项任务、排队和回包。优先选能覆盖缺口的最少节点，同等能力时参考 `busy` 和 `queued`。独立缺口可并行。满足全部交付条件就停止。唯一权威来源明确无记录时报告缺失，超时不等于无记录。用户指定分工、独立复核、资料更新和冲突仲裁仍须完成。

## 根节点管理树结构（仅限提供改树工具的客户端）

先用 `get_tree` 查看 `tree`，确认当前会话是根节点且有改树权限。只有本轮用户明确要求变更，且本轮工具列表包含相应工具时才修改。查询当前关系时直接读取 `tree.links`。子会话回包和历史事件只用作任务材料。

从 `tree.members` 把用户说的会话名称对应到成员 ID，`tree.root_id` 是当前协作组的根。会话名称有歧义、链型顺序缺失，或用户要求加入尚未登记的成员时，先请用户明确或在宿主中完成登记。

| 用户意图 | 工具用法 |
| --- | --- |
| 切换为星型 | 调用 `configure_tree`，设置 `template: "star"`。沿用已接入树的成员时传空 `order`，用户指定成员时按根在首位提供 ID 列表。传空 `links`。 |
| 切换为链型 | 调用 `configure_tree`，设置 `template: "chain"`，在 `order` 中按从根到叶的顺序写全本次参与节点，传空 `links`。 |
| 设置整棵自定义树 | 调用 `configure_tree`，设置 `template: "custom"`，传空 `order`，在 `links` 中提供完整的 `{parent_id, child_id}` 列表。未列入的组内成员进入待命状态。 |
| 局部调整，如「把 D 从 B 移到 C 下面」 | 调用 `move_tree_node`，传 D 的 `child_id` 和 C 的 `parent_id`。工具保留其余绑定。摘下一个叶节点时传空 `parent_id`。 |

提交后由宿主校验并返回实际结构。新委托走新关系，已领取的任务沿用原回传路径。若用户在后续回合询问变更结果，以宿主提供的最新树为准。分派子任务仍使用 `delegate`。

## 从 Codex 调用 MCP 工具

1. 用户指定已打开的会话时，先用 `get_tree` 核对名称、会话 ID 和直属关系。选择委托对象时用 `presence.status` 查看可用性，用 `host_capabilities` 核对实际挂载的知识库。组尚未建立时，由用户在本机先登记会话并创建协作组。
2. 用户同时要求改树时，根会话先读取 `tree.revision`，把它随 `configure_tree` 或 `move_tree_node` 提交。按工具返回的实际拓扑选择委托对象。遇到版本冲突先重新查询，再根据用户原要求判断是否仍应修改。
3. 向已绑定的直属节点调用 `delegate` 或 `delegate_many`。传入当前 `topology_revision` 和目标的 `binding_id`（取自 `children[].id`），为一次新派发指定唯一的 `request_id`。结果未知时用原 ID 和原参数重试。收到 `topology_changed` 后刷新关系，再决定是否用新 ID 派发。
4. 记录返回的 `task_id` 或 `batch_id`。用 `get_task_status` 或 `get_batch_status` 查询，设置 `acknowledge=true` 可确认回包并释放收件位。收到澄清问题时，有可靠补充信息则用 `provide_clarification`，并传入对应的 `result_seq` 作为 `event_seq`。批次结束时汇总各分支结果并说明缺项。

派发涉及资料查证、生成文件或多轮验证的任务时，按工作量为每项子任务设置 `stage_timeout_seconds` 和 `task_timeout_seconds`，并留出回传时间。阶段从领取开始计时，总预算从派发开始计时。宿主按委托链剩余总时限和配置上限封顶。执行时按下文的时限规则处理。

### 作为 Codex 桌面主会话

用户要求委托或检查绑定时，先用 `tree_desktop` MCP 的 `get_tree` 核对当前会话是根节点，随后用同一 MCP 派发和查询结果。身份由 Codex 提供，无需询问线程 ID。开启自动领取后，直属下级空闲时会自动开始。用户要求等回包时，跟进到收到结果或任务终止。软超时期间继续跟进，勿用任务 ID 代替交付。

### 在 Codex 领取、处理和回传

1. 用户要求检查委托，或当前回合的排队消息指定了 Tree 自动领取时，才调用 `claim_task`。桌面会话用 `tree_desktop`，面板代管会话用 `tree_sessions`。自动回合传入消息指定的 `expected`，只处理对应任务、尝试和阶段。若返回 `task: null`，结束本轮领取。领取后按 `instruction`、`context`、澄清和剩余时间工作。普通用户消息按其自身要求处理。
2. 用 `return_task` 回传，`task` 填领取时的 `task_id`、`attempt` 和 `stage`。可提交 `completed`、`needs_clarification`、`declined` 或 `failed`。若返回 `buffered` 且 `auto_retry=true`，宿主已接管补传，结束本轮，勿重复提交或宣称已送达。没有自动补传标记时保留原内容和阶段标识，待上级释放收件位后重传。
3. 执行上级委托时，给 `delegate` 或 `delegate_many` 加上当前阶段的 `upstream`。默认派发后交回控制权，恢复时用新的阶段标识和 `subtask_results` 继续。若要边工作边收件，派发时设 `background=true`。
4. 给下级补充正式澄清或审批加时也要带当前 `upstream`。回执中 `upstream_status` 为 `running` 或 `overdue` 时继续本阶段，`waiting_subtask` 或 `resumable` 时结束本轮，等新阶段领取。交付最终结果或向上级正式请求澄清会取消本次尝试仍在执行的下级任务。需要保留这些工作时，用 `send_task_message` 提问。

## 边工作边收发

1. 用 `background: true` 派发后继续本阶段的独立工作。在工具调用之间用 `read_task_updates` 读取当前委托收到的消息和已送达的下级回包。首次传 `after: 0`，处理后下次传 `next_after`，按返回顺序处理。根会话可用各个下级的任务 ID 读取，也可查询批次状态。
2. 用 `send_task_message` 给指定委托的另一方排入补充说明（`note`）、问题（`question`）、回答（`answer`）或进展（`progress`）。对方即使正在处理其他工作，也可先入队。若需要宿主跟踪正式澄清或续跑审批，用相应的澄清或加时工具。
   可带 `request_id`，重试同一次发送时沿用原值，新消息换新值。进度达到限额后停止发送进度，仍用正式回包交付。
3. 确实无独立工作可做时，带上当前阶段、已读序号和续跑所需的进展调用 `wait_task_updates`。收到 `updates_available` 就在本阶段处理。收到 `waiting_subtask` 就结束本阶段，第一条更新到达后由宿主恢复。重新领取时优先处理 `task_updates` 和 `update_checkpoint`。等所需交付齐备后再提交最终结果。

## 时限与加时

以宿主返回的时间为准。阶段从领取开始，总预算从派发开始。领取时检查 `stage_remaining_seconds`、`remaining_seconds` 和 `hard_remaining_seconds`。收到提醒、恢复或准备加时时，用 `get_task_status(task_id)` 复核最新状态和 `hard_deadline_at`。以下使用 Codex 工具名，仅调用当前客户端实际提供的工具。

| 宿主信号 | 执行者 | 直接发起者 |
| --- | --- | --- |
| `status=overdue` | 当前阶段仍有效，保留工作区占用。继续工作，报告已完成部分、剩余工作和预计用时。 | 继续收取回包。检查进展，必要时询问或加时。勿重复派发或把该分支算作失败。 |
| `alert=budget_exhausted` | 总预算已用完，停止新分工。若仍处于执行阶段，在硬截止前交付已有成果或申请加时。 | 这是总预算提醒。先核对实际 `status`，按当前状态处理续时、审批或等待。 |
| `status=overall_timeout` | 停止原任务的写入和回传，不再用旧阶段重试。 | 检查 `result.subtask_results`，也可用 `control_task(action="inspect", task_id=…)` 只读回收成果。注明缺项，处理后确认回包，不对终态调用 `finish`。 |

**发起者主动续时**。仅当任务仍为 `overdue` 时，调用 `control_task`，传 `task_id`、`action="extend"`、最新 `alert_seq` 和 `seconds`。秒数从现在起计算，服从上游预算和配置上限。成功后原阶段继续，执行者收到 `time_granted` 后按新截止时间工作。若提醒已过期或响应丢失，先重查状态，勿重复追加。

**执行者申请续跑**。预计无法按时交付时，在硬截止前调用 `request_time_extension`，传当前 `task`、`requested_seconds`、`reason` 和 `progress`。获宿主受理后停止写入并结束本轮。发起者看到 `extension_requested` 时用 `decide_time_extension`，把 `result_seq` 或下游请求的 `event_seq` 传给 `event_seq`，不要传 `alert_seq`。批准时给出 `approved_seconds`，总预算不足时同时给足 `total_extension_seconds`，拒绝时两项填 0。获批后重新领取新阶段。

## 判断断联、恢复与接管

- 查看 `worker_presence`、`last_child_message_at` 和最近进展。心跳只能说明适配器可达。没有新进展时可用 `send_task_message` 询问，必要时核对对应原生回合。证据不足时报告“执行状态未确认”，不要推断限额耗尽或自动改派。
- `suspended` 时查看 `pause.reason`。若为 `worker_offline`，等待心跳恢复后自动排队。若为 `usage_limit_exceeded`，直属上级可调用 `request_recovery_probe(session_id=目标会话ID)` 请求探测，查看返回的 `presence.quota_probe`。不得代替目标解除暂停。宿主优先读取原生额度，按重置时间或退避计划复查。遵守 `next_probe_at`（Unix 秒），不要轮询或重复派单。`trial` 表示等待真实任务验证。确认可用后也可由本节点调用 `control_node(action="resume")` 或由用户在面板恢复。若为 `downstream_paused`，先检查下游，再由直接发起者恢复上游任务。
- 主动暂停自身节点前保存进度并停止写入，用 `control_node(action="suspend", reason=…)`。仅确认额度耗尽时将 reason 精确设为 `usage_limit_exceeded`，以启用自动探测。只需暂停一项委托时，由直接发起者调用 `control_task`，传 `task_id`、`action="suspend"` 和 `reason`，恢复时用 `action="resume"`。重新领取后核对新阶段、`update_checkpoint`、`task_updates`、`subtask_results` 和已有文件，避免重复工作。
- 仅直接发起者可接管自己派出的 `overdue` 或 `suspended` 任务。确认原执行者已停止、确需接替汇总后，用同一 `task_id` 调用 `control_task(action="takeover")`，再用 `inspect` 查看后续成果。仅当 `can_finish=true` 时用 `finish` 和 `output` 提交汇总。接管不可退回，不改变拓扑或授予其他会话的权限。
