# 连接指南：把 DSH 注册为 Tree 节点并绑定父子关系

本文只讲“怎么接上”：注册 DSH 子节点、准备上级会话、绑定、验证、解绑。适配器的实现和验收记录见 [README.md](README.md)。

最短路径：

1. `--print-identity` 注册子节点，拿到 `session_id` 和 `token`；
2. 准备上级会话（新建 HTTP 上级，或终端接入的 Codex 会话）；
3. `POST /sessions/bind` 绑定 `父 → 子`；
4. 启动 `python -m tree_node_dsh` 常驻进程，确认 `online`；
5. `POST /sessions/delegate` 派发，`POST /sessions/task-status` 读回包。

> 适用环境：Windows + DeepSeek Harness Desktop；Tree 服务与 DSH 在同一台机器，默认 `http://127.0.0.1:8000`。
> Tree 的会话接口只接受本机回环请求，跨机器接入不在本版范围内。

## 0. 前置条件

1. Tree 服务已启动（在项目根目录）：

   ```powershell
   python -m agent_harness.server
   ```

   另开一个终端确认：

   ```powershell
   Invoke-RestMethod 'http://127.0.0.1:8000/health' | ConvertTo-Json -Compress
   ```

2. Python 3.10+ 可用；命令都在项目根目录执行。
3. DSH 能在本机启动。适配器会自动查找 `dsh`；启动适配器时可显式指定：

   ```powershell
   --dsh-command "E:\ds-harness\resources\runtime\cli\bin\dsh.cmd"
   ```

## 1. 准备：一个 UTF-8 安全的请求函数

Windows PowerShell 5.1 在发送字符串请求体时会按本地代码页编码，带中文的指令会乱码；统一用 UTF-8 字节发送即可。先粘贴这段到当前终端：

```powershell
$base = 'http://127.0.0.1:8000'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$env:PYTHONIOENCODING = 'utf-8'

function Invoke-TreeJson {
    param([string]$Uri, [string]$Method = 'Post', [hashtable]$Headers = @{}, $Body = $null)
    $params = @{ Uri = $Uri; Method = $Method; ContentType = 'application/json; charset=utf-8' }
    if ($Headers.Count) { $params.Headers = $Headers }
    if ($null -ne $Body) {
        $params.Body = [Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Compress -Depth 8))
    }
    Invoke-RestMethod @params
}
```

> 如果把整段保存成 `.ps1` 文件，请用 **UTF-8 with BOM** 保存；Windows PowerShell 5.1 会把无 BOM 的 UTF-8 当成本地代码页读取，中文字符串会直接语法报错。

## 2. 注册 DSH 节点身份

> 只需执行一次；之后重启会自动复用。

```powershell
$child = python -m tree_node_dsh --print-identity `
    --base-url $base --label dsh-node `
    --state-file data/tree-node-dsh/state.json `
    --log-level WARNING | ConvertFrom-Json

$child.session_id
$child.token
```

输出是一个 JSON 对象，包含：

| 字段 | 含义 |
| --- | --- |
| `session_id` | Tree 子节点 ID，绑定和派发时用 |
| `token` | 该节点凭据，等于密码；只在本机使用 |
| `label` | 注册名（默认 `dsh-node`） |
| `state_file` | 保存位置 |

说明：

- `--print-identity` 只做“注册或复用身份 + 打印”，**不会常驻**；常驻进程见第 5 步。
- 身份保存在 `data/tree-node-dsh/state.json`（`data/` 已被 git 忽略，且文件权限尽量收紧）。
- `--label` 只在首次注册时写入；之后改名不会改变已有节点。
- 重启时复用同一个 `session_id` 和 `token`，**不需要重新绑定**。
- 删除状态文件等于换一个新节点：会得到新的 `session_id`，需要重新绑定。
- 令牌不要贴到聊天、日志或提交到仓库。

## 3. 准备上级会话

上级就是“派发委托的一方”。按你实际的来源三选一。

### 3.1 新建一个 HTTP 上级（推荐先做连通性验证）

```powershell
$parent = Invoke-TreeJson -Uri "$base/sessions" -Body @{ label = 'my-main' }
$parent.session_id
$parent.token
```

这是脚本 / 另一个 Harness 扮演的上级，后面所有示例都用它的凭据。

### 3.2 已有 Codex 会话（终端接入）

给要接入的 Codex 对话创建本地协作身份：

```powershell
python -m agent_sessions --port 8000 register A
# 凭据写入 data/agent-sessions/8000/A.json（含 token）
```

然后用该身份启动 Codex 对话（完整命令见项目根目录 [README.md](../README.md) 的「通过终端接入已有的 Codex 对话」一节，核心是给 MCP 传 `--session A`）。这样这个 Codex 会话就是上级，可以把它的凭据读出来供第 4 步绑定：

```powershell
$parent = Get-Content -Raw -Encoding UTF8 'data/agent-sessions/8000/A.json' | ConvertFrom-Json
$parent.session_id
```

### 3.3 现有 Codex 桌面主会话

启动 DSH 适配器后，在新版 Tree 面板打开现有协作组，在「外部 Harness 节点」勾选 `dsh-node` 并保存绑定。随后在桌面主会话使用 `$tree-session-collaboration` 发出委托。下文手工绑定步骤用于单独的 HTTP 或终端上级。

## 4. 绑定父子关系

```powershell
$parentHeaders = @{ Authorization = "Bearer $($parent.token)" }

