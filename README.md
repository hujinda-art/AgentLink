# AgentLink

**让 Codex、DeepSeek Harness 和 OpenCode 中已有的对话在本机协作。**

[下载 Windows x64 预发布版](https://github.com/hujinda-art/AgentLink/releases/tag/v0.4.0-beta.1) · [配置与排错](docs/guide.md) · [安全与隐私](SECURITY.md) · [更新记录](CHANGELOG.md)

开发者预览分支提供 [ALAP 1.0 适配器协议与实验](docs/alap-v1/README.md)。已发布的 Windows Beta 1 尚未包含该接口。

## 第一次使用

1. 准备 Windows 10/11 x64、.NET Framework 4.8，安装并登录要用的客户端。使用 Codex 时请确保本机可运行支持 App Server 的 Codex CLI。无需另装 Python。
2. 在发布页的 Assets 下载 **AgentLink.exe**。文件尚未签名，可用同页的 SHA256SUMS.txt 核对完整性。源码压缩包不含 EXE。
3. 双击启动器，点击「启动并打开工作台」。勾选客户端，预览将写入的文件并确认。已有同名配置时先检查冲突。
4. 重启刚接入的客户端，打开工作区，点击「重新检测」。收到适配器信号后，点击「完成引导，进入协作面板」。以后可从「Harness 管理」返回。
5. 添加两个历史会话，按面板提示接入。新建 Tree 协作组，选主会话并保存绑定。确保执行会话在线，需要后台领取时开启自动领取。
6. 在主会话试一句「请用 Tree 将计算 17 × 23 的任务委托给已绑定的子会话，收到回复后告诉我结果。」核对任务记录中的执行会话和返回值 391。模型调用可能消耗客户端额度。

![首次配置](docs/setup.png)

## 三种协作方式

| 拓扑 | 适用场景 |
| --- | --- |
| Tree | 由上级分派任务，下级可继续委派并汇总 |
| Graph | 对等会话之间互相请求协作 |
| Hybrid | 层级委派与同级交流并存 |

## Beta 范围

仅供可信的单用户本机测试。支持的接入方式为 Codex 桌面 MCP、DeepSeek Harness 桌面插件和 OpenCode 目录插件。客户端版本、登录状态、原会话写入权和工具权限会影响实际执行。目前尚未完成多台干净电脑上的端到端兼容性验证。请先用非敏感任务试用。

启动器关闭后服务继续运行。卸载前先用「Harness 管理」卸载各接入项，再停止服务。升级、故障排查及从源码构建见[详细指南](docs/guide.md)。

## 使用许可

保留版权，允许下载官方 Beta 程序在本机试用。源码及程序的再分发未获额外授权。详见 [LICENSE](LICENSE)。
