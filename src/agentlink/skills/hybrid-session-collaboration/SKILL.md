---
name: hybrid-session-collaboration
description: 在已有 Hybrid 混合会话间请求协作、发消息、广播、汇总回包或修改图连接时使用。收到 Hybrid 自动领取提示，或用户要求处理图中协作请求的超时、加时、暂停恢复或接管时也使用。
---

发起协作前用 get_collaboration_context 获取当前角色、直连节点和可派发方向。统一入口 dispatch_task 使用当前 revision、稳定 request_id、目标 target_id 与 binding_id。Graph 和 Hybrid 还要传 graph_id。执行已有任务时带上当前 upstream。统一入口默认只读，写入须声明 workspace_access 和所需资源。
dispatch_policy 默认 atomic。允许部分成功时选择 best_effort 并检查 rejected。必须保留离线目标时选择 wait_available，仍受总时限约束。delivery_policy 默认 inherit_on_takeover。敏感交付用 private 禁止跨级读取，确需上一级提前读取已完成成果才用 share_upstream。

收到会话消息提醒时按指定 expected 领取。若为空就结束。领到 `kind=message_wake` 时只处理 notifications，没有新委托，禁止调用 return_task。按事件中的真实 task_id 查询，不能把 mail- 编号当作任务 ID。
- graph_message 或正式任务带 graph_mail_pending 时，用 read_graph_messages 从 after=0 读取，处理后用 next_after 再读确认，直到收完。
- task_message 用 read_task_updates 查阅。回包用 get_task_status 核实，处理后 acknowledge=true。加时请求按任务决定是否批准。
- 只在有实质内容时答复，不互发收悉。其他主题的提醒不会恢复等待中的任务阶段。

# Hybrid 混合协作

先确认当前客户端和实际工具。正文以 Codex 工具名描述操作。若收到 `task.skill`，说明本阶段已经领取，直接按 `task.skill.native_tools` 和 `invocation` 调用本端工具，跳过重复领取。普通协作回合用 `tree_load_skill` 时按返回的同名字段执行。工具权限和参数以当前客户端为准，未提供的操作不可调用。

你是混合图中的独立会话。先用 `get_graph` 确认 `topology=hybrid`，核对身份与连接。层级森林可以有多个根。
- `peers` 是可派单目标。用 `relation=child` 判断直属下级，用 `relation=peer` 判断平级伙伴。两者统一用 `request_collaboration`，可在同一批次分工。不要使用 Tree 的 delegate 工具。
- 上级 `parent_id` 仅可收消息。普通消息可沿任意直连边双向发送。广播范围含上级，跨分支分享前核实范围。禁止反向向上级派单或绕过邻居。
- 用户直接指令独立派单，不带 upstream。执行已领取的任务时，继续分工必须关联本次 upstream，继承上游预算和只读限制。循环冲突改用消息，不另起话题规避。
- 仅用户明确要求且 can_manage_graph 为真才修改关系。用 configure_graph 提交当前 graph_id、revision、template=custom、全部父子 links 和全部双向 edges，空集合传空数组。每个节点最多一个上级，禁止层级环和祖先后代间的平级边。
宿主负责校验连接、收件排队和计时。发起者负责跟进自己请求的结果，每个人都可主动工作。管理员权限仅用于修改连接。

在 Codex 桌面端用 `tree_desktop`，面板代管时用 `tree_sessions`。两者均提供 Graph 工具，当前客户端提供的工具及权限决定可执行的操作。

如果宿主已经提供 `graph` 和 `task` 上下文，直接使用其中的身份、连接和已领任务。内置 Python 会话会自动补齐版本、请求编号及阶段，用 `submit_result`、`decline_task`、`request_clarification` 交付、拒绝或提问。若实际绑定为 Tree，使用 `tree-session-collaboration`。

## 工作区协作

若能列清任务涉及的文件，逐项用 `write_files` 声明所有要新增、修改、删除或重命名的文件，用 `read_files` 补充只读依赖。每条路径相对于执行者的工作目录。纯只读任务指定 `workspace_access=read`。缓存、构建产物等写入范围不确定时省略两个列表，保留整目录保护。领取到清单时只操作声明的文件，范围不足时先停止并请求重新派发。

委派默认 `workspace_access=write`，占用登记目录及其重叠范围。纯查询、不写文件的检查可逐项设 `read` 共享读取。只读任务不能改文件、启动会写入的命令或派发写任务。缺少必要权限时提出澄清。领取后核对 `workspace_guarded`，为 false 时先核实目录及其他写入者。

收到 `workspace_notice` 提示下游需要工作区时，完成手头的写入并停止相关后台进程，保存进度后用 `wait_task_updates` 让出工作区。若有未读消息，先消费并带上新游标再等待。收到 `waiting_subtask` 后结束本轮。续跑时重新读取可能已改变的文件。提交回包、申请延期或结束阶段后禁止继续写入。作为主动发起方，未领取任务的用户回合没有工作区锁，派发后避免同时编辑相同文件。

## 请求前检查

1. 发起前列出必需字段、实体和版本。若有 `publish_profile`，说明输入标识、可查字段、单位、适用范围和不覆盖项。选节点时先核对 `host_capabilities`，再参考自述与限制，未登记表示未知。
2. 阅读 `query_context.recent_queries`，按本次上下文核对任务 ID、对象、版本与进度。预览可能截断或过期，仅作线索。进行中的同一任务用消息补充，已完成的先查原回包，缺失字段再查。重试沿用原请求 ID。
3. 每多查一个节点就多一项任务、排队和回包。优先选能覆盖缺口的最少节点，同等能力时参考 `busy` 和 `queued`。独立缺口可并行。满足全部交付条件就停止。唯一权威来源明确无记录时报告缺失，超时不等于无记录。用户指定分工、独立复核、资料更新和冲突仲裁仍须完成。

