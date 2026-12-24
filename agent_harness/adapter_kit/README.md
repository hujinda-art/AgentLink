# AgentLink Adapter Protocol 1.0 · 开发预览

适用范围为单用户本地 HTTP 适配器。每条原生会话独立连接、独立持有凭据。宿主负责拓扑、调度、任务正文、时间、权限、结果和收件箱。适配器负责在正确的原生窗口排队、执行、回传。现有三种内置客户端保留原接口。

## 开发版的可选唤醒

连接后用本会话的 Bearer 令牌向 `/adapters/v1/capabilities` POST `{}`。返回的 `features` 表示宿主支持的功能，`strict_active` 表示该会话当前是否处于 Strict 轮次，绑定变化后重新查询。旧宿主没有此接口时仅按下面的正式任务流程运行。

适配器能执行两种提醒、能加载当前 Skill 且具有所需工具时，才可在 `/adapters/v1/pending` 发送 `{"notifications":true}`。宿主须同时支持 `message_wake` 和 `board_wake`。默认发送 `{}` 仅接收正式任务。通知类型为 `notification.available`，按下文第 6 步原样传递 expected 并领取。领取前应保持空闲状态。收到空结果就结束。

- `task.kind=message_wake` 时按拓扑 Skill 读取对应会话的消息，按需回应。
- `task.kind=board_wake` 时先调用 `board_overview`，按 notifications 和当前权限读取条目。不要自行推断其它节点权限。

上述提醒均跳过第 7 步，禁止调用 return_task 或提交 /sessions/result。正式委派仍需回传结果。

## 接入顺序

1. 使用开发版面板当前实例的本机地址并核对 /health，不要沿用发行版的端口或会话凭据。仅连接服务对应的 127.0.0.1，禁止转发到外网。以下均为 JSON POST，Content-Type 为 application/json。协议请求体上限 64 KiB。
2. 用户确认要接入的原生会话后，首次向 /sessions 发送 {"label":"演示节点"}。本地受信进程保存返回的 session_id 和 token，后续传 Authorization: Bearer <token>。重启应重用原凭据。不要将令牌写进提示词、日志、Manifest 或发送给其他模型。
3. 向 /adapters/v1/connect 发送 [示例请求](connect.example.json)。新会话 generation 为 0，重连使用上次返回的 generation。宿主按偏好选双方支持的版本，目前只支持 1.0。成功后 generation 增加，生成新的 connection_id，初始 state 为 unknown。未显式声明 discoverable 时不进入可发现列表。
4. 向 /adapters/v1/event 发送 {"connection_id":"替换成返回值","sequence":1,"type":"session.ready"}。空闲才发 ready。忙碌发 session.busy，异常发 session.error，退出发 session.offline。按返回的 lease_seconds 的三分之一间隔发 heartbeat，每条事件 sequence 加一。心跳不会改变忙闲状态。会话的节点暂停及额度限制仍由宿主管理，不能用 ready 解除。
5. 用户在受信控制端完成拓扑绑定。向 /adapters/v1/pending 发送 {}。响应 event 为 null 时等待后再轮询。有任务时返回 type 为 task.available 的事件，含 event_id 和 expected，后者含 task_id、attempt、stage。重复轮询可能再次看到相同事件，按会话和 event_id 去重。通知不含任务正文。
6. 原生窗口确认可执行时，在对应回合向 /sessions/claim 提交 {"connection_id":"当前连接","expected":上一项的原始对象,"include_skill":true}。收到 task 为 null 时停止本次执行。成功后按宿主下发的时限、资源范围和协作要求执行。可通过 /sessions/load-skill 动态读取当前拓扑的 Skill。仅在领取成功后执行受委派内容。
7. 向 /sessions/result 提交 expected 的三个字段及 status、content。成功状态为 completed。保持同一任务阶段的重试内容一致。如果宿主返回 buffered，依据 auto_retry 确认由谁负责重试，未确认交付前保留本地结果。上级通过 /sessions/task-status 查询，读取并确认后释放收件箱容量。中途交流沿用 /sessions/task-message 和 /sessions/task-updates。
8. 向 /adapters/v1/status 发送 {} 可恢复握手信息。响应与 connect、event 一致，包括协议版本、会话与实例、连接代数、当前序号、声明、租约、state 和宿主 presence。宿主重启或租约过期进入 offline；显式离线保留身份和绑定。恢复后重新 connect，再发 ready。不要抢占仍活跃的连接。

