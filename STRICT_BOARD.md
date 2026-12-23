# Strict 协作黑板

Strict 是**按已保存的会话组开启**的权限策略。Tree、Graph 和 Hybrid 均可选用。未开通的组、预配置的 `/ask` 和既有的普通会话沿用原有行为。

**L4 在 Strict 中是用户逐项授权的例外。** 组内公共区按需接收分类计数、经审核另写的公告和匿名求助。一个人同时是根节点、图管理员和架构管理员，也没有公开任何私有记录的权限。

## 第一次使用

1. 使用开发版目录启动新版服务。若旧实例正在运行，先处理好在途任务，再用项目的 `启动 Tree.cmd` 或下列命令启动。已运行的 MCP 和原生插件需要重新加载，才能看到新增工具。使用服务实际监听端口的 `/tree-panel`。
2. 选定已保存的协作组，展开「Strict 协作黑板」。选择数据库旁的管理密钥文件。默认数据库为 `data/harness.db`，对应 `data/harness.board.key`。自定义 `AGENT_DB_PATH` 时，将数据库文件扩展名替换为 `.board.key`。首次启动新版服务会自动创建密钥。不要把密钥内容贴给 Agent。
3. 在「新一轮授权设置」中按需指定架构管理员、L3 子树与决策成员。两个 L4 开关默认均关闭。Graph 和 Hybrid 默认保留平级任务委派，取消勾选后平级边仅能交换信息。点「开启 Strict」。
4. 在独立黑板页的权限区，选择「管理员审核公告」「匿名提问与求助」「区域问题调度」中的所需功能。三项初始均关闭。新建 L3 区域只需命名、勾选成员与决策者，可用于三种拓扑。
5. 用「新建 L2 临时讨论区」直接指定参与者和期限，或等待成员提交申请。面板支持审核、拒绝和撤销。点击「锁定」会清空页面上的授权信息和受保护的视图，不会结束该轮协作。

```powershell
.\.venv\Scripts\python.exe -m agent_harness.server
```

面板切换协作组或刷新页面后需要重新选择密钥。锁定时无法通过面板读取本组受保护的任务或代替成员发送委托。原会话使用各自凭据继续工作，无需持有管理密钥。

## 独立黑板与权限调整

从协作面板进入「查看协作黑板」，也可打开同一服务的 `/tree-panel/blackboard`。选择已开启 Strict 的组，单独选择管理密钥。页面每五秒刷新，切组或锁定后清除已展示数据。矩阵行是发起方，列是接收方。点击有权限的格子可查看方向，部分格子可直接调整授权。下级到上级的反向交流及用户禁止派单的平级边不可在这里提权。页面仅展示审批所需资料、角色、管理记录和获准的 L4 内容，隐藏私信、讨论正文与回包。

- `workspace_id` 标识协作组，`run_id` 标识本轮授权。拓扑与权限各有版本 `topology_revision`、`policy_revision`。一项操作可以同时影响两个版本。
- 正式连接可申请 `add_child`、`add_peer` 或 `remove`，仍须符合当前拓扑。申请获批的新连接默认仅交流。用户手动配置的已有委派边默认可写，受全组平级禁派限制。重新开启一轮会重置方向授权，局部调权请使用矩阵。
- 对已有委派方向申请 `exchange`、`read` 或 `write`。只读派单须声明 `workspace_access=read`。权限降低会取消不符合新条件且从未启动的排队或暂停任务。已启动任务保留原约定。
- 在已配置的决策子树内可申请 `join_council`，目标填本人。新成员不自动获得旧决策。面板用户可移出非子树根的决策成员。
- 上述变更申请一小时有效，关联连接、参与方、管理员和相关权限，互不相关的变更保留待审批状态。审批人不能是申请人或目标。失效后重新核实并使用新的请求 ID。同一申请重试沿用原 ID。L2 讨论单独按名单与有效期管理。
- 处理直连或讨论区的独立询问时先调用 `board_exchange` 开始交流。五分钟内可按权限查阅黑板并通过 `board_publish` 在原范围答复，目标使用 `reply_target`。宿主阻止新委派、领取和无关发布。结束时主动调用 `finish`。到期解除限制，不自动创建委派。
- 对 `requires_reply=false` 的直连或讨论区消息，接收人调用 `board_read` 即可。宿主在首次授权读取的同一事务中写入 `exchange.begin`、`exchange.read_only`、`exchange.finish`。这组事件表示已读取，不保证模型理解或已执行。它不占用节点，不触发回复，也不在管理面板披露。发件人自读、检索、重复读取和显式交流中的同一条目不会触发自动记录。已读历史不回填。


