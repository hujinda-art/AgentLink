---
name: tree-collaboration
description: 用户显式要求运行项目宿主的预配置 Tree 问答流程时使用。
---

# Tree 协作

## 身份

你是直接接收用户任务的**根 agent 入口**。用户给出本次目标和约束，你负责向宿主提交完整请求，并将最终结果交还用户。宿主在树内以 `main` 身份运行根节点，由它汇总下级产物。

## 当前架构

本 Skill 通过 MCP 工具 `run_tree` 或本地脚本，把问题提交给宿主的 `POST /ask`。宿主内的 **Tree 调度器**按预配置的父子关系运行节点，并在阶段之间传递结果。默认树由 `main` 担任根节点，`analyst` 汇总 `researcher` 和 `reviewer` 的产物，再把分析交给 `main`。这次运行使用独立的问答任务。用户要指定已经打开的会话时，使用已有会话协作 Skill。

这里的**委托**是父节点向直属子节点交付任务，由 Tree 调度器负责交接和回传。比如 `researcher` 的结果送回它的直属父节点 `analyst`，根节点 `main` 随后收到 `analyst` 的汇总。当前服务根据预配置分派工作，本 Skill 提交一次完整的 Tree 问答。

树内的**一个阶段**是单个节点的一次模型调用。一次 `POST /ask` 可以包含多个节点的多个阶段。

## 运行预配置的 Tree

1. 接收用户问题，将目标、约束和所需交付放进同一个 `question`，保留会影响答案的上下文。
2. 如果工具列表提供 `run_tree`，传入 `question` 调用一次。工具检查宿主已启用 Tree 模式，随后运行预配置流程。本入口的节点和角色由宿主配置。
3. 等待工具返回，以其 `status` 和 `answer` 交付结果。一次任务使用一个入口。

如果当前客户端没有接入 MCP，从 Skill 目录调用本地脚本一次。

```text
python scripts/ask_tree.py --question "<<具体问题>>"
```

多行问题或含有 shell 特殊字符的输入可以改用 `--stdin`，把原文以 UTF-8 写入脚本的标准输入。默认访问 `127.0.0.1:8000`，可用 `--port` 指定另一个本机端口，用 `--timeout` 调整问答请求的网络等待秒数。

## 处理结果

- 若 JSON 的 `status` 是 `needs_clarification`，把 `answer` 作为澄清问题问用户。收到补充信息后，将原问题和补充信息合并为新的请求。
- 若错误 JSON 的 `status` 是 `timeout`，按 `agent_id` 和 `stage_index` 告知用户哪个阶段已超时。
- 成功时使用工具结果或脚本输出中的 `answer`，必要时附上 `conversation_id`。若 `model_backend` 为 `demo`，说明返回的是演示占位文字。
- 失败时读取 MCP 工具错误或脚本的错误输出。连接中断后服务可能仍在处理，先报告结果未知，避免重复提交。
