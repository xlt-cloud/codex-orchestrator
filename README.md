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
