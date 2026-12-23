---
name: agent-collaboration
description: 在已绑定的 Codex 会话中使用 Tree、Graph、Hybrid 或协作黑板，委派、领取或回传任务时使用。根据原线程和委托来源加载当前服务的协作规则。
---

普通协作先调用 tree_desktop 的 load_collaboration_skill。若用户指定实例，tree_service 传对应的完整实例名，例如 dev、dev2、release 或 release2。收到 selection_required 时先询问用户选择。按返回的 skill.body、tools 和实际工具参数工作。

自动唤醒先按原始 expected 调用 claim_task。空任务结束本轮。读取 task.skill.body，不重复领取。后续调用沿用同一 tree_service。不得猜测、跨服务转发或在失败后切换服务重试。服务不可达时说明原因并保留原任务标识。
