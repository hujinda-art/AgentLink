# Tree × DeepSeek Harness 子节点适配器

DeepSeek 原会话接入开发版和发布版请使用[共享桌面插件](desktop-plugin.md)。下文的独立进程不需要同时启动。

桌面插件使用[共享协作 Skill](../README.md#跨-harness-共享协作-skill)。自动领取后查看 `task.skill.body`，用 `task.skill.native_tools` 对照本端工具。普通回合需要协作时先调用 `tree_load_skill({})`。升级时先更新宿主，再重载插件。

把本机的 **DeepSeek Harness（DSH）** 接入 Tree，作为一个可以领取委托、在本机执行、再把结果回传给上级的独立子节点。适配层只使用 Tree 现有的 HTTP 接口，不修改 `agent_harness/`、`agent_sessions/` 或 `agent_tree/` 的任何代码。

- 运行位置：与 Tree 服务同一台 Windows 机器，默认 Tree 地址 `http://127.0.0.1:8000`。
- Harness 入口：DSH 自带的官方 `dsh` 命令，`acp` profile（ACP v1 over stdio）。
- 依赖：仅 Python 标准库；不需要额外 pip 包。

## 1. 运行入口结论（先确认再实现）

本机安装的是 DeepSeek Harness Desktop `0.2.2-rc.5`，`dsh` 启动器位于
`E:\ds-harness\resources\runtime\cli\bin\dsh.cmd`（也可用 `--dsh-command` 或环境变量 `DSH_CLI` 指向其他安装）。

官方入口有三种，结论如下：

| 入口 | 能否恢复指定已有会话 | 能否单轮执行并取回结果 | 本适配器是否采用 |
| --- | --- | --- | --- |
| `dsh --profile acp`（ACP stdio） | **能**：`session/resume` 按 session id 恢复已保存且未活跃的会话 | **能**：`session/prompt` 阻塞到回合结束，`session/update` 流式返回文本 | **采用** |
| `dsh --profile headless --session-id <id>` | 能，但要求 cwd、agent preset 与保存记录完全一致，未知 id 直接失败 | 能，stdout 打印最终答复，`--json` 给事件流 | 未采用 |
| Python SDK `DeepSeekHarness.run(..., session_id=...)` | 能 | 能 | 未采用（本机未安装 SDK 包） |

为什么选 ACP：

1. `headless` profile 会**忽略 GUI 已保存的登录凭据**，只读启动环境、`<cwd>/.env` 或 `$DSH_HOME/.env` 里的 `DEEPSEEK_API_KEY`。本机没有该环境变量，直接跑 headless 会报 `no API key for provider route "deepseek-official"`。ACP profile 沿用凭据存储（默认顺序：已保存凭据优先），无需把密钥写进任何文件。
2. ACP 一个进程可长期持有同一会话，每个 Tree 任务就是一次 `session/prompt`；进程退出后 `session/resume` 可以接着用同一段历史。
3. ACP 是 DSH 官方声明的自动化接口（`initialize` / `session/new` / `session/resume` / `session/set_config_option` / `session/prompt` / `session/cancel` / `session/close`）。

已实测的恢复限制：

- **已保存、当前未活跃的会话可以恢复**。适配器重启后会恢复自己的 DSH 会话（实测同一 session id 连续两轮）。
- **DSH 桌面端加载的会话可能继续持有写入锁**。显式指定 `--dsh-session-id` 后，适配器会先登记在线，有待办时再尝试恢复原会话。写入锁被占用期间，委托留在 Tree 的队列中；取得写入权后领取，执行结束后释放。其他恢复错误会随委托回传。
- ACP 会话恢复要求同一个工作目录。用原来的 `--dsh-cwd` 接入，并用独立的 `--state-file` 保留对应的 Tree 身份。

## 2. 目录

```
tree_node_dsh/
├── README.md            # 实现、配置与验收
├── CONNECT.md           # 连接指南：注册节点、绑定父子关系
├── __main__.py          # CLI 入口、配置、信号处理
├── tree_api.py          # Tree 会话 HTTP 客户端（Bearer token）
├── worker.py            # 身份复用、在线状态、领取循环、回传与 buffered 重传
├── acp.py               # DSH ACP stdio 客户端（进程、会话、模型、权限、取消）
├── agent_runner.py      # 把任务拼成提示词、执行、按 Tree 状态归一化
├── state.py             # 原子写入的状态文件
├── scripts/e2e_live.py  # 真实 Tree 服务联调脚本
└── tests/               # 12 个无模型单元测试
```

## 3. 快速开始

完整的注册、绑定、验证步骤见 [CONNECT.md](CONNECT.md)。常驻运行：

```powershell
# 常驻子节点：首次自动注册，之后复用身份
python -m tree_node_dsh --base-url http://127.0.0.1:8000 --label dsh-node
```

只注册/查看身份（用于在 Tree 侧绑定）：

```powershell
python -m tree_node_dsh --print-identity --label dsh-node
# {"session_id": "...", "token": "...", "label": "dsh-node", "state_file": "..."}
```

运行单元测试：

```powershell
python -m unittest discover -s tree_node_dsh/tests -t . -v
```

真实联调（会自动注册上级会话与子节点、绑定、派发只读任务、启动适配器、读取真实回包）：

```powershell
python -m tree_node_dsh.scripts.e2e_live
```

## 4. 工作流程

1. **注册与身份复用**：`POST /sessions` 取得 `session_id` 和 `token`，写入状态文件；重启时先用保存的 token 调
   `POST /sessions/runtime` 验证，403 才重新注册。后续所有请求都带 `Authorization: Bearer <token>`。
2. **登记 Harness 类型与在线状态**：`POST /sessions/runtime` 登记 `backend`（默认 `deepseek-harness`）与模型名；
   `POST /sessions/presence` 用一次性 `lease` 上线并每 5 秒续约，正常退出时撤销，异常退出则由租约过期变离线。
3. **领取**：空闲时 `POST /sessions/claim`；返回 `task: null` 就按 `--poll-interval` 继续等待。领取后按返回的
   `remaining_seconds` 与 `stage_remaining_seconds` 取较小值，减去 `--timeout-margin`（默认 5 秒）作为本阶段预算，
   预算耗尽前主动取消并回传 `failed`，保证仍赶在阶段截止前送达。
4. **执行**：把 `instruction`、`context` 和（恢复阶段时的）`subtask_results` 拼成一条提示词，交给持久 DSH 会话执行。
   任务允许在提示词里用一行 `NEEDS_CLARIFICATION: <问题>` 或 `DECLINED: <理由>` 映射为 Tree 的对应状态。
5. **回传**：`POST /sessions/result` 提交领取时的 `task_id`、`attempt`、`stage`、`status` 与 `content`（≤16000 字符）。
6. **buffered / 网络失败重传**。独立 worker 先把回包写入状态文件，再发送。桌面插件和 worker 收到 `buffered` 且 `auto_retry=true` 时由宿主按接收者 FIFO 接管补传。缺少接管标记或连接失败时，
   保留同一份 payload 并按间隔重试；**重试只重发 HTTP 请求，不重新运行模型**。适配器重启后也会先补发未送达的回包。

## 5. 配置

| 参数 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--base-url` | `TREE_BASE_URL` | `http://127.0.0.1:8000` | Tree 服务地址 |
| `--label` | `TREE_NODE_LABEL` | `dsh-node` | 首次注册的节点名称 |
| `--state-file` | — | `data/tree-node-dsh/state.json` | 身份、DSH 会话、未送达回包 |
| `--backend` | `TREE_NODE_BACKEND` | `deepseek-harness` | `/sessions/runtime` 登记的 Harness 类型 |
| `--model-name` | `TREE_NODE_MODEL` | 取 `--dsh-model` 的模型部分 | 登记的模型名 |
| `--dsh-command` | `DSH_CLI` | 自动查找 `dsh` / Desktop 自带 `dsh.cmd` | DSH 启动器 |
| `--dsh-profile` | — | `acp` | ACP profile |
| `--dsh-cwd` | — | 已保存的工作目录或当前目录 | DSH 会话工作目录（恢复会话要求一致） |
| `--dsh-session-id` | `TREE_NODE_DSH_SESSION` | 空 | 严格恢复指定原会话，并在后续启动保留此约束 |
| `--dsh-model` | `TREE_NODE_DSH_MODEL` | 原对话模型或 `deepseek-account/deepseek-flash` | `provider/model`，用于显式切换模型 |
| `--reasoning-effort` | — | 空 | 可选，ACP 支持时生效 |
| `--permission` | — | `allow` | 工具审批：`allow` 自动允许，`reject` 自动拒绝 |
| `--poll-interval` | — | `2.0` | 空闲领取间隔 |
| `--retry-interval` | — | `2.0` | 回传重试间隔 |
| `--presence-interval` | — | `5.0` | 在线续约间隔 |
| `--timeout-margin` | — | `5.0` | 阶段预算中留给回传的秒数 |
| `--max-tasks` / `--once` | — | — | 处理 N 个任务后退出 / 只处理一次 |

状态文件示例：

```json
{
  "tree": {"session_id": "…", "token": "…", "label": "dsh-node"},
  "dsh":  {"session_id": "example-session", "cwd": "C:\\work\\AgentLink"},
  "pending_result": {"payload": {"task_id": "…", "attempt": 1, "stage": 1,
                                 "status": "completed", "content": "…"},
                     "overall_deadline_at": 1796397219.8, "parked_at": 1796396662.4}
}
```

`data/` 已在 `.gitignore` 中，状态文件含 Tree token，默认只在本机保存。

## 6. 与 Codex 主会话联调

在 Tree 面板中打开 Codex 协作组，在「DeepSeek 桌面对话」找到原对话，点击「接入」并保存绑定。星型布局会把它挂到主会话下，自定义布局可选直属上级。面板会启动对应原会话的适配器。

本轮实际验证的是**完全相同的 HTTP 路径**：脚本注册一个上级会话，用 `POST /sessions/bind` 绑定 DSH 子节点，用 `POST /sessions/delegate` 派发只读任务，再由上级用 `POST /sessions/task-status` 读回真实回包。Codex 的 Tree MCP 调用的就是这些端点，回包也落在同一套服务端记录里。

Codex 主会话在保存绑定后可以这样委托：

```text
$tree-session-collaboration 用 get_tree 核对我当前会话与直属下级；
向 DSH 子节点（session_id 由 --print-identity 给出）派发一条只读任务并查询回包。
```

## 7. 验收记录

单元测试（12 个，全部通过）：

- 领取 → 执行 → 回传，校验 `task_id`/`attempt`/`stage`/`status`/`content`。
- 没有待办时保持空闲，不产生回包。
- 执行抛错 → `failed` + 原因正文。
- 回传连续两次 `buffered` → 只运行一次模型，第三次送达同 payload。
- 未送达回包写入状态文件，模拟重启后直接补发，不重新运行模型。
- 阶段预算取 `min(总剩余, 阶段剩余) - 回传余量`。
- `NEEDS_CLARIFICATION:` → `needs_clarification`。
- 模型选项值必须是无空格的紧凑 JSON（修复过一次真实联调中的 `unknown model option`）。

真实联调（`python -m tree_node_dsh.scripts.e2e_live`，对运行中的 `127.0.0.1:8000`）：

- 子节点注册、runtime/presence 登记、父子绑定。
- 第 1 轮：`queued → running → completed`，上级 `task-status` 读到真实正文（列出工作区顶层条目并解释 `/sessions/claim`）。
- 第 2 轮：适配器**重启**后复用同一 Tree 身份、恢复同一 DSH 会话（日志 `已恢复 DSH 会话`），再次完成并回传。
- 无待办：新起适配器 `--once`，不领取、不产生回包，退出码 0。
- 真实失败路径：一次使用 `deepseek-v4-pro` 的联调中任务超过 85 秒阶段预算，适配器主动取消并回传 `failed`（“超过本阶段时限”），上级读到失败正文。

未覆盖的部分：

- `buffered` 只在单元测试里触发；真实服务只有在上级收件箱满（默认 8 条未确认回包）时才会缓冲，联调没有刻意占满上级收件箱。
- 此处的适配器原始验收使用 HTTP 上级。桌面主会话的接入方式见第 6 节。
- 跨机器接入：当前按同机 `127.0.0.1` 设计；`--base-url` 可改，但 Tree 的会话接口只接受本机回环请求。

## 8. 运维注意

- `--permission allow` 会自动批准 DSH 工具审批请求。委托内容来自 Tree 上级，请只把适配器接入可信的 Tree 服务；需要更严策略时用 `--permission reject`，或在 `agent_runner.build_prompt` 里收紧任务边界。
- 适配器按阶段预算取消 DSH 回合，但取消后模型可能仍在收尾；下一次任务会复用同一会话。
- 联调会产生若干测试 DSH 会话（`~/.dsh/sessions/<workspace>/`），可在 DSH 桌面端自行删除；适配器自身只固定使用一个会话。
