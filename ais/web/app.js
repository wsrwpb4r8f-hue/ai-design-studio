/* AI Design Studio — 前端工作台逻辑（零构建、零依赖、纯 DOM）
 *
 * C3 专业四栏深色 CAD 工作台（+ 中英文切换 ais/web/i18n.js + 底部实时日志）：
 *   左栏：项目列表 / 10 零件模板快选 / 版本历史（回退查看）/ 导出格式区 + STEP·STL 下载
 *   中栏：原生离线 WebGL STL 3D 预览（viewer.js）+ 工程工作区 11 tab dock
 *   右栏：工程图 → 3D（live 默认）/ 对话与浏览器端语音输入 / C1 多模态入口 / 追问确认 /
 *         PartSpec 动态参数面板（0-LLM 改参）/ C1–C5 自检表 / repair_log / 设计顾问入口
 *   底栏：可折叠实时日志面板（只记录真实 /api/ 请求与真实语音事件，绝不伪造后台日志）
 *
 * 关键约定：
 *   - 参数面板 **完全** 由 PartSpec.parameters 动态渲染（不硬编码任何零件字段）；
 *   - 改参提交走 POST /api/projects/{id}/params（0-LLM 确定性重算）；
 *   - 追问确认走 POST /api/projects/{id}/confirm；
 *   - C5-approx 明确标注 warning / approximate（非合格门）。
 */