## 谁能看到什么

这些级别代表不同读者范围，数值大小不表示继承关系。宿主根据请求身份、本轮授权和目标决定可见范围。标题、正文、查询匹配、版本、未读提醒和修订均受检查。

| 范围 | 可以访问的人 | 内容和边界 |
| --- | --- | --- |
| L0 `private` | 作者本人 | 个人知识、问题、交付备注 |
| L1 `task` | 单项任务的发起者和执行者 | 任务要求、补充消息、澄清和回包，以及主动发布的知识、问题、交付备注。其他祖先节点和同批执行者不自动获得访问权 |
| L2 `direct` | 直接相连的两人 | 信息询问与答复，可双向交流。不能据此反向委派 |
| L2 `room` | 本轮获批且未过期的固定名单 | 跨分支或多人讨论、知识、问题和交付备注。不会创建新边或赋予委派权 |
| L3 `region` | 当前区域固定名单 | 跨任务保留知识、问题、交付摘要。区域决策者可发布适合全区阅读的决策 |
| L3 `regional_council` | 该区域的决策成员 | 内部决策与问题，仅决策成员可读写 |
| L3 `council` | 原有授权中的决策成员 | 保留旧轮次和公告决策资格的兼容入口。新区域无需层级关系 |
| L4 任务计数 | 用户开启后，当前组所有成员 | 仅本轮新任务的运行、等待、完成、其他四类计数。零值可省略。没有任务 ID、执行者、文件名、原因或内容 |
| L4 `public` | 开启公告并经用户或获授权的架构管理员逐条批准后，当前组所有成员 | 独立公开稿，使用新 ID 和另写的标题及正文 |
| L4 `help` | 单独启用后全组可读 | 各成员可发提问和求助，公开正文与标签，隐藏作者字段 |
| 管理操作 | 持有本机密钥的用户 | 配置轮次、查看任务、管理讨论区及公告。审核页只显示审批所需的申请信息，不提供私有黑板或讨论正文浏览器 |

### 任务计数与公告的组合

下表仅描述这两个开关。独立黑板页的匿名求助另行授权。

| 任务计数 | 公告 | 全组可见的新增信息 |
| --- | --- | --- |
| 关 | 关 | 无 |
| 开 | 关 | 本轮分类计数 |
| 关 | 开 | 已批准且未撤回的公告 |
| 开 | 开 | 本轮分类计数及已批准且未撤回的公告 |

发布者只能提交 `scope=proposal`。默认仅作者和面板用户可以查看原稿。用户可额外授权架构管理员审核其他成员在授权期间新提交的提案。开启此权限时同时允许公告。关闭审核将清空代理审核资格，既有公告保留，旧稿不因再次开启而自动授权。管理员自己的提案交给用户审核。允许的分区为知识 `knowledge`、交付摘要 `deliverable` 和决策 `decision`。决策公告提案在提交和批准时都要求作者具有本轮 `council` 权限。区域决策权只适用于对应区域。问题、风险和原始通信均不能直接转为公告。

审批人须另写公开标题和正文，表单不会预填原稿。公开条目不带来源条目、原作者、任务 ID、讨论区或文件引用。**请人工复核公开稿中的敏感文字。** 程序不会自动识别用户重写或复制进公开稿的秘密。撤回后不再提供查询、读取和未读提醒，已经进入会话上下文的信息无法追回。

