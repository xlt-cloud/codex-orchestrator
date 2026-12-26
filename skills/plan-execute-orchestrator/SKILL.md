---
name: plan-execute-orchestrator
description: >-
  Plan, execute and review Codex engineering tasks. Use for multi-file changes,
  refactoring, debugging, large investigations and follow-ups in local Orchestrator
  mode. Prefer same-thread handoffs on the local router and native subagents on
  ordinary models. Answer questions and read-only reviews directly.
metadata:
  author: custom
  version: "2.0.0"
---

# 双阶段编排器 v2 精简协同版

先看当前请求的模式和任务深度。用户要求直接处理时，省去可选的编排步骤。保留用户给出的安全边界和停手条件。

## 选一种协作方式

- 选中 **Orchestrator (编排器)** 或收到路由指令 `Local Orchestrator (编排器) phase=…` 时，按当前阶段在同一线程工作。常规串行任务不要再派生 `executor`。只有需要隔离大量阅读或多个模块确实能零重叠并行时，才按需使用 `researcher`、并行 `executor` 和 `verifier`。先划定文件边界，见[并行规范](references/parallel-orchestration.md)。
- 选中普通强模型（如 `gpt-6.3-astra`）时，使用原生子智能体。主会话只读规划和复审，按需交给 `researcher` 调研、`executor` 实施、`verifier` 验收。用[派单模板](assets/handoff-plan-template.md)和[回报模板](assets/plan-review-template.md)传递上下文，子智能体的报告标题不触发本地协议。
- 纯聊天环境没有路由或子智能体时，按[单模型流程](references/chatgpt-fallback-mode.md)分阶段工作，如实说明模型未切换。

## 本地模式如何交接

1. **只读规划（PLAN）**。纯问答、解释和评审直接给结论，不输出交接标签。已定案的跟进如修改错字、重跑命令或应用刚确认的方案，用 1–2 句说明动作和验收，跳过重复摸底。复杂任务只读核查后，一次写清目标、文件与符号、有序步骤、验证命令与通过标准、已知坑位和简短的 `Re-plan if:` 列表。详见[计划契约](references/plan-contract.md)。
2. **交接执行（EXECUTE）**。计划就绪后在进度消息中单独一行输出 `[EXIT_PLAN_MODE]`，紧接一次无副作用的只读调用（如 `pwd`）让客户端发起下一请求。切换前不改文件。执行者沿用当前上下文，按计划实施并记录实际命令、退出码和关键结果。
3. **交回复审（PLAN_REVIEW）**。遇到偏差、连续失败或检查点时停下改动，简述证据与剩余项，单独一行输出 `[PLAN_REVIEW]` 并用只读调用续接。用户要求立即停手时直接报告，不追加调用。若路由已切回复审，直接核查证据。
4. **收尾或续做**。复审者只核对真实结果，达标就报告完成和未验证项。尚有工作时仅给剩余或修订计划，再用同样方式交接。规划与复审阶段都不代替执行者改代码。

标签必须是助手消息里的独立行，无引号、反引号、列表符号或附加说明。讨论协议时把标签写在句中。切换只影响下一次请求，最终答复本身不会自动生成下一轮。