(function () {
  "use strict";

  var state = {
    health: null,
    projects: [],
    projectId: null,
    project: null,
    version: null,
    view: null,
    pendingEdits: {},
    pendingQuestions: [],
    viewer: null,
    wireframe: false,
    viewerTool: "section",
    busy: false,
    drawing: { sessionId: null, mode: null, result: null, schema: null, answers: {}, answered: {} },
    lastActionRes: null,
    quickTemplates: [],
  };

  // ---------------------------------------------------------------- i18n / status / live log
  function T(zh, params) {
    return window.AISI18N && window.AISI18N.t ? window.AISI18N.t(zh, params) : zh;
  }

  var statusMsgs = {};
  var voiceState = { ctor: null, ctorName: "", supported: false, recognizing: false, recog: null };
  var c1State = { caps: null, pdf: null, mv: null, sketch: null };

  function statusRender(nodeId) {
    var node = $(nodeId);
    var m = statusMsgs[nodeId];
    if (!node) return;
    node.textContent = m && m.zh ? T(m.zh, m.params) : "";
    if (nodeId === "drawing-status") {
      var bad = !!(m && m.isErr);
      node.classList.toggle("err", bad);
      node.classList.toggle("error", bad);
      return;
    }
    node.className = "status-line" + (m && m.isErr ? " error" : "");
  }

  function statusSet(nodeId, zh, isErr, params) {
    statusMsgs[nodeId] = { zh: zh || "", params: params || null, isErr: !!isErr };
    statusRender(nodeId);
  }

  // ---- live log panel: records only real window.fetch("/api/...") calls and real voice events
  var LOG = { entries: [], max: 200, seq: 0 };

  function logClock(ts) {
    var d = new Date(ts || Date.now());
    function p(n) { return n < 10 ? "0" + n : String(n); }
    return p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  function logApiPath(url) {
    try {
      var a = document.createElement("a");
      a.href = url;
      return (a.pathname || url) + (a.search || "");
    } catch (e) {
      return String(url || "");
    }
  }

  function logPush(entry) {
    LOG.seq += 1;
    entry.seq = LOG.seq;
    entry.ts = entry.ts || Date.now();
    LOG.entries.push(entry);
    while (LOG.entries.length > LOG.max) LOG.entries.shift();
    renderLog();
  }

  function logVoiceEvent(action, detail) {
    logPush({
      kind: "voice",
      method: "VOICE",
      path: action,
      status: detail && detail.status ? detail.status : null,
      code: detail && detail.code ? detail.code : null,
      ms: null,
    });
  }

  function logStatusLabel(e) {
    if (e.statusText !== undefined) return T(e.statusText, e.statusParams);
    return (e.status ? String(e.status) : "—") + (e.code ? " [" + e.code + "]" : "");
  }

  function humanFileSize(bytes) {
    var n = Number(bytes) || 0;
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / 1024 / 1024).toFixed(2) + " MB";
  }

  function homeLogFile(method, file, statusText, params, ok) {
    var name = (file && file.name) || "file";
    logPush({
      kind: "file",
      method: method,
      path: name + " · " + humanFileSize(file ? file.size : 0),
      statusText: statusText,
      statusParams: params || null,
      ok: !!ok,
      ms: null,
    });
  }

  function renderLog() {
    var panel = $("bottom-log-panel");
    if (!panel) return;
    var countNode = $("log-count");
    var summary = $("log-summary");
    var list = $("log-list");
    if (countNode) countNode.textContent = T("{n} 条", { n: LOG.entries.length });
    var last = LOG.entries[LOG.entries.length - 1];
    if (summary) {
      summary.textContent = last
        ? "· " + logClock(last.ts) + " " + last.method + " " + last.path + " → " + logStatusLabel(last)
        : "· " + T("暂无操作记录");
    }
    if (!list) return;
    clear(list);
    if (!LOG.entries.length) {
      list.appendChild(el("div", "log-empty", T("暂无操作记录：本会话的真实请求与语音操作会按时间显示在这里。")));
      return;
    }
    LOG.entries.forEach(function (e) {
      var ok = e.ok !== undefined ? !!e.ok : (e.status >= 200 && e.status < 300 && !e.code);
      var line = el("div", "log-line" + (ok ? " ok" : " err"));
      line.appendChild(el("span", "log-time", "[" + logClock(e.ts) + "]"));
      line.appendChild(el("span", "log-method", e.method));
      line.appendChild(el("span", "log-path", e.path));
      line.appendChild(el("span", "log-status", logStatusLabel(e)));
      if (e.ms !== null && e.ms !== undefined) line.appendChild(el("span", "log-ms", e.ms + " ms"));
      list.appendChild(line);
    });
    var body = $("log-body");
    if (body && panel.classList.contains("expanded")) body.scrollTop = body.scrollHeight;
  }

  function setLogExpanded(flag) {
    var panel = $("bottom-log-panel");
    if (!panel) return;
    panel.classList.toggle("collapsed", !flag);
    panel.classList.toggle("expanded", !!flag);
    var body = $("log-body");
    if (body) body.classList.toggle("hidden", !flag);
    var t1 = $("btn-log-toggle");
    if (t1) t1.setAttribute("aria-expanded", flag ? "true" : "false");
    var caret = $("log-caret");
    if (caret) caret.textContent = flag ? "▾" : "▸";
    var t2 = $("btn-log-toggle-2");
    if (t2) t2.textContent = flag ? T("折叠") : T("展开");
    if (flag && body) body.scrollTop = body.scrollHeight;
  }

  (function installFetchLogger() {
    if (typeof window.fetch !== "function" || window.__AIS_FETCH_LOGGED__) return;
    window.__AIS_FETCH_LOGGED__ = true;
    var origFetch = window.fetch.bind(window);
    window.fetch = function (input, init) {
      var url = typeof input === "string" ? input : (input && input.url) || "";
      if (url.indexOf("/api/") < 0) return origFetch(input, init);
      var method = String((init && init.method) || (input && input.method) || "GET").toUpperCase();
      var t0 = (typeof performance !== "undefined" && performance.now) ? performance.now() : Date.now();
      function ms() {
        var now = (typeof performance !== "undefined" && performance.now) ? performance.now() : Date.now();
        return Math.max(0, Math.round(now - t0));
      }
      return origFetch(input, init).then(function (res) {
        var took = ms();
        var path = logApiPath(url);
        function record(code) {
          logPush({ ts: Date.now(), method: method, path: path, status: res.status, code: code || null, ms: took });
        }
        try {
          var ct = "";
          try { ct = (res.headers && res.headers.get("Content-Type")) || ""; } catch (e1) { ct = ""; }
          if (ct.indexOf("json") >= 0 && typeof res.clone === "function") {
            res.clone().json().then(function (data) {
              var code = null;
              if (data && typeof data === "object") {
                if (data.error && typeof data.error === "object" && data.error.code) code = String(data.error.code);
                else if (data.detail && typeof data.detail === "object" && data.detail.code) code = String(data.detail.code);
              }
              record(code);
            }, function () { record(null); });
          } else {
            record(null);
          }
        } catch (e2) {
          record(null);
        }
        return res;
      }, function (err) {
        logPush({ ts: Date.now(), method: method, path: logApiPath(url), status: 0, code: "NETWORK_ERROR", ms: ms() });
        throw err;
      });
    };
  })();

  function $(id) {
    return document.getElementById(id);
  }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function fmtNum(v) {
    if (typeof v !== "number" || !isFinite(v)) return v === undefined || v === null ? "—" : String(v);
    if (Math.abs(v - Math.round(v)) < 1e-9) return String(Math.round(v));
    return String(Math.round(v * 1000) / 1000);
  }

  function fmtVal(v) {
    if (v === undefined || v === null) return "—";
    if (typeof v === "object") {
      try {
        var s = JSON.stringify(v);
        return s.length > 80 ? s.slice(0, 77) + "…" : s;
      } catch (e) {
        return String(v);
      }
    }
    return String(v);
  }

  function shortSha(s) {
    return s ? String(s).slice(0, 12) : "—";
  }

  function fmtTime(ts) {
    if (!ts) return "";
    try {
      return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
    } catch (e) {
      return "";
    }
  }

  async function api(path, opts) {
    var res = await fetch(path, opts);
    var data = null;
    try {
      data = await res.json();
    } catch (e) {
      data = null;
    }
    if (!res.ok) {
      var d = (data && data.detail) || {};
      var msg = typeof d === "string" ? d : d.message || res.statusText || ("HTTP " + res.status);
      var err = new Error(msg);
      err.code = d.code || null;
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function jsonPost(body) {
    return {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    };
  }

  // ------------------------------------------------------------------ health
  function renderHealthPills() {
    var h = state.health;
    if (!h) return;
    $("health-engine").textContent = T("引擎 {v}", {
      v: h.engine.name + " " + (h.engine.available ? h.engine.build123d : T("不可用")),
    });
    var llm = h.llm || {};
    $("health-llm").textContent = T("LLM {mode} · {model} · Key {key}", {
      mode: llm.mode,
      model: llm.model || T("未设模型"),
      key: llm.key_configured ? T("已配置") : T("未配置"),
    });
    $("health-sandbox").textContent = T("沙箱 {mode}", { mode: (h.sandbox && h.sandbox.sandbox_mode) || "—" });
  }

  async function loadHealth() {
    try {
      var h = await api("/api/health");
      state.health = h;
      renderHealthPills();
      var llm = h.llm || {};
      $("health-engine").title = JSON.stringify(h.engine);
      $("health-llm").title = JSON.stringify(llm) + T("（不显示 Key）");
      $("health-sandbox").title = JSON.stringify(h.sandbox);
    } catch (err) {
      $("health-llm").textContent = T("健康检查失败: {msg}", { msg: err.message });
    }
  }

  // ------------------------------------------------------------------ projects
  async function refreshProjects() {
    try {
      var data = await api("/api/projects");
      state.projects = data.projects || [];
      renderProjectList();
      if (!state.projectId && state.projects.length > 0) {
        await selectProject(state.projects[0].project_id);
      } else if (state.projectId && !state.projects.some(function (p) { return p.project_id === state.projectId; })) {
        state.projectId = null;
        state.project = null;
        state.view = null;
        renderAll();
      }
    } catch (err) {
      setRunStatus("读取项目列表失败: {msg}", true, { msg: err.message });
    }
  }

  function stateBadge(stateName) {
    var map = {
      PREVIEW_READY: ["pass", "可预览"],
      CLARIFYING: ["warn", "待确认"],
      NEEDS_HUMAN: ["fail", "需人工"],
      SPEC_INVALID: ["fail", "规格无效"],
      SPEC_READY: ["warn", "规格就绪"],
      IDLE: ["mut", "空闲"],
    };
    var m = map[stateName] || ["mut", stateName || "—"];
    return el("span", "badge " + m[0], T(m[1]));
  }

  function renderProjectList() {
    var list = $("project-list");
    clear(list);
    var emptyHint = $("project-empty-hint");
    if (emptyHint && state.projects.length) emptyHint.classList.add("hidden");
    if (!state.projects.length) {
      list.appendChild(el("li", "empty", T("还没有项目 —— 在上方新建一个")));
      return;
    }
    state.projects.forEach(function (p) {
      var li = el("li", "project-item" + (p.project_id === state.projectId ? " active" : ""));
      var top = el("div", "row between");
      top.appendChild(el("span", "project-title", p.title || p.project_id));
      top.appendChild(stateBadge(p.state));
      li.appendChild(top);
      var sub = el("div", "muted small");
      sub.textContent = p.project_id + " · " + T("当前 v{v}", { v: p.current_version || 0 }) + " · " + fmtTime(p.updated_at || p.created_at);
      li.appendChild(sub);
      li.addEventListener("click", function () {
        selectProject(p.project_id);
      });
      list.appendChild(li);
    });
  }

  async function selectProject(pid) {
    state.projectId = pid;
    state.version = null;
    state.view = null;
    state.pendingEdits = {};
    renderProjectList();
    await loadProject();
  }

  async function loadProject(viewVersion) {
    if (!state.projectId) {
      renderAll();
      return;
    }
    var data = await api("/api/projects/" + encodeURIComponent(state.projectId));
    state.project = data;
    var meta = data.project || {};
    var agent = meta.agent || {};
    state.pendingQuestions = meta.state === "CLARIFYING" ? agent.pending_questions || [] : [];
    state.pendingEdits = {};
    renderProjectList();

    // pick the version to display: explicit -> already selected -> current good -> latest attempt
    var target = viewVersion || state.version || data.current_version || meta.latest_version || 0;
    if (target && target >= 1) {
      await loadVersion(target);
    } else {
      state.version = null;
      state.view = null;
      renderVersionList();
      renderAll();
    }
    renderClarify();
  }

  async function loadVersion(v) {
    try {
      var view = await api(
        "/api/projects/" + encodeURIComponent(state.projectId) + "/versions/" + encodeURIComponent(v)
      );
      state.view = view;
      state.version = v;
    } catch (err) {
      setRunStatus("读取版本失败: {msg}", true, { msg: err.message });
      return;
    }
    renderVersionList();
    renderViewerTitle();
    renderParamsPanel();
    renderChecks();
    renderRepairLog();
    renderDownloads();
    await loadStlForVersion(v);
  }

  // ------------------------------------------------------------------ versions
  function renderVersionList() {
    var list = $("version-list");
    clear(list);
    var versions = (state.project && state.project.versions) || [];
    var cur = state.project ? state.project.current_version || 0 : 0;
    $("version-current-label").textContent = cur ? T("当前可用 v{n}", { n: cur }) : "";
    if (!versions.length) {
      list.appendChild(el("li", "empty", T("尚无版本 —— 生成后出现")));
      return;
    }
    var sorted = versions.slice().sort(function (a, b) { return b.version - a.version; });
    sorted.forEach(function (m) {
      var li = el("li", "version-item" + (m.version === state.version ? " active" : ""));
      var top = el("div", "row between");
      var left = el("div", "row gap6");
      left.appendChild(el("span", "version-no", "v" + m.version));
      if (m.version === cur) left.appendChild(el("span", "badge pass", T("当前")));
      top.appendChild(left);
      var st = m.status || "unknown";
      var b = st === "preview_ready" ? el("span", "badge pass", T("已通过")) : st === "needs_human" ? el("span", "badge fail", T("需人工")) : st === "failed" ? el("span", "badge fail", T("失败")) : el("span", "badge mut", st);
      top.appendChild(b);
      li.appendChild(top);
      var parts = [];
      if (m.outcome === "first_pass") parts.push(T("一次通过 first_pass"));
      else if (m.outcome === "post_repair") parts.push(T("修复后通过 post_repair"));
      else if (m.outcome === "param_edit") parts.push(T("0-LLM 改参"));
      else if (m.outcome === "needs_human") parts.push(T("NEEDS_HUMAN"));
      else if (m.outcome === "repairing") parts.push(T("失败→修复"));
      if (m.repair_round) parts.push("R" + m.repair_round);
      if (m.gate_fail_ids && m.gate_fail_ids.length) parts.push(T("失败项 {ids}", { ids: m.gate_fail_ids.join(",") }));
      if (m.edits_applied) parts.push(T("改参 {v}", { v: JSON.stringify(m.edits_applied) }));
      li.appendChild(el("div", "muted small", parts.join(" · ")));
      li.title = T("点击查看 v{n}（只读回退查看）", { n: m.version });
      li.addEventListener("click", function () {
        loadVersion(m.version);
      });
      list.appendChild(li);
    });
  }

  // ------------------------------------------------------------------ clarify
  function renderClarify() {
    var sec = $("clarify-section");
    var list = $("clarify-list");
    clear(list);
    if (!state.pendingQuestions || !state.pendingQuestions.length) {
      sec.classList.add("hidden");
      return;
    }
    sec.classList.remove("hidden");
    state.pendingQuestions.forEach(function (q, idx) {
      var card = el("div", "clarify-card");
      card.appendChild(el("div", "clarify-q", q.question || T("请确认参数")));
      var meta = el("div", "muted small");
      meta.textContent = T("参数 {p} · 问题 {q}", { p: q.parameter || q.id || "—", q: q.id || "Q" + (idx + 1) });
      card.appendChild(meta);
      var row = el("div", "row gap6");
      var input = el("input", "num-input");
      input.type = "number";
      input.step = "any";
      if (q.suggested_value !== undefined && q.suggested_value !== null) input.value = q.suggested_value;
      input.dataset.param = q.parameter || q.id || ("q" + idx);
      input.placeholder = T("输入数值");
      row.appendChild(input);
      row.appendChild(el("span", "muted small", q.unit || "mm"));
      card.appendChild(row);
      list.appendChild(card);
    });
  }

  async function onConfirm() {
    if (!state.projectId || state.busy) return;
    var answers = {};
    var inputs = $("clarify-list").querySelectorAll("input");
    for (var i = 0; i < inputs.length; i++) {
      var key = inputs[i].dataset.param;
      var raw = inputs[i].value;
      if (raw === "" || raw === null) continue;
      var num = Number(raw);
      if (!isFinite(num)) {
        setRunStatus("确认值必须是数字: {raw}", true, { raw: raw });
        return;
      }
      answers[key] = num;
    }
    setBusy(true);
    try {
      var res = await api(
        "/api/projects/" + encodeURIComponent(state.projectId) + "/confirm",
        jsonPost({ answers: answers, generate: true })
      );
      await handleActionResult(res);
    } catch (err) {
      setRunStatus("确认失败: {msg}{code}", true, { msg: err.message, code: err.code ? " (" + err.code + ")" : "" });
    } finally {
      setBusy(false);
    }
  }

  // ------------------------------------------------------------------ generate
  async function onGenerate() {
    if (state.busy) return;
    if (!state.projectId) {
      setRunStatus("请先新建或选择一个项目", true);
      return;
    }
    var text = $("design-text").value.trim();
    if (!text) {
      setRunStatus("请输入设计需求文字", true);
      return;
    }
    setBusy(true);
    setRunStatus("生成中：Clarify/Spec → CodeGen → 沙箱 → C1–C5 …");
    try {
      var res = await api(
        "/api/projects/" + encodeURIComponent(state.projectId) + "/generate",
        jsonPost({ text: text })
      );
      await handleActionResult(res);
    } catch (err) {
      setRunStatus("生成失败: {msg}{code}", true, { msg: err.message, code: err.code ? " (" + err.code + ")" : "" });
    } finally {
      setBusy(false);
    }
  }

  async function handleActionResult(res) {
    renderRunStatus(res);
    if (res && res.state === "CLARIFYING") {
      await loadProject();
      return;
    }
    if (res && res.state === "SPEC_INVALID") {
      await loadProject();
      return;
    }
    var target = res && res.version ? res.version : null;
    if (target) state.version = target;
    await loadProject(target);
  }

  function renderRunStatus(res) {
    if (!res) return;
    state.lastActionRes = res;
    var bits = [T("状态 {state}", { state: res.state })];
    if (res.outcome === "first_pass") bits.push(T("一次通过 first_pass"));
    else if (res.outcome === "post_repair") bits.push(T("修复后通过 post_repair"));
    else if (res.outcome === "needs_human") bits.push(T("NEEDS_HUMAN"));
    else if (res.outcome === "param_edit") bits.push(T("0-LLM 改参"));
    else if (res.outcome === "clarifying") bits.push(T("追问中"));
    else if (res.outcome === "spec_invalid") bits.push(T("规格校验失败"));
    if (res.version) bits.push("v" + res.version);
    bits.push(T("修复 {n} 轮", { n: res.repair_rounds || 0 }));
    bits.push(T("LLM {n} 次", { n: res.llm_calls || 0 }));
    bits.push(T("JSON修复 {n}", { n: res.json_repair_attempts || 0 }));
    if (res.error_code) bits.push(T("错误码 {code}", { code: res.error_code }));
    if (res.error_message) bits.push(res.error_message);
    setRunStatus(bits.join(" · "), ["NEEDS_HUMAN", "SPEC_INVALID"].indexOf(res.state) >= 0 || !!res.error_code);
  }

  function setRunStatus(text, isError, params) {
    statusSet("run-status", text, isError, params);
  }

  function setBusy(flag) {
    state.busy = flag;
    $("btn-generate").disabled = flag;
    $("btn-confirm").disabled = flag;
    $("btn-apply-params").disabled = flag || Object.keys(state.pendingEdits).length === 0;
  }

  // ------------------------------------------------------------------ params panel (dynamic from PartSpec)
  function paramStep(p) {
    if (p.unit === "deg") return 1;
    var span = Number(p.max) - Number(p.min);
    if (span <= 20) return 0.1;
    if (span <= 200) return 1;
    return 5;
  }

  function currentGoodSpec() {
    if (!state.project) return null;
    if (state.project.current && state.project.current.spec) return state.project.current.spec;
    return state.project.spec || null;
  }

  function renderParamsPanel() {
    var list = $("params-list");
    clear(list);
    var spec = currentGoodSpec();
    var cur = state.project ? state.project.current_version || 0 : 0;
    $("params-source").textContent = spec && cur ? T("(当前可用版本 v{cur} · 共 {n} 项)", { cur: cur, n: (spec.parameters || []).length }) : "";
    if (!spec || !Array.isArray(spec.parameters) || !spec.parameters.length) {
      list.appendChild(el("div", "muted small", T("尚无 PartSpec")));
      $("btn-apply-params").disabled = true;
      $("btn-reset-params").disabled = true;
      return;
    }
    spec.parameters.forEach(function (p) {
      var row = el("div", "param-row");
      var head = el("div", "param-head");
      var title = el("span", "param-name", p.description || p.name);
      title.title = p.name;
      head.appendChild(title);
      var badges = el("span", "row gap4");
      var src = el("span", "badge " + (p.source === "user" ? "user" : "ai"), p.source === "user" ? "user" : "ai_default");
      badges.appendChild(src);
      badges.appendChild(el("span", "badge " + (p.criticality === "critical" ? "crit" : "sec"), p.criticality));
      if (!p.confirmed) badges.appendChild(el("span", "badge warn", T("未确认")));
      head.appendChild(badges);
      row.appendChild(head);

      var controls = el("div", "param-controls");
      var range = el("input", "param-range");
      range.type = "range";
      range.min = p.min;
      range.max = p.max;
      range.step = paramStep(p);
      range.value = p.value;
      range.dataset.name = p.name;
      var num = el("input", "param-number");
      num.type = "number";
      num.min = p.min;
      num.max = p.max;
      num.step = "any";
      num.value = p.value;
      num.dataset.name = p.name;
      var unit = el("span", "param-unit muted small", p.unit || "mm");
      controls.appendChild(range);
      controls.appendChild(num);
      controls.appendChild(unit);
      row.appendChild(controls);

      var foot = el("div", "param-foot muted small");
      foot.textContent = T("name={name} · 范围 {min} – {max} {unit}", { name: p.name, min: fmtNum(p.min), max: fmtNum(p.max), unit: p.unit || "mm" });
      row.appendChild(foot);

      function onEdit(raw) {
        var v = Number(raw);
        if (!isFinite(v)) return;
        if (Math.abs(v - Number(p.value)) < 1e-12) delete state.pendingEdits[p.name];
        else state.pendingEdits[p.name] = v;
        range.value = v;
        num.value = v;
        row.classList.toggle("edited", Object.prototype.hasOwnProperty.call(state.pendingEdits, p.name));
        var n = Object.keys(state.pendingEdits).length;
        $("btn-apply-params").disabled = n === 0 || state.busy;
        $("btn-reset-params").disabled = n === 0;
        $("params-status").textContent = n ? T("待应用 {n} 项改参（0-LLM）", { n: n }) : "";
      }
      range.addEventListener("input", function () { onEdit(range.value); });
      num.addEventListener("input", function () { onEdit(num.value); });
      list.appendChild(row);
    });
    $("btn-apply-params").disabled = true;
    $("btn-reset-params").disabled = true;
  }

  async function onApplyParams() {
    if (!state.projectId || state.busy) return;
    var edits = state.pendingEdits;
    var names = Object.keys(edits);
    if (!names.length) return;
    setBusy(true);
    statusSet("params-status", "0-LLM 重算中：写回 PartSpec → 语义校验 → 沙箱 → C1–C5 …", false);
    try {
      var res = await api(
        "/api/projects/" + encodeURIComponent(state.projectId) + "/params",
        jsonPost({ edits: edits })
      );
      state.pendingEdits = {};
      state.version = res.version || state.version;
      renderRunStatus(res);
      await loadProject(res.version || null);
      statusSet("params-status", "已生成 v{v}（0 次 LLM 调用）", false, { v: res.version || "?" });
    } catch (err) {
      var extra = err.data && err.data.detail && err.data.detail.error_codes ? " [" + err.data.detail.error_codes.join(", ") + "]" : "";
      statusSet("params-status", "改参被拒绝: {msg}{extra}{code}", true, { msg: err.message, extra: extra, code: err.code ? " (" + err.code + ")" : "" });
    } finally {
      setBusy(false);
      $("btn-apply-params").disabled = Object.keys(state.pendingEdits).length === 0;
    }
  }

  function onResetParams() {
    state.pendingEdits = {};
    statusSet("params-status", "", false);
    renderParamsPanel();
  }

  // ------------------------------------------------------------------ checks table
  function renderChecks() {
    var box = $("checks-table");
    clear(box);
    var view = state.view;
    $("checks-version").textContent = view ? "v" + view.version : "";
    var checks = view && view.checks;
    if (!checks || !checks.length) {
      box.appendChild(el("div", "muted small", T("该版本没有自检结果（生成/改参后出现）")));
      return;
    }
    var table = el("table", "checks");
    var thead = el("thead");
    var hr = el("tr");
    ["项", "标题", "结果", "期望", "实测", "容差", "方法"].forEach(function (h) {
      hr.appendChild(el("th", "", T(h)));
    });
    thead.appendChild(hr);
    table.appendChild(thead);
    var tbody = el("tbody");
    checks.forEach(function (c) {
      var tr = el("tr", "check-row " + (c.status || ""));
      tr.appendChild(el("td", "check-id", c.id));
      var tdTitle = el("td", "check-title");
      tdTitle.appendChild(el("div", "", c.title || ""));
      var sev = el("span", "badge " + (c.severity === "gate" ? "gate" : "warning"), c.severity === "gate" ? T("硬门禁 gate") : T("仅告警 warning"));
      tdTitle.appendChild(sev);
      if (c.approximate) tdTitle.appendChild(el("span", "badge approx", "approximate: true"));
      tr.appendChild(tdTitle);
      var tdStatus = el("td");
      tdStatus.appendChild(el("span", "badge " + (c.status || "mut"), c.status || "—"));
      tr.appendChild(tdStatus);
      tr.appendChild(el("td", "mono small", fmtVal(c.expected)));
      tr.appendChild(el("td", "mono small", fmtVal(c.actual)));
      tr.appendChild(el("td", "mono small", c.tolerance === undefined || c.tolerance === null ? "—" : fmtNum(Number(c.tolerance))));
      var tdMethod = el("td", "mono small");
      tdMethod.textContent = c.method || "—";
      if (c.message) tdMethod.title = c.message;
      tr.appendChild(tdMethod);
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    box.appendChild(table);
    var approx = checks.filter(function (c) { return c.id === "C5-approx"; })[0];
    if (approx) {
      box.appendChild(
        el("div", "muted small note", T("说明：C5-approx 为射线采样近似最小壁厚（approximate: true），只报 warning，不作合格门、不触发修复。"))
      );
    }
  }

  // ------------------------------------------------------------------ repair_log
  function measurementSummary(m) {
    if (!m) return "—";
    var bits = [];
    if (m.bbox_size) bits.push("bbox " + m.bbox_size.map(fmtNum).join("×"));
    if (typeof m.volume === "number") bits.push("vol " + fmtNum(m.volume));
    if (m.holes && m.holes.length) bits.push("holes " + m.holes.map(function (h) { return "Ø" + fmtNum(h.diameter); }).join(","));
    return bits.join(" · ") || "—";
  }

  function renderRepairLog() {
    var box = $("repair-log");
    clear(box);
    var view = state.view;
    var doc = view && view.repair_log;
    var rounds = (doc && doc.rounds) || [];
    $("repair-count").textContent = doc ? T("round={round} · {n} 轮", { round: doc.round, n: rounds.length }) : "";
    if (!doc) {
      box.appendChild(el("div", "muted small", T("该版本没有 repair_log.json")));
      return;
    }
    var summary = el("div", "repair-summary");
    var bits = ["version v" + (doc.version || "?"), "round " + doc.round];
    if (doc.passed_after !== undefined && doc.passed_after !== null) bits.push("passed_after=" + doc.passed_after);
    if (doc.edits_applied) bits.push("edits=" + JSON.stringify(doc.edits_applied));
    if (doc.source) bits.push("source=" + doc.source);
    summary.textContent = bits.join(" · ");
    box.appendChild(summary);

    if (!rounds.length) {
      box.appendChild(el("div", "muted small", T("没有修复轮次（首轮即通过 / 或 0-LLM 改参）。")));
    }
    rounds.forEach(function (rec) {
      var card = el("details", "repair-round");
      if (rec.round === doc.round) card.open = true;
      var sum = el("summary");
      var ids = (rec.failed || []).map(function (f) { return f.id; }).join(",") || "—";
      sum.textContent = T("第 {round} 轮 · 失败项 {ids} · {code} · passed_after={passed}", { round: rec.round, ids: ids, code: rec.error_code || "—", passed: rec.passed_after });
      card.appendChild(sum);
      var body = el("div", "repair-body");
      if (rec.failure_reason) body.appendChild(el("div", "small", T("失败原因：{v}", { v: rec.failure_reason })));
      var failedUl = el("ul", "failed-list");
      (rec.failed || []).forEach(function (f) {
        var li = el("li", "small");
        li.textContent = T("{id} {title} — 期望 {expected} / 实测 {actual}", { id: f.id, title: f.title || "", expected: fmtVal(f.expected), actual: fmtVal(f.actual) }) + (f.message ? " · " + f.message : "");
        failedUl.appendChild(li);
      });
      if (failedUl.childNodes.length) body.appendChild(failedUl);
      if (rec.fix_summary) body.appendChild(el("div", "small", T("修复说明：{v}", { v: rec.fix_summary })));
      body.appendChild(el("div", "mono small", "script sha256: " + shortSha(rec.script_sha256_before) + " → " + shortSha(rec.script_sha256_after)));
      body.appendChild(el("div", "mono small", T("测量 before: {v}", { v: measurementSummary(rec.measurement_before) })));
      body.appendChild(el("div", "mono small", T("测量 after : {v}", { v: measurementSummary(rec.measurement_after) })));
      if (rec.traceback_excerpt) {
        var pre = el("pre", "traceback", rec.traceback_excerpt);
        body.appendChild(pre);
      }
      card.appendChild(body);
      box.appendChild(card);
    });
    var raw = el("details", "raw-json");
    raw.appendChild(el("summary", "muted small", T("查看 repair_log.json 原始 JSON")));
    raw.appendChild(el("pre", "json-pre", JSON.stringify(doc, null, 2)));
    box.appendChild(raw);
  }

  // ------------------------------------------------------------------ downloads
  function renderDownloads() {
    var box = $("download-links");
    clear(box);
    if (!state.projectId || !state.version) {
      box.appendChild(el("span", "muted small", T("尚无版本")));
      return;
    }
    var pid = encodeURIComponent(state.projectId);
    var v = state.version;
    var base = "/api/projects/" + pid + "/versions/" + v + "/artifacts/";
    [
      ["step", "下载 STEP"],
      ["stl", "下载 STL"],
    ].forEach(function (pair) {
      var a = el("a", "dl-btn", T(pair[1]));
      a.href = base + pair[0];
      a.download = state.projectId + "_v" + v + "_" + (pair[0] === "step" ? "part.step" : "part.stl");
      box.appendChild(a);
    });
    [
      ["measure", "measure.json"],
      ["check", "check.json"],
      ["repair_log", "repair_log.json"],
      ["spec", "spec.json"],
    ].forEach(function (pair) {
      var a = el("a", "dl-link", pair[1]);
      a.href = base + pair[0];
      a.target = "_blank";
      a.rel = "noopener";
      box.appendChild(a);
    });
    var note = el("div", "muted small");
    note.textContent = T("v{v} 产物（白名单下载；路径穿越会被 400/404 拒绝）", { v: v });
    box.appendChild(note);
  }

  // ------------------------------------------------------------------ 3D viewer
  function renderViewerTitle() {
    var view = state.view;
    var title = $("viewer-title");
    var sc = state.viewer && state.viewer.getSceneInfo ? state.viewer.getSceneInfo() : null;
    var manual = !!(sc && (sc.kind === "demo" || sc.kind === "obj" || sc.kind === "glb"));
    if (!view || manual) {
      if (sc && sc.partCount > 0) {
        title.textContent = T("3D 预览 — {label}", { label: T(sc.label || "") });
        return;
      }
      title.textContent = T("3D 预览 — 未加载");
      return;
    }
    var meta = view.meta || {};
    var bits = ["v" + view.version];
    if (meta.outcome) bits.push(meta.outcome);
    if (view.measure && view.measure.bbox_size) bits.push("bbox " + view.measure.bbox_size.map(fmtNum).join(" × ") + " mm");
    if (view.measure && typeof view.measure.volume === "number") bits.push(T("体积 {v} mm³", { v: fmtNum(view.measure.volume) }));
    title.textContent = T("3D 预览 — {bits}", { bits: bits.join(" · ") });
  }

  async function loadStlForVersion(v) {
    var empty = $("viewport-empty");
    var stats = $("viewport-stats");
    if (!state.projectId) return;
    try {
      var res = await fetch(
        "/api/projects/" + encodeURIComponent(state.projectId) + "/versions/" + encodeURIComponent(v) + "/artifacts/stl"
      );
      if (!res.ok) {
        state.viewer.clear();
        state.stlStats = null;
        empty.classList.remove("hidden");
        empty.textContent = T("v{v} 没有 STL 产物（构建失败的版本只保留脚本与检查记录）", { v: v });
        stats.textContent = "";
        return;
      }
      var buf = await res.arrayBuffer();
      var info = state.viewer.loadStl(buf);
      empty.classList.add("hidden");
      state.stlStats = { n: info.triangles, bbox: info.bbox.map(fmtNum).join(" × ") };
      stats.textContent = T("三角面 {n} · bbox {bbox} mm", state.stlStats);
    } catch (err) {
      state.viewer.clear();
      empty.classList.remove("hidden");
      empty.textContent = T("STL 预览加载失败: {msg}", { msg: err.message });
      stats.textContent = "";
    }
  }

  function backendLabel() {
    var b = state.viewer && state.viewer.backend ? state.viewer.backend.name : "none";
    if (b === "softraster") return T("渲染器 Canvas 2D 软光栅 · 离线（零外部请求）");
    if (b === "webgl") return T("渲染器 原生 WebGL · 离线（无 CDN）");
    if (b === "canvas2d") return T("渲染器 Canvas 2D 兜底 · 离线");
    if (b === "three-vendored") return T("渲染器 three.js（本地 vendored）");
    return T("渲染器 {name}", { name: b });
  }

  // ------------------------------------------------------------------ D1: 3D viewer tools (grouping / section / measure / material / lighting / selection)
  var VIEWER_TOOLS = ["section", "measure", "material", "light"];

  function viewerReady() {
    return !!(state.viewer && state.viewer.getSceneInfo && state.viewer.parts);
  }
  function viewerI18nLang() {
    return (window.AISI18N && window.AISI18N.getLang && window.AISI18N.getLang()) || "zh";
  }
  function viewerMatName(m) {
    if (!m) return "—";
    return viewerI18nLang() === "en" ? (m.nameEn || m.nameZh) : (m.nameZh || m.nameEn);
  }
  function viewerOptionLabel(selectId, value) {
    var sel = $(selectId);
    if (!sel) return String(value || "");
    for (var i = 0; i < sel.options.length; i++) {
      if (sel.options[i].value === value) return sel.options[i].textContent;
    }
    return String(value || "");
  }

  function refreshViewerOptions() {
    var opts = document.querySelectorAll("#viewer-side select option[data-zh]");
    for (var i = 0; i < opts.length; i++) {
      opts[i].textContent = T(opts[i].getAttribute("data-zh"));
    }
  }

  function refreshViewerToolPanes() {
    var tabs = document.querySelectorAll("#viewer-side .vt-tab");
    for (var i = 0; i < tabs.length; i++) {
      var on = tabs[i].getAttribute("data-vtool") === state.viewerTool;
      tabs[i].classList.toggle("active", on);
      tabs[i].setAttribute("aria-selected", on ? "true" : "false");
    }
    for (var j = 0; j < VIEWER_TOOLS.length; j++) {
      var pane = $("vt-pane-" + VIEWER_TOOLS[j]);
      if (pane) pane.classList.toggle("hidden", VIEWER_TOOLS[j] !== state.viewerTool);
    }
  }

  function viewerSetTool(tool) {
    if (VIEWER_TOOLS.indexOf(tool) < 0) tool = "section";
    state.viewerTool = tool;
    refreshViewerToolPanes();
    syncViewerMeasureMode();
  }

  function syncViewerMeasureMode() {
    if (!viewerReady() || !state.viewer.setMeasureMode) return;
    var sel = $("measure-preset");
    var preset = sel ? sel.value : "free";
    var wantMode = state.viewerTool === "measure" && preset === "free";
    if (state.viewer.getSceneInfo().measureMode !== wantMode) state.viewer.setMeasureMode(wantMode);
  }

  function populateMaterialOptions() {
    var sel = $("mat-preset");
    if (!sel || !viewerReady() || !state.viewer.getMaterials) return;
    var mats = state.viewer.getMaterials();
    var cur = sel.value;
    clear(sel);
    mats.forEach(function (m) {
      var opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = viewerMatName(m) + " " + m.colorHex;
      sel.appendChild(opt);
    });
    if (cur) sel.value = cur;
  }

  function refreshClipReadout(sec) {
    var cr = $("clip-readout");
    if (!cr) return;
    if (!sec.enabled) {
      cr.textContent = T("未开启剖切");
      return;
    }
    cr.textContent = T("剖切面 {axis} = {v} mm · 保留 {axis} {op} {v} mm 侧 · 断面环 {loops} · 断面积≈{area} mm²", {
      axis: String(sec.axis || "").toUpperCase(), v: fmtNum(sec.plane), op: sec.keep, loops: sec.loops, area: fmtNum(Math.round(sec.capArea || 0))
    });
  }

  function refreshMeasureReadout() {
    var box = $("measure-readout");
    if (!box || !viewerReady() || !state.viewer.getMeasure) return;
    var m = state.viewer.getMeasure();
    if (m.error === "no_selection") {
      box.textContent = T("需要先选中一个零件，再使用该预设测量");
      return;
    }
    if (!m.p1) {
      box.textContent = m.preset === "free" ? T("测量模式：在画布上依次点击两点（自动吸附最近特征顶点）") : T("选择预设或点击画布拾取两点");
      return;
    }
    if (m.p1 && !m.p2) {
      box.textContent = T("P1 = ({x}, {y}, {z}) mm · 请点击第二点", { x: fmtNum(m.p1[0]), y: fmtNum(m.p1[1]), z: fmtNum(m.p1[2]) });
      return;
    }
    var dist = T("距离 {d} mm", { d: m.distance.toFixed(2) });
    var delta = T("ΔX {dx} · ΔY {dy} · ΔZ {dz} mm", { dx: m.dx.toFixed(2), dy: m.dy.toFixed(2), dz: m.dz.toFixed(2) });
    var coords = T("P1 ({x1}, {y1}, {z1}) → P2 ({x2}, {y2}, {z2}) mm", {
      x1: fmtNum(m.p1[0]), y1: fmtNum(m.p1[1]), z1: fmtNum(m.p1[2]),
      x2: fmtNum(m.p2[0]), y2: fmtNum(m.p2[1]), z2: fmtNum(m.p2[2])
    });
    box.textContent = (m.preset === "free" ? "" : T("预设 {preset} · ", { preset: viewerOptionLabel("measure-preset", m.preset) })) + dist + " · " + delta + "\n" + coords;
  }

  function refreshMaterialReadout() {
    var box = $("mat-readout");
    if (!box || !viewerReady() || !state.viewer.getParts) return;
    var sel = state.viewer.getSelectedPart();
    if (sel) {
      box.textContent = T("选中零件 {name} → {mat} {hex}", { name: sel.name, mat: viewerMatName({ nameZh: sel.materialNameZh, nameEn: sel.materialNameEn }), hex: sel.colorHex });
      return;
    }
    var parts = state.viewer.getParts();
    if (!parts.length) { box.textContent = ""; return; }
    var seen = {}, kinds = 0;
    parts.forEach(function (p) { var k = p.materialId + "|" + p.colorHex; if (!seen[k]) { seen[k] = true; kinds += 1; } });
    if (kinds === 1) {
      var p0 = parts[0];
      box.textContent = T("全部零件（{n} 件）→ {mat} {hex}", { n: parts.length, mat: viewerMatName({ nameZh: p0.materialNameZh, nameEn: p0.materialNameEn }), hex: p0.colorHex });
    } else {
      box.textContent = T("全部零件（{n} 件）→ 混合材质（{k} 种），选择零件可单独改材质 / 颜色", { n: parts.length, k: kinds });
    }
  }

  function refreshLightControls() {
    if (!viewerReady() || !state.viewer.getLighting) return;
    var li = state.viewer.getLighting();
    var presetSel = $("light-preset");
    if (presetSel) presetSel.value = li.preset;
    var kEl = $("light-key"), fEl = $("light-fill"), aEl = $("light-ambient");
    if (kEl) kEl.value = String(Math.round(li.key * 100));
    if (fEl) fEl.value = String(Math.round(li.fill * 100));
    if (aEl) aEl.value = String(Math.round(li.ambient * 100));
    if ($("light-key-val")) $("light-key-val").textContent = li.key.toFixed(2);
    if ($("light-fill-val")) $("light-fill-val").textContent = li.fill.toFixed(2);
    if ($("light-ambient-val")) $("light-ambient-val").textContent = li.ambient.toFixed(2);
    if ($("light-readout")) $("light-readout").textContent = T("主光 {key} · 补光 {fill} · 环境光 {ambient} · 预设 {preset}", {
      key: li.key.toFixed(2), fill: li.fill.toFixed(2), ambient: li.ambient.toFixed(2), preset: viewerOptionLabel("light-preset", li.preset)
    });
  }

  function renderViewerGroups(sc) {
    var host = $("viewer-groups");
    if (!host || !viewerReady() || !state.viewer.getGroups) return;
    var groups = state.viewer.getGroups();
    var parts = state.viewer.getParts();
    var partMap = {};
    parts.forEach(function (p) { partMap[p.id] = p; });
    clear(host);
    var countNode = $("viewer-group-count");
    if (countNode) countNode.textContent = T("{p} 零件 · {g} 组", { p: (sc && sc.partCount) || parts.length, g: groups.length });
    if (!groups.length) {
      host.appendChild(el("div", "muted small", T("暂无模型：载入装配演示或打开本地模型")));
      return;
    }
    groups.forEach(function (g) {
      var gWrap = el("div", "vgroup" + (g.collapsed ? " collapsed" : "") + (g.visible ? "" : " hidden-group"));
      gWrap.setAttribute("data-group-id", g.id);
      var head = el("div", "vgroup-head");
      var caret = el("button", "vgroup-caret", g.collapsed ? "▸" : "▾");
      caret.type = "button";
      caret.setAttribute("aria-expanded", g.collapsed ? "false" : "true");
      caret.setAttribute("title", T("展开 / 折叠分组"));
      caret.setAttribute("data-group-caret", g.id);
      caret.addEventListener("click", function () { state.viewer.toggleGroupCollapsed(g.id); refreshViewerUI(); });
      head.appendChild(caret);
      head.appendChild(el("span", "vgroup-name", g.name + " (" + g.partCount + ")"));
      var eye = el("button", "vgroup-btn" + (g.visible ? "" : " off"), g.visible ? T("隐藏") : T("显示"));
      eye.type = "button";
      eye.setAttribute("data-group-toggle", g.id);
      eye.addEventListener("click", function () { state.viewer.setGroupVisible(g.id, !g.visible); refreshViewerUI(); });
      head.appendChild(eye);
      var iso = el("button", "vgroup-btn", T("隔离"));
      iso.type = "button";
      iso.setAttribute("data-group-isolate", g.id);
      iso.addEventListener("click", function () { state.viewer.isolateGroup(g.id); refreshViewerUI(); });
      head.appendChild(iso);
      gWrap.appendChild(head);
      var bodyEl = el("div", "vgroup-parts");
      g.partIds.forEach(function (pid) {
        var p = partMap[pid];
        if (!p) return;
        var row = el("div", "vpart-row" + (p.selected ? " selected" : "") + (p.visible ? "" : " part-hidden"));
        row.setAttribute("data-part-id", p.id);
        row.setAttribute("role", "button");
        row.setAttribute("tabindex", "0");
        var dot = el("span", "vpart-dot");
        dot.style.background = p.colorHex;
        row.appendChild(dot);
        row.appendChild(el("span", "vpart-name", p.name));
        var pe = el("button", "vpart-eye" + (p.ownVisible ? "" : " off"), p.ownVisible ? T("隐藏") : T("显示"));
        pe.type = "button";
        pe.setAttribute("data-part-toggle", p.id);
        pe.addEventListener("click", function (ev) { ev.stopPropagation(); state.viewer.setPartVisible(p.id, !p.ownVisible); refreshViewerUI(); });
        row.appendChild(pe);
        row.addEventListener("click", function () { state.viewer.selectPart(p.id); refreshViewerUI(); });
        row.addEventListener("keydown", function (ev) {
          if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); state.viewer.selectPart(p.id); refreshViewerUI(); }
        });
        bodyEl.appendChild(row);
      });
      gWrap.appendChild(bodyEl);
      host.appendChild(gWrap);
    });
  }

  function renderViewerPartInfo() {
    var box = $("viewer-part-info");
    if (!box || !viewerReady() || !state.viewer.getSelectedPart) return;
    var p = state.viewer.getSelectedPart();
    clear(box);
    if (!p) {
      box.className = "vpart-info muted small";
      box.textContent = T("未选中零件：点击画布或列表选择");
      return;
    }
    box.className = "vpart-info small";
    box.appendChild(el("div", "vpi-name", p.name));
    function addRow(k, v) {
      var r = el("div", "vpi-row");
      r.appendChild(el("span", "vpi-k", k));
      r.appendChild(el("span", "vpi-v", v));
      box.appendChild(r);
    }
    addRow(T("分组"), p.groupName + (p.groupVisible ? "" : " · " + T("组已隐藏")));
    addRow(T("材质"), viewerMatName({ nameZh: p.materialNameZh, nameEn: p.materialNameEn }) + " " + p.colorHex + (p.customColor ? " · " + T("自定义色") : ""));
    addRow(T("三角面"), String(p.triangles));
    addRow(T("包围盒 (mm)"), p.bboxSize.map(function (x) { return fmtNum(Math.round(x * 100) / 100); }).join(" × "));
    addRow(T("体积（估算）"), fmtNum(Math.round(p.volume)) + " mm³");
    addRow(T("表面积（估算）"), fmtNum(Math.round(p.area)) + " mm²");
    addRow(T("状态"), p.visible ? T("显示中") : T("已隐藏"));
    if (box.scrollIntoView) {
      try { box.scrollIntoView({ block: "nearest" }); } catch (e) { /* ignore */ }
    }
  }

  function refreshViewerUI() {
    if (!viewerReady()) return;
    var v = state.viewer;
    var sc = v.getSceneInfo();
    renderViewerTitle();
    if ($("viewer-backend")) $("viewer-backend").textContent = backendLabel();
    if (sc.partCount > 0) {
      $("viewport-empty").classList.add("hidden");
      $("viewport-stats").textContent = T("三角面 {n} · bbox {bbox} mm · 零件 {p} · 组 {g}", {
        n: sc.triangles, bbox: sc.bbox.map(fmtNum).join(" × "), p: sc.partCount, g: sc.groupCount
      });
    } else {
      $("viewport-stats").textContent = "";
    }
    // shade mode segmented control + legacy wireframe button
    var mode = v.getShadeMode();
    var shadeBtns = document.querySelectorAll("#shade-mode .seg-btn");
    for (var i = 0; i < shadeBtns.length; i++) {
      shadeBtns[i].classList.toggle("active", shadeBtns[i].getAttribute("data-shade-mode") === mode);
    }
    state.wireframe = mode === "wire";
    var wf = $("btn-wireframe");
    if (wf) {
      wf.classList.toggle("active", state.wireframe);
      wf.textContent = state.wireframe ? T("实体着色") : T("线框");
    }
    // section controls
    var sec = v.getSection();
    if ($("clip-enabled")) $("clip-enabled").checked = !!sec.enabled;
    if ($("clip-flip")) $("clip-flip").checked = !!sec.flip;
    if ($("clip-slider") && document.activeElement !== $("clip-slider")) $("clip-slider").value = String(Math.round(sec.t * 100));
    var axisBtns = document.querySelectorAll("#clip-axis .seg-btn");
    for (var j = 0; j < axisBtns.length; j++) {
      axisBtns[j].classList.toggle("active", axisBtns[j].getAttribute("data-clip-axis") === sec.axis);
    }
    refreshClipReadout(sec);
    // measure controls
    var mSel = $("measure-preset");
    if (mSel) mSel.value = sc.measurePreset || "free";
    refreshMeasureReadout();
    // material controls
    populateMaterialOptions();
    var pSel = $("mat-preset");
    if (pSel) {
      var selPart = v.getSelectedPart();
      if (selPart) pSel.value = selPart.materialId;
      else {
        var parts = v.getParts();
        var first = parts.length ? parts[0].materialId : "";
        var mixed = parts.some(function (p) { return p.materialId !== first; });
        pSel.value = mixed ? "" : first;
      }
    }
    refreshMaterialReadout();
    refreshLightControls();
    renderViewerGroups(sc);
    renderViewerPartInfo();
  }

  async function loadViewerDemo() {
    if (!viewerReady()) return;
    try {
      state.viewer.loadDemoAssembly();
      refreshViewerUI();
    } catch (err) {
      $("viewport-empty").classList.remove("hidden");
      $("viewport-empty").textContent = T("载入装配演示失败: {msg}", { msg: err.message });
      refreshViewerUI();
    }
  }

  async function importViewerFile(file, method) {
    var mode = method || "FILE";
    if (!viewerReady()) {
      homeLogFile(mode, file, "载入失败：3D 查看器不可用", null, false);
      setLogExpanded(true);
      return false;
    }
    var name = file.name || "model";
    var lower = name.toLowerCase();
    var fmt = lower.slice(-4) === ".stl" ? "STL" : lower.slice(-4) === ".obj" ? "OBJ" : lower.slice(-4) === ".glb" ? "GLB" : "";
    try {
      if (lower.slice(-4) === ".stl") {
        var buf = await file.arrayBuffer();
        state.viewer.loadStl(buf, { name: name, label: name, groupName: T("模型") });
      } else if (lower.slice(-4) === ".obj") {
        var txt = await file.text();
        state.viewer.loadObj(txt);
      } else if (lower.slice(-4) === ".glb") {
        var gbuf = await file.arrayBuffer();
        state.viewer.loadGlb(gbuf);
      } else {
        throw new Error(T("仅支持 .stl / .obj / .glb"));
      }
      refreshViewerUI();
      var sc = state.viewer.getSceneInfo();
      homeLogFile(mode, file, "已载入 {fmt} 模型：三角面 {n} · 零件 {p} · bbox {bbox} mm", {
        fmt: fmt || "?",
        n: sc.triangles,
        p: sc.partCount,
        bbox: (sc.bbox || []).map(fmtNum).join(" × ")
      }, true);
      setLogExpanded(true);
      return true;
    } catch (err) {
      var box = $("viewer-part-info");
      if (box) { box.className = "vpart-info small"; box.textContent = T("本地模型加载失败: {msg}", { msg: err.message }); }
      homeLogFile(mode, file, "载入失败：{msg}", { msg: err.message }, false);
      setLogExpanded(true);
      return false;
    }
  }

  async function onViewerFilePicked() {
    var input = $("viewer-file");
    if (!input || !input.files || !input.files.length || !viewerReady()) return;
    var file = input.files[0];
    await importViewerFile(file, "FILE");
    input.value = "";
  }

  // ------------------------------------------------------------------ D5: home quick-start hub (6 entries)
  var homeState = { expanded: true };
  var HOME_EXAMPLE_PROMPTS = {
    plate: {
      zh: "100×60×8 安装板，四角 4×Ø6 通孔（孔心距边 10），四角 R5 圆角",
      en: "100×60×8 mounting plate, 4×Ø6 through holes at the corners (10 from the edges), R5 fillets on all four corners"
    },
    bracket: {
      zh: "L 形支架 80×50×60，壁厚 6，底板 2×Ø8 安装孔，竖板 1×Ø12 轴孔",
      en: "L-bracket 80×50×60, wall 6, base plate with 2×Ø8 mounting holes, upright with 1×Ø12 shaft hole"
    }
  };

  function switchToTab(name) {
    if (window.AISPanels && typeof window.AISPanels.switchTab === "function") {
      window.AISPanels.switchTab(name);
      return;
    }
    var btn = document.querySelector('#tabbar .tab-btn[data-tab="' + name + '"]');
    if (btn) btn.click();
  }

  function scrollToEl(node) {
    if (!node || !node.scrollIntoView) return;
    try { node.scrollIntoView({ block: "nearest", behavior: "auto" }); } catch (e) { try { node.scrollIntoView(); } catch (e2) { /* ignore */ } }
  }

  function flashHomeHighlight(node) {
    if (!node || !node.classList) return;
    node.classList.add("home-highlight");
    if (node.__homeHlTimer) clearTimeout(node.__homeHlTimer);
    node.__homeHlTimer = setTimeout(function () { node.classList.remove("home-highlight"); }, 2400);
  }

  function setHomeHubExpanded(flag) {
    homeState.expanded = !!flag;
    var hub = $("home-hub");
    if (hub) hub.classList.toggle("collapsed", !homeState.expanded);
    var toggle = $("btn-home-hub-toggle");
    if (toggle) toggle.setAttribute("aria-expanded", homeState.expanded ? "true" : "false");
    var col = $("home-hub-toggle-collapse");
    if (col) col.classList.toggle("hidden", !homeState.expanded);
    var exp = $("home-hub-toggle-expand");
    if (exp) exp.classList.toggle("hidden", homeState.expanded);
    if (state.viewer && typeof state.viewer.render === "function") {
      try { state.viewer.render(); } catch (e) { /* ignore */ }
    }
  }

  function homeActionNewProject() {
    switchToTab("workbench");
    setHomeHubExpanded(false);
    var form = $("new-project-form");
    flashHomeHighlight(form);
    scrollToEl(form);
    var input = $("new-project-title");
    if (input) {
      try { input.focus({ preventScroll: true }); } catch (e) { input.focus(); }
      scrollToEl(input);
    }
  }

  function homeActionImageIntake() {
    switchToTab("workbench");
    setHomeHubExpanded(false);
    var box = $("drawing-intake");
    flashHomeHighlight(box);
    scrollToEl(box);
    var input = $("drawing-file");
    if (input) input.click();
  }

  function homeActionCadFile() {
    switchToTab("workbench");
    setHomeHubExpanded(false);
    var input = $("viewer-file");
    if (input) input.click();
  }

  function homeActionTextGenerate() {
    switchToTab("workbench");
    setHomeHubExpanded(false);
    var box = $("chat-input");
    var ex = $("chat-example-prompts");
    if (ex) { ex.classList.remove("hidden"); flashHomeHighlight(ex); }
    var ta = $("design-text");
    if (ta) {
      try { ta.focus({ preventScroll: true }); } catch (e) { ta.focus(); }
    }
    scrollToEl(box);
    if (ta) scrollToEl(ta);
  }

  function homeActionConceptImage() {
    switchToTab("workbench");
    setHomeHubExpanded(false);
    var panel = $("home-concept-panel");
    if (panel) panel.classList.remove("hidden");
    var sk = $("c1-sketch-channel");
    if (sk) sk.open = true;
    var c1 = $("c1-intake");
    flashHomeHighlight(c1);
    scrollToEl(c1);
    if (panel) scrollToEl(panel);
  }

  function homeActionOpenProject() {
    switchToTab("workbench");
    setHomeHubExpanded(false);
    var list = $("project-list");
    var hint = $("project-empty-hint");
    flashHomeHighlight(list);
    scrollToEl(list);
    if (!state.projects.length) {
      if (hint) hint.classList.remove("hidden");
      return;
    }
    if (hint) hint.classList.add("hidden");
    var first = list && list.querySelector(".project-item");
    if (first) {
      first.classList.add("home-highlight");
      try { first.setAttribute("tabindex", "-1"); first.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
      setTimeout(function () { first.classList.remove("home-highlight"); }, 2400);
    }
  }

  function setDropOverlay(show) {
    var ov = $("drop-overlay");
    if (!ov) return;
    ov.classList.toggle("hidden", !show);
    ov.setAttribute("aria-hidden", show ? "false" : "true");
  }

  function bindHomeHub() {
    var cards = document.querySelectorAll("#home-hub [data-home-action]");
    for (var i = 0; i < cards.length; i++) {
      (function (card) {
        card.addEventListener("click", function () {
          var action = card.getAttribute("data-home-action");
          if (action === "new-project") homeActionNewProject();
          else if (action === "image-intake") homeActionImageIntake();
          else if (action === "cad-file") homeActionCadFile();
          else if (action === "text-generate") homeActionTextGenerate();
          else if (action === "concept-image") homeActionConceptImage();
          else if (action === "open-project") homeActionOpenProject();
        });
      })(cards[i]);
    }
    var toggle = $("btn-home-hub-toggle");
    if (toggle) toggle.addEventListener("click", function () { setHomeHubExpanded(!homeState.expanded); });
    var emptyBtn = $("btn-project-empty-new");
    if (emptyBtn) emptyBtn.addEventListener("click", homeActionNewProject);
    var chips = document.querySelectorAll(".home-example-chip");
    for (var j = 0; j < chips.length; j++) {
      (function (chip) {
        chip.addEventListener("click", function () {
          var key = chip.getAttribute("data-example");
          var item = HOME_EXAMPLE_PROMPTS[key];
          var ta = $("design-text");
          if (!item || !ta) return;
          var lang = window.AISI18N && window.AISI18N.getLang ? window.AISI18N.getLang() : "zh";
          ta.value = lang === "en" ? item.en : item.zh;
          try { ta.focus({ preventScroll: true }); } catch (e) { ta.focus(); }
          flashHomeHighlight(ta);
        });
      })(chips[j]);
    }
  }

  // ------------------------------------------------------------------ D5: workspace drag & drop (real routing)
  var DND_MODEL_EXT = [".stl", ".obj", ".glb"];
  var DND_IMAGE_EXT = [".png", ".jpg", ".jpeg", ".webp"];
  var dndState = { depth: 0, imageHint: null, pdfHint: null };

  function fileExtOf(name) {
    var s = String(name || "").toLowerCase();
    var dot = s.lastIndexOf(".");
    return dot >= 0 ? s.slice(dot) : "";
  }

  function hasDragFiles(ev) {
    var dt = ev && ev.dataTransfer;
    if (!dt) return false;
    var types = dt.types;
    if (!types || !types.length) return false;
    for (var i = 0; i < types.length; i++) {
      if (String(types[i]) === "Files" || String(types[i]).indexOf("Files") >= 0) return true;
    }
    return false;
  }

  function readImageDimensions(buf) {
    try {
      var u8 = new Uint8Array(buf);
      if (u8.length >= 24 && u8[0] === 0x89 && u8[1] === 0x50 && u8[2] === 0x4e && u8[3] === 0x47) {
        var pw = ((u8[16] << 24) | (u8[17] << 16) | (u8[18] << 8) | u8[19]) >>> 0;
        var ph = ((u8[20] << 24) | (u8[21] << 16) | (u8[22] << 8) | u8[23]) >>> 0;
        return { w: pw, h: ph };
      }
      if (u8.length >= 4 && u8[0] === 0xff && u8[1] === 0xd8) {
        var i = 2;
        while (i + 9 < u8.length) {
          if (u8[i] !== 0xff) { i++; continue; }
          var m = u8[i + 1];
          if (m === 0xd8 || m === 0x01 || (m >= 0xd0 && m <= 0xd7)) { i += 2; continue; }
          if (m === 0xd9 || m === 0xda) break;
          var len = (u8[i + 2] << 8) | u8[i + 3];
          if (m >= 0xc0 && m <= 0xcf && m !== 0xc4 && m !== 0xc8 && m !== 0xcc) {
            return { h: (u8[i + 5] << 8) | u8[i + 6], w: (u8[i + 7] << 8) | u8[i + 8] };
          }
          if (len < 2) break;
          i += 2 + len;
        }
        return null;
      }
      if (u8.length >= 30 && u8[0] === 0x52 && u8[1] === 0x49 && u8[2] === 0x46 && u8[3] === 0x46 && u8[8] === 0x57 && u8[9] === 0x45 && u8[10] === 0x42 && u8[11] === 0x50) {
        var c0 = u8[12], c1 = u8[13], c2 = u8[14], c3 = u8[15];
        if (c0 === 0x56 && c1 === 0x50 && c2 === 0x38 && c3 === 0x20) {
          return { w: (u8[26] | (u8[27] << 8)) & 0x3fff, h: (u8[28] | (u8[29] << 8)) & 0x3fff };
        }
        if (c0 === 0x56 && c1 === 0x50 && c2 === 0x38 && c3 === 0x4c) {
          var b0 = u8[21], b1 = u8[22], b2 = u8[23], b3 = u8[24];
          return { w: 1 + (((b1 & 0x3f) << 8) | b0), h: 1 + (((b3 & 0x0f) << 10) | (b2 << 2) | ((b1 & 0xc0) >> 6)) };
        }
        if (c0 === 0x56 && c1 === 0x50 && c2 === 0x38 && c3 === 0x58) {
          return { w: 1 + (u8[24] | (u8[25] << 8) | (u8[26] << 16)), h: 1 + (u8[27] | (u8[28] << 8) | (u8[29] << 16)) };
        }
      }
    } catch (e) { /* ignore */ }
    return null;
  }

  function assignInputFile(inputId, file) {
    var input = $(inputId);
    if (!input) return false;
    try {
      var dt = new DataTransfer();
      dt.items.add(file);
      input.files = dt.files;
      return true;
    } catch (e) { return false; }
  }

  function renderDropHints() {
    var d = $("drawing-picked-hint");
    if (d) {
      if (dndState.imageHint) {
        d.textContent = T(dndState.imageHint.zh, dndState.imageHint.params);
        d.classList.remove("hidden");
      } else {
        d.classList.add("hidden");
        d.textContent = "";
      }
    }
    var p = $("pdf-drop-hint");
    if (p) {
      if (dndState.pdfHint) {
        p.textContent = T(dndState.pdfHint.zh, dndState.pdfHint.params);
        p.classList.remove("hidden");
      } else {
        p.classList.add("hidden");
        p.textContent = "";
      }
    }
  }

  function showDrawingPicked(file, dim) {
    var name = (file && file.name) || "image";
    if (dim && dim.w && dim.h) {
      dndState.imageHint = {
        zh: "已接收图片：{name} · {w}×{h} px · 已切换至工程图识别入口（未自动上传，点击「上传并提取」才会调用 API）",
        params: { name: name, w: dim.w, h: dim.h }
      };
    } else {
      dndState.imageHint = {
        zh: "已接收图片：{name} · 尺寸未知 · 已切换至工程图识别入口（未自动上传，点击「上传并提取」才会调用 API）",
        params: { name: name }
      };
    }
    renderDropHints();
  }

  async function onDrawingFilePicked() {
    var input = $("drawing-file");
    var file = input && input.files && input.files[0];
    if (!file) return;
    var dim = null;
    try { dim = readImageDimensions(await file.arrayBuffer()); } catch (e) { dim = null; }
    showDrawingPicked(file, dim);
    flashHomeHighlight($("drawing-intake"));
    scrollToEl($("drawing-intake"));
  }

  async function handleDroppedImage(file) {
    switchToTab("workbench");
    assignInputFile("drawing-file", file);
    var dim = null;
    try { dim = readImageDimensions(await file.arrayBuffer()); } catch (e) { dim = null; }
    showDrawingPicked(file, dim);
    var box = $("drawing-intake");
    flashHomeHighlight(box);
    scrollToEl(box);
    if (dim && dim.w && dim.h) {
      homeLogFile("DROP", file, "已分流至工程图识别：图片 {w}×{h} px（未调用 API）", { w: dim.w, h: dim.h }, true);
    } else {
      homeLogFile("DROP", file, "已分流至工程图识别：图片 {name}（尺寸未知，未调用 API）", { name: file.name }, true);
    }
    setLogExpanded(true);
  }

  function handleDroppedPdf(file) {
    switchToTab("workbench");
    var details = $("c1-pdf-channel");
    if (details) details.open = true;
    assignInputFile("c1-pdf-file", file);
    var size = humanFileSize(file.size);
    dndState.pdfHint = {
      zh: "已识别 PDF 文件：{name}（{size}）— 请在下方「PDF 工程图上传校验」点击「校验并解析 PDF」做页数预检（最多 64 页，单次最多 8 页）",
      params: { name: file.name, size: size }
    };
    renderDropHints();
    var c1 = $("c1-intake");
    flashHomeHighlight(c1);
    scrollToEl(c1);
    scrollToEl(details);
    homeLogFile("DROP", file, "已识别 PDF 文件，请在 C1 入口点击「校验并解析 PDF」进行页数预检", null, true);
    setLogExpanded(true);
  }

  function rejectDroppedFile(file) {
    var ext = fileExtOf(file && file.name) || "(no extension)";
    if (ext === ".dwg") {
      homeLogFile("DROP", file, "已拒收：暂不支持原生 DWG，请先转为 DXF/STEP", null, false);
    } else {
      homeLogFile("DROP", file, "已拒收：不支持的格式 {ext}", { ext: ext }, false);
    }
    setLogExpanded(true);
  }

  function routeDroppedFile(file) {
    if (!file) return;
    var ext = fileExtOf(file.name);
    if (DND_MODEL_EXT.indexOf(ext) >= 0) {
      switchToTab("workbench");
      importViewerFile(file, "DROP");
      return;
    }
    if (DND_IMAGE_EXT.indexOf(ext) >= 0) { handleDroppedImage(file); return; }
    if (ext === ".pdf") { handleDroppedPdf(file); return; }
    rejectDroppedFile(file);
  }

  function handleDroppedFiles(fileList) {
    var files = [];
    for (var i = 0; i < (fileList ? fileList.length : 0); i++) files.push(fileList[i]);
    if (!files.length) return;
    files.forEach(function (f) { routeDroppedFile(f); });
  }

  function bindWorkspaceDnd() {
    document.addEventListener("dragenter", function (ev) {
      if (!hasDragFiles(ev)) return;
      ev.preventDefault();
      dndState.depth += 1;
      setDropOverlay(true);
    });
    document.addEventListener("dragover", function (ev) {
      if (!hasDragFiles(ev)) return;
      ev.preventDefault();
      if (ev.dataTransfer) { try { ev.dataTransfer.dropEffect = "copy"; } catch (e) { /* ignore */ } }
      if (dndState.depth < 1) dndState.depth = 1;
      setDropOverlay(true);
    });
    document.addEventListener("dragleave", function (ev) {
      if (!hasDragFiles(ev)) return;
      dndState.depth = Math.max(0, dndState.depth - 1);
      if (dndState.depth === 0) setDropOverlay(false);
    });
    document.addEventListener("drop", function (ev) {
      if (!hasDragFiles(ev)) return;
      ev.preventDefault();
      dndState.depth = 0;
      setDropOverlay(false);
      var dt = ev.dataTransfer;
      handleDroppedFiles(dt && dt.files ? dt.files : []);
    });
  }

  function applyViewerCustomColor() {
    if (!viewerReady()) return;
    var hex = String(($("mat-custom-hex") && $("mat-custom-hex").value) || "").trim();
    if (!/^#?[0-9a-fA-F]{6}$/.test(hex)) {
      if ($("mat-readout")) $("mat-readout").textContent = T("HEX 颜色格式应为 #RRGGBB");
      return;
    }
    if (hex.charAt(0) !== "#") hex = "#" + hex;
    var res = state.viewer.applyColor(hex);
    if (res) {
      if ($("mat-custom-color")) $("mat-custom-color").value = hex.toLowerCase();
      if ($("mat-custom-hex")) $("mat-custom-hex").value = hex.toLowerCase();
    }
    refreshViewerUI();
  }

  function bindViewerControls() {
    var shadeBtns = document.querySelectorAll("#shade-mode .seg-btn");
    for (var i = 0; i < shadeBtns.length; i++) {
      (function (btn) {
        btn.addEventListener("click", function () { state.viewer.setShadeMode(btn.getAttribute("data-shade-mode")); refreshViewerUI(); });
      })(shadeBtns[i]);
    }
    var vtabs = document.querySelectorAll("#viewer-side .vt-tab");
    for (var j = 0; j < vtabs.length; j++) {
      (function (tab) {
        tab.addEventListener("click", function () { viewerSetTool(tab.getAttribute("data-vtool")); refreshViewerUI(); });
      })(vtabs[j]);
    }
    if ($("clip-enabled")) $("clip-enabled").addEventListener("change", function () { state.viewer.setSection({ enabled: $("clip-enabled").checked }); refreshViewerUI(); });
    if ($("clip-flip")) $("clip-flip").addEventListener("change", function () { state.viewer.setSection({ flip: $("clip-flip").checked }); refreshViewerUI(); });
    if ($("clip-slider")) $("clip-slider").addEventListener("input", function () { state.viewer.setSection({ enabled: true, t: Number($("clip-slider").value) / 100 }); refreshViewerUI(); });
    var axisBtns = document.querySelectorAll("#clip-axis .seg-btn");
    for (var k = 0; k < axisBtns.length; k++) {
      (function (btn) {
        btn.addEventListener("click", function () { state.viewer.setSection({ axis: btn.getAttribute("data-clip-axis") }); refreshViewerUI(); });
      })(axisBtns[k]);
    }
    if ($("measure-preset")) $("measure-preset").addEventListener("change", function () {
      state.viewer.setMeasurePreset($("measure-preset").value);
      syncViewerMeasureMode();
      refreshViewerUI();
    });
    if ($("measure-clear")) $("measure-clear").addEventListener("click", function () { state.viewer.clearMeasure(); refreshViewerUI(); });
    if ($("mat-preset")) $("mat-preset").addEventListener("change", function () { state.viewer.applyMaterial($("mat-preset").value); refreshViewerUI(); });
    if ($("mat-custom-color")) $("mat-custom-color").addEventListener("input", function () { if ($("mat-custom-hex")) $("mat-custom-hex").value = $("mat-custom-color").value; });
    if ($("mat-apply-custom")) $("mat-apply-custom").addEventListener("click", applyViewerCustomColor);
    if ($("mat-custom-hex")) $("mat-custom-hex").addEventListener("keydown", function (ev) { if (ev.key === "Enter") { ev.preventDefault(); applyViewerCustomColor(); } });
    if ($("light-preset")) $("light-preset").addEventListener("change", function () { state.viewer.setLighting({ preset: $("light-preset").value }); refreshViewerUI(); });
    function bindLightSlider(kind, nodeId) {
      var node = $(nodeId);
      if (!node) return;
      node.addEventListener("input", function () {
        var patch = { preset: "custom" };
        patch[kind] = Number(node.value) / 100;
        state.viewer.setLighting(patch);
        refreshViewerUI();
      });
    }
    bindLightSlider("key", "light-key");
    bindLightSlider("fill", "light-fill");
    bindLightSlider("ambient", "light-ambient");
    if ($("btn-viewer-showall")) $("btn-viewer-showall").addEventListener("click", function () { state.viewer.showAll(); refreshViewerUI(); });
    if ($("btn-load-demo")) $("btn-load-demo").addEventListener("click", loadViewerDemo);
    if ($("viewer-file")) $("viewer-file").addEventListener("change", onViewerFilePicked);
  }

  // ------------------------------------------------------------------ drawing intake (工程图 -> 3D)
  function base64ToArrayBuffer(b64) {
    var bin = atob(b64);
    var len = bin.length;
    var bytes = new Uint8Array(len);
    for (var i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
    return bytes.buffer;
  }

  function setDrawingStatus(text, isErr, params) {
    statusSet("drawing-status", text, isErr, params);
  }

  var DRAWING_STATUS_MAP = {
    ready: ["pass", "ready · 真 3D"],
    ready_dryrun: ["pass", "ready（dry-run，未建沙箱）"],
    needs_clarification: ["warn", "needs_clarification · 待澄清"],
    safe_gate_blocked: ["fail", "safe_gate_blocked · 拒猜拦截"],
    v2_contract_failed: ["fail", "v2_contract_failed"],
    invalid_spec_v1: ["fail", "invalid_spec_v1"],
    build_failed: ["fail", "build_failed"],
    clarified_ready: ["pass", "clarified_ready · 真 3D"],
    clarified_ready_dryrun: ["pass", "clarified_ready（dry-run）"],
    incomplete: ["warn", "incomplete · 仍有未回答问题"],
    rejected_by_mapper: ["fail", "rejected_by_mapper"],
    invalid_spec: ["fail", "invalid_spec"],
  };

  function drawingStatusBadge(status) {
    var m = DRAWING_STATUS_MAP[status] || ["mut", status || "—"];
    return el("span", "badge " + m[0], T(m[1]));
  }

  function listBlock(title, items) {
    var wrap = el("div", "muted small");
    wrap.style.marginTop = "6px";
    wrap.appendChild(el("b", null, title));
    var ul = el("ul");
    ul.style.margin = "4px 0 0 16px";
    (items || []).forEach(function (it) {
      ul.appendChild(el("li", null, typeof it === "string" ? it : JSON.stringify(it)));
    });
    wrap.appendChild(ul);
    return wrap;
  }

  function drawingControlHtml(control) {
    var box = el("div", "clarify-item");
    box.style.marginTop = "8px";
    var answered = !!state.drawing.answered[control.id];
    var head = el("div", "row between");
    head.appendChild(el("b", null, control.short_label || control.id));
    head.appendChild(el("span", "badge " + (answered ? "pass" : "mut"), answered ? "已回答" : "未回答"));
    box.appendChild(head);
    var q = el("div", "muted small", control.verbatim_question || "");
    box.appendChild(q);
    var prev = state.drawing.answers[control.id];
    var prefix = "drawing-ctl-" + control.id + "-";
    if (control.kind === "choice") {
      var sel = document.createElement("select");
      sel.id = "drawing-ctl-" + control.id;
      var opt0 = document.createElement("option");
      opt0.value = "";
      opt0.textContent = "— 请选择（未选择 = 不回答）—";
      sel.appendChild(opt0);
      (control.options || []).forEach(function (o) {
        var op = document.createElement("option");
        op.value = o.value;
        op.textContent = o.label || o.value;
        sel.appendChild(op);
      });
      var curChoice = typeof prev === "string" ? prev : (prev && prev.choice) || "";
      sel.value = curChoice;
      box.appendChild(sel);
      (control.fields || []).forEach(function (f) {
        var inp = document.createElement("input");
        inp.type = "number";
        inp.step = "any";
        inp.id = prefix + f.name;
        inp.placeholder = (f.label || f.name) + (f.unit ? " (" + f.unit + ")" : "");
        if (prev && prev.fields && prev.fields[f.name] !== undefined) inp.value = prev.fields[f.name];
        box.appendChild(el("div", "muted small", f.label || f.name));
        box.appendChild(inp);
      });
    } else if (control.kind === "numbers") {
      (control.fields || []).forEach(function (f) {
        var inp = document.createElement("input");
        inp.type = "number";
        inp.step = "any";
        inp.id = prefix + f.name;
        inp.placeholder = (f.label || f.name) + (f.unit ? " (" + f.unit + ")" : "");
        if (prev && prev[f.name] !== undefined) inp.value = prev[f.name];
        box.appendChild(el("div", "muted small", f.label || f.name));
        box.appendChild(inp);
      });
    } else if (control.kind === "confirm") {
      var cb = document.createElement("input");
      cb.type = "checkbox";
      cb.id = "drawing-ctl-" + control.id;
      cb.checked = prev === true;
      var lab = document.createElement("label");
      lab.className = "muted small";
      lab.appendChild(cb);
      lab.appendChild(document.createTextNode(" " + (control.confirm_label || "确认")));
      box.appendChild(lab);
    }
    return box;
  }

  function collectDrawingAnswers() {
    var schema = state.drawing.schema;
    var answers = {};
    if (!schema) return answers;
    (schema.controls || []).forEach(function (c) {
      if (c.kind === "choice") {
        var sel = document.getElementById("drawing-ctl-" + c.id);
        var val = sel ? sel.value : "";
        if (!val) return;
        var opt = (c.options || []).filter(function (o) { return o.value === val; })[0];
        if (opt && opt.requires_fields) {
          var fvals = {};
          var ok = true;
          (c.fields || []).forEach(function (f) {
            var inp = document.getElementById("drawing-ctl-" + c.id + "-" + f.name);
            var n = inp && inp.value !== "" ? Number(inp.value) : NaN;
            if (!isFinite(n)) ok = false;
            else fvals[f.name] = n;
          });
          if (!ok) return;
          answers[c.id] = { choice: val, fields: fvals };
        } else {
          answers[c.id] = val;
        }
      } else if (c.kind === "numbers") {
        var obj = {};
        var all = true;
        (c.fields || []).forEach(function (f) {
          var inp = document.getElementById("drawing-ctl-" + c.id + "-" + f.name);
          var n = inp && inp.value !== "" ? Number(inp.value) : NaN;
          if (!isFinite(n)) all = false;
          else obj[f.name] = n;
        });
        if (all) answers[c.id] = obj;
      } else if (c.kind === "confirm") {
        var cb = document.getElementById("drawing-ctl-" + c.id);
        if (cb && cb.checked) answers[c.id] = true;
      }
    });
    return answers;
  }

  function renderDrawingResult() {
    var box = $("drawing-result");
    if (!box) return;
    clear(box);
    var r = state.drawing.result;
    if (!r) return;

    var head = el("div", "row gap6 wrap");
    head.appendChild(drawingStatusBadge(r.status));
    head.appendChild(el("span", "badge mut", (r.mode || "?") + " · " + (r.source || "")));
    if (r.image_id) head.appendChild(el("span", "badge mut", r.image_id));
    head.appendChild(el("span", "badge mut", r.live_vlm_call ? T("live VLM 已调用") : T("零 LLM/VLM 外呼")));
    box.appendChild(head);

    if (r.safe_gate && r.safe_gate.triggered) {
      var sg = el("div", "muted small");
      sg.style.marginTop = "6px";
      sg.appendChild(el("b", null, T("safe_gate 拒猜拦截 — 未进入 drawing_to_spec / 建模 / 沙箱，无 spec_v1、无 3D")));
      box.appendChild(sg);
      box.appendChild(listBlock(T("拦截原因："), r.safe_gate.reasons || []));
      if (r.safe_gate.notes) box.appendChild(el("div", "muted small", T("原始说明：{v}", { v: r.safe_gate.notes })));
      if ((r.open_questions || []).length) box.appendChild(listBlock(T("原始 open_questions（逐字）："), r.open_questions));
    }

    if (r.clarification && state.drawing.schema && r.status !== "clarified_ready" && r.status !== "ready") {
      box.appendChild(listBlock(T("open_questions（逐字，共 {n} 条；全部回答后才会构建）：", { n: (r.open_questions || []).length }), r.open_questions || []));
      (state.drawing.schema.controls || []).forEach(function (c) { box.appendChild(drawingControlHtml(c)); });
      var btn = el("button", "primary", T("提交澄清并构建"));
      btn.type = "button";
      btn.style.marginTop = "8px";
      btn.addEventListener("click", onDrawingClarify);
      box.appendChild(btn);
    } else if (r.status === "incomplete" || (r.remaining_count && r.remaining_count > 0)) {
      box.appendChild(listBlock(T("仍缺 {n} 条 open_questions 的回答（ready=false，无 3D）：", { n: r.remaining_count }), r.open_questions || []));
      if (state.drawing.schema) {
        (state.drawing.schema.controls || []).forEach(function (c) { box.appendChild(drawingControlHtml(c)); });
        var btn2 = el("button", "primary", T("提交澄清并构建"));
        btn2.type = "button";
        btn2.style.marginTop = "8px";
        btn2.addEventListener("click", onDrawingClarify);
        box.appendChild(btn2);
      }
    }

    var rows = r.parameters || (r.spec_v2 && r.spec_v2.parameters) || [];
    if (rows.length) {
      var pt = el("table", "checks-table");
      var th = document.createElement("tr");
      ["参数", "值", "来源"].forEach(function (t) { th.appendChild(el("th", null, T(t))); });
      pt.appendChild(th);
      rows.forEach(function (p) {
        var tr = document.createElement("tr");
        tr.appendChild(el("td", null, p.name));
        tr.appendChild(el("td", null, fmtNum(p.value) + " " + (p.unit || "")));
        var prov = p.provenance_label || p.provenance || p.source || "";
        tr.appendChild(el("td", null, prov));
        pt.appendChild(tr);
      });
      box.appendChild(pt);
    }

    if (r.build) {
      var b = r.build;
      var line = el("div", "muted small");
      line.style.marginTop = "6px";
      line.textContent =
        "validate_spec=" + (b.validate_spec_ok ? "PASS" : "FAIL") +
        " · build_pass=" + (b.build_pass ? "PASS" : (b.dry_run ? "dry-run" : "FAIL")) +
        " · gates=" + JSON.stringify(b.gates || {}) +
        (b.bbox_mm ? " · bbox=" + b.bbox_mm.map(fmtNum).join("×") + " mm" : "") +
        (b.volume_mm3 !== null && b.volume_mm3 !== undefined ? " · volume=" + fmtNum(b.volume_mm3) + " mm³" : "") +
        (b.solid_count !== null && b.solid_count !== undefined ? " · solid_count=" + b.solid_count : "");
      box.appendChild(line);
      if (!b.build_pass) {
        box.appendChild(el("div", "muted small build-error", T("build_error: {v}", { v: b.error || "(no error detail)" })));
        var bnotes = r.notes || [];
        if (bnotes.length) box.appendChild(listBlock("notes:", bnotes));
      }
    }
    if (r.stages) {
      var st = el("div", "muted small stages");
      st.style.marginTop = "4px";
      st.textContent = "stages: " + JSON.stringify(r.stages);
      box.appendChild(st);
    }

    if (r.stl_base64) {
      try {
        var info = state.viewer.loadStl(base64ToArrayBuffer(r.stl_base64));
        $("viewport-empty").classList.add("hidden");
        $("viewer-title").textContent = T("3D 预览 — 工程图 {id}{bbox}", { id: r.image_id || "", bbox: r.build && r.build.bbox_mm ? " · bbox " + r.build.bbox_mm.map(fmtNum).join(" × ") + " mm" : "" });
        $("viewport-stats").textContent = T("三角面 {n} · bbox {bbox} mm", { n: info.triangles, bbox: info.bbox.map(fmtNum).join(" × ") });
        if (state.viewer.render) state.viewer.render();
      } catch (e) {
        setDrawingStatus("STL 预览加载失败: {msg}", true, { msg: e.message });
      }
    }
  }

  async function onDrawingExtract(ev) {
    if (ev) ev.preventDefault();
    var fileInput = $("drawing-file");
    var file = fileInput && fileInput.files && fileInput.files[0];
    if (!file) {
      setDrawingStatus("请先选择一张工程图（PNG/JPEG/WebP）", true);
      return;
    }
    var mode = $("drawing-mode").value || "replay";
    var fd = new FormData();
    fd.append("file", file, file.name);
    fd.append("mode", mode);
    if (mode === "mock") {
      var mockText = ($("drawing-mock-prediction").value || "").trim();
      if (!mockText) {
        setDrawingStatus("mock 模式需要粘贴 mock_prediction JSON", true);
        return;
      }
      fd.append("mock_prediction", mockText);
    }
    if (mode === "live") {
      setDrawingStatus("上传中… 适配器={mode}（真联网 · 用本机 / .env 的 GEMINI_API_KEY；未配置 Key 会返回 503）", false, { mode: mode });
    } else {
      setDrawingStatus("上传中… 适配器={mode}（replay/mock 零外呼）", false, { mode: mode });
    }
    try {
      var res = await fetch("/api/v2/drawing/extract", { method: "POST", body: fd });
      var data = await res.json().catch(function () { return null; });
      if (!res.ok) {
        var ecode = data && data.error && data.error.code;
        var em = (data && data.error && data.error.message) || ("HTTP " + res.status);
        if (ecode === "LIVE_VLM_NOT_CONFIGURED") {
          setDrawingStatus("提取失败 [503 LIVE_VLM_NOT_CONFIGURED]：本机未配置视觉 Key（GEMINI_API_KEY），live 识图未发出任何请求；请先在 .env 配置 Key，或改用 replay 回放。", true);
          return;
        }
        if (ecode === "LIVE_VLM_NOT_AUTHORIZED") {
          setDrawingStatus("提取失败 [403 LIVE_VLM_NOT_AUTHORIZED]：live 已被 AIS_ENABLE_LIVE_VLM=0 关闭，未发出任何请求；设为 1 并重启后端后可启用。", true);
          return;
        }
        setDrawingStatus("提取失败{code}: {msg}", true, { code: ecode ? " [" + ecode + "]" : "", msg: em });
        return;
      }
      state.drawing.sessionId = data.session_id;
      state.drawing.mode = data.mode;
      state.drawing.result = data;
      state.drawing.answers = {};
      state.drawing.answered = {};
      state.drawing.schema = data.clarification && data.clarification.schema ? data.clarification.schema : null;
      setDrawingStatus("完成：{status} · image_id={id}", false, { status: data.status || "", id: data.image_id || "" });
      renderDrawingResult();
    } catch (err) {
      setDrawingStatus("提取失败: {msg}", true, { msg: err.message });
    }
  }

  async function onDrawingClarify() {
    if (!state.drawing.sessionId || !state.drawing.schema) return;
    var answers = collectDrawingAnswers();
    state.drawing.answers = answers;
    setDrawingStatus("提交澄清（已回答 {a} / {b} 条）…", false, { a: Object.keys(answers).length, b: (state.drawing.schema.controls || []).length });
    try {
      var res = await fetch("/api/v2/drawing/clarify", jsonPost({
        session_id: state.drawing.sessionId,
        answers: answers,
      }));
      var data = await res.json().catch(function () { return null; });
      if (!res.ok) {
        var em = (data && data.error && data.error.message) || ("HTTP " + res.status);
        setDrawingStatus("澄清失败: {msg}", true, { msg: em });
        return;
      }
      var answered = {};
      (data.answered_control_ids || []).forEach(function (cid) { answered[cid] = true; });
      state.drawing.answered = answered;
      state.drawing.result = data;
      setDrawingStatus("澄清结果：{status} · ready={ready}", false, { status: data.status || "", ready: data.ready ? "true" : "false" });
      renderDrawingResult();
    } catch (err) {
      setDrawingStatus("澄清失败: {msg}", true, { msg: err.message });
    }
  }

  // ------------------------------------------------------------------ render all
  function renderAll() {
    renderVersionList();
    renderClarify();
    renderParamsPanel();
    renderChecks();
    renderRepairLog();
    renderDownloads();
    renderViewerTitle();
    if (!state.view) {
      var sc0 = state.viewer && state.viewer.getSceneInfo ? state.viewer.getSceneInfo() : null;
      if (!sc0 || sc0.partCount === 0 || sc0.kind === "stl") {
        state.viewer.clear();
        $("viewport-empty").classList.remove("hidden");
        $("viewport-empty").textContent = T("选择项目并生成，或点击左侧版本查看 3D 预览");
        $("viewport-stats").textContent = "";
      }
    }
  }

  // ------------------------------------------------------------------ refresh dynamic text after language switch
  function refreshDynamicText() {
    var wf = $("btn-wireframe");
    if (wf) wf.textContent = state.wireframe ? T("实体着色") : T("线框");
    $("viewer-backend").textContent = backendLabel();
    renderHealthPills();
    renderProjectList();
    renderQuickTemplates();
    renderAll();
    if (state.stlStats) $("viewport-stats").textContent = T("三角面 {n} · bbox {bbox} mm", state.stlStats);
    if (state.drawing.result) renderDrawingResult();
    updateVoiceButton();
    renderVoiceStatus();
    renderC1Caps();
    renderLog();
    renderDropHints();
    var panel = $("bottom-log-panel");
    var expanded = !!(panel && panel.classList.contains("expanded"));
    var t2 = $("btn-log-toggle-2");
    if (t2) t2.textContent = expanded ? T("折叠") : T("展开");
    if (state.lastActionRes) renderRunStatus(state.lastActionRes);
    Object.keys(statusMsgs).forEach(function (id) {
      statusRender(id);
    });
    refreshViewerOptions();
    refreshViewerUI();
  }

  // ------------------------------------------------------------------ quick templates (left column)
  function renderQuickTemplates() {
    var host = $("quick-template-list");
    if (!host) return;
    var list = state.quickTemplates || [];
    clear(host);
    if (!list.length) {
      host.appendChild(el("div", "muted small", T("暂无模板")));
      return;
    }
    var en = window.AISI18N && window.AISI18N.getLang() === "en";
    list.slice(0, 10).forEach(function (t) {
      var btn = el("button", "quick-tpl-item");
      btn.type = "button";
      btn.setAttribute("data-tpl-id", t.id);
      btn.appendChild(el("span", "qt-name", (en && t.name_en) ? t.name_en : (t.name || t.id)));
      btn.appendChild(el("span", "qt-id", t.id));
      btn.title = (t.summary || "") + " · " + T("跳转 ⑧ 模板与知识库并查看参数 schema");
      btn.addEventListener("click", function () {
        if (window.AISPanels && typeof window.AISPanels.openTemplate === "function") {
          window.AISPanels.openTemplate(t.id);
        } else {
          var fallback = document.querySelector('#tabbar .tab-btn[data-tab="templates"]');
          if (fallback) fallback.click();
        }
      });
      host.appendChild(btn);
    });
  }

  async function loadQuickTemplates() {
    var host = $("quick-template-list");
    if (!host) return;
    try {
      var doc = await api("/api/v2/templates");
      state.quickTemplates = (doc && doc.templates) || [];
      renderQuickTemplates();
    } catch (err) {
      clear(host);
      host.appendChild(el("div", "muted small", T("模板列表加载失败: {msg}", { msg: err.message })));
    }
  }

  // ------------------------------------------------------------------ voice input (browser Web Speech API)
  function detectSpeech() {
    var Ctor = null;
    var name = "";
    try {
      if (typeof window.SpeechRecognition === "function") {
        Ctor = window.SpeechRecognition;
        name = "SpeechRecognition";
      } else if (typeof window.webkitSpeechRecognition === "function") {
        Ctor = window.webkitSpeechRecognition;
        name = "webkitSpeechRecognition";
      }
    } catch (e) {
      Ctor = null;
    }
    voiceState.ctor = Ctor;
    voiceState.supported = !!Ctor;
    voiceState.ctorName = name;
  }

  function updateVoiceButton() {
    var btn = $("btn-voice");
    if (!btn) return;
    var label = $("voice-btn-label");
    if (!voiceState.supported) {
      btn.disabled = true;
      btn.classList.add("voice-unsupported");
      btn.classList.remove("listening");
      btn.setAttribute("aria-pressed", "false");
      btn.title = T("当前浏览器不支持 Web Speech API（Firefox / 部分 WebView 常见）· 已诚实降级，不会伪造转写");
      if (label) label.textContent = "🎙️ " + T("语音输入（不可用）");
      return;
    }
    btn.disabled = false;
    btn.classList.toggle("listening", !!voiceState.recognizing);
    btn.setAttribute("aria-pressed", voiceState.recognizing ? "true" : "false");
    btn.title = T("浏览器端 Web Speech API 语音输入（可能外发厂商云端，非完全离线）");
    if (label) label.textContent = voiceState.recognizing ? "⏹ " + T("停止语音") : "🎙️ " + T("语音输入");
  }

  function renderVoiceStatus() {
    if (!voiceState.supported) {
      statusSet(
        "voice-status",
        "语音输入不可用：当前浏览器未提供 SpeechRecognition / webkitSpeechRecognition 接口（Firefox / 部分 WebView 常见）。已诚实禁用按钮，不会伪造任何转写文字。",
        false
      );
      return;
    }
    statusSet(
      "voice-status",
      "语音输入可用（{name} · 浏览器端 Web Speech API）：点击开始、再次点击停止；识别文字只追加到输入框，需你确认后才生成。提示：Chromium 系可能将音频发往浏览器厂商云端服务，非完全离线。",
      false,
      { name: voiceState.ctorName }
    );
  }

  function voiceErrorDetail(code) {
    var map = {
      "not-allowed": "麦克风权限被拒绝",
      "service-not-allowed": "浏览器禁止语音识别服务",
      "no-speech": "没有检测到语音",
      "audio-capture": "没有可用麦克风",
      "network": "浏览器语音服务网络不可达（浏览器端识别依赖厂商服务）",
      "aborted": "语音识别已中止",
      "language-not-supported": "当前语言不受支持",
    };
    return T(map[code] || "浏览器返回错误（见错误码）");
  }

  function onVoiceClick() {
    if (!voiceState.supported || !voiceState.ctor) return;
    if (voiceState.recognizing && voiceState.recog) {
      try { voiceState.recog.stop(); } catch (e) { /* noop */ }
      return;
    }
    var rec = null;
    try {
      rec = new voiceState.ctor();
    } catch (e) {
      statusSet("voice-status", "语音识别初始化失败: {msg}；未写入任何文字。", true, { msg: e.message || String(e) });
      logVoiceEvent("start", { status: 0, code: "VOICE_INIT_FAILED" });
      return;
    }
    rec.lang = (window.AISI18N && window.AISI18N.getLang() === "en") ? "en-US" : "zh-CN";
    rec.continuous = false;
    rec.interimResults = false;
    rec.maxAlternatives = 1;
    rec.onresult = function (ev) {
      var text = "";
      try {
        for (var i = ev.resultIndex || 0; i < ev.results.length; i++) {
          var alt = ev.results[i][0];
          if (alt && alt.transcript) text += alt.transcript;
        }
      } catch (e) { text = ""; }
      text = String(text || "").trim();
      if (!text) {
        logVoiceEvent("result", { status: 0, code: "EMPTY_TRANSCRIPT" });
        return;
      }
      var box = $("design-text");
      if (box) {
        box.value = (box.value ? box.value.replace(/\s+$/, "") + " " : "") + text;
        box.dispatchEvent(new Event("input"));
      }
      statusSet("voice-status", "已收到浏览器端转写（{n} 字），已追加到输入框；请核对文字后自行点击「生成」。", false, { n: text.length });
      logVoiceEvent("result", { status: 200, code: null });
    };
    rec.onerror = function (ev) {
      var code = (ev && ev.error) ? String(ev.error) : "unknown";
      voiceState.recognizing = false;
      voiceState.recog = null;
      updateVoiceButton();
      statusSet("voice-status", "语音识别不可用 [{code}]：{detail}。未写入任何文字，也不会伪造转写；可改用文字输入。", true, { code: code, detail: voiceErrorDetail(code) });
      logVoiceEvent("error", { status: 0, code: code });
    };
    rec.onend = function () {
      voiceState.recognizing = false;
      voiceState.recog = null;
      updateVoiceButton();
    };
    voiceState.recog = rec;
    try {
      rec.start();
      voiceState.recognizing = true;
      updateVoiceButton();
      statusSet("voice-status", "正在监听（浏览器端识别，可能外发厂商云端）… 再次点击停止。", false);
      logVoiceEvent("start", { status: 200, code: null });
    } catch (e) {
      voiceState.recognizing = false;
      voiceState.recog = null;
      updateVoiceButton();
      statusSet("voice-status", "语音识别启动失败 [{code}]：{msg}。未写入任何文字。", true, { code: "start_failed", msg: e.message || String(e) });
      logVoiceEvent("error", { status: 0, code: "start_failed" });
    }
  }

  // ------------------------------------------------------------------ C1 multimodal intake (honest probes + uploads)
  function capBadge(ok, labelOk, labelNo) {
    return el("span", "badge " + (ok ? "pass" : "unavail"), ok ? labelOk : labelNo);
  }

  function capGrid(pairs) {
    var box = el("div", "c1-cap-grid");
    pairs.forEach(function (pair) {
      if (pair[1] === undefined || pair[1] === null || pair[1] === "") return;
      box.appendChild(el("span", null, pair[0] + "=" + String(pair[1])));
    });
    return box;
  }

  function renderC1Caps() {
    var host = $("c1-capabilities");
    if (!host) return;
    clear(host);
    var caps = c1State.caps;
    if (!caps) {
      host.appendChild(el("div", "muted small", T("尚未探测，点击上方按钮读取 GET /api/v2/intake/capabilities。")));
      return;
    }
    var pdf = caps.pdf || {};
    var mv = caps.multiview || {};
    var sk = caps.sketch || {};
    var vo = caps.voice || {};

    var pdfCard = el("div", "c1-cap-card");
    var pdfTitle = el("div", "c1-cap-title");
    pdfTitle.appendChild(el("span", null, "PDF"));
    pdfTitle.appendChild(capBadge(!!pdf.available, "available", "unavailable"));
    pdfTitle.appendChild(el("span", "badge mut", "can_render_png=" + (pdf.can_render_png ? "true" : "false")));
    pdfCard.appendChild(pdfTitle);
    pdfCard.appendChild(capGrid([
      ["renderer", pdf.renderer || "null"],
      ["parser", pdf.page_parser || "null"],
      ["text_extractor", pdf.text_extractor || "null"],
      ["reasons", (pdf.reasons || []).join(",") || "[]"],
    ]));
    if ((pdf.notes || []).length) pdfCard.appendChild(el("div", "c1-cap-note", pdf.notes[0]));
    host.appendChild(pdfCard);

    var mvCard = el("div", "c1-cap-card");
    var mvTitle = el("div", "c1-cap-title");
    mvTitle.appendChild(el("span", null, "Multi-view"));
    mvTitle.appendChild(el("span", "badge unavail", String(mv.reconstruction_status || "not_executed")));
    mvTitle.appendChild(el("span", "badge mut", "geometry_generated=" + (mv.geometry_generated ? "true" : "false")));
    mvCard.appendChild(mvTitle);
    mvCard.appendChild(capGrid([
      ["views", (mv.min_views || "?") + "–" + (mv.max_views || "?")],
      ["roles", (mv.roles || []).join(",")],
      ["sharpness", mv.sharpness_available ? ("available:" + (mv.sharpness_backend || "?")) : "unavailable"],
      ["multi_view_vlm_connected", mv.multi_view_vlm_connected ? "true" : "false"],
      ["reasons", (mv.reasons || []).join(",") || "[]"],
    ]));
    if ((mv.notes || []).length) mvCard.appendChild(el("div", "c1-cap-note", mv.notes[0]));
    host.appendChild(mvCard);

    var skCard = el("div", "c1-cap-card");
    var skTitle = el("div", "c1-cap-title");
    skTitle.appendChild(el("span", null, "Sketch"));
    skTitle.appendChild(capBadge(!!sk.available, "available", "unavailable"));
    skTitle.appendChild(el("span", "badge unavail", "dimension_recognition=" + (sk.dimension_recognition ? "true" : "false")));
    skCard.appendChild(skTitle);
    skCard.appendChild(capGrid([
      ["pixel_analysis", sk.pixel_analysis_available ? (sk.pixel_analysis_backend || "available") : "unavailable"],
      ["dimension_recognition_reason", sk.dimension_recognition_reason || "—"],
      ["reasons", (sk.reasons || []).join(",") || "[]"],
    ]));
    if (sk.notice) skCard.appendChild(el("div", "c1-cap-note", sk.notice));
    host.appendChild(skCard);

    var voCard = el("div", "c1-cap-card");
    var voTitle = el("div", "c1-cap-title");
    voTitle.appendChild(el("span", null, "Voice"));
    voTitle.appendChild(el("span", "badge unavail", "backend_connected=" + (vo.backend_connected ? "true" : "false")));
    voTitle.appendChild(el("span", "badge mut", "browser_web_speech_api_eval_only=" + (vo.browser_web_speech_api_eval_only ? "true" : "false")));
    voCard.appendChild(voTitle);
    voCard.appendChild(capGrid([
      ["cloud_speech_api_called", vo.cloud_speech_api_called ? "true" : "false"],
      ["audio_upload_supported", vo.audio_upload_supported ? "true" : "false"],
      ["speech_endpoints_mounted", vo.speech_endpoints_mounted ? "true" : "false"],
      ["local_whisper_ready", vo.local_whisper_ready ? "true" : "false"],
      ["reasons", (vo.reasons || []).join(",") || "[]"],
    ]));
    voCard.appendChild(el("div", "c1-cap-note", T("语音后端未接入（backend_connected=false）；本页的 🎙️ 按钮只调用浏览器原生 Web Speech API，可能外发厂商云端、非完全离线。")));
    host.appendChild(voCard);
  }

  async function loadC1Capabilities() {
    statusSet("c1-probe-status", "探测中…", false);
    try {
      var caps = await api("/api/v2/intake/capabilities");
      c1State.caps = caps;
      statusSet("c1-probe-status", "已读取真实能力契约（{v} · external_calls_made={e}）", false, { v: caps.contract_version || "—", e: caps.external_calls_made ? "true" : "false" });
      renderC1Caps();
    } catch (err) {
      c1State.caps = null;
      statusSet("c1-probe-status", "探测失败: {msg}", true, { msg: err.message });
      renderC1Caps();
    }
  }

  function c1SummaryBox(hostId, lines) {
    var host = $(hostId);
    if (!host) return;
    clear(host);
    lines.forEach(function (it) {
      var row = el("div", "c1-result-row");
      row.appendChild(el("span", "badge " + (it[0] || "mut"), it[1]));
      row.appendChild(el("span", "small", " " + it[2]));
      host.appendChild(row);
    });
  }

  async function onC1Pdf() {
    var input = $("c1-pdf-file");
    var f = input && input.files && input.files[0];
    if (!f) {
      statusSet("c1-pdf-status", "请先选择一个 PDF 文件", true);
      return;
    }
    statusSet("c1-pdf-status", "上传校验中（POST /api/v2/intake/pdf）…", false);
    var fd = new FormData();
    fd.append("file", f, f.name);
    fd.append("include_png", "0");
    try {
      var res = await fetch("/api/v2/intake/pdf", { method: "POST", body: fd });
      var data = await res.json().catch(function () { return null; });
      c1State.pdf = data;
      if (!res.ok) {
        var e = (data && data.error) || {};
        statusSet("c1-pdf-status", "PDF 返回不可用/失败 [{code}] HTTP {status}：{msg}；reasons={reasons}", true, {
          code: e.code || "—",
          status: res.status,
          msg: e.message || "",
          reasons: JSON.stringify(e.reasons || (data && data.reasons) || []),
        });
        c1SummaryBox("c1-pdf-result", [["unavail", "unavailable", T("未生成任何页面图像 / 几何（诚实降级）")]]);
        return;
      }
      statusSet("c1-pdf-status", "完成：status={status} · pages={n}", false, { status: data.status || "—", n: (data.pages_rendered || data.page_metadata || []).length });
      var capPdf = (c1State.caps && c1State.caps.pdf) || {};
      var lines = [
        [
          data.status === "rendered" ? "pass" : "warn",
          String(data.status || "—"),
          T("page_count={n} · renderer={r}", { n: data.page_count || (data.page_metadata || []).length, r: data.renderer || capPdf.renderer || "—" }),
        ],
      ];
      if (data.text && data.text.total_chars !== undefined) lines.push(["mut", "text", T("text.total_chars={n}（仅内存抽取，不落盘）", { n: data.text.total_chars })]);
      lines.push(["unavail", "not_executed", T("未做 OCR、未接 VLM、未生成 3D 几何")]);
      c1SummaryBox("c1-pdf-result", lines);
    } catch (err) {
      statusSet("c1-pdf-status", "PDF 上传失败: {msg}", true, { msg: err.message });
    }
  }

  async function onC1Multiview() {
    var input = $("c1-mv-files");
    var files = input && input.files ? Array.prototype.slice.call(input.files) : [];
    if (files.length < 2) {
      statusSet("c1-mv-status", "多视图需要 2–6 张图片（当前 {n} 张）", true, { n: files.length });
      return;
    }
    if (files.length > 6) {
      statusSet("c1-mv-status", "多视图最多 6 张（当前 {n} 张）", true, { n: files.length });
      return;
    }
    statusSet("c1-mv-status", "上传校验中（POST /api/v2/intake/multiview）…", false);
    var fd = new FormData();
    files.forEach(function (f) { fd.append("files", f, f.name); });
    try {
      var res = await fetch("/api/v2/intake/multiview", { method: "POST", body: fd });
      var data = await res.json().catch(function () { return null; });
      c1State.mv = data;
      if (!res.ok) {
        var e = (data && data.error) || {};
        statusSet("c1-mv-status", "多视图校验失败 [{code}] HTTP {status}：{msg}", true, { code: e.code || "—", status: res.status, msg: e.message || "" });
        return;
      }
      statusSet("c1-mv-status", "完成：view_count={n} · reconstruction_status={s}", false, { n: data.view_count || files.length, s: data.reconstruction_status || "not_executed" });
      var lines = [
        ["unavail", String(data.reconstruction_status || "not_executed"), T("未接入多视图 VLM 重建，不生成 3D 几何")],
        ["mut", "view_count=" + (data.view_count || files.length), T("roles_present={r}", { r: (data.roles_present || []).join(",") || "—" })],
        ["mut", "hard_checks_passed=" + (data.hard_checks_passed ? "true" : "false"), T("all_checks_passed={a} · has_warnings={w}", { a: data.all_checks_passed ? "true" : "false", w: data.has_warnings ? "true" : "false" })],
        ["mut", "geometry_generated=" + (data.geometry_generated ? "true" : "false"), T("multi_view_vlm_connected={c}", { c: data.multi_view_vlm_connected ? "true" : "false" })],
      ];
      (data.warnings || []).slice(0, 4).forEach(function (w) {
        lines.push(["warn", String(w.code || "warning"), String(w.message || w.view || "")]);
      });
      c1SummaryBox("c1-mv-result", lines);
    } catch (err) {
      statusSet("c1-mv-status", "多视图上传失败: {msg}", true, { msg: err.message });
    }
  }

  async function onC1Sketch() {
    var input = $("c1-sketch-file");
    var f = input && input.files && input.files[0];
    if (!f) {
      statusSet("c1-sketch-status", "请先选择一张草图图片（PNG/JPEG/WebP）", true);
      return;
    }
    statusSet("c1-sketch-status", "预检中（POST /api/v2/intake/sketch）…", false);
    var fd = new FormData();
    fd.append("file", f, f.name);
    try {
      var res = await fetch("/api/v2/intake/sketch", { method: "POST", body: fd });
      var data = await res.json().catch(function () { return null; });
      c1State.sketch = data;
      if (!res.ok) {
        var e = (data && data.error) || {};
        statusSet("c1-sketch-status", "草图预检失败 [{code}] HTTP {status}：{msg}", true, { code: e.code || "—", status: res.status, msg: e.message || "" });
        return;
      }
      var dr = data.dimension_recognition || {};
      var q = data.quality || {};
      statusSet("c1-sketch-status", "完成：status={s} · dimension_recognition.executed={e}", false, { s: data.status || "—", e: dr.executed ? "true" : "false" });
      var lines = [
        ["unavail", "dimension_recognition.executed=" + (dr.executed ? "true" : "false"), T("不识别任何尺寸（{r}）", { r: dr.reason || "hand_drawn_dimension_recognition_not_implemented" })],
        ["mut", "status=" + (data.status || "—"), T("quality.verdict={v} · backend={b}", { v: q.verdict || "—", b: q.backend || "—" })],
        ["mut", "geometry_generated=" + (data.geometry_generated ? "true" : "false"), T("vlm_connected={c}", { c: data.vlm_connected ? "true" : "false" })],
      ];
      (data.warnings || []).slice(0, 4).forEach(function (w) {
        lines.push(["warn", String(w.code || "warning"), String(w.message || "")]);
      });
      var notice = (data.clarification && data.clarification.notice) || data.notice;
      if (notice) lines.push(["warn", "notice", String(notice)]);
      c1SummaryBox("c1-sketch-result", lines);
    } catch (err) {
      statusSet("c1-sketch-status", "草图上传失败: {msg}", true, { msg: err.message });
    }
  }

  // ------------------------------------------------------------------ events
  function bindEvents() {
    $("new-project-form").addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var title = $("new-project-title").value.trim();
      if (!title) return;
      try {
        var created = await api("/api/projects", jsonPost({ title: title }));
        $("new-project-title").value = "";
        await refreshProjects();
        await selectProject(created.project.project_id);
      } catch (err) {
        setRunStatus("新建项目失败: {msg}", true, { msg: err.message });
      }
    });
    var drawingForm = $("drawing-form");
    if (drawingForm) drawingForm.addEventListener("submit", onDrawingExtract);
    var drawingFile = $("drawing-file");
    if (drawingFile) drawingFile.addEventListener("change", onDrawingFilePicked);
    var drawingMode = $("drawing-mode");
    if (drawingMode) {
      drawingMode.addEventListener("change", function () {
        var mockBox = $("drawing-mock-prediction");
        if (mockBox) mockBox.classList.toggle("hidden", drawingMode.value !== "mock");
      });
    }
    $("btn-generate").addEventListener("click", onGenerate);
    $("btn-confirm").addEventListener("click", onConfirm);
    $("btn-apply-params").addEventListener("click", onApplyParams);
    $("btn-reset-params").addEventListener("click", onResetParams);
    $("btn-reset-view").addEventListener("click", function () {
      state.viewer.resetView();
    });
    $("btn-wireframe").addEventListener("click", function () {
      state.wireframe = !state.wireframe;
      state.viewer.setWireframe(state.wireframe);
      $("btn-wireframe").classList.toggle("active", state.wireframe);
      $("btn-wireframe").textContent = state.wireframe ? T("实体着色") : T("线框");
    });

    // language switch: i18n.js applies static text, this re-renders dynamic text
    document.addEventListener("ais:langchange", refreshDynamicText);

    // workspace dock + quick nav chips reuse the real tab buttons (single switchTab source of truth)
    var jumpers = document.querySelectorAll("[data-jump-tab]");
    for (var j = 0; j < jumpers.length; j++) {
      (function (jumpBtn) {
        jumpBtn.addEventListener("click", function () {
          var name = jumpBtn.getAttribute("data-jump-tab");
          var real = document.querySelector('#tabbar .tab-btn[data-tab="' + name + '"]');
          if (real) real.click();
        });
      })(jumpers[j]);
    }

    // bottom live log panel: expand / collapse / clear
    function toggleLog() {
      var panel = $("bottom-log-panel");
      setLogExpanded(!(panel && panel.classList.contains("expanded")));
    }
    var logToggle = $("btn-log-toggle");
    if (logToggle) logToggle.addEventListener("click", toggleLog);
    var logToggle2 = $("btn-log-toggle-2");
    if (logToggle2) logToggle2.addEventListener("click", toggleLog);
    var logClear = $("btn-log-clear");
    if (logClear) logClear.addEventListener("click", function () {
      LOG.entries = [];
      renderLog();
    });

    // voice input button (browser Web Speech API, zero backend voice API)
    var voiceBtn = $("btn-voice");
    if (voiceBtn) voiceBtn.addEventListener("click", onVoiceClick);

    // C1 multimodal intake (capabilities + uploads; honest not_executed / unavailable boundaries)
    var probeBtn = $("c1-probe-btn");
    if (probeBtn) probeBtn.addEventListener("click", loadC1Capabilities);
    var pdfBtn = $("c1-pdf-run");
    if (pdfBtn) pdfBtn.addEventListener("click", onC1Pdf);
    var mvBtn = $("c1-mv-run");
    if (mvBtn) mvBtn.addEventListener("click", onC1Multiview);
    var skBtn = $("c1-sketch-run");
    if (skBtn) skBtn.addEventListener("click", onC1Sketch);
  }

  async function init() {
    try {
      state.viewer = new window.AISViewer($("viewport"));
      state.viewer.onChange = function () { refreshViewerUI(); };
    } catch (err) {
      $("viewport-empty").textContent = T("3D 预览初始化失败: {msg}", { msg: err.message });
      state.viewer = { loadStl: function () { throw err; }, clear: function () {}, setWireframe: function () {}, resetView: function () {}, render: function () {}, backend: { name: "none" } };
    }
    $("viewer-backend").textContent = backendLabel();
    bindEvents();
    bindHomeHub();
    bindWorkspaceDnd();
    if (viewerReady()) bindViewerControls();
    detectSpeech();
    updateVoiceButton();
    renderVoiceStatus();
    renderLog();
    setLogExpanded(false);
    renderC1Caps();
    await loadHealth();
    await refreshProjects();
    renderAll();
    if (viewerReady() && !state.view)
      try { state.viewer.loadDemoAssembly(); } catch (err) { /* keep empty viewer */ }
    refreshViewerOptions();
    refreshViewerUI();
    if (state.viewer) state.viewer.render();
    window.__AIS_VIEWER__ = state.viewer;
    window.__AIS_VIEWER_READY__ = true;
    loadQuickTemplates();
    loadC1Capabilities();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
