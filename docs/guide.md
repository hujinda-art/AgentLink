# 配置、排错与开发

## 管理页常见问题

- 配置正常但无信号时，先完全退出并重开对应客户端，打开已登录的工作区。Codex 需启动桌面 MCP，OpenCode 需加载目录插件。检查项目内是否另有同名配置。点击重新检测更新状态。
- 适配器每 5 秒写入一个本机时间标记。近 20 秒有信号只表示适配器进程近期活动。启停、休眠或系统时钟变更可能造成短暂滞后。在线数按宿主收到的会话心跳统计，未登记的会话和按需调用的桌面入口可能显示 0。请在协作组内核对具体节点与任务记录。
- 缺失受管注册或 Skill 时，使用「修复接入」预览并确认。手工修改或外部链接冲突会被保留，先检查文件再继续。跳过首次引导后可从面板顶部返回管理。
- 如需核对下载文件，在下载目录运行 PowerShell 命令 `Get-FileHash .\AgentLink.exe -Algorithm SHA256`，与发布页提供的校验文件比对。

## 图形化接入

Windows 10/11 x64 推荐直接双击 `dist/AgentLink.exe`，点击「启动并打开工作台」。只需复制该文件，无需 Python、pip 或相邻的 Wheel。启动器使用 Windows 的 .NET Framework 4.8，首次启动会校验并离线解压内置运行环境到 `%LOCALAPPDATA%\AgentLink\Desktop`。关闭窗口后服务继续运行，再次打开可点击「停止服务」。启动记录位于此目录的 `launcher.log`。启动器不会自动修改客户端配置。

切换版本前先停用旧服务。使用旧包接入的客户端需要在管理页检查并更新接入路径。卸载前先在管理页卸载受管接入，停止服务，再清理对应运行目录。用户配置和数据库默认保存在 `%USERPROFILE%\.agentlink`，与运行环境分开。当前 EXE 未签名，分发时应同时提供 `dist/SHA256SUMS.txt`。

旧版脚本方式仍可使用。Windows 用户安装带 Tk 的 Python 3.10 或更高版本后，解压 自行构建的旧版 Windows 启动包，双击 `打开 AgentLink.pyw`。从本仓库使用时，先确保 `dist` 中有对应版本的 Wheel。点击「安装并打开管理页」并确认后，启动器会在 `%LOCALAPPDATA%\AgentLink\runtime` 创建独立环境，安装本地 Wheel 和联网获取的依赖，再打开浏览器。后续可以从同一窗口打开面板或停止服务。旧版本服务仍运行时，请先保存工作并停服。

已用 pip 安装的用户可以双击安装环境的 `Scripts/agentlink-panel.exe`，或运行 `agentlink ui`。也可在会话协作面板顶部点击「Harness 管理」。管理页位于当前服务的 `/tree-panel/harness`。

1. 选择「接入与更新」，勾选客户端，查看配置路径。未检测到的客户端也可提前准备配置。
2. 点击「预览更改」，检查文件列表。涉及已有同名配置时需另行勾选接管。预览五分钟后失效。发生配置变动时，请重新预览。
3. 确认后重启相关客户端，再到协作面板添加会话。请在协作组中核对实际任务执行状态。
4. 「停用」移除受管注册，保留原备份和 Skill。再次「接入与更新」可启用。「卸载」会恢复安装前配置，可能重新启用原有插件。取消勾选不会停用客户端。请勿在任务执行中切换。

直接执行 `agentlink install` 会进入交互式向导。输入一个或多个编号，可用空格或逗号分隔，输入 a 选择检测到或已管理的客户端。默认不写入，核对预览后输入 y 确认。脚本可继续使用原有的单客户端或 --all 命令。

## 本地安装

使用 Python 3.10 以上版本，在本目录执行以下命令。建议使用独立虚拟环境。

```sh
python -m pip install .
agentlink --version
agentlink paths
agentlink init
agentlink start
agentlink status
```

根据 start 或 status 输出的地址打开网页面板。首次启动会创建 SQLite 数据库。无需模型密钥即可检查面板和绑定接口。