$binding = Invoke-TreeJson -Uri "$base/sessions/bind" -Headers $parentHeaders `
    -Body @{ child_token = $child.token }
$binding
```

成功时返回（示例）：

```json
{
  "binding_id": "example-c",
  "parent_id": "example-e",
  "child_id": "example-c",
  "active": true
}
```

规则：

- 用**父会话**的凭据调用；`child_token` 是子节点的 token。
- 父子双方都不能已经在别的协作组里；否则返回 409。
- 绑定是单向的：`父 → 子`。子节点不需要知道父的凭据。
- 绑定后，父会话的 `GET /sessions/inbox` 里 `children` 会出现这个子节点。
- 未组队时 `GET /sessions/tree` 返回 `null` 是正常的；Codex 的 `get_tree` 仍能从 `children` 看到直属子会话。

### 可选：用 `agent_sessions` 按名字绑定

如果父会话是用 `agent_sessions register` 建的（已有 `data/agent-sessions/<port>/A.json`），可以把 DSH 身份也写成同样的凭据文件，之后按名字管理：

```powershell
$dir = 'data/agent-sessions/8000'
New-Item -ItemType Directory -Force $dir | Out-Null
$json = @{ label = 'dsh-node'; session_id = $child.session_id; token = $child.token } | ConvertTo-Json -Compress
[IO.File]::WriteAllText((Join-Path $dir 'dsh-node.json'), $json)

python -m agent_sessions --port 8000 bind A dsh-node
python -m agent_sessions --port 8000 unbind A dsh-node   # 解除
```

注意用 `[IO.File]::WriteAllText` 写文件（UTF-8 无 BOM）。PowerShell 5.1 的 `Set-Content -Encoding UTF8` 会加 BOM，Python 读取时会解析失败。

## 5. 启动节点并确认在线

另开一个终端常驻运行：

```powershell
python -m tree_node_dsh --base-url http://127.0.0.1:8000 --label dsh-node
```

- 首次启动会复用第 2 步保存的身份，不再重复注册。
- 如果第 2 步用了别的 `--state-file`，这里要带上同一个路径；默认都是 `data/tree-node-dsh/state.json`。
- 日志出现 `子节点上线，开始领取任务` 即已登记在线状态。
- 在线状态每 5 秒续约；进程退出会主动撤销，异常退出则在租约（约 30 秒）过期后变离线。

确认在线（用父会话凭据）：

```powershell
$catalog = Invoke-TreeJson -Uri "$base/sessions/catalog" -Method Get -Headers $parentHeaders
($catalog.sessions | Where-Object { $_.session_id -eq $child.session_id }).presence.status
# 期望：online
```

> Tree 会拒绝向**已知离线**的节点派发，返回 `409 目标子会话当前离线`。所以先启动节点，再派发任务。

## 6. 验证一条只读任务