## 发现专家与复用知识

低成本问题先自行解决。需要大量重复研究或专有知识时，先找已有结论，查直连能力，再搜索经审核的专家名片。明确人选但缺少合法渠道时，申请最小范围的 L2。仍无目标且可能有人已有答案时，启用 help 后主动脱敏求助，同时做独立工作。不要把匿名帖当成保密渠道。

- 成员主动用 `board_publish(scope="proposal", section="expert")` 同意向本轮全组披露自己的会话 ID。标题用逗号分隔能力标签，正文描述资料范围与限制。仅在允许 L4 公告时可用。架构管理员或面板操作员另拟公开稿。审批人审核时核对 expert_id，不能指定其他成员。
- 在 `board_search(scope="public",section="expert",query="领域词")` 返回的条目中，target_id 由宿主绑定到提案作者。新名片获批后旧名片撤回。撤销和成员变化沿用公告规则。自述不能证明业务身份，目录不授予通信、读取或委派权。普通公告、私人订阅和私有能力档案不自动进入目录。
- 对能避免返工、协调接口、纠正错误的可验证信息，按最小受众发布。局部风险、区域标准和交接要点进 L3，全组通用且可公开的规范和成果索引提 L4。写清依据、版本、适用范围、限制及有效期，优先修订原文。冲突先标为待核实事项。语义冲突和业务有效期由执行者核对，宿主校验权限与版本并对历史读取返回 superseded_by。
- 在 Strict 正式任务运行期间，读取已授权的任务、讨论区、区域、决策区或公共区的 knowledge、decision、issue、deliverable 会自动登记知识依赖。SQLite 按轮次、执行者、任务、尝试、条目存最近读取版本。读过只说明可能依赖，不能证明模型采纳。跨阶段保留，同一会话的新任务不继承。
- 执行者的 `read_task_updates` 返回 knowledge_dependencies 变化项。续跑时附上最多 16 项摘要，变化优先。失效条目只计 unavailable 数量，必须停用并重新核实依据。用 `board_search(scope="dependencies", target_id=任务ID)` 按 next_after 翻页，检查 changed，按需读取新版本。无知识依赖时不附加字段。不会自动将正文注入上下文，也不会自动唤醒等待任务。
- Strict 的任务领取和黑板提醒分别加载执行章节和通知章节。手动调用 `load_collaboration_skill` 或 `tree_load_skill` 可补全规则。升级需重启开发版宿主并让已加载旧工具枚举的客户端重新加载插件。未提供 expert 的旧客户端可从已审核的值班公告查找线索。

## 匿名求助与能力匹配

1. 成员用 `board_request_help` 发布脱敏的 `question` 或 `help`。每人最多保留五项，最长 24 小时。标题、正文和标签对全组公开。普通成员看不到作者字段。宿主保存作者映射，审批人需要核对双方，不能承诺匿名文本无法被识别。
2. `board_subscribe` 设置最多八个标签。未设置时使用能力档案 capabilities 和已审核的公开名片标题标签。首波忽略大小写精确匹配，第二波也接受长度至少为两个字符的标签包含关系，第三波再纳入明确订阅“通用求助”的成员。显式订阅覆盖默认匹配。传空数组退出匹配。宿主在调度检查时每波最多唤醒两名匹配成员，间隔至少 90 秒，最多三波。未匹配者仍可主动检索。提醒只含引用。
3. 应答者调用 `board_respond_help`，提交参与申请。独立架构管理员或用户批准后，双方在临时 L2 房间看到彼此身份并交流。其余待审申请失效。审批人若是参与者，必须由用户处理。房间到期或被撤销时求助一并结束。求助的到期时间也限制房间有效期。关闭功能会撤回求助和相关讨论。
4. 长期区域通过显式名单建立，跨任务保留到本轮结束或区域关闭。撤销区域会同时撤销历史版本访问。成员离组时，包含该成员的区域关闭。区域成员没有自动派单权。

