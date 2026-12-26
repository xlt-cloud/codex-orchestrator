# Plan Review Template（复审回报模板）

> Executor / Worker / Verifier 在批次完成、命中 `Re-plan if:` 条件或独立验收结束时，严格按此格式回报给 Planner。

```markdown
## [PLAN REVIEW] <Batch ID / Task Name>

- **Status**: `<BATCH_DONE | REPLAN_REQUIRED | BLOCKED_NEEDS_USER | PASS>`
- **Triggered Rule**: `<Normal Checkpoint | Verification Failed Twice | Assumption Mismatch | Undecided Design | Boundary Exceeded | External Action Gate>`

### 1. Progress（进度）
- **Completed**:
  - <已完成步骤>
- **Remaining**:
  - <尚未执行步骤；若全部完成写 None>

### 2. Modified Files（实际改动文件）
- `<file path>`（简述改动内容；只读/验收任务写 None）

### 3. Verification Evidence（验证证据，仅填实际运行结果）
| Command | Exit Code | Key Output / Scope |
| --- | --- | --- |
| `<command>` | `<0 / non-zero>` | `<关键结果、通过数/失败数、是否全量或局部>` |

### 4. Deviations / Blockers（偏差与阻塞说明）
- **发现的问题 / 假设差异**：<具体文件路径、报错或现象>
- **为何停手**：<对应哪条 Re-plan if>
- **备选方案（如有）**：<供 Planner 或用户决策的选项，不擅自拍板>
```
