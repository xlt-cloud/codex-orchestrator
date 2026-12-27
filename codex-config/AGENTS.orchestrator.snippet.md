<!-- BEGIN plan-execute-orchestrator -->
## 自动编排规则 v4

- 跨文件改动、模块重构、复杂排障或大量阅读时自动使用 `plan-execute-orchestrator`。用户说“不用编排器”或“直接改”时遵从。问答、解释和只读评审直接回答，不交接。
- 选中 **Orchestrator (编排器)** 或收到 `<plan_execute_protocol>` 时，串行工作留在同一线程，使用 `exit_plan_mode` / `request_plan_review` 交接，不额外派生 `executor`。仅为隔离大量阅读或零重叠并行模块按需用 `researcher`、并行 `executor` 或 `verifier`。
- 本地 PLAN 与 PLAN_REVIEW 严格只读（受 `PreToolUse` 钩子硬拦截）。已定案的小跟进用 1–2 句微计划；复杂任务一次给出目标、文件与符号、有序步骤、验证命令与标准、坑位和 `Re-plan if:`，调用 `mcp__orchestrator__exit_plan_mode(plan="...")` 交接 EXECUTE。
- EXECUTE 遇到偏差、未决选择、连续报错或检查点时停止修改并调用 `mcp__orchestrator__request_plan_review(reason="...", report="...")` 交回复审。复审只核验证据，完成或给出剩余计划再交接，不能代改。支持 `get_orchestrator_status` / `configure_orchestrator` 随时自由切换思考与执行模型。仅当 MCP 不可用时退回 `[EXIT_PLAN_MODE]` / `[PLAN_REVIEW]`。
- 普通强模型（如 `gpt-6.3-astra`）使用原生子智能体模式。主会话只读规划与复审，按需委派 `researcher` 调研、`executor` 实施、`verifier` 验收。
<!-- END plan-execute-orchestrator -->