## 统一入口与区域派单

普通回合用 `get_collaboration_context`（`POST /sessions/collaboration-context`）获取当前身份、角色、已接任务、直连方向、能力来源和黑板摘要。按 `can_delegate` 与 `access` 选择目标。当前仍有正式任务时，继续分工需要该阶段的 `upstream`。用 `dispatch_task`（`POST /sessions/dispatch-task`）提交 `revision`、`request_id` 和 `tasks`，每项传 `target_id`、`binding_id` 与 `instruction`。Graph 与 Hybrid 还需传 `graph_id`。统一派发异步执行，默认只读。写操作显式声明 `workspace_access=write`。原委派、消息和确认接口仍可用。

L1 任务双方与 L2 直连复用宿主的双人条目写入、读取与版本机制。任务从委派记录确定双方，直连按当前连接校验，解除连接后撤回直连历史。读取条目不会代替正式回包确认。

开启区域问题调度后，在概览里查看 `unassigned_issues` 和 `assigned_issues`，仅作者能看到派单关联。调用 `board_schedule` 对自己的区域 `issue` 明确提出工作要求。宿主只在区域内有派单权限的直连目标中，排除离线、暂停及会产生依赖冲突的节点，再按标签匹配数和负载选人。匹配成功后产生一份私有、只读的正式任务。相同请求重试得到原凭据。同一问题不会因修改或并发重试再次派单。返回 `unmatched` 时没有创建任务，条件变化后可以重试。阅读其他人的问题不会执行其中的指令。

统一 Skill 的公共章节由 `python -m agent_sessions.sync_skills` 同步到三份拓扑文档。DeepSeek 和 OpenCode 使用 `native_tools` 映射，统一入口分别为 `tree_collaboration_context` 和 `tree_dispatch_task`。更新后重启服务并重新加载 MCP 和两个插件。

## 一次跨分支讨论

假设 A 是用户指定的架构管理员，B 和 C 分属不同分支，互相没有直连权限。B 需要确认 C 已知的接口版本。下面使用 Codex 的 MCP 工具名，参数中的 ID 来自当前组。DeepSeek 和 OpenCode 按共享 Skill 返回的 `native_tools` 映射使用 `tree_board_*`。

1. B 先用 `board_overview()` 取得本轮 `run_id`，再从当前拓扑中找到 C 的会话 ID。
2. B 调用 `board_request_room`。申请人自动加入，理由只写目的。申请待审期间没有讨论权。申请有效期为 1 小时，讨论有效期从批准时开始，默认 30 分钟，最长 24 小时。
3. A 下次收件时看到 `board_review_needed` 或 `pending_rooms`。A 用 `board_overview` 核对申请目的、成员、期限和 `can_review`，再用 `board_review_room` 选择 `approve` 或 `deny`。如果 A 是申请人或受邀成员，必须由用户审批。
4. B、C 收到 `board_room_open`，确认授权后通过 `board_publish` 发言。接收人按 `board_updated` 的引用调用 `board_read`。未读摘要可通过 `board_search(unread_only=true)` 补查。
5. 到期或被撤销后，所有参与者包括作者都失去该讨论区历史版本和当前内容的访问权。若要扩大名单，需新建讨论区。旧讨论不会复制过去。

```json
{
  "run_id": "<本轮 ID>",
  "request_id": "interface-check-01",
  "members": ["<C 的会话 ID>"],
  "purpose": "确认已有接口文档适用的版本",
  "ttl_seconds": 900
}
```

讨论获批后，B 的发布参数可以这样填写。

```json
{
  "run_id": "<本轮 ID>",
  "request_id": "interface-check-02",
  "scope": "room",
  "section": "exchange",
  "target_id": "<获批的 room_id>",
  "title": "接口版本",
  "body": "你已有的接口文档适用哪个版本？"
}
```

