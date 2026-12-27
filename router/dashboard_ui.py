#!/usr/bin/env python3
"""Self-contained local Web Control Panel for the Codex Dual-Model Orchestrator."""

from __future__ import annotations

_DASHBOARD_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Codex 双阶段编排器控制台</title>
  <style>
    :root {
      --bg: #0f172a;
      --card: #1e293b;
      --card-2: #162032;
      --border: #334155;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-strong: #0284c7;
      --green: #22c55e;
      --green-bg: rgba(34, 197, 94, 0.14);
      --blue-bg: rgba(56, 189, 248, 0.14);
      --amber: #f59e0b;
      --amber-bg: rgba(245, 158, 11, 0.14);
      --red: #ef4444;
      --red-bg: rgba(239, 68, 68, 0.14);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      font-variant-numeric: tabular-nums;
    }
    .container {
      max-width: 1180px;
      margin: 0 auto;
      padding: 24px 20px 48px;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 20px;
      padding-bottom: 16px;
      border-bottom: 1px solid var(--border);
    }
    .title-group h1 {
      margin: 0;
      font-size: 22px;
      font-weight: 700;
      letter-spacing: -0.01em;
    }
    .title-group p {
      margin: 4px 0 0;
      color: var(--muted);
      font-size: 13px;
    }
    .badges {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 11px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--text);
      white-space: nowrap;
    }
    .pill.ok { background: var(--green-bg); border-color: rgba(34, 197, 94, 0.35); color: #86efac; }
    .pill.info { background: var(--blue-bg); border-color: rgba(56, 189, 248, 0.35); color: #7dd3fc; }
    .pill.warn { background: var(--amber-bg); border-color: rgba(245, 158, 11, 0.35); color: #fcd34d; }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: currentColor;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 20px;
      margin-bottom: 18px;
    }
    .card-header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 16px;
    }
    .card-header h2 {
      margin: 0;
      font-size: 16px;
      font-weight: 650;
    }
    .card-header .sub {
      color: var(--muted);
      font-size: 12.5px;
    }
    .grid-2 {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 16px;
    }
    .grid-4 {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px;
    }
    @media (max-width: 860px) {
      .grid-2 { grid-template-columns: 1fr; }
      .grid-4 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    .panel-box {
      background: var(--card-2);
      border: 1px solid var(--border);
      border-radius: 11px;
      padding: 15px;
    }
    .panel-box h3 {
      margin: 0 0 12px;
      font-size: 14px;
      font-weight: 600;
      color: #e2e8f0;
    }
    label {
      display: block;
      font-size: 12px;
      color: var(--muted);
      margin-bottom: 5px;
    }
    select, input[type="number"] {
      width: 100%;
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 9px 11px;
      font-size: 13.5px;
      margin-bottom: 12px;
      outline: none;
    }
    select:focus, input[type="number"]:focus {
      border-color: var(--accent);
    }
    .banner {
      padding: 11px 14px;
      border-radius: 10px;
      font-size: 13px;
      margin: 4px 0 14px;
      border: 1px solid transparent;
    }
    .banner.same {
      background: var(--green-bg);
      border-color: rgba(34, 197, 94, 0.35);
      color: #bbf7d0;
    }
    .banner.dual {
      background: var(--blue-bg);
      border-color: rgba(56, 189, 248, 0.35);
      color: #bae6fd;
    }
    .presets {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 16px;
    }
    button {
      cursor: pointer;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--card-2);
      color: var(--text);
      padding: 8px 13px;
      font-size: 13px;
      font-weight: 500;
      transition: background 0.15s, border-color 0.15s;
    }
    button:hover { border-color: var(--accent); background: #23324a; }
    button.primary {
      background: var(--accent-strong);
      border-color: var(--accent);
      color: #ffffff;
      font-weight: 600;
      padding: 10px 18px;
    }
    button.primary:hover { background: #0369a1; }
    button.small { padding: 5px 10px; font-size: 12px; }
    .actions-row {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-top: 8px;
    }
    .toast {
      font-size: 13px;
      color: #86efac;
      min-height: 20px;
    }
    .toast.err { color: #fca5a5; }
    .kpi {
      background: var(--card-2);
      border: 1px solid var(--border);
      border-radius: 11px;
      padding: 14px;
    }
    .kpi .label { font-size: 12px; color: var(--muted); }
    .kpi .val { font-size: 24px; font-weight: 700; margin-top: 4px; }
    .bar-row {
      display: grid;
      grid-template-columns: 160px 1fr 120px;
      align-items: center;
      gap: 12px;
      margin-bottom: 10px;
      font-size: 13px;
    }
    .bar-track {
      height: 9px;
      background: var(--bg);
      border-radius: 999px;
      overflow: hidden;
      border: 1px solid var(--border);
    }
    .bar-fill {
      height: 100%;
      background: linear-gradient(90deg, #0284c7, #22c55e);
      border-radius: 999px;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 12.5px;
    }
    th, td {
      text-align: left;
      padding: 9px 10px;
      border-bottom: 1px solid var(--border);
      white-space: nowrap;
    }
    th { color: var(--muted); font-weight: 600; }
    .table-wrap { overflow-x: auto; }
    .phase-tag {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 6px;
      font-size: 11.5px;
      font-weight: 600;
    }
    .phase-PLAN { background: var(--blue-bg); color: #7dd3fc; }
    .phase-EXECUTE { background: var(--green-bg); color: #86efac; }
    .phase-PLAN_REVIEW { background: var(--amber-bg); color: #fcd34d; }
    .phase-DIRECT { background: rgba(148, 163, 184, 0.16); color: #cbd5e1; }
    .session-card {
      background: var(--card-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 13px;
      margin-bottom: 10px;
    }
    .session-top {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 10px;
    }
    .session-controls {
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr));
      gap: 8px;
      align-items: end;
    }
    @media (max-width: 900px) {
      .session-controls { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    .session-controls select { margin-bottom: 0; padding: 6px 8px; font-size: 12px; }
    .empty { color: var(--muted); font-size: 13px; padding: 8px 0; }
    .check-row {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 13px;
      color: var(--text);
      margin-bottom: 8px;
      cursor: pointer;
    }
    .check-row input[type="checkbox"] {
      width: 15px;
      height: 15px;
      margin: 0;
      accent-color: var(--accent);
      cursor: pointer;
    }
    .cand-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 6px 10px;
      margin-top: 8px;
    }
    @media (max-width: 600px) {
      .cand-grid { grid-template-columns: 1fr; }
    }
    .cand-item {
      display: flex;
      align-items: center;
      gap: 7px;
      padding: 6px 8px;
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 7px;
      font-size: 12.5px;
      cursor: pointer;
      overflow: hidden;
    }
    .cand-item span {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .cand-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-bottom: 6px;
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="title-group">
        <h1>Codex 双阶段编排器控制台</h1>
        <p>自由切换思考与执行模型 · 前缀零改写高缓存 · 实时遥测</p>
      </div>
      <div class="badges">
        <span class="pill ok"><span class="dot"></span><span id="endpointBadge">运行中</span></span>
        <span class="pill" id="mcpBadge"><span class="dot"></span>等待 MCP 状态</span>
        <button id="refreshBtn" type="button">刷新状态</button>
      </div>
    </header>

    <section class="card">
      <div class="card-header">
        <div>
          <h2>自由模型与推理强度搭配</h2>
          <div class="sub">保存后立即对下一轮请求生效，无需重启 Codex 桌面端或路由服务</div>
        </div>
      </div>

      <div class="presets" id="presetBar"></div>

      <div class="grid-2">
        <div class="panel-box">
          <h3>思考模型（规划 PLAN / 复审 PLAN_REVIEW）</h3>
          <label for="plannerModel">选择思考模型</label>
          <select id="plannerModel"></select>
          <label for="plannerEffort">思考推理强度</label>
          <select id="plannerEffort"></select>
        </div>

        <div class="panel-box">
          <h3>执行模型（实施 EXECUTE / 验证）</h3>
          <label for="executorModel">选择执行模型</label>
          <select id="executorModel"></select>
          <label for="executorEffort">执行推理强度</label>
          <select id="executorEffort"></select>
        </div>
      </div>

      <div id="cacheBanner" class="banner dual">正在加载缓存模式说明…</div>

      <div class="grid-4">
        <div>
          <label for="cacheMode">前缀缓存策略</label>
          <select id="cacheMode">
            <option value="strict_prefix">Antigravity 同款零改写 (strict_prefix)</option>
            <option value="gate_tools">双模型规划期隐藏写工具 (gate_tools)</option>
          </select>
        </div>
        <div>
          <label for="reviewInterval">自动检查点轮数（0=关闭）</label>
          <input id="reviewInterval" type="number" min="0" max="200" step="1">
        </div>
        <div>
          <label for="errorThreshold">连续报错升级阈值</label>
          <input id="errorThreshold" type="number" min="1" max="20" step="1">
        </div>
        <div>
          <label for="audioModel">语音消息锁定模型</label>
          <select id="audioModel"></select>
        </div>
      </div>

      <div class="actions-row">
        <div id="saveToast" class="toast"></div>
        <button id="saveBtn" class="primary" type="button">保存并立即生效</button>
      </div>
    </section>

    <section class="card">
      <div class="card-header">
        <div>
          <h2>Codex 模型选择页切换选项配置</h2>
          <div class="sub">直接在 Codex 客户端模型选择页内切换思考模型与执行模型（支持主列表精简 + Experiments 二级菜单收纳）</div>
        </div>
      </div>

      <div class="grid-2" style="margin-bottom: 12px;">
        <div class="panel-box">
          <h3>菜单模式与生成项</h3>
          <label class="check-row"><input id="pickerEnabled" type="checkbox"><span>启用 Codex 选择页内置切换选项</span></label>
          <label class="check-row"><input id="pickerPlannerSwitches" type="checkbox"><span>二级菜单显示思考模型选项（推荐，如 编排器 · 6.3-Astra / 6.2-Sol）</span></label>
          <label class="check-row"><input id="pickerExecutorSwitches" type="checkbox"><span>额外显示“单侧换执行模型”项</span></label>
          <label class="check-row"><input id="pickerPairMatrix" type="checkbox"><span>额外显示完整“思考 → 执行”两两组合矩阵</span></label>
          <label class="check-row"><input id="pickerPersistSingle" type="checkbox"><span>选中思考/执行项后自动更新全局默认</span></label>
        </div>

        <div class="panel-box">
          <h3>在 Codex 选择页中的位置</h3>
          <label for="pickerGroupMode">菜单呈现方式</label>
          <select id="pickerGroupMode">
            <option value="main">直接平铺在 Codex 主模型选择列表（推荐，一键直选）</option>
            <option value="experiments">折叠进 Codex 原生 Experiments 二级菜单（保持主列表最短）</option>
          </select>
          <div id="pickerPreviewBanner" class="banner dual" style="margin-bottom: 0;">正在计算切换选项数量…</div>
        </div>
      </div>

      <div class="grid-2" style="margin-bottom: 12px;">
        <div class="panel-box">
          <h3>思考模型候选（未勾选则跟随全部可见模型）</h3>
          <div class="cand-actions">
            <button type="button" class="small" id="btnPlanMain5">主力5模</button>
            <button type="button" class="small" id="btnPlanAll">全部勾选</button>
            <button type="button" class="small" id="btnPlanClear">跟随全部可见模型</button>
          </div>
          <div id="pickerPlannerList" class="cand-grid"></div>
        </div>

        <div class="panel-box">
          <h3>执行模型候选（未勾选则跟随全部可见模型）</h3>
          <div class="cand-actions">
            <button type="button" class="small" id="btnExecMain5">主力5模</button>
            <button type="button" class="small" id="btnExecAll">全部勾选</button>
            <button type="button" class="small" id="btnExecClear">跟随全部可见模型</button>
          </div>
          <div id="pickerExecutorList" class="cand-grid"></div>
        </div>
      </div>

      <div class="actions-row">
        <div id="pickerToast" class="toast"></div>
        <button id="savePickerBtn" class="primary" type="button">保存选择页选项并刷新目录</button>
      </div>
    </section>

    <section class="card">
      <div class="card-header">
        <div>
          <h2>提示词缓存命中率（Prompt Cache 实时统计）</h2>
          <div class="sub">统计来自上游 response.completed 的实际 cached_tokens / input_tokens</div>
        </div>
      </div>
      <div class="grid-4" style="margin-bottom: 16px;">
        <div class="kpi"><div class="label">综合缓存命中率</div><div class="val" id="kpiHit">-</div></div>
        <div class="kpi"><div class="label">命中缓存 Token</div><div class="val" id="kpiCached">-</div></div>
        <div class="kpi"><div class="label">总输入 Token</div><div class="val" id="kpiInput">-</div></div>
        <div class="kpi"><div class="label">已统计轮次</div><div class="val" id="kpiTurns">0</div></div>
      </div>
      <div class="grid-2" style="margin-bottom: 14px;">
        <div class="panel-box">
          <h3>按模型缓存命中率</h3>
          <div id="byModelBars" class="empty">暂无请求数据</div>
        </div>
        <div class="panel-box">
          <h3>按阶段缓存命中率</h3>
          <div id="byPhaseBars" class="empty">暂无请求数据</div>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>时间</th>
              <th>阶段</th>
              <th>模型</th>
              <th>强度</th>
              <th>原因</th>
              <th>输入 Token</th>
              <th>缓存命中</th>
              <th>命中率</th>
              <th>清洗推理</th>
            </tr>
          </thead>
          <tbody id="recentBody">
            <tr><td colspan="9" class="empty">暂无编排请求记录</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <section class="card">
      <div class="card-header">
        <div>
          <h2>活跃会话与单会话覆写</h2>
          <div class="sub">可为某一个正在进行的 Codex 对话单独指定思考/执行模型或重置阶段</div>
        </div>
      </div>
      <div id="sessionsList" class="empty">当前没有活跃的编排会话</div>
    </section>
  </div>

  <script>
    const state = { config: null, models: [] };
    const MAIN_FIVE_SLUGS = ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna"];

    function getCheckedCandidates(containerId) {
      return [...document.querySelectorAll(`#${containerId} input[type="checkbox"]:checked`)].map(el => el.value);
    }

    function renderCandidateChecks(containerId, selectedList) {
      const container = document.getElementById(containerId);
      const selected = new Set(selectedList || []);
      container.innerHTML = "";
      for (const m of state.models) {
        const lbl = document.createElement("label");
        lbl.className = "cand-item";
        lbl.title = `${m.display_name || m.slug} (${m.slug})`;
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.value = m.slug;
        cb.checked = selected.has(m.slug);
        cb.addEventListener("change", updatePickerPreview);
        const span = document.createElement("span");
        span.textContent = (m.display_name || m.slug).replace(/^GPT-/, "");
        lbl.appendChild(cb);
        lbl.appendChild(span);
        container.appendChild(lbl);
      }
    }

    function updatePickerPreview() {
      const banner = document.getElementById("pickerPreviewBanner");
      const enabled = document.getElementById("pickerEnabled").checked;
      if (!enabled) {
        banner.className = "banner dual";
        banner.textContent = "当前已关闭选择页内置切换选项，Codex 仅显示默认编排器与真实模型。";
        return;
      }
      const pChecked = getCheckedCandidates("pickerPlannerList");
      const eChecked = getCheckedCandidates("pickerExecutorList");
      const pCount = pChecked.length ? pChecked.length : state.models.length;
      const eCount = eChecked.length ? eChecked.length : state.models.length;
      const showPlan = document.getElementById("pickerPlannerSwitches").checked;
      const showExec = document.getElementById("pickerExecutorSwitches").checked;
      const showMatrix = document.getElementById("pickerPairMatrix").checked;
      const planN = showPlan ? pCount : 0;
      const execN = showExec ? eCount : 0;
      const matrixN = showMatrix ? (pCount * eCount) : 0;
      const execSlug = document.getElementById("executorModel").value || "gpt-6.1-terra";
      const execEff = document.getElementById("executorEffort").value || "medium";
      const execObj = state.models.find(m => m.slug === execSlug);
      const execLabel = (execObj ? (execObj.display_name || execSlug) : execSlug).replace(/^GPT-/, "");
      const modeText = document.getElementById("pickerGroupMode").value === "experiments"
        ? "Experiments 折叠二级菜单"
        : "Codex 主模型选择列表";
      banner.className = "banner same";
      if (showPlan && !showExec && !showMatrix) {
        banner.textContent = `预计生成：${planN} 个思考模型选项（显示在 ${modeText}；执行默认跟随上方 ${execLabel} ${execEff}，保存后刷新或重开 Codex 生效）。`;
      } else {
        banner.textContent = `预计生成：思考 ${planN} 项 / 换执行 ${execN} 项 / 组合 ${matrixN} 项 = 总计 ${planN + execN + matrixN} 项（显示在 ${modeText}；保存后刷新或重开 Codex 生效）。`;
      }
    }

    function fmtNum(n) {
      return typeof n === "number" ? n.toLocaleString("en-US") : "-";
    }

    function fmtPct(p) {
      return typeof p === "number" ? p.toFixed(1) + "%" : "-";
    }

    function modelDisplay(slug) {
      const found = state.models.find(m => m.slug === slug);
      return found ? `${found.display_name || slug} (${slug})` : slug;
    }

    function effortsFor(slug) {
      const found = state.models.find(m => m.slug === slug);
      if (found && Array.isArray(found.supported_efforts) && found.supported_efforts.length) {
        return found.supported_efforts;
      }
      return ["low", "medium", "high", "xhigh", "max"];
    }

    function populateEffortSelect(selectEl, slug, currentVal, includeFollow) {
      const list = effortsFor(slug);
      selectEl.innerHTML = "";
      if (includeFollow) {
        const opt = document.createElement("option");
        opt.value = "follow_client";
        opt.textContent = "跟随 Codex 下拉框 (follow_client)";
        selectEl.appendChild(opt);
      }
      for (const eff of list) {
        const opt = document.createElement("option");
        opt.value = eff;
        opt.textContent = eff;
        selectEl.appendChild(opt);
      }
      if ([...selectEl.options].some(o => o.value === currentVal)) {
        selectEl.value = currentVal;
      } else if (selectEl.options.length) {
        selectEl.selectedIndex = 0;
      }
    }

    function populateModelSelect(selectEl, currentVal, includeInherit = false) {
      selectEl.innerHTML = "";
      if (includeInherit) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "跟随全局默认";
        selectEl.appendChild(opt);
      }
      for (const m of state.models) {
        const opt = document.createElement("option");
        opt.value = m.slug;
        opt.textContent = `${m.display_name || m.slug} (${m.slug})`;
        selectEl.appendChild(opt);
      }
      if (currentVal && ![...selectEl.options].some(o => o.value === currentVal)) {
        const opt = document.createElement("option");
        opt.value = currentVal;
        opt.textContent = currentVal;
        selectEl.appendChild(opt);
      }
      selectEl.value = currentVal || "";
    }

    function populateSessionEffortSelect(selectEl, slug, currentVal, includeFollowClient) {
      const list = effortsFor(slug);
      selectEl.innerHTML = "";
      const inheritOpt = document.createElement("option");
      inheritOpt.value = "";
      inheritOpt.textContent = "跟随全局";
      selectEl.appendChild(inheritOpt);
      if (includeFollowClient) {
        const followOpt = document.createElement("option");
        followOpt.value = "follow_client";
        followOpt.textContent = "跟随客户端 (follow_client)";
        selectEl.appendChild(followOpt);
      }
      for (const eff of list) {
        const opt = document.createElement("option");
        opt.value = eff;
        opt.textContent = eff;
        selectEl.appendChild(opt);
      }
      if ([...selectEl.options].some(o => o.value === currentVal)) {
        selectEl.value = currentVal;
      } else {
        selectEl.value = "";
      }
    }

    function updateCacheBanner() {
      const p = document.getElementById("plannerModel").value;
      const pe = document.getElementById("plannerEffort").value;
      const e = document.getElementById("executorModel").value;
      const ee = document.getElementById("executorEffort").value;
      const banner = document.getElementById("cacheBanner");
      if (p && e && p === e && pe && pe !== "follow_client" && pe === ee) {
        banner.className = "banner same";
        banner.textContent = "同模型同强度直通模式：思考与执行解析为相同模型与相同推理强度，将直接单模型运行，不走双阶段交接（与 Antigravity 编排器一致）。";
      } else if (p && e && p === e) {
        banner.className = "banner same";
        banner.textContent = "同模型分强度模式：思考与执行共用同一模型和完全一致的工具/指令前缀，跨阶段零冷启动；若当前轮思考与执行强度相同，将自动单模型直通无交接。";
      } else {
        banner.className = "banner dual";
        banner.textContent = "双模型协作模式：思考和执行各自维持独立缓存前缀；已冻结指令与工具前缀、改用永久工具输出交接并减少无效切换。";
      }
    }

    function renderPresets() {
      const presets = [
        { label: "Astra → 6.1 Terra (默认推荐)", p: "gpt-6.3-astra", pe: "follow_client", e: "gpt-6.1-terra", ee: "medium" },
        { label: "Sol → 6.1 Terra", p: "gpt-6.2-sol", pe: "follow_client", e: "gpt-6.1-terra", ee: "medium" },
        { label: "Astra → Sol", p: "gpt-6.3-astra", pe: "follow_client", e: "gpt-6.2-sol", ee: "medium" },
        { label: "Astra → Luna (极速轻量)", p: "gpt-6.3-astra", pe: "follow_client", e: "gpt-6-luna", ee: "low" },
        { label: "Astra (xhigh) → Astra (low) (旗舰高缓存)", p: "gpt-6.3-astra", pe: "xhigh", e: "gpt-6.3-astra", ee: "low" },
        { label: "Sol (xhigh) → Sol (low) (高缓存均衡)", p: "gpt-6.2-sol", pe: "xhigh", e: "gpt-6.2-sol", ee: "low" }
      ];
      const slugs = new Set(state.models.map(m => m.slug));
      const bar = document.getElementById("presetBar");
      bar.innerHTML = "";
      for (const item of presets) {
        if (slugs.size && (!slugs.has(item.p) || !slugs.has(item.e))) continue;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.textContent = item.label;
        btn.addEventListener("click", () => {
          document.getElementById("plannerModel").value = item.p;
          populateEffortSelect(document.getElementById("plannerEffort"), item.p, item.pe, true);
          document.getElementById("executorModel").value = item.e;
          populateEffortSelect(document.getElementById("executorEffort"), item.e, item.ee, false);
          updateCacheBanner();
        });
        bar.appendChild(btn);
      }
    }

    function renderBars(containerId, map) {
      const el = document.getElementById(containerId);
      const entries = Object.entries(map || {});
      if (!entries.length) {
        el.innerHTML = '<div class="empty">暂无请求数据</div>';
        return;
      }
      el.innerHTML = "";
      for (const [label, stats] of entries) {
        const pct = typeof stats.hit_pct === "number" ? stats.hit_pct : 0;
        const row = document.createElement("div");
        row.className = "bar-row";
        row.innerHTML = `
          <div style="overflow:hidden;text-overflow:ellipsis;">${label}</div>
          <div class="bar-track"><div class="bar-fill" style="width:${Math.max(0, Math.min(100, pct))}%"></div></div>
          <div style="text-align:right;">${fmtPct(stats.hit_pct)} (${stats.turns || 0}轮)</div>
        `;
        el.appendChild(row);
      }
    }

    function renderRecent(events) {
      const tbody = document.getElementById("recentBody");
      if (!events || !events.length) {
        tbody.innerHTML = '<tr><td colspan="9" class="empty">暂无编排请求记录</td></tr>';
        return;
      }
      tbody.innerHTML = "";
      for (const ev of [...events].reverse().slice(0, 20)) {
        const tr = document.createElement("tr");
        const phase = ev.phase || "-";
        tr.innerHTML = `
          <td>${(ev.ts || "").replace("T", " ").slice(11) || "-"}</td>
          <td><span class="phase-tag phase-${phase}">${phase}</span></td>
          <td>${ev.target_model || "-"}</td>
          <td>${ev.effort || "-"}</td>
          <td>${ev.reason || "-"}</td>
          <td>${fmtNum(ev.input_tokens)}</td>
          <td>${fmtNum(ev.cached_tokens)}</td>
          <td>${fmtPct(ev.cache_hit_pct)}</td>
          <td>${ev.stripped_reasoning ?? 0}</td>
        `;
        tbody.appendChild(tr);
      }
    }

    function renderSessions(sessions) {
      const el = document.getElementById("sessionsList");
      if (!sessions || !sessions.length) {
        el.innerHTML = '<div class="empty">当前没有活跃的编排会话</div>';
        return;
      }
      el.innerHTML = "";
      for (const s of sessions) {
        const card = document.createElement("div");
        card.className = "session-card";
        const directBadge = s.direct_mode
          ? '<span style="color:#cbd5e1;font-size:11px;margin-left:6px;">直通无交接</span>'
          : "";
        card.innerHTML = `
          <div class="session-top">
            <div>
              <strong>会话 ${s.session}</strong>
              <span class="phase-tag phase-${s.phase}" style="margin-left:8px;">${s.phase}</span>${directBadge}
              <span style="color:var(--muted);font-size:12px;margin-left:8px;">当前目标: ${s.target_model || "-"} · 执行轮数: ${s.exec_turns ?? 0} · 缓存命中: ${fmtPct(s.cache_hit_pct)}</span>
            </div>
            <button type="button" class="small" data-reset="${s.session}">重置为 PLAN</button>
          </div>
          <div class="session-controls">
            <div><label>单会话思考模型</label><select data-sp="${s.session}"></select></div>
            <div><label>思考强度</label><select data-spe="${s.session}"></select></div>
            <div><label>单会话执行模型</label><select data-se="${s.session}"></select></div>
            <div><label>执行强度</label><select data-see="${s.session}"></select></div>
            <div><button type="button" class="primary small" style="width:100%;" data-apply="${s.session}">应用覆写</button></div>
          </div>
        `;
        const sp = card.querySelector(`[data-sp="${s.session}"]`);
        const se = card.querySelector(`[data-se="${s.session}"]`);
        const spe = card.querySelector(`[data-spe="${s.session}"]`);
        const see = card.querySelector(`[data-see="${s.session}"]`);
        populateModelSelect(sp, s.override_planner_model || "", true);
        populateModelSelect(se, s.override_executor_model || "", true);
        const effPlanSlug = sp.value || state.config?.planner_model || "";
        const effExecSlug = se.value || state.config?.executor_model || "";
        populateSessionEffortSelect(spe, effPlanSlug, s.override_planner_effort || "", true);
        populateSessionEffortSelect(see, effExecSlug, s.override_executor_effort || "", false);
        sp.addEventListener("change", () => {
          populateSessionEffortSelect(spe, sp.value || state.config?.planner_model || "", spe.value, true);
        });
        se.addEventListener("change", () => {
          populateSessionEffortSelect(see, se.value || state.config?.executor_model || "", see.value, false);
        });

        card.querySelector(`[data-apply="${s.session}"]`).addEventListener("click", async () => {
          await fetch("/api/session/override", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              session: s.session,
              planner_model: sp.value,
              planner_effort: spe.value,
              executor_model: se.value,
              executor_effort: see.value,
            }),
          });
          await loadAll();
        });
        card.querySelector(`[data-reset="${s.session}"]`).addEventListener("click", async () => {
          await fetch("/api/session/override", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ session: s.session, phase: "PLAN" }),
          });
          await loadAll();
        });
        el.appendChild(card);
      }
    }

    async function loadAll() {
      const [cfgRes, cacheRes, statusRes] = await Promise.all([
        fetch("/api/config"),
        fetch("/api/cache-stats"),
        fetch("/status"),
      ]);
      const cfgData = await cfgRes.json();
      const cacheData = await cacheRes.json();
      const statusData = await statusRes.json();

      state.config = cfgData;
      state.models = cfgData.available_models || [];

      const mcpBadge = document.getElementById("mcpBadge");
      if (cfgData.mcp_connected) {
        mcpBadge.className = "pill ok";
        mcpBadge.innerHTML = '<span class="dot"></span>MCP 已连接';
      } else {
        mcpBadge.className = "pill info";
        mcpBadge.innerHTML = '<span class="dot"></span>MCP 就绪 (/mcp)';
      }

      const pm = document.getElementById("plannerModel");
      const em = document.getElementById("executorModel");
      const pe = document.getElementById("plannerEffort");
      const ee = document.getElementById("executorEffort");
      const am = document.getElementById("audioModel");

      populateModelSelect(pm, cfgData.planner_model, false);
      populateModelSelect(em, cfgData.executor_model, false);
      populateModelSelect(am, cfgData.audio_model || cfgData.planner_model, false);
      populateEffortSelect(pe, pm.value, cfgData.planner_effort_mode || "follow_client", true);
      populateEffortSelect(ee, em.value, cfgData.executor_reasoning_effort || "medium", false);

      document.getElementById("cacheMode").value = cfgData.cache_mode || "strict_prefix";
      document.getElementById("reviewInterval").value = cfgData.review_interval ?? 20;
      document.getElementById("errorThreshold").value = cfgData.error_escalation_threshold ?? 2;

      const pmCfg = cfgData.picker_menu || {};
      document.getElementById("pickerEnabled").checked = pmCfg.enabled !== false;
      document.getElementById("pickerPlannerSwitches").checked = pmCfg.include_planner_switches !== false;
      document.getElementById("pickerExecutorSwitches").checked = pmCfg.include_executor_switches === true;
      document.getElementById("pickerPairMatrix").checked = pmCfg.include_pair_matrix === true;
      document.getElementById("pickerPersistSingle").checked = pmCfg.persist_single_side_selection !== false;
      document.getElementById("pickerGroupMode").value = pmCfg.group_mode || "experiments";
      renderCandidateChecks("pickerPlannerList", pmCfg.planner_candidates || []);
      renderCandidateChecks("pickerExecutorList", pmCfg.executor_candidates || []);
      updatePickerPreview();

      renderPresets();
      updateCacheBanner();

      document.getElementById("kpiHit").textContent = fmtPct(cacheData.overall_hit_pct);
      document.getElementById("kpiCached").textContent = fmtNum(cacheData.total_cached_tokens);
      document.getElementById("kpiInput").textContent = fmtNum(cacheData.total_input_tokens);
      document.getElementById("kpiTurns").textContent = fmtNum(cacheData.total_turns_with_usage || 0);
      renderBars("byModelBars", cacheData.by_model);
      renderBars("byPhaseBars", cacheData.by_phase);
      renderRecent(statusData.recent_decisions || []);
      renderSessions(statusData.sessions || []);
    }

    document.getElementById("plannerModel").addEventListener("change", () => {
      const pm = document.getElementById("plannerModel").value;
      const pe = document.getElementById("plannerEffort");
      populateEffortSelect(pe, pm, pe.value || "follow_client", true);
      updateCacheBanner();
    });

    document.getElementById("plannerEffort").addEventListener("change", updateCacheBanner);

    document.getElementById("executorModel").addEventListener("change", () => {
      const em = document.getElementById("executorModel").value;
      const ee = document.getElementById("executorEffort");
      populateEffortSelect(ee, em, ee.value || "medium", false);
      updateCacheBanner();
      updatePickerPreview();
    });
    document.getElementById("executorEffort").addEventListener("change", () => {
      updateCacheBanner();
      updatePickerPreview();
    });

    document.getElementById("saveBtn").addEventListener("click", async () => {
      const toast = document.getElementById("saveToast");
      toast.className = "toast";
      toast.textContent = "正在保存并应用…";
      try {
        const res = await fetch("/api/config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            planner_model: document.getElementById("plannerModel").value,
            planner_effort_mode: document.getElementById("plannerEffort").value,
            executor_model: document.getElementById("executorModel").value,
            executor_reasoning_effort: document.getElementById("executorEffort").value,
            cache_mode: document.getElementById("cacheMode").value,
            review_interval: Number(document.getElementById("reviewInterval").value),
            error_escalation_threshold: Number(document.getElementById("errorThreshold").value),
            audio_model: document.getElementById("audioModel").value,
          }),
        });
        const data = await res.json();
        if (!res.ok) {
          throw new Error(data.error || "保存失败");
        }
        toast.textContent = `已生效：${data.planner_model} (${data.planner_effort_mode}) → ${data.executor_model} (${data.executor_reasoning_effort})`;
        await loadAll();
      } catch (err) {
        toast.className = "toast err";
        toast.textContent = "保存失败：" + err.message;
      }
    });

    document.getElementById("refreshBtn").addEventListener("click", loadAll);

    for (const id of ["pickerEnabled", "pickerPlannerSwitches", "pickerExecutorSwitches", "pickerPairMatrix", "pickerPersistSingle", "pickerGroupMode"]) {
      document.getElementById(id).addEventListener("change", updatePickerPreview);
    }

    document.getElementById("btnPlanMain5").addEventListener("click", () => {
      renderCandidateChecks("pickerPlannerList", MAIN_FIVE_SLUGS);
      updatePickerPreview();
    });
    document.getElementById("btnPlanAll").addEventListener("click", () => {
      renderCandidateChecks("pickerPlannerList", state.models.map(m => m.slug));
      updatePickerPreview();
    });
    document.getElementById("btnPlanClear").addEventListener("click", () => {
      renderCandidateChecks("pickerPlannerList", []);
      updatePickerPreview();
    });
    document.getElementById("btnExecMain5").addEventListener("click", () => {
      renderCandidateChecks("pickerExecutorList", MAIN_FIVE_SLUGS);
      updatePickerPreview();
    });
    document.getElementById("btnExecAll").addEventListener("click", () => {
      renderCandidateChecks("pickerExecutorList", state.models.map(m => m.slug));
      updatePickerPreview();
    });
    document.getElementById("btnExecClear").addEventListener("click", () => {
      renderCandidateChecks("pickerExecutorList", []);
      updatePickerPreview();
    });

    document.getElementById("savePickerBtn").addEventListener("click", async () => {
      const toast = document.getElementById("pickerToast");
      toast.className = "toast";
      toast.textContent = "正在保存并刷新目录…";
      try {
        const res = await fetch("/api/config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            picker_menu: {
              enabled: document.getElementById("pickerEnabled").checked,
              group_mode: document.getElementById("pickerGroupMode").value,
              include_planner_switches: document.getElementById("pickerPlannerSwitches").checked,
              include_executor_switches: document.getElementById("pickerExecutorSwitches").checked,
              include_pair_matrix: document.getElementById("pickerPairMatrix").checked,
              persist_single_side_selection: document.getElementById("pickerPersistSingle").checked,
              planner_candidates: getCheckedCandidates("pickerPlannerList"),
              executor_candidates: getCheckedCandidates("pickerExecutorList"),
            },
          }),
        });
        const data = await res.json();
        if (!res.ok) {
          throw new Error(data.error || "保存失败");
        }
        toast.textContent = "已更新 Codex 选择页选项并同步本地模型目录。";
        await loadAll();
      } catch (err) {
        toast.className = "toast err";
        toast.textContent = "保存失败：" + err.message;
      }
    });

    loadAll();
  </script>
</body>
</html>
"""


def render_dashboard_html() -> str:
    return _DASHBOARD_HTML