```powershell
$task = Invoke-TreeJson -Uri "$base/sessions/delegate" -Headers $parentHeaders -Body @{
    child_id    = $child.session_id
    instruction = '只读检查：列出当前工作区顶层前 5 个条目，不要修改任何文件。'
    context     = '连接验证任务'
}
$task.task_id
```

轮询回包（`acknowledge=true` 表示读取后确认，释放父会话的收件位）：

```powershell
do {
    $view = Invoke-TreeJson -Uri "$base/sessions/task-status" -Headers $parentHeaders `
        -Body @{ task_id = $task.task_id; acknowledge = $true }
    Start-Sleep -Seconds 2
} until ($view.status -in @('completed', 'failed', 'declined', 'needs_clarification', 'timeout', 'overall_timeout'))

$view.status
$view.result.output
```

期望看到 `completed`，以及 DSH 返回的真实正文。此时整条链路已经通了：`父 → claim → 本机 DSH 执行 → result → 父读取`。

## 7. 需要成组时（多级树）

如果这条关系要作为协作组的一部分（例如之后还要挂更多层级），用建组代替单点绑定：

```powershell
$tree = Invoke-TreeJson -Uri "$base/sessions/tree/create" -Headers $parentHeaders -Body @{
    member_tokens = @($child.token)
    template      = 'star'
}
$tree
```

- 调用者是根节点，`member_tokens` 是其余成员；`template` 可选 `star`、`chain`。
- 建组成功后 `GET /sessions/tree` 会返回成员、`links` 和 `revision`。
- 如果先做了第 4 步的单点绑定，再建组，这条绑定会作为组成员关系保留；反过来，组内会话不能再走 `/sessions/bind`（会 409）。
- `POST /sessions/tree` 和 `/sessions/tree/move` 用于调整组内关系。已有 Codex 面板组可按第 3.3 节添加外部节点。

## 8. 解除绑定与下线

```powershell
Invoke-TreeJson -Uri "$base/sessions/unbind" -Headers $parentHeaders `
    -Body @{ child_token = $child.token }
```

然后在子节点终端按 `Ctrl+C` 停掉进程。进程正常退出会撤销在线状态；父会话里的绑定关系需要上面这一步解除。

## 9. 常见问题

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `403 会话凭据无效` | token 不对、端口不对，或服务端数据库被重建 | 删除 `data/tree-node-dsh/state.json` 后重新执行第 2 步，并重新绑定 |
| `409 目标子会话当前离线` | 先派发了任务、后启动节点 | 先启动节点，确认第 5 步 `online` 后再派发 |
| `409 协作组的绑定由该组根节点统一修改` | 父或子已在协作组里 | 用建组方式（第 7 节），或换未入组的上层会话 |
| `409 只能委托当前直属子会话` | 没绑定、绑定被解除，或 child_id 写错 | 重新执行第 4 节，核对 `child_id` |
| 回传返回 `buffered` | 父会话收件箱满（默认 8 条未确认） | 父会话用 `task-status (... acknowledge=true)` 或 `/sessions/flow` 确认回包，适配器会自动重传同一份产物，不重跑模型 |
| 任务 `failed`，正文为“超过本阶段时限” | 单阶段默认 90 秒，模型没跑完 | 换更快的模型（`--dsh-model deepseek-account/deepseek-flash`，默认值）或把任务拆小 |
| 日志出现 `无法恢复 DSH 会话 … active write handle` | 该 DSH 会话正在桌面端打开 | 关闭桌面端对应会话后重启适配器；或让适配器新建会话（自动） |
| 注册后 `session_id` 变了 | 删除了状态文件或换了 `--state-file` | 用同一条 `--state-file` 路径启动，且不要删除该文件 |

## 10. 安全与清理

- `data/tree-node-dsh/state.json` 和 `data/agent-sessions/<port>/*.json` 都含凭据，只留在本机，不要提交。
- `--permission allow`（默认）会自动批准 DSH 的工具审批请求；只把适配器接到可信的 Tree 服务。需要更严时用 `--permission reject`。
- 联调可能在 `~/.dsh/sessions/<workspace>/` 留下测试会话，可在 DSH 桌面端删除；适配器自身固定复用一个会话。
- 换 Tree 端口时，所有 `$base` 和 `--base-url` 一起改；`agent_sessions` 用 `--port`。
