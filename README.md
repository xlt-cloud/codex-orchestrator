# Codex 双阶段编排器 v2 精简协同版

在模型下拉框选择 **Orchestrator (编排器)**，本机路由在同一线程内将规划和复审请求发给 `gpt-6.3-astra`，将执行请求发给 `gpt-6.2-sol`（`low`）。客户端提供的消息和工具结果随请求保留。路由不会补回客户端已裁剪的历史。

## 两种协作方式

- **本地路由**在虚拟模型的请求指令末尾标明当前阶段。串行开发不再额外派生 `executor`。仅在隔离大量阅读或模块确实能零重叠并行时，按需使用 `researcher`、并行 `executor`、`verifier`。
- **普通强模型**的请求体原样转发。使用原生子智能体，主会话做只读规划与复审，三个角色分别调研、实施和验收。安装 Skill 本身不会注册下拉框模型。

问答、解释、只读评审直接回答。已定案的小跟进用 1–2 句微计划交接。复杂任务先只读核实，一次写清目标、文件与符号、有序步骤、验证命令及通过标准、坑位和 `Re-plan if:`。遇到偏差、连续失败或检查点即回报证据。复审只读核对改动和命令结果，达标就结束，否则仅给剩余或修订计划，交回执行。

### 切换时机

| 助手进度消息中的独立行 | 下一次请求 |
| --- | --- |
| `[EXIT_PLAN_MODE]`（兼容 `[HANDOFF_TO_EXECUTOR]`） | 从 PLAN 或 PLAN_REVIEW 进入 EXECUTE |
| `[PLAN_REVIEW]` | 进入 PLAN_REVIEW，重置计数器 |

实际标签不带反引号。写完后紧接一次只读工具调用（例如 `pwd`）让客户端发起下一请求，收到新的阶段指令后再改文件。正文中提及标签不会切换。标签无法中断当前响应，也无法自行启动新请求。详见[计划契约](skills/plan-execute-orchestrator/references/plan-contract.md)。

无标签时保留写工具、规划只读上限、连续报错和定期复审兜底。默认第 5 次只读续接进入执行，连续 2 次报错或执行满 6 轮后回到复审。新用户消息重新规划。含音频的请求固定使用 Astra。压缩请求也使用 Astra，不推进任务步数。路由清理不兼容的推理项与关联响应 ID，相关 400 只清洗重试一次。路由识别上游完成事件后保存阶段。状态仅驻留内存，重启后重新建立。缺少会话标识的请求仍会识别当前输入的交接标记，但不会跨请求累计轮数。

## 与现有编排 Skill 的差距

本项目适合在 Codex 的同一个线程里推进串行工程任务。安装 Skill 可以使用规划、交接和验收流程。启用本地路由并选中 **Orchestrator (编排器)** 后，路由才会按阶段自动切换模型。下表比较公开文档中的工作方式，未对成本、速度或代码质量做横评。

| 对照项目 | 它擅长什么 | 本项目的做法和差距 |
| --- | --- | --- |
| Superpowers 的 [Subagent-Driven Development](https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/skills/subagent-driven-development/SKILL.md) 与 [Executing Plans](https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/skills/executing-plans/SKILL.md) | 前者给每个任务分配独立上下文，逐项检查规格与代码质量，再做整体验收。后者支持同会话执行，用台账、逐任务测试和最终审查留证。 | 本地模式默认让规划、执行和复审沿用同一线程，按交接标记、失败阈值或轮次检查点切换模型。Skill 要求提供验证证据，可按需派独立验收者。目前没有默认的逐任务双重审查、台账或测试先行门槛。 |
| [Planning with Files](https://github.com/OthmanAdi/planning-with-files/blob/82adfce16fc17cafae3b4c1d6999208fe8645a7c/skills/planning-with-files/SKILL.md) | 将计划、发现和进度分别写入 Markdown，方便跨会话恢复和交接。在支持的环境里可用钩子注入相关上下文。 | 本项目利用客户端随请求发送的历史，路由在内存里保存阶段与轮数，日志记录路由决策。服务重启会清空这些状态，路由也无法恢复被客户端裁剪的历史。目前没有独立于会话的任务台账和恢复流程。 |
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
