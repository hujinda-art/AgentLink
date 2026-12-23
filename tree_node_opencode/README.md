# Tree × OpenCode 原会话子节点适配器

桌面插件使用[共享协作 Skill](../README.md#跨-harness-共享协作-skill)。自动领取后查看 `task.skill.body`，用 `task.skill.native_tools` 对照本端工具。普通回合需要协作时先调用 `tree_load_skill({})`。升级时先更新宿主，再重载插件。

把**已经打开的一条 OpenCode 原会话**接入 Tree 子节点。用户继续在 OpenCode 原窗口发消息；Codex 主会话通过 Tree 委托同一个会话，OpenCode 在队列中执行 Tree 任务，再把该委托的结果回传。适配器不创建新的 OpenCode 会话，也不修改原会话的工作目录、模型和权限。

- 运行位置：与 Tree 服务同一台 Windows 机器。
- Tree 地址：默认 `http://127.0.0.1:8000`。
- 用户级插件支持同一本机 OpenCode 服务下的多条原会话，包括不同工作目录。每条会话使用独立的 Tree 节点身份。
- 依赖：OpenCode Desktop 自带服务端插件运行时；Python 侧仅用标准库。

## 1. 支持范围

本机 OpenCode Desktop 2.3.0，通过服务端插件连接已有会话。

## 2. 目录

```text
tree_node_opencode/
├── README.md                       # 本文
├── opencode.example.json           # OpenCode 插件配置示例
├── __main__.py                     # 注册/复用 Tree 身份，校验 OpenCode 原会话
├── opencode_api.py                 # OpenCode 本机 HTTP 客户端（Basic 认证）
├── tree_api.py                     # Tree 会话 HTTP 客户端（Bearer token）
├── state.py                        # 原子写入的本机状态文件
├── plugin/
│   ├── index.js                    # OpenCode 服务端插件入口
│   └── core.mjs                    # 轮询/排队/领取/回传/重传状态机
├── scripts/
│   ├── e2e_live.py                 # 真实 Tree + 真实 OpenCode 验收脚本
│   ├── reload_opencode.py          # 重载目录插件并检查加载状态
│   └── flaky_tree_proxy.py         # 回包失败注入（仅验收测试）
└── tests/
    └── plugin.test.mjs             # 6 个无模型的插件状态机测试
```

## 3. 接入方式

### 3.1 为什么用 OpenCode 服务端插件

OpenCode 2.3.0 提供 `delivery: "queue"`：

```text
POST /api/session/{sessionID}/prompt
{
  "id": "msg_...",
  "text": "...",
  "delivery": "queue"
}
```

`delivery` 默认是 `steer`，会插入当前回合；显式传 `queue` 时，消息进入同一会话的持久队列，等当前工作结束后再开始。适配器因此可以直接运行在原窗口所属的服务实例里：

- 不需要抢占会话文件或启动第二个 OpenCode；
- 原窗口马上能看到 Tree 唤醒消息和工具调用；
- 原会话的目录、模型、权限和工具配置保持不变；
- 服务端插件可以直接注册 `tree_claim_task` / `tree_return_task` 两个工具。

### 3.2 Tree 身份与登记

1. `POST /sessions` 首次注册，`label` 使用可辨识名称。
2. 本地状态文件保存返回的 Tree `session_id` 和 token；重启复用。
3. `POST /sessions/runtime` 登记：

```json
{
  "backend": "opencode",
  "discoverable": true,
  "model_name": "opencode-go/deepseek-v4.1-flash",
  "conversation": {
    "session_id": "ses_...",
    "title": "原会话标题",
    "workspace": "F:\\...\\agent协作"
  }
}
```

登记完成后，Tree 面板的「外部 Harness 节点」会出现这个节点，标签后显示 `opencode`，可勾选并绑定到 Codex 根会话。

### 3.3 排队、唤醒和领取

插件每 2 秒调用 Tree 的通用 `POST /sessions/pending`，只拿到 `{expected}`：

```json
{"expected": {"task_id": "…", "attempt": 1, "stage": 1}}
```

拿到后不立刻领取，而是先向原会话排入一条 `delivery: "queue"` 的唤醒消息，消息 ID 由 `(task_id, attempt, stage, wake_generation)` 生成。然后：

1. OpenCode 发出 `session.inbox.delivered`，且 `inboxID` 等于唤醒消息 ID；
2. 插件确认该唤醒消息真正进入了原会话回合；
3. 模型调用 `tree_claim_task`，工具用同一个 `expected` 调 `POST /sessions/claim`；
4. 领取成功后，模型拿到 `instruction`、`context`、`subtask_results`、`remaining_seconds`、`stage_remaining_seconds`；
5. 模型执行后用 `tree_return_task` 回传 `task_id`、`attempt`、`stage`、`status`、`content`。

启用 Code Mode 的会话通过 `execute` 中的 `tools.tree_claim_task` 和 `tools.tree_return_task` 收发，未启用时直接调用同名工具。适配插件管理 Tree 凭据，并将回包正文作为 UTF-8 JSON 发送。联调脚本的 `--expect-result` 参数可以逐字核对回包。

用户消息也走同一会话队列。插件注册了 `prompt` hook：在**已接入的这条会话**里，把客户端默认的 `steer` 改成 `queue`。因此用户在 Tree 任务执行期间发消息时，消息会排在 Tree 回合之后，而不会插进 Tree 回合、把用户回复混进委托结果。这个行为可以用 `queueUserMessages: false` 关闭，但不建议在第一版关闭。

回包只来自 `tree_return_task` 的显式 `content`。即使同一条会话里还有用户消息，Tree 也只会收到模型给该委托填写的正文。

### 3.4 回包失败与重传

- 回传前先把 payload 写入 `data/tree-node-opencode/state.json` 的 `pending_result`；
- 收到 `buffered` 且 `auto_retry=true` 时清除本地副本，宿主按接收者 FIFO 补传。
- 缺少自动补传标记的 `buffered`、HTTP 5xx 或网络中断时保留同一份 payload，每 2 秒重发。
- **重发只重发 HTTP，不重新运行模型**；
- 适配器重启后先补发 `pending_result`，再继续轮询；
- `400/403/409` 视为不可重试，停止重发并记录。

### 3.5 Tree 侧改动

新增通用接口：

```text
POST /sessions/pending
Authorization: Bearer <子节点 token>
{"native_session_id": "ses_..."}
```

行为：

- 用 token 找到 Tree 子节点；
- 校验 `agent_session_runtime.native_session_id` 与请求中的原会话 ID 一致；
- 返回 `{"expected": {"task_id", "attempt", "stage"}}` 或 `{"expected": null}`；
- 不限制 backend，因此 `opencode`、`deepseek-harness` 等原会话宿主都能使用。

原有 `POST /sessions/dsh-desktop/pending` 保留，继续校验 `backend='deepseek-harness'`，兼容旧 DeepSeek 适配器。

## 4. 配置

把 `tree_node_opencode/opencode.example.json` 的内容合并到项目根目录的 `opencode.json`（或 `opencode.jsonc`）：

```json
{
  "$schema": "https://opencode.ai/config.json",
  "plugins": [
    {
      "package": "./tree_node_opencode/plugin",
      "options": {
        "stateFile": "data/tree-node-opencode/state.json",
        "baseUrl": "http://127.0.0.1:8000",
        "queueUserMessages": true,
        "pollIntervalMs": 2000,
        "presenceIntervalMs": 5000,
        "retryIntervalMs": 2000,
        "maxWakeAttempts": 8
      }
    }
  ]
}
```

`stateFile` 相对路径按 OpenCode 项目的 canonical 目录解析。项目配置会被子目录继承；插件在非原会话目录会直接 no-op，不会重复接入。

状态文件示例（含 Tree token，默认在 `data/`，已被 `.gitignore` 忽略）：

```json
{
  "tree": {
    "session_id": "…",
    "token": "…",
    "label": "opencode-node",
    "base_url": "http://127.0.0.1:8000"
  },
  "opencode": {
    "session_id": "ses_…",
    "title": "…",
    "workspace": "F:\\…\\agent协作",
    "base_url": "http://127.0.0.1:28894",
    "model": "…"
  },
  "pending_result": {
    "task_id": "…", "attempt": 1, "stage": 1,
    "status": "completed", "content": "…"
  }
}
```

凭据只保存在本机状态文件里，不出现在 OpenCode 提示词、会话历史、Git 或配置示例中。

## 5. Windows 启动与停用

### 从 Tree 面板接入多条原会话

在 Tree 项目根目录运行一次用户级安装命令：

```powershell
.\.venv\Scripts\python.exe -m tree_node_opencode.scripts.install_user_plugin
```

安装命令将旧项目插件条目迁移到 OpenCode 用户配置，保留已有 `state.json` 的身份。确认已启动新版 Tree 服务及本机 OpenCode 服务。在 Tree 面板把 OpenCode 原会话加入侧栏，点击「接入」后保存绑定。面板按原会话 ID 自动登记，重复接入复用节点。新节点状态保存在 `data/tree-node-opencode/desktop-<Tree 节点 ID>.json`。点击「移出」并保存可解除绑定。

### 手动配置单会话

### 启动

1. 启动 Tree 服务（需要包含本文的 `/sessions/pending` 改动）：

```powershell
# 在仓库根目录运行
python -m agent_harness.server
```

2. 列出 OpenCode 现有会话，选定要接入的一条：

```powershell
python -m tree_node_opencode --list-sessions
```

3. 首次登记 Tree 子节点（一条命令即可，重复执行会复用身份）：

```powershell
python -m tree_node_opencode `
  --opencode-session-id ses_你的会话ID `
  --label opencode-node
```

4. 在项目根目录按第 4 节创建/合并 `opencode.json`。

5. 重载当前 OpenCode 目录，让插件生效（无需关闭 OpenCode）：

```powershell
python -m tree_node_opencode.scripts.reload_opencode
```

如果输出中 `tree_plugin.state.status` 为 `active`，说明插件已加载。也可以在 OpenCode Desktop 重启后自动加载。

6. 打开 Tree 面板，将已登记的 OpenCode 会话加入侧栏，刷新「OpenCode 与外部节点」的状态，点击「接入」后保存绑定。要解除绑定，点击「移出」后保存。

### 停用

1. 从 `opencode.json` 删除对应的 `plugins` 条目；
2. 重载目录或重启 OpenCode：

```powershell
python -m tree_node_opencode.scripts.reload_opencode
```

此时插件停止，租约撤销，节点变为离线。若还需彻底退出 Tree 协作组，在面板解除绑定；需要忘记本机身份时删除：

```powershell
Remove-Item data\tree-node-opencode\state.json
```

## 6. 已知限制

- 手动单会话配置仍可用，每份状态仅对应一条原会话。面板接入流程由用户级插件管理多条会话。
- OpenCode 2.3.0 的 HTTP API 标注为 experimental；升级 OpenCode 后需要重新验证 `delivery: "queue"`、`session.inbox.delivered` 和工具 API。
- 插件工具注册在项目 location 上，同项目其他 OpenCode 会话也能看到 `tree_claim_task` / `tree_return_task`；工具执行时会校验 `context.sessionID`，非接入会话调用会被拒绝。
- 插件被频繁热重载时，旧实例可能留下未完成的唤醒等待；正常使用只需在配置变化后重载一次。每次新的唤醒使用递增的 `wake_generation`，不会复用已经 delivered 的消息 ID。
- 如果模型收到唤醒但没有调用 `tree_claim_task`，插件会在该回合结束后重新排队新的唤醒；同一委托最多排 `maxWakeAttempts` 次（默认 8），超过后停止继续排队并写日志，任务由 Tree 自身排队/总时限结束。没有领取就不会给 Tree 回包。
- Tree 面板的「启动适配器」按钮目前只支持 DeepSeek；OpenCode 节点由 OpenCode 服务端插件自动运行，面板中只需绑定。
- 只支持本机回环地址；Tree 会话接口本身也只接受本机请求。
