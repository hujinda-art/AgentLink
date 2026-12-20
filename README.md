# AgentLink

**让 Codex、DeepSeek Harness、OpenCode 和 MiniMax Code 中已有的对话在本机协作。**

[配置与排错](docs/guide.md) · [安全与隐私](SECURITY.md) · [更新记录](CHANGELOG.md)

## 1. 从源码安装并启动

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

使用 MiniMax Code 时，请直接前往下方的[声明导入步骤](#minimax-code)。其他三种内置客户端按以下步骤接入。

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

## MiniMax Code

先在 MiniMax Code 创建至少一条可见会话。打开 AgentLink 的「Harness 管理 → 接入其他 Harness」，导入 [MiniMax 声明](docs/alap-v1/mcode/adapter.json) 并确认。文件在仓库的 `docs/alap-v1/mcode/adapter.json`，也可从管理页下载开发包并解压，在 `alap-v1/mcode/` 中找到。旧版已登记过此声明的用户需重新导入一次。AgentLink 从当前用户的 `.minimax` 或 `MINIMAX_HOME` 定位客户端，安装三份协作 Skill 并合并 MCP 和 Stop 钩子。首次安装后可重启 MiniMax 让已打开的会话加载新工具。

回到协作面板，点击「添加历史会话」，选择 MiniMax Code，搜索标题或工作目录，点击「接入侧栏」。勾选节点并保存绑定。AgentLink 启动时自动恢复历史发现，只为选中的会话创建连接。解除绑定并保存后，可在 MiniMax Code 栏点击「取消常用」，原会话仍保留在历史记录里。移除声明会停止同步，保留已写入的客户端配置。历史发现只同步可见、未归档会话的元数据。原生任务投递依赖 Stop 钩子，空闲窗口不保证自动开始新回合。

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

使用 Git 克隆的用户可在任务结束后执行以下命令升级。重新打开面板后，到「Harness 管理」检查是否需要更新接入并重启客户端。

```powershell
.\.venv\Scripts\python.exe -m agentlink stop
git pull --ff-only
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe -m agentlink ui
```

默认配置和数据库保存在 `%USERPROFILE%\.agentlink`。卸载前请先在「Harness 管理」卸载受管接入，再停止服务，最后移除虚拟环境。

## 三种协作方式

| 拓扑 | 适用场景 |
| --- | --- |
| Tree | 由上级分派任务，下级可继续委派并汇总 |
| Graph | 对等会话之间互相请求协作 |
| Hybrid | 层级委派与同级交流并存 |

## Beta 范围

仅供可信的单用户本机测试。支持的接入方式为 Codex 桌面 MCP、DeepSeek Harness 桌面插件和 OpenCode 目录插件。客户端版本、登录状态、原会话写入权和工具权限会影响实际执行。目前尚未完成多台干净电脑上的端到端兼容性验证。请先用非敏感任务试用。

## 使用许可

保留版权，允许下载官方 Beta 程序在本机试用。源码及程序的再分发未获额外授权。详见 [LICENSE](LICENSE)。