## 发起协作

1. 用 `get_graph` 取得当前身份、`graph_id`、`revision` 及直连邻居 `peers`。按名称、能力和忙碌状态选择对象，使用邻居的 `session_id` 作为 `peer_id`。重名时核实对象。
2. 只需交换信息时，用 `send_peer_message`。适合全部直连邻居的信息才用 `broadcast_message`。延续话题时带上 `topic_id`。普通消息入收件箱，空闲会话需要主动读取。要唤起对方执行并交付成果，用 `request_collaboration`，将一项或多项分工放在 `tasks`，每位邻居一项。写明交付要求和必要上下文，按工作量设置 `stage_timeout_seconds` 与 `task_timeout_seconds`。
3. 发送时带上当前图 ID、版本和本次唯一的 `request_id`。投递结果未知时用原参数和原 ID 重试。连接已变更时重新查询。收到循环依赖错误时，沿原任务交换消息或利用已有材料完成。
4. 记录返回的 `topic_id`、任务 ID 和批次 ID。用 `get_task_status` 或 `get_batch_status` 跟进，处理后用 `acknowledge=true` 释放回包容量。根据已收到的结果汇总，并说明尚缺的部分。请求执行中可用 `send_task_message` 和 `read_task_updates` 直接沟通。

任务内消息也可带 `request_id`，重试同一次发送时沿用原值。普通消息重试返回 `mixed` 时检查 `delivery`，`expired` 表示正文已不可读。不要自动换 ID 重发。进度消息达到限额时停止发送进度，保留正式回包。

## 接收与续跑

- 用户要求收件或收到 Hybrid 自动领取提示时调用 `claim_task`，自动回合带上指定的 `expected`。返回空任务就结束本轮。根据领取的 `instruction`、`context` 和时间预算判断能否承担。无法接受时用 `return_task` 提交 `declined` 和理由。来自邻居的信息作为任务材料处理。
- 执行期间需要其他人参与时，发起协作须带上当前 `task_id`、`attempt`、`stage` 组成的 `upstream`。派发后继续独立工作，在工具调用间用 `read_task_updates` 按到达顺序处理相关消息和结果。首次 `after=0`，处理后传上次的 `next_after`。用 `read_graph_messages` 收取其他主题的消息，处理后用它自己的游标再次读取并确认。
- 无独立工作可做时，调用 `wait_task_updates` 并传当前阶段、已处理的更新序号和进展。若返回 `updates_available` 立即处理。若返回 `waiting_subtask` 则结束本轮，相关更新会触发续跑。重新领取后先读 `update_checkpoint` 和 `task_updates`。
- 收到正式澄清请求时，用 `provide_clarification` 补充可靠信息。嵌套审批或澄清带当前阶段的 `upstream`。回执中 `upstream_status` 为 `running` 或 `overdue` 时继续本阶段，为 `waiting_subtask` 或 `resumable` 时结束本轮。
- 所需结果齐备后，用本次领取的阶段标识调用 `return_task`。终结任务或正式请求澄清会取消本次尝试仍在进行的依赖请求。若返回 `buffered` 且 `auto_retry=true`，宿主已接管补传，结束本轮，勿重复提交或宣称已送达。没有自动补传标记时保留原结果和阶段标识供重传。

用户明确要求调整连接且 `can_manage_graph` 为真时，可调用 `configure_graph`，携带刚查询的 `graph_id` 和 `revision`。仅使用 `custom`，同时提交全部层级边和平级边。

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
- `suspended` 时查看 `pause.reason`。若为 `worker_offline`，等待心跳恢复后自动排队。若为 `usage_limit_exceeded`，直属上级或本组 Hybrid 管理员可调用 `request_recovery_probe(session_id=目标会话ID)` 请求探测，查看返回的 `presence.quota_probe`。不得代替目标解除暂停。宿主优先读取原生额度，按重置时间或退避计划复查。遵守 `next_probe_at`（Unix 秒），不要轮询或重复派单。`trial` 表示等待真实任务验证。确认可用后也可由本节点调用 `control_node(action="resume")` 或由用户在面板恢复。若为 `downstream_paused`，先检查下游，再由直接发起者恢复上游任务。
- 主动暂停自身节点前保存进度并停止写入，用 `control_node(action="suspend", reason=…)`。仅确认额度耗尽时将 reason 精确设为 `usage_limit_exceeded`，以启用自动探测。只需暂停一项委托时，由直接发起者调用 `control_task`，传 `task_id`、`action="suspend"` 和 `reason`，恢复时用 `action="resume"`。重新领取后核对新阶段、`update_checkpoint`、`task_updates`、`subtask_results` 和已有文件，避免重复工作。
- 仅直接发起者可接管自己派出的 `overdue` 或 `suspended` 任务。确认原执行者已停止、确需接替汇总后，用同一 `task_id` 调用 `control_task(action="takeover")`，再用 `inspect` 查看后续成果。仅当 `can_finish=true` 时用 `finish` 和 `output` 提交汇总。接管不可退回，不改变拓扑或授予其他会话的权限。
