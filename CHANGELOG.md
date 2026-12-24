# AgentLink v0.5.0-beta.3

- 发行版可通过 `link-dev` 关联本机开发版，在协作面板和 Harness 管理页新建、启动和切换开发版进程。
- 新增 `unlink-dev`。未关联或开发版目录失效时，面板给出配置提示，发行版仍可独立使用。

# AgentLink v0.5.0-beta.2

- 发行版面板支持独立创建、切换、启动、停止和重启多个进程。默认等待任务结束，强制重启需二次确认。
- Codex 桌面入口按会话查找在线绑定，DeepSeek Harness 和 OpenCode 自动发现多个实例的适配器目录。
- 协作和接入页面使用粉白配色。升级后请在接入页面更新客户端配置并重启相关客户端。
- 支持按节点设置角色与长期提示词，并将其用于协作回合。
- 通过协作面板的「添加历史会话」选择支持 ALAP 历史发现的客户端。仅为用户选择的会话建立连接，重启后保留选择。
- 适配器开发包包含实例级发现协议。请按 README 从源码安装。

# AgentLink v0.5.0-beta.1

Windows x64 公开测试版。下载 **AgentLink.exe** 并启动，在「Harness 管理」中找到「接入其他 Harness」。已内置开发包，单独的 AgentLink-Adapter-Kit.zip 可供目标客户端开发时使用。

- 支持 ALAP 1.0 协议握手、会话身份、心跳、忙闲状态及任务领取。原有三种客户端保持兼容。
- 支持复制开发提示词、导入和移除 adapter.json 声明，以及检测允许显示的会话连接。声明只作登记，不执行第三方代码。请在目标 Harness 完成安装和启动。
- 适配器开发包包含协议、示例、参考实现与三份协作 Skill。未知 Harness 的真实支持范围取决于原生接口，目前已用模拟客户端验证。

升级前请结束正在执行的任务、停止旧服务并备份用户目录。启动新版后在管理页更新已有接入并重启相关客户端。需要 Windows 10/11 x64 和 .NET Framework 4.8。EXE 未签名，下载后可核对 SHA256SUMS.txt。仅供可信本机试用。

[快速开始](https://github.com/hujinda-art/AgentLink#readme) · [安全说明](https://github.com/hujinda-art/AgentLink/blob/main/SECURITY.md)

# AgentLink v0.4.0-beta.1

首个 Windows x64 公开测试版。下载 **AgentLink.exe**，双击启动并在网页选择需要接入的客户端。无需额外安装 Python。

- 首次配置引导、变更预览、接入修复、停用与卸载。可跳过引导，之后从「Harness 管理」继续配置。
- Codex 安装 MCP 和三份 Skill，DeepSeek Harness 与 OpenCode 通过各自的适配器按需读取共享 Skill。
- 分开显示配置状态、近 20 秒的适配器信号和在线会话数量。支持 Tree、Graph 和 Hybrid 协作。

需要 Windows 10/11 x64 和 .NET Framework 4.8。请自行安装并登录对应客户端。EXE 尚未数字签名，同页提供 SHA256SUMS.txt。仅限可信本机试用，未完成多机和全客户端真实模型兼容性验证。原客户端权限和模型计费仍然适用。升级前请停止旧服务，升级后在管理页更新接入并重启相关客户端。

[快速开始](https://github.com/hujinda-art/AgentLink#readme) · [安全须知](https://github.com/hujinda-art/AgentLink/blob/main/SECURITY.md)