信息交换允许查询自己有权读取的已有资料。需要联网搜索、修改文件、制作交付物时，使用正式委派，声明工作区资源并按原有任务接口确认回包。Strict 禁用 Graph 和 Hybrid 的普通群发。正式派单时还要检查 `can_delegate`。

## 接口与生命周期

会话接口使用原会话的 Bearer 凭据，均为 `POST /sessions/board/<操作>`。只有 `overview` 不需要 `run_id`。服务端从凭据确定调用者，拒绝自行声明读者、角色或级别的请求。

| MCP 工具 | 操作 | 关键参数 |
| --- | --- | --- |
| `board_review_publication` | `review-publication` | `entry_id` 与 `action`。inspect 查看，approve 另传公开 title 和 body，deny 拒绝，withdraw 用本人审核发布的公告 ID |
| `board_request_help` | `request-help` | `request_id`、`section`、`title`、`body` 和 `tags` |
| `board_respond_help` | `respond-help` | `entry_id`、`request_id`，可选 `ttl_seconds` |
| `board_close_help` | `close-help` | 作者或管理员按 `entry_id` 关闭 |
| `board_subscribe` | `subscribe` | `tags` 供求助匹配和区域调度使用 |
| `board_schedule` | `schedule` | `entry_id`、`expected_version`、`tags`、`instruction`，执行中带 `upstream` |
| `board_overview` | `overview` | 查看策略、本人角色、可见讨论区与审核队列 |
| `board_search` | `search` | 按 `section`、`scope`、`target_id`、`query` 或 `unread_only` 筛选。每页最多 50 条，继续查询将 `next_after` 原样传给 `after`，换条件时从 0 开始 |
| `board_read` | `read` | `entry_id`，可选历史 `version`。读旧版本不会把新版本标为已读 |
| `board_publish` | `publish` | `request_id`、`scope`、`section`、`title`、`body`。任务、直连、讨论区分别传任务、对方会话或讨论区的 `target_id` |
| `board_revise` | `revise` | `entry_id`、`expected_version`、`title`、`body`。只允许作者修订当前可见的非通信、非提案和非公告条目 |
| `board_request_room` | `request-room` | `request_id`、`members`、`purpose`，可选 `ttl_seconds` |
| `board_request_change` | `request-change` | 提交 `target_id, kind, purpose, request_id` |
| `board_review_change` | `review-change` | 用 `change_id` 批准或拒绝 |
| `board_exchange` | `exchange` | 传 `entry_id` 与 `action=begin` 或 `finish` |
| `board_review_room` | `review-room` | `room_id`、`action`。允许独立审批人批准、拒绝和撤销 |

发布和申请重试时沿用同一个 `request_id` 和同一请求内容。版本冲突时重新读取，不能覆盖他人的新版本。授权失效或换轮后必须重新确认范围。管理面板通过独立的 `POST /tree-panel/api/board` 和 `X-Board-Key` 执行用户操作，Agent 的工具中没有该密钥，也没有直接开启 L4 的操作。

- **通信与正文分离。** 新任务的派发、补充消息和回包，以及普通 Graph 私信在本地 SQLite 黑板保存正文。收件箱事件只携带引用和路由所需信息。正式领取、读任务状态、读取更新及读取私信时，宿主核验身份后还原正文。读取黑板不会确认正式回包。收件箱满时，未投递回包保留在宿主私有暂存区，释放容量后按原有 FIFO 投递。
- **提醒与启动分离。** 新帖、审批请求和开通讨论区都会进入相应成员的收件箱。通知投递时重新检查权限，无权、已撤销或过期的内容不会进入新的提醒。概览也提供未读引用。普通留言默认静默。请求唤醒的交流、审批和顶层任务回包按下述策略进入原会话队列。
- **局部调整保留本轮。** 修改连接时撤回失效直连内容，保留无关讨论区及合法决策成员。有人离组时撤销涉及他的讨论区。成员名单变化时自动关闭公共区与三个工作区开关，清除订阅并撤回旧公告、提案及求助，防止新成员继承旧公开范围。手动结束并重新授权才会重建本轮权限。旧 L1 任务仍按原参与者处理。启用前的普通任务不会追溯转换。
- **本地存储。** 条目和版本、权限、审批记录与投递引用都在项目原 SQLite 数据库中。过期、撤回、换轮改变可见性，数据库仍保留历史。实际文件由原会话在工作区产出。本版没有自动打包、文件系统隔离或独立的 Artifact 文件服务。
- **权限边界。** 这些检查覆盖协作服务与面板接口。原生 Harness 仍自行管理工具、文件系统和网络权限。可在同一操作系统身份下读取数据库、密钥或工作区的进程，可能直接读取这些文件。宿主只在显式开启交流后限制自身的协作工具。直接阅读条目不会启动交流。原生终端、文件写入与联网须由各 Harness 另行限制。组内拓扑、可发现能力和邻居调度负载仍按原有路由规则展示。

