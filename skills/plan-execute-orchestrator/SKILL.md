---
name: plan-execute-orchestrator
description: >-
  Plan, execute and review Codex engineering tasks. Use for multi-file changes,
  refactoring, debugging, large investigations and follow-ups in local Orchestrator
  mode. Prefer same-thread handoffs via exit_plan_mode / request_plan_review on the
  local router and native subagents on ordinary models. Answer questions and
  read-only reviews directly.
metadata:
  author: custom
  version: "4.0.0"
---

# 双阶段编排器 v4（Antigravity 同款机制 · 高缓存自由配模版）

先看当前请求的模式和任务深度。用户要求直接处理时，省去可选的编排步骤。保留用户给出的安全边界和停手条件。

## 选一种协作方式

- 选中 **Orchestrator (编排器)** 或收到 `<plan_execute_protocol>` 指令时，按当前阶段在同一线程工作。当思考与执行最终解析为同一模型且同一推理强度时，路由自动进入 `DIRECT` 直通模式，直接单模型运行、不做交接；强度不同时仍正常走双阶段交接。常规串行任务不要再派生 `executor`。只有需要隔离大量阅读或多个模块确实能零重叠并行时，才按需使用 `researcher`、并行 `executor` 和 `verifier`。先划定文件边界，见[并行规范](references/parallel-orchestration.md)。
- 选中普通强模型（如 `gpt-6.3-astra`）时，使用原生子智能体。主会话只读规划和复审，按需交给 `researcher` 调研、`executor` 实施、`verifier` 验收。用[派单模板](assets/handoff-plan-template.md)和[回报模板](assets/plan-review-template.md)传递上下文，子智能体的报告标题不触发本地协议。
- 纯聊天环境没有路由或子智能体时，按[单模型流程](references/chatgpt-fallback-mode.md)分阶段工作，如实说明模型未切换。

## 本地模式如何交接（前缀零改写 · 高缓存）

1. **只读规划（PLAN）**。每次新用户消息进入只读规划阶段，写文件与改写类命令会被本机 `PreToolUse` 钩子直接拒绝。纯问答、代码解释和只读评审直接回答并停下，不调用交接工具。已定案的小跟进用 1–2 句说明改动和验收后即可交接。复杂任务先只读摸底，一次写清目标、文件与符号、有序步骤、验证命令与通过标准、已知坑位和简短的 `Re-plan if:` 列表。详见[计划契约](references/plan-contract.md)。
2. **交接执行（EXECUTE）**。计划就绪后，调用 `mcp__orchestrator__exit_plan_mode(plan="...")`（在 `exec` 代码模式下为 `text(await tools.mcp__orchestrator__exit_plan_mode({ plan: "..." }))`），然后结束当前工具步骤。工具返回结果会永久标记进入执行阶段，下一轮自动切到执行模型并按计划实施。
3. **交回复审（PLAN_REVIEW）**。遇到 `Re-plan if:` 触发、未决设计选择、连续 2 次验证失败、阻塞或达到检查点（默认 20 轮）时，立即停下改动并调用 `mcp__orchestrator__request_plan_review(reason="...", report="...")` 交回规划模型。用户中途打断执行也会切回 `PLAN_REVIEW`。
4. **复审与收尾**。`PLAN_REVIEW` 同样只读，不得代执行模型改代码。复审只核对实际改动与验证证据：全部达标就直接汇报完成与未验证项；尚有工作时仅给出剩余或修订步骤，再次调用 `exit_plan_mode(plan="...")` 交回执行。
5. **随时自由切换模型**：当用户想更换思考模型、执行模型或推理强度时，可直接调用 `mcp__orchestrator__get_orchestrator_status()` 查看可选模型和实时缓存命中率，或调用 `mcp__orchestrator__configure_orchestrator(...)` 在当前会话或全局即时生效（也可引导用户打开 `http://127.0.0.1:18787/` 控制台）。

仅当 `mcp__orchestrator` 不可用时，才退回纯文本兜底标签 `[EXIT_PLAN_MODE]` / `[PLAN_REVIEW]`（单独一行 + 一次只读工具调用）。