## 服务和配置

| 命令 | 用途 |
|---|---|
| `agentlink init` | 创建用户目录及默认 .env，保留已有配置 |
| `agentlink start` | 后台启动，重复运行时复用当前实例 |
| `agentlink status` | 查看版本、进程和面板地址，未运行时退出码为 1 |
| `agentlink restart` | 请求当前宿主退出，再读取新配置启动 |
| `agentlink stop` | 停止当前配置的宿主，已停止时可重复执行 |
| `agentlink doctor` | 检查端口、健康状态、数据库、Skill、插件资源和可选客户端命令 |
| `agentlink serve` | 前台运行，按 Ctrl+C 停止 |

用户目录默认为 `~/.agentlink`。在启动前通过进程环境变量 `AGENTLINK_HOME` 切换目录，服务与所有客户端使用同一目录。在目录中的 `.env` 设置 `AGENTLINK_PORT` 和 `AGENT_DB_PATH`，环境变量优先。数据库默认位于 `data/harness.db`。不要与仍在运行的研究版或 0.1 版共享数据库。

首选端口为 18765，冲突时自动改用空闲端口。使用 `agentlink start --port 0` 让系统分配，或 `agentlink restart --port 18766` 指定固定端口。显式指定的非零端口冲突会报错。后续启动默认恢复配置中的首选端口。MCP 与会话命令默认自动发现当前地址。显式传入客户端端口时由使用者保证端口正确。旧版桌面插件需更新并重新接入才能跟随地址变更。

每个目录和数据库各有一个操作系统文件锁。宿主退出后锁自动释放。停止命令检查本机健康接口和实例标识，宿主通过本地文件接收停止请求。请在任务完成后重启，进行中的原生回合不会随宿主自动停止。服务日志写入 `logs/agentlink.log`，约 2 MB 轮换，保留三个归档。不要公开包含身份凭据的用户目录。

## 从 0.1 版升级

先停止旧宿主并保留用户目录。安装新包后在相同配置下执行 `agentlink start`。首次打开旧版未标记的数据库时会使用 SQLite 备份接口在原文件旁生成 `.v0-时间戳.bak`，初始化成功后写入版本 1。宿主拒绝打开更高版本的数据库。旧的按端口保存的会话凭据在首次使用时会与当前数据库核对，再按数据库路径保存。若需恢复，请停服后用备份和对应版本程序恢复，勿直接修改版本号。

## 安装客户端接入组件

使用稳定的 Python 虚拟环境。注册信息引用当前 Python 和包内插件的绝对路径。先查看检测结果，确认目标后再安装。

```sh
agentlink integrations
agentlink install --all --dry-run
agentlink install --all
agentlink integrations --all
agentlink doctor
```

也可单独执行 `agentlink install codex`、`agentlink install dsh` 或 `agentlink install opencode`。自动模式通过用户配置目录或 PATH 中的可执行文件发现客户端，不会下载安装 Harness 本身。手动指定客户端时，即使暂未检测到，也会按默认用户路径准备配置。

| 客户端 | 默认写入位置 | 加载方式 |
|---|---|---|
| Codex | `~/.codex/config.toml` 与 `~/.agents/skills/` | 注册 `tree_desktop`，安装 Tree、Graph 和 Hybrid 三份 Skill |
| DeepSeek Harness | `~/.dsh/profiles/desktop/cordis.patch.yml` | 注册 `tree-desktop-node` 和 DSH 桌面会话状态目录 |
| OpenCode | `~/.config/opencode/opencode.json` 或已有的 `opencode.jsonc` | 注册本项目适配的 `plugins` 目录插件及会话状态目录 |

支持 `CODEX_HOME`、`DSH_HOME` 和 `XDG_CONFIG_HOME`。在测试目录预演时，先设置单独的 `AGENTLINK_HOME`，再给安装、检查和卸载命令传同一个 `--user-home 路径`。该选项只切换客户端配置根目录，自动模式只检查这个目录。若 OpenCode 配置只有单数 `plugin` 字段，或两个配置文件同时存在，安装器会提示冲突。请先确认客户端版本是否兼容本项目使用的插件接口。

