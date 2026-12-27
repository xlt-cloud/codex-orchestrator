# Codex 双阶段编排器 v4（Antigravity 同款机制 · 高缓存自由配模版）

> **二次改动说明**：本版本在[仓库前版](https://github.com/xlt-cloud/codex-orchestrator/tree/2ef3eea32bb2749532da971847079c01bec57e42)基础上进行二次开发，增加本地控制台、模型与推理强度切换、缓存统计、规划期守卫及相关回归测试。

在 Codex 模型下拉框选择编排器，即可在同一线程内实现“强模型只读规划/复审 + 快模型执行 + 原生工具自动交接”。同时支持**思考模型、执行模型与推理强度的完全自由选择**（Web 控制台 / 命令行 / 对话内 MCP 工具即时热切换，无需重启），以及**对标 Antigravity 的前缀零改写高缓存架构**。

## 为什么之前缓存命中率低，v4 如何解决

提示词缓存（Prompt Caching）要求同一个模型下从第 0 个 Token 开始的指令、工具声明和历史前缀字节完全一致。v2/v3 存在 4 个破坏缓存的根源，v4 已全部修复：

1. **指令前缀零改写（Token-0 冻结）**：旧版每切一次阶段就改写 `instructions`（注入不同的 `phase=` / `model=`），导致整段前缀失效。v4 在所有阶段发送**字节完全一致**的静态 `<plan_execute_protocol>`。
2. **工具声明零改写（`strict_prefix` 默认模式）**：旧版每次在规划和执行间来回删改 `apply_patch` 与 `input[0]` 工具描述，直接击穿缓存。v4 采用与 Antigravity 相同的思路：**工具清单全程保持原样，靠本机 `PreToolUse` 钩子在调用瞬间拒绝规划期写入**（同时保留可选的 `gate_tools` 模式供未启用钩子时使用）。
3. **永久工具输出交接 + 降低无效切模**：`exit_plan_mode` 与 `request_plan_review` 的交接提示直接写在永久保留的 MCP 工具返回里，不再在正常切换时往消息尾部插入“阅后即焚”的临时消息；同时默认 `review_interval = 20`（不限只读调研轮数），减少无意义的跨模型冷启动。
4. **400 推理项墓碑去抖 + 同模型分强度选项**：一旦因跨模型 `encrypted_content` 触发一次 400 重试清洗，路由会记住这批坏推理项 ID 并在后续轮次稳定剔除；如果你想追求理论最高缓存命中率（~95%+），还可在控制台把思考与执行设为**同一模型不同推理强度**（例如 `gpt-6.3-astra (xhigh) → gpt-6.3-astra (low)` 或 `gpt-6.2-sol (xhigh) → gpt-6.2-sol (low)`）。

## 自由选择思考与执行模型

| 方式 | 怎么用 | 特点 |
| --- | --- | --- |
| **本地 Web 控制台（推荐）** | 浏览器打开 `http://127.0.0.1:18787/`（或运行 `./scripts/orchestrator-ctl.sh ui`） | 下拉框自由任选任意可用思考/执行模型与推理强度，查看实时缓存命中率仪表盘，支持单会话独立覆写，保存即时生效 |
| **命令行热切换** | `./scripts/orchestrator-ctl.sh models`<br>`./scripts/orchestrator-ctl.sh set --planner gpt-6.2-sol --planner-effort xhigh --executor gpt-6-luna --executor-effort low` | 无需重启 Codex 或后台服务，立即持久化并生效 |
| **对话内直接让 AI 切换** | 直接说“把执行模型换成 Luna / 把思考和执行都换成 Sol 分高低强度” | Codex 自动调用 `configure_orchestrator` / `get_orchestrator_status` 完成切换 |
| **Codex 下拉框预设** | 主列表保持精简，仅保留 `Orchestrator (编排器)` 与真实模型；在原生 **Experiments** 二级菜单内提供干净的思考模型选项（如 `编排器 · 6.3-Astra`、`编排器 · 6.2-Sol`），后台默认由 `gpt-6.1-terra (medium)` 执行 | 可在 Web 控制台调整默认执行模型、勾选思考候选，或按需开启换执行/组合矩阵选项 |

## 两种协作方式

- **本地路由**在虚拟模型的请求指令末尾标明当前阶段。串行开发不再额外派生 `executor`。仅在隔离大量阅读或模块确实能零重叠并行时，按需使用 `researcher`、并行 `executor`、`verifier`。
- **普通强模型**的请求体原样转发。使用原生子智能体，主会话做只读规划与复审，三个角色分别调研、实施和验收。安装 Skill 本身不会注册下拉框模型。

问答、解释、只读评审直接回答。已定案的小跟进用 1–2 句微计划交接。复杂任务先只读核实，一次写清目标、文件与符号、有序步骤、验证命令及通过标准、坑位和 `Re-plan if:`。遇到偏差、连续失败或检查点即回报证据。复审只读核对改动和命令结果，达标就结束，否则仅给剩余或修订计划，交回执行。

### 切换时机与只读保护

| 方式 | 触发时机 | 下一次请求 |
| --- | --- | --- |
| `mcp__orchestrator__exit_plan_mode(plan=...)` | 规划或复审就绪，准备实施 | 自动从 PLAN / PLAN_REVIEW 切入 EXECUTE，注入 `[execute mode]` |
| `mcp__orchestrator__request_plan_review(reason=..., report=...)` | 需要决策、触发 `Re-plan if:`、阻塞或待复审 | 自动切回 PLAN_REVIEW，并向规划模型注入 `[plan review]` 报告 |
| 纯文本兜底（无 MCP 时） | 独立一行 `[EXIT_PLAN_MODE]` 或 `[PLAN_REVIEW]` + 一次只读调用 | 兼容旧流程切换阶段 |

- **规划期写入保护**：默认 `cache_mode = "strict_prefix"` 下保持工具前缀不变，由 `orchestrator-ctl.sh enable` 在 `~/.codex/hooks.json` 注册的 `PreToolUse` 守卫（`router/plan_mode_guard.py`）拦截识别出的写入工具和命令。守卫在无法读取会话、配置或路由状态时放行，不能代替沙箱权限。首次触发时如 Codex 弹窗提示是否信任本地 hook，允许一次即可生效。若未启用钩子，可在控制台把 `cache_mode` 切为 `gate_tools` 以在规划期隐藏 `apply_patch`。
- **不再强踢规划轮**：默认 `max_plan_read_turns = 0`（不限只读调研轮数），规划模型只有主动调用 `exit_plan_mode` 才会交接执行；执行阶段连续 2 次验证报错（中间穿插 `apply_patch` 或纯只读查看命令不会清零计数，只有验证命令通过才清零）、用户中途打断执行或每满 20 轮检查点自动切回 `PLAN_REVIEW`（可在控制台调为 `0` 关闭定时检查点）。
- **同模型同强度直通（对标 Antigravity）**：当规划与执行最终解析为**同一模型且同一推理强度**时，自动进入 `DIRECT` 直通模式，直接单模型运行，不注入双阶段交接协议，也不触发规划期只读拦截；同模型但推理强度不同（例如 `xhigh → low`）时，仍正常走双阶段交接。
- **压缩保留计划与实时遥测**：执行期间若触发上下文压缩（`/responses/compact`），路由会在下一轮自动补回当前活跃计划；每次响应的 `cached_tokens / input_tokens` 会实时汇总到 `http://127.0.0.1:18787/` 仪表盘与 `./scripts/orchestrator-ctl.sh cache-stats`。详见[计划契约](skills/plan-execute-orchestrator/references/plan-contract.md)。

## 与现有编排 Skill 的差距

本项目适合在 Codex 的同一个线程里推进串行工程任务。安装 Skill 可以使用规划、交接和验收流程。启用本地路由并选中任一编排器组合后，路由才会按阶段自动切换模型。下表比较公开文档中的工作方式，未对成本、速度或代码质量做横评。

| 对照项目 | 它擅长什么 | 本项目的做法和差距 |
| --- | --- | --- |
| Superpowers 的 [Subagent-Driven Development](https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/skills/subagent-driven-development/SKILL.md) 与 [Executing Plans](https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/skills/executing-plans/SKILL.md) | 前者给每个任务分配独立上下文，逐项检查规格与代码质量，再做整体验收。后者支持同会话执行，用台账、逐任务测试和最终审查留证。 | 本地模式默认让规划、执行和复审沿用同一线程，按交接标记、失败阈值或轮次检查点切换模型。Skill 要求提供验证证据，可按需派独立验收者。目前没有默认的逐任务双重审查、台账或测试先行门槛。 |
| [Planning with Files](https://github.com/OthmanAdi/planning-with-files/blob/82adfce16fc17cafae3b4c1d6999208fe8645a7c/skills/planning-with-files/SKILL.md) | 将计划、发现和进度分别写入 Markdown，方便跨会话恢复和交接。在支持的环境里可用钩子注入相关上下文。 | 本项目利用客户端随请求发送的历史，把阶段、轮数、单会话模型覆写与 400 推理项墓碑持久化到 `state_file`（明文 `active_plan` 为隐私仅保留在内存）。目前没有独立于会话的任务台账和恢复流程。 |
| GSD 的[阶段执行](https://github.com/gsd-build/get-shit-done/blob/bdcaab2c752d9a33a1a1ca9acf3a3c81fb991815/get-shit-done/workflows/execute-phase.md)与[模型配置](https://github.com/gsd-build/get-shit-done/blob/bdcaab2c752d9a33a1a1ca9acf3a3c81fb991815/get-shit-done/references/model-profiles.md) | 按任务依赖把计划分成多批，交给子智能体执行并汇总结果。也支持按角色分配模型。 | 本项目的着力点是同一 Codex 线程内的请求级模型切换。并行时由规划者划分互不重叠的写入范围，再按需派发。当前没有自动构建依赖图、按批调度或自动隔离工作区。 |

**怎么选。** 希望在 macOS 上保留 Codex 当前线程，让较强模型负责规划和复审、较快模型负责串行执行，适合启用本地路由。需要逐项独立审查、跨会话恢复或跨模块批量调度时，可以优先参考上表对应的工作流。

**运行边界。** 本地自动切换依赖当前 Codex 客户端、模型目录和上游接口。阶段指令、写入识别和错误检测用于决定后续请求的模型，实际文件权限和审批仍由 Codex 的沙箱与审批设置控制。

## 安装与启用

需要 macOS、Bash 3.2 及以上和 Python 3.11 及以上。先确认本机模型清单包含上述模型。路由只监听 `127.0.0.1:18787`，沿用客户端发送的认证头。日志只写决策元数据，超过 5 MiB 滚动到 `.1`。保留仓库位置，LaunchAgent 从这里运行路由脚本。

```bash
./scripts/install-codex.sh --scope user \
  --executor-model gpt-6.2-sol --researcher-model gpt-6-luna \
  --verifier-model gpt-6.2-sol --enable-auto-trigger --apply-agents-config
./scripts/orchestrator-ctl.sh enable
```

首次启用会同步目录、备份并校验配置，再启动服务。如果本地模型缓存缺失，先打开 Codex 刷新模型列表。退出并重新打开 Codex 后选用虚拟模型。升级安装或改动路由参数后，执行以下命令重新加载。

```bash
./scripts/orchestrator-ctl.sh sync-catalog
./scripts/orchestrator-ctl.sh restart
plutil -lint ~/Library/LaunchAgents/com.local.codex-orchestrator-router.plist
./scripts/orchestrator-ctl.sh status
curl -sS http://127.0.0.1:18787/health
```

`status` 展示最近决策，`logs` 查看日志。模型、代理和检查点配置在 [router_config.json](router/router_config.json)。`--codex-home <目录>` 自动禁用 launchd，测试应在独立副本中指定空闲端口。

## 回退和其他安装方式

- `./scripts/orchestrator-ctl.sh disable` 恢复原 provider 和目录设置。仅在当前模型仍为虚拟模型时恢复之前的模型，缺失时用规划模型。移除音频白名单中的虚拟模型并停服。兼容旧 `prev-provider`。修改前的配置保存在同目录 `.bak.<时间戳>`。
- `./scripts/install-codex.sh --scope user --disable-auto-trigger` 仅移除自动触发规则。项目安装使用 `--scope project --target <项目路径>`。加 `--dry-run` 可预览。
- 纯聊天环境仅能模拟阶段。用 `./scripts/package-chatgpt-skill.sh` 生成可上传的 Skill 压缩包。

## 离线验证

```bash
python3 scripts/validate-package.py
python3 -B -m unittest discover -s router -v
bash -n scripts/orchestrator-ctl.sh
bash -n scripts/install-codex.sh
bash -n scripts/package-chatgpt-skill.sh
```

回归测试使用本机 Mock 和临时配置目录。健康检查只证明本地服务可用，实际模型访问还取决于客户端、账号和上游。