## 身份、能力与安全边界

[Manifest](Manifest.schema.json) 中的 id 是适配器类型，instance_id 标识本机客户端配置实例。两者与 native_session_id 共同确定原生身份，绑定后不可切换。新建另一个相同原生身份的会话会被拒绝。每次连接允许更新标题、工作区、模型和能力。旧式 runtime 和 presence 不可覆盖 ALAP 会话。系统用 alap: 前缀隔离自报名称。

[Connect](Connect.schema.json) · [NativeSession](NativeSession.schema.json) · [Event](Event.schema.json) 描述字段类型。能力可省略单项，默认缺失为不支持。native_queue 要求 session_wakeup。skill_loading 为真时在 native、dynamic、injected 中选择，否则用 none。能力声明只供协商与展示，不授予读写、管理或跨会话权限。第一阶段不执行 Manifest 中的代码，不验证客户端厂商身份，不实现第三方插件安装、桌面历史扫描或自动生成工具。

宿主只校验会话凭据及原有任务权限，不提供本机多用户隔离。connection_id 用于拒绝过期的事件与领取请求，不能代替令牌。拥有令牌的进程可查询该会话当前连接，不能将凭据交给不可信插件。禁止把同一个会话凭据交给多个执行者。已领取任务的回包继续以会话令牌、任务、尝试及阶段校验，允许连接恢复后补交。

## 错误与重放

协议层错误包含 code。原有 /sessions 接口保持原错误格式。

| HTTP | code | 处理 |
|---|---|---|
| 400 | invalid_request | 检查类型、大小、额外字段 |
| 403 | access_denied | 检查本机来源与对应会话令牌 |
| 404 | unknown_operation | 核对操作名称 |
| 422 | unsupported_version / invalid_capabilities | 读取 versions 或修正能力组合 |
| 409 | identity_conflict / already_connected | 核对原会话与已有连接，禁止抢占 |
| 409 | not_connected / stale_generation / stale_connection / lease_expired | 读取 status，确认已离线后再连接 |
| 409 | sequence_conflict | 用 status 核对已确认序号，重发缺失事件 |

事件从 1 开始连续递增。只允许重放最后一条完全相同的事件，返回当前状态且不续租。断线后重新连接重置序号。在线与可领取分开判断，只有未过期且 idle 的适配器会话可领取，仍需通过宿主资源及拓扑检查。

## 复现实验

在隔离 Python 3.11 环境安装本项目，运行以下命令。

    python -m unittest discover -s tests -p test_adapter_protocol.py -v

测试用临时数据库启动真实 HTTP 宿主，以虚构的 lab-editor 模拟第四种 Harness，使用旧接口创建上级并验证中文任务闭环、并发领取、重复提交、版本协商、跨实例身份和重启恢复。无需模型密钥。此实验没有启动真实的第四款桌面客户端。

## 可选的实例级历史发现

先在侧栏「第三方适配器」导入支持 session_discovery 的声明。实例生成并保存 32 至 80 位随机 ASCII 字母数字密钥（建议 32 字节随机值转 hex），首次使用时本机服务按 adapter_id 与 instance_id 固定密钥摘要。该密钥只用于目录，不能代替会话令牌。

每隔几秒 POST /adapters/v1/catalog，Authorization 为 Bearer 加实例密钥。请求示例

~~~json
{"adapter_id":"example-client","instance_id":"personal","offset":0,"more":false,"sessions":[{"native_session_id":"demo","title":"示例","workspace":"","updated_at_ms":0}]}
~~~

只上传可见会话的元数据，禁止上传正文和凭据。每页不超过 100 条、64 KiB。单实例串行发送，offset 为此前条目数，more 为 true 时继续传下一页，中断后从 0 重发。最后一页原子替换目录，响应 selected 列出用户选中的可用原生 ID。30 秒未更新即视为离线。面板移出后停止轮询该会话，保留本地身份以便再次接入。

每个选中项分别登记 /sessions 并保存自己的令牌。/adapters/v1/connect 用会话令牌认证，正文另带 discovery_key 为实例密钥。沿用原 generation、事件和续租流程。传统单会话适配器使用独立 instance_id，无需目录握手。
