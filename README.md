# AgentLink

**让 Codex、DeepSeek Harness 和 OpenCode 中已有的对话在本机协作。**

[选择通信拓扑](#选择通信拓扑) · [协作面板操作](#协作面板操作) · [配置与排错](docs/guide.md) · [安全与隐私](SECURITY.md) · [更新记录](CHANGELOG.md)

## 选择版本

| 使用场景 | 下载与启动 |
| --- | --- |
| 首次接入已有对话，使用 Tree、Graph 或 Hybrid | 使用当前 `main` 分支，按下方步骤安装，运行 `python -m agentlink ui` |
| 使用 Strict 黑板，或统一管理开发版与发行版 | [开发版源码](https://github.com/hujinda-art/AgentLink/tree/codex/development) · [开发版快速配置](#开发版快速配置) |

两版都能连接已有会话。模型和额度由原客户端提供，启动面板和保存绑定无需另填 API Key。下图使用示例会话展示发行版的星型协作组。

![发行版协作面板，主会话分别连接接口检查和测试验证](docs/panel.png)

## 发行版多进程（从 0.5.0b2 开始）

在协作面板点击「＋ 新建进程」，保留建议名称或输入如 `release-docs`。服务会分配本机端口并打开新进程。通过页顶下拉框切换，点击「进程管理」可启动离线进程、停止或重启当前进程。普通重启等待在途任务完成，等待期间可以取消。强制重启有两次确认，未交付的结果可能丢失。

默认实例为 `release`，新进程的数据库、日志和绑定保存在 `~/.agentlink/data/instances/<名称>`。客户端安装配置由各进程共用。升级后请在 Harness 管理页更新接入并重启客户端。请为不同进程选择不同的原生会话和工作目录。Codex 会拒绝路由到多个在线绑定，DeepSeek 和 OpenCode 对同一会话只使用最先发现的连接。

停止最后一个进程后，用 `python -m agentlink ui` 重新打开默认实例，再从「进程管理」启动其他进程。独立发行版不包含 Strict 黑板。使用开发版共享路由时，统一通过开发版入口管理进程，避免重复登记。

![发行版进程管理](docs/instances.png)

### 从发行版新建开发版进程

从 `0.5.0b3` 起，安装两版源码后可以在同一个面板管理两种进程。请先按下方「开发版快速配置」准备开发版仓库及其 `.venv`。已有开发版的用户请在开发版目录执行 `git pull --ff-only`，确认其中包含 `agent_harness/release_bridge.py`。

在发行版目录运行一次以下命令，将路径换成你信任的开发版根目录。发行版会使用该目录中的虚拟环境运行开发版启动器。

```powershell
.\.venv\Scripts\python.exe -m agentlink link-dev "E:\AI\AgentLink-dev"
```

刷新面板，选择「＋ 新建进程 → 版本 → 开发版」，保留建议名称或填写 `dev-docs` 等名称。保存后自动进入新面板。如果只想启动已登记的 `dev` 或 `dev2`，可在「进程管理 → 启动」中选择。开发版进程使用开发版目录的环境配置和数据库，Strict 黑板仅在开发版面板显示。桌面客户端跨版本协作仍需配置共享路由。

移动开发版目录后重新执行 `link-dev`。运行 `.\.venv\Scripts\python.exe -m agentlink unlink-dev` 可解除关联，已运行的开发版进程会继续运行。

## 1. 安装发行版

如果已有 Windows 版 `AgentLink.exe`，双击并选择「启动并打开工作台」，然后转到第 2 步。关闭启动器窗口后服务仍会运行。使用源码的用户请继续以下步骤。

以下步骤适用于 Windows 10/11 x64 的 PowerShell。准备好 Git 和 Python 3.10 或更高版本（推荐 3.11），并安装、登录要接入的客户端。使用 Codex 时，请确认本机已安装支持 App Server 的 Codex CLI。首次安装需要联网下载 Python 依赖。

**已克隆仓库的用户**直接在包含 `pyproject.toml` 的仓库根目录打开 PowerShell，跳到第二个命令块。尚未克隆时先运行下面两行。

```powershell
git clone https://github.com/hujinda-art/AgentLink.git
Set-Location AgentLink
```

创建独立环境、安装当前仓库的代码并打开管理页。无需激活虚拟环境，也无需下载或编译 Windows 安装包。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe -m agentlink ui
```

第二行末尾的 `.` 表示当前目录。若系统仅能识别 `py`，且已安装 Python 3.11，可将第一行换成 `py -3.11 -m venv .venv`。

首次启动会自动初始化配置和数据库，并在浏览器打开「Harness 管理」。若浏览器没有弹出，打开终端打印的地址即可。已完成引导的用户会直接进入协作面板，点击顶部的「Harness 管理」即可返回。

> 从旧版 EXE 切换时，先结束正在执行的任务并停止旧服务。接入配置会引用虚拟环境的绝对路径，请保留仓库位置和 `.venv`。如果之前使用过旧版，请在下一步预览并核对接入路径。

## 2. 在 Harness 管理页配置客户端

1. **选择客户端。** 在「接入与更新」中只勾选要使用的客户端。只用一种 Harness 也能让其中两个已有会话协作。管理页不会替你安装客户端。
2. **检查并写入配置。** 点击「预览更改」，核对文件位置后点击「确认写入」。Codex 会注册 MCP 并安装 Tree、Graph、Hybrid 三份 Skill。DeepSeek Harness 和 OpenCode 会注册各自的插件，按需加载共享 Skill。
3. **重启并检测。** 完全退出并重新打开刚配置的客户端，进入要协作的工作区，回到网页点击「重新检测」。看到「近 20 秒收到适配器信号」说明适配器近期有活动。尚未接入具体会话时，在线会话数可以为 0。
4. **进入协作面板。** 点击「完成引导，进入协作面板」。也可以先「跳过配置」，稍后从面板顶部返回。

如果出现「检查失败」或提示接管已有配置，请先查看卡片上的文件路径和原因。使用多服务共享插件或自定义 Skill 时，先确认覆盖会影响哪些服务。可参考[配置与排错](docs/guide.md)。

![首次配置](docs/setup.png)

## 3. 绑定两个会话并验证第一次委派

1. 点击「新建协作组」，选择「Tree · 层级」。在「添加历史会话」中选择 Harness，搜索已有对话，分别点击「加入侧栏」，选好两个会话后点击「完成」。
2. 在侧栏按客户端分栏勾选要协作的会话。点击「改名」可以设置 AgentLink 节点名称，原客户端的对话标题保持不变。**加入侧栏只方便查找，保存绑定后才会建立协作关系。**
3. 选择「主会话」，布局选「星型 · 直接分派」。如果想在原 Codex 窗口发出委派，将「主会话运行位置」设为「Codex 桌面端」。点击「保存绑定」。
4. 如果子会话是 Codex，想让它自动接收任务，请在保存后开启「自动领取」。选择桌面端执行时，保持目标对话打开。DeepSeek 和 OpenCode 由各自适配器领取任务。
5. 在主会话发送下面这条测试指令。模型调用可能消耗客户端额度。

> 请用 Tree 把计算 17 × 23 的任务委托给已绑定的子会话，等它回包后告诉我结果。

在面板的「任务与回包」中确认执行者是选定的子会话、任务已完成，且主会话收到了 **391**。仅凭主会话答对算式无法确认发生过委派。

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

第一条脚本会**同时配置 Codex 和 OpenCode**，需要已有的 `%USERPROFILE%\.codex\config.toml`（设置了 `CODEX_HOME` 时以该目录为准）。仅使用 OpenCode 且没有 Codex 配置时，请按 [OpenCode 独立接入说明](https://github.com/hujinda-art/AgentLink/blob/codex/development/tree_node_opencode/README.md) 操作。使用 Codex 时还需支持 App Server 的 Codex CLI。

完全退出并重新打开已配置的客户端，打开对应工作区。点击「添加历史会话」，将两条对话加入侧栏并勾选，选择「Tree · 层级」和主会话，点击「保存绑定」。在主会话要求把 `17 × 23` 委托给子会话，检查「任务与回包」里的执行者、完成状态和结果 `391`。如果同一会话绑定了多个服务，明确指定 `tree_service=dev`。

需要第二组独立任务时，执行 `.\.venv\Scripts\python.exe -m agent_harness.instances start dev dev2 --open`，通过页顶「进程」切换。每个进程独立保存绑定和任务。请给不同进程分配不同的原生会话和工作目录。

[开发版面板截图](https://github.com/hujinda-art/AgentLink/blob/codex/development/docs/panel.png) · [同时运行两版及配置 Strict 黑板](https://github.com/hujinda-art/AgentLink/tree/codex/development#切换进程与版本)

## 选择通信拓扑

每个节点代表一条已有对话。连线决定谁可以直接联系谁、谁能向谁派发任务。任务的执行顺序由发起者安排。第一次使用时，建议先用两个会话完成上面的验证，再按分工增加节点。

| 拓扑 | 如何配置 | 适合的分工 |
| --- | --- | --- |
| Tree · 层级 | 选定主会话。星型让主会话直接分派，链型让节点逐级分派，自定义布局可以逐个指定上级。 | A 将代码检查和文档检查分别交给 B、C，收到两份回包后统一汇总。 |
| Graph · 平级 | 全连接让任意两个节点直接协作，环形按选择顺序首尾相连，自定义布局只保留需要的连接。 | B 和 C 需要相互发起请求，双方都可以直接向对方交付结果。 |
| Hybrid · 混合 | 在同一张图中添加父子关系和平级连接。 | A 负责分派和验收，B、C 各自向 A 回包，也能直接核对接口。 |

**怎样搭建上面的 Hybrid 示例**

1. 勾选 A、B、C，选择「Hybrid · 混合」。在「连接方式」选「父 → 子 · 先选上级」，依次点击 A、B，再依次点击 A、C。
2. 切换到「平级 ↔ 双向协作」，依次点击 B、C。画布应显示两条橙色箭头和一条绿色双箭头。祖先和后代之间不能再加平级边。
3. 点击「保存绑定」。此时 A 可以分别委派 B、C，B 和 C 可以直接讨论。若希望 C 等 B 完成后再开始，请让 A 收到 B 的回包后再派发给 C。

## 协作面板操作

| 想做什么 | 操作 |
| --- | --- |
| 找到并绑定原会话 | 在「添加历史会话」中按客户端搜索，加入侧栏后勾选成员。核对工作目录和节点名称，配置连线，再点击「保存绑定」。 |
| 调整连接 | 在 Graph 自定义布局中依次点击两个节点可添加或移除连线。在 Hybrid 中先选择连接方式，同一对节点重新连接会替换旧关系。拖动节点只调整画布位置。 |
| 发送任务或消息 | 在 Graph 或 Hybrid 中选择「发起会话」。需要结果时选择「协作请求 · 需要交付」并指定接收会话。补充信息用「点对点消息」，通知全部直连邻居用「广播给所有直连邻居」。 |
| 避免多个任务争用工作区 | 展开「指定文件」填写读写范围。只查资料时选「只读检查（允许并行）」。多个节点需要修改同一文件时，建议分批派发。 |
| 查看执行进度 | 在任务列表中核对实际执行会话、领取状态和回包。任务一直排队时，先检查接收端是否在线，再检查 Codex 的「自动领取」、时间预算和工作区占用情况。 |
| 移出成员 | 在已保存的组中取消勾选目标会话，核对剩余节点的连线并保存。移出协作组会保留原客户端中的对话。 |

保存后可以回到原客户端直接发出协作指令。例如在 A 的对话里输入以下要求。

> 请用 Hybrid 让 B 只读检查接口定义，C 只读检查调用示例。遇到参数不一致时请双方直接核对。等两份回包到齐后，列出差异及对应的文件位置。

## 配置每个节点的角色

保存绑定后，在协作面板点击「节点配置」，选择主会话、下级或平级成员。填写角色名称和长期角色提示词，点击「保存配置」。切换成员前先保存。要恢复默认行为，点击「清空角色」后保存。侧栏「改名」只改变本机节点显示名。

例如给复核节点设置「数据复核员」，提示词写「检查数据来源、单位和计算过程。列出不一致项，标明哪些结论仍需核实。」具体问题和本次交付要求仍由用户或派单者给出。

角色按本地会话 ID 保存在本版数据库，重启和调整拓扑后保留。每版单独设置。下一次协作 Skill 加载或领取任务时生效，不改变已经在运行的阶段、原生系统提示词或访问权限。没有加载协作工具的普通对话不会自动收到角色。提示词会交给执行节点及其模型，不要填写凭据。自定义客户端不请求 Skill 时，应将领取结果中的 `node_role` 作为本节点职责传给模型。

## 接入其他 Harness

如果客户端没有出现在内置列表中，请使用支持「接入其他 Harness」的版本（从 v0.5.0-beta.1 起提供）。

1. 在「Harness 管理」中找到「接入其他 Harness」，下载开发包并解压到目标 Agent 的工作区。
2. 点击「复制开发提示词」，发送给目标 Agent，让它依据 [ALAP 1.0 协议](docs/alap-v1/README.md) 实现适配器、配置 Skill 并生成 `adapter.json`。
3. 点击「导入 adapter.json」登记声明。在目标客户端运行适配器，允许选定会话对面板可见，再点击「检测连接」。导入声明不会执行代码或自动绑定会话，原生唤醒能力取决于目标客户端。

## 日常启动、停止与升级

以后可双击仓库中的 `.venv\Scripts\agentlink-panel.exe`，也可在仓库根目录运行以下任一命令。关闭浏览器后后台服务仍会运行。

```powershell
# 启动或复用服务并打开面板
.\.venv\Scripts\python.exe -m agentlink ui

# 查看服务状态和实际地址
.\.venv\Scripts\python.exe -m agentlink status

# 检查环境、数据库及 Skill
.\.venv\Scripts\python.exe -m agentlink doctor

# 停止服务
.\.venv\Scripts\python.exe -m agentlink stop
```

### 通过 Git 更新发行版

在包含 `pyproject.toml` 的发行版仓库根目录打开 PowerShell，确认当前分支是 `main`。先等任务结束，在网页中停止其他发行版实例。以下命令适用于默认实例。每步成功后再执行下一步。

```powershell
git pull --ff-only
.\.venv\Scripts\python.exe -m agentlink stop
.\.venv\Scripts\python.exe -m pip install --upgrade .
.\.venv\Scripts\python.exe -m agentlink ui
.\.venv\Scripts\python.exe -m agentlink status
```

`git pull` 更新仓库源码。`pip install` 将源码安装到虚拟环境，重新启动后服务才会加载新代码。只运行 `ui` 可能复用已有进程。可对照 `pyproject.toml` 的 `version` 与 `status` 显示的运行版本。到「Harness 管理」检查是否需要更新接入并重启客户端。使用开发版共享路由时请保留原来的路由配置。独立 EXE 需要另行更新。

默认配置和数据库保存在 `%USERPROFILE%\.agentlink`。卸载前请先在「Harness 管理」卸载受管接入，再停止服务，最后移除虚拟环境。

## Beta 范围

仅供可信的单用户本机测试。支持的接入方式为 Codex 桌面 MCP、DeepSeek Harness 桌面插件和 OpenCode 目录插件。客户端版本、登录状态、原会话写入权和工具权限会影响实际执行。目前尚未完成多台干净电脑上的端到端兼容性验证。请先用非敏感任务试用。

## 使用许可

保留版权，允许下载官方 Beta 程序在本机试用。源码及程序的再分发未获额外授权。详见 [LICENSE](LICENSE)。