安装后重新加载对应客户端，在面板接入会话并保存绑定。Codex 新会话可用 `/mcp` 检查工具，桌面模式需要选择桌面执行位置并开启自动领取。DeepSeek 和 OpenCode 的插件通过 `tree_load_skill` 或领取任务的返回值读取共享 Skill，无需额外复制。运行 `agentlink integrations codex` 等可检查单个受管配置，失配或未受管时退出码为 1。配置检查不能证明客户端已加载或会话已上线，请在面板确认节点状态并实际派发一次任务。

### 冲突处理、升级与卸载

- `--dry-run` 只预览。批量安装先检查全部目标，常规写入失败时回滚本次修改。每个文件原子替换，跨文件断电恢复没有保证。
- 同名注册或不同内容的 Skill 默认阻止覆盖。确认迁移旧接入后可对指定客户端执行 `agentlink install codex --replace`。相同内容的现有 Skill 会复用，卸载时保留。安装器不写入指向其他目录的 Skill 链接。用户级安装不改项目内配置，旧项目内的同名 MCP 或插件仍可能影响该项目。
- 安装记录写入 `AGENTLINK_HOME/integrations/`，含原文件的 Base64 备份，可能含其他客户端凭据。备份没有加密，请妥善保护整个用户目录，不要上传或分享。
- 升级安装包后重新执行 `agentlink install --all` 并重新加载客户端。换虚拟环境或删除软件包前先运行 `agentlink uninstall --all --dry-run`，再运行 `agentlink uninstall --all`。支持按客户端单独卸载，例如 `agentlink uninstall dsh`。
- 文件未变化时按原字节恢复。存在无关修改时只撤销受管注册。若用户自行编辑了受管注册或 Skill，安装器会停止，先备份个人修改并恢复受管内容后再卸载。卸载接入组件不会删除数据库、对话或软件包。

## 手动配置 MCP

启动一个常驻宿主，各客户端各自启动 stdio 进程。Codex 桌面会话需要客户端提供线程身份、在面板建立绑定并选择桌面执行方式。以下是手动配置示例，客户端找不到命令时用虚拟环境中可执行文件的绝对路径。

```toml
[mcp_servers.tree_desktop]
command = "agentlink-mcp"
args = ["--harness", "codex", "--desktop-root"]
```

也可执行 `agentlink mcp --help` 或 `agentlink-session --help`。通过 `agentlink paths` 查看资源位置。将 skills 下三个目录复制到 Codex 用户级 `~/.agents/skills/` 后新开会话。避免覆盖已有同名 Skill。安装 Python 包本身不会自动修改客户端配置。原生自动唤醒依赖各自 Harness 支持和插件配置。本版本不迁移研究版的数据库、身份和会话绑定。

## 开发和验证

```sh
python -m pip install build
python -m build
python -m unittest discover -s tests
node --test tests/desktop.test.mjs tests/plugin.test.mjs
```

先安装当前版本再运行测试。插件测试另需 Node.js 22.12 或更高版本。构建产物位于 dist。测试使用临时数据库、模拟模型与本地 stdio，无需模型密钥。跨平台和真实桌面客户端的兼容性仍需验证。

## 从源码构建 Windows 单文件版

使用 Windows x64、Python 3.11、.NET Framework 4.8 和独立构建环境。在项目目录执行以下 PowerShell 命令。

```powershell
py -3.11 -m venv .build-env
.\.build-env\Scripts\python.exe windows/build_kit.py
.\.build-env\Scripts\python.exe -m pip install "pyinstaller==6.22.3" .
.\.build-env\Scripts\python.exe windows/build.py
.\.build-env\Scripts\python.exe windows/smoke.py
```

测试会复制 EXE 到临时目录，隔离用户配置，移除子进程 PATH 中的 Python，验证服务启停、管理页、三个客户端的配置生成与回滚、MCP 工具发现。真实模型调用仍需安装对应客户端并登录。
