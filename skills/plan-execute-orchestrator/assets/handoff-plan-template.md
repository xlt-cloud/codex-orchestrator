# Handoff Plan Template（规划交接单模板）

> Planner 每次向 `executor`、`researcher` 或 `verifier` 派发任务时，复制并填写以下结构（确保子智能体在无历史上下文时也能独立准确执行）。

```markdown
## [HANDOFF] <Batch ID，例如 Batch 1/3> | Role: <executor | researcher | verifier>

### 1. Goal（本批目标）
<一句话说明本批要完成的明确交付物>

### 2. Verified Context（已核实上下文）
- 仓库/工作区路径：<绝对路径>
- 已确认的相关文件与符号：<仅列已核实存在的路径、函数/类、接口约定>
- 共享契约（如属并行分片）：<已冻结的接口/类型/输出格式>

### 3. File Boundaries（文件边界）
- **Allowed Write Paths**:
  - `<仅允许修改或新建的文件/目录；只读任务写 None (read-only)>`
- **Forbidden Paths**:
  - `<明确禁止触碰的文件/目录>`

### 4. Ordered Steps（有序执行步骤，建议 3–5 步）
1. <步骤 1>
2. <步骤 2>
3. <步骤 3>

### 5. Verification Commands & Pass Criteria（验证命令与通过标准）
- 命令：`<exact command>`
- 通过标准：<例如：退出码 0，且输出包含 X 个用例全部通过、无 skipped>

### 6. Known Pitfalls（已知注意点）
- <平台兼容性、环境限制、禁止改动已有注释等>

### 7. Checkpoint Rule & Re-plan if（检查点与停手交回条件）
- 完成以上步骤并跑通第 5 节验证后，立即停止并按 `[PLAN REVIEW]` 模板回报。
- **Re-plan if:**
  1. 第 5 节验证连续失败 2 次；
  2. 实际文件/接口与第 2 节描述不符；
  3. 遇到本交接单未做决定的设计选择；
  4. 需要修改 `Allowed Write Paths` 之外的文件；
  5. 涉及 `git push`、部署、删除数据或对外操作。
```
