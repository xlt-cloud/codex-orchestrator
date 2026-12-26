<!-- BEGIN plan-execute-orchestrator -->
## 自动编排规则 v2

- 跨文件改动、模块重构、复杂排障或大量阅读时自动使用 `plan-execute-orchestrator`。用户说“不用编排器”或“直接改”时遵从。问答、解释和只读评审直接回答，不交接。
- 选中 **Orchestrator (编排器)** 或路由指令含 `Local Orchestrator (编排器) phase=…` 时，串行工作留在同一线程，不额外派生 `executor`。仅为隔离大量阅读或零重叠并行模块按需用 `researcher`、并行 `executor` 或 `verifier`。
- 本地 PLAN 保持只读。已定案的小跟进用 1–2 句微计划。复杂任务一次给出目标、文件与符号、有序步骤、验证命令与标准、坑位和 `Re-plan if:`。在进度消息中独立一行输出 `[EXIT_PLAN_MODE]` 后只读调用一次以续接 EXECUTE。偏差、连续报错或检查点时报告证据，独立一行输出 `[PLAN_REVIEW]` 后只读续接。复审只核验证据，完成或给出剩余计划再交接，不能代改。用户要求停手时立即停止。
- 普通强模型（如 `gpt-6.3-astra`）使用原生子智能体模式。主会话只读规划与复审，按需委派 `researcher` 调研、`executor` 实施、`verifier` 验收。
<!-- END plan-execute-orchestrator -->
