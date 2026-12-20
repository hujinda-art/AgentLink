# 给当前 Harness 中的编程 Agent

使用支持 MiniMax Code 自动配置的 AgentLink 源码版时，直接在「Harness 管理」导入本包的 alap-v1/mcode/adapter.json，然后去协作面板的「添加历史会话」中选择对话。下方开发步骤用于其他客户端。

请为你当前所在的 Harness 实现一个 AgentLink ALAP 1.0 本地适配器，并在当前用户授权范围内完成协作 Skill 配置和自测。直接编写可运行代码，提供安装、诊断、停用和回滚入口。不要修改 AgentLink Core。此包供本机开发参考，不含 AgentLink 服务。保留原有配置与用户数据。

## 先探测能力

阅读 alap-v1/README.md、connect.example.json 和 Schema。核实当前客户端版本及其公开插件、工具注册、原生会话标识、队列、回合完成通知、Skill 目录和重载机制。给出证据，按实际能力填写 Manifest，不要复制示例身份。仅能主动调用工具时先实现手动收件，明确标记不支持自动唤醒。无法可靠识别当前原生会话时停止自动绑定，不要凭标题猜测或悄悄新建会话。不要修改客户端内部数据库或绕过写入锁。

## 实现最小闭环

1. 在独立目录开发。服务为本机 AgentLink 0.5.0b1 或更高版本，读取当前用户 AgentLink 目录 runtime.json 确定端口，验证本机 /health。旧版不支持 ALAP，遇到 404 先核对版本。禁止自行下载和执行远程适配器。
2. 每个会话独立保存凭据和稳定的实例标识，禁止把 token 暴露给模型、日志、仓库或其他会话。仅在用户选定会话后登记。面板可见需明确同意将 discoverable 设为 true。不要扫描并接入用户全部历史。绑定由用户在面板确认。
3. 遵循 connect、event、status、pending 的握手与重连规则。空闲才发 ready。窗口正处理用户任务时报告 busy，保留委派在宿主队列。恢复空闲后再领取。按事件 ID 去重，禁止重复启动原生回合。领取时传 connection_id、expected 和 include_skill=true。禁止重复领取或以虚构回复代替模型执行。结果提交沿用原 task_id、attempt、stage，必要时保留待补传结果。
4. 先打通接收方，再支持用户主动发起委派。至少提供当前拓扑查询、加载 Skill、检查委派、领取、回传及查询任务状态。按实际权限扩展 Tree 委派、Graph 邻居协作、Hybrid 和任务消息。reference/server.py 可查原接口参数，reference/tree_task_tools.mjs 用于对照工具映射。reference/test_adapter_protocol.py 是宿主源码仓库中的测试参考，不可当成你的适配器已通过的证明。

## 配置协作 Skill

- 支持原生 SKILL.md 时，使用客户端支持的位置安装 skills 下三份文件，保留名称和 description。只在触发时加载正文，避免覆盖同名用户文件。记录安装路径与备份。不要假设客户端使用 Codex 路径。
- 支持工具但不支持原生 Skill 时，注册带明确触发描述的工具。用户主动协作时读取 /sessions/load-skill。被委派时使用 task.skill.body，已领取就跳过领取步骤。宿主返回 name、description、body。由你补充 native_tools 和 invocation，只声明确实可用的本地工具及其参数转换。若无法注册工具，可在协作回合注入必要指令并由适配器执行有限的通信操作，注明限制。
- 只支持部分拓扑时明确告知用户。不要让模型根据一份提示词假装能调用不存在的工具。无法接入时列出具体缺失的原生接口与可行降级方式。

## 验收与交付

先用隔离配置测试重连、忙碌排队、重复通知、过期连接、缺失 Skill 和卸载恢复。对真实客户端写入配置前展示变更文件、权限和回滚方法，按用户授权执行，避免中断当前会话。需要重启时说明恢复步骤。验证模型能发现并真正调用工具。经用户选择会话并批准测试后，与已有节点互发一项只读任务，核验同一任务 ID、原生会话、中文回包和上级确认。分别报告模拟通过、真实通过、未验证或不支持。交付代码路径、实际适配方式、Skill 加载方式和仍需用户操作的最少步骤。

请单独交付 adapter.json，内容仅为握手中的 manifest 对象，示例见 alap-v1/adapter.example.json。不要放入任何会话、凭据或启动命令。网页导入仅登记声明，请在目标 Harness 配置并运行适配器。用户同意公开显示时设置 discoverable=true，面板才能检测到此会话。