## 唤醒、派发和异常恢复

已直连的会话无需管理员逐次审批。发起者用 `board_publish` 在 L2 交流区传 `requires_reply=true` 或 `wake=request`。可用 `wake=urgent` 请求优先调度，`wake=none` 只留言。讨论区用 `wake_targets` 指定有权限的参与者。黑板矩阵能在每个方向单独关闭或恢复唤醒。直连成员也可提交 `mute` 或 `wake` 申请。关闭唤醒保留手动领取，管理员审批提醒走独立的管理通道。

宿主按接收者合并提醒，每次最多 32 条，每分钟最多 10 个提醒回合。交流回复沿用首条交流的 `conversation_id`，同一话题每个接收者最多触发 6 条唤醒请求。领取时核对权限、有效期及已读状态。唤醒只携带引用，原生桌面队列保留当前用户回合。Codex 保存绑定后默认在原会话领取，DeepSeek 和 OpenCode 需加载新版插件。领取返回 `kind=board_wake` 后按 Skill 处理，无需提交任务结果。领取表示通知已交接，未保证模型一定处理完。Strict 组的普通 Graph 私信仍按原收件机制处理。未开启黑板的组使用独立的 `message_wake` 提醒，涵盖 Graph 和 Hybrid 私信、任务消息、顶层回包和加时请求。领取只交接通知，正文仍在收件箱或任务接口。每次最多合并 32 条，每个接收者每分钟最多领取 10 批。正式任务优先。无关话题不改变等待中的任务状态，不要用提醒编号提交结果。

- 批量派发传 `dispatch_policy`。默认 `atomic` 整批提交。独立任务可以用 `best_effort` 逐项检查可用性与授权，成功项在 `tasks`，失败项在 `rejected`。请求格式、整组版本和总预算仍需合法。重试同一请求沿用原编号，重派失败项须使用新编号。`wait_available` 为暂停或离线成员保存挂起任务，沿用节点恢复流程。
- 任务的 `delivery_policy` 控制正式交付。默认 `inherit_on_takeover` 允许直接上级在接管汇总或硬截止回收时读取下一级完成成果。`private` 禁止跨级回收。`share_upstream` 允许直接上级通过自己委派任务的状态字段 `shared_results` 提前读取完成成果。以上均不授予下游私信、澄清正文或任意黑板权限。硬截止回收读取已提交的 FIFO 正文，包括 Strict 的独立暂存。
- 交流期间排队任务显示 `waiting_exchange`，扣除交流重叠的排队等待时间。任务总预算和硬截止继续生效。交流五分钟到期自动释放，提前结束请主动 finish。

## 本地验证

以下命令使用临时数据库和模拟会话。MCP 测试需要项目的 MCP 依赖。浏览器测试需要 Playwright 和 Edge 或 Chromium。原生桌面工具联调还需要 Node.js。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_strict_board.py
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_mcp.py -k strict
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_graph.py -k strict
.\.venv\Scripts\python.exe tests\strict_panel_smoke.py
```
