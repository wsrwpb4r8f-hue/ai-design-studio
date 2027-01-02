/* AI Design Studio — 前端工作台逻辑（零构建、零依赖、纯 DOM）
 *
 * 三栏深色 CAD 工作台：
 *   左栏：项目列表 / 版本历史（回退查看）/ STEP·STL 下载
 *   中栏：原生离线 WebGL STL 3D 预览（viewer.js）
 *   右栏：文字设计输入、追问确认区、PartSpec 动态参数面板（0-LLM 改参）、C1–C5 自检表、repair_log 折叠面板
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
    busy: false,
    drawing: { sessionId: null, mode: null, result: null, schema: null, answers: {}, answered: {} },
  };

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
  async function loadHealth() {
    try {
      var h = await api("/api/health");
      state.health = h;
      $("health-engine").textContent =
        "引擎 " + h.engine.name + " " + (h.engine.available ? h.engine.build123d : "不可用");
      var llm = h.llm || {};
      $("health-llm").textContent =
        "LLM " + llm.mode + " · " + (llm.model || "未设模型") + " · Key " + (llm.key_configured ? "已配置" : "未配置");
      $("health-sandbox").textContent = "沙箱 " + ((h.sandbox && h.sandbox.sandbox_mode) || "—");
      $("health-engine").title = JSON.stringify(h.engine);
      $("health-llm").title = JSON.stringify(llm) + "（不显示 Key）";
      $("health-sandbox").title = JSON.stringify(h.sandbox);
    } catch (err) {
      $("health-llm").textContent = "健康检查失败: " + err.message;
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
      setRunStatus("读取项目列表失败: " + err.message, true);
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
    return el("span", "badge " + m[0], m[1]);
  }

  function renderProjectList() {
    var list = $("project-list");
    clear(list);
    if (!state.projects.length) {
      list.appendChild(el("li", "empty", "还没有项目 —— 在上方新建一个"));
      return;
    }
    state.projects.forEach(function (p) {
      var li = el("li", "project-item" + (p.project_id === state.projectId ? " active" : ""));
      var top = el("div", "row between");
      top.appendChild(el("span", "project-title", p.title || p.project_id));
      top.appendChild(stateBadge(p.state));
      li.appendChild(top);
      var sub = el("div", "muted small");
      sub.textContent = p.project_id + " · 当前 v" + (p.current_version || 0) + " · " + fmtTime(p.updated_at || p.created_at);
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
      setRunStatus("读取版本失败: " + err.message, true);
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
    $("version-current-label").textContent = cur ? "当前可用 v" + cur : "";
    if (!versions.length) {
      list.appendChild(el("li", "empty", "尚无版本 —— 生成后出现"));
      return;
    }
    var sorted = versions.slice().sort(function (a, b) { return b.version - a.version; });
    sorted.forEach(function (m) {
      var li = el("li", "version-item" + (m.version === state.version ? " active" : ""));
      var top = el("div", "row between");
      var left = el("div", "row gap6");
      left.appendChild(el("span", "version-no", "v" + m.version));
      if (m.version === cur) left.appendChild(el("span", "badge pass", "当前"));
      top.appendChild(left);
      var st = m.status || "unknown";
      var b = st === "preview_ready" ? el("span", "badge pass", "已通过") : st === "needs_human" ? el("span", "badge fail", "需人工") : st === "failed" ? el("span", "badge fail", "失败") : el("span", "badge mut", st);
      top.appendChild(b);
      li.appendChild(top);
      var parts = [];
      if (m.outcome === "first_pass") parts.push("一次通过 first_pass");
      else if (m.outcome === "post_repair") parts.push("修复后通过 post_repair");
      else if (m.outcome === "param_edit") parts.push("0-LLM 改参");
      else if (m.outcome === "needs_human") parts.push("NEEDS_HUMAN");
      else if (m.outcome === "repairing") parts.push("失败→修复");
      if (m.repair_round) parts.push("R" + m.repair_round);
      if (m.gate_fail_ids && m.gate_fail_ids.length) parts.push("失败项 " + m.gate_fail_ids.join(","));
      if (m.edits_applied) parts.push("改参 " + JSON.stringify(m.edits_applied));
      li.appendChild(el("div", "muted small", parts.join(" · ")));
      li.title = "点击查看 v" + m.version + "（只读回退查看）";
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
      card.appendChild(el("div", "clarify-q", q.question || "请确认参数"));
      var meta = el("div", "muted small");
      meta.textContent = "参数 " + (q.parameter || q.id || "—") + " · 问题 " + (q.id || "Q" + (idx + 1));
      card.appendChild(meta);
      var row = el("div", "row gap6");
      var input = el("input", "num-input");
      input.type = "number";
      input.step = "any";
      if (q.suggested_value !== undefined && q.suggested_value !== null) input.value = q.suggested_value;
      input.dataset.param = q.parameter || q.id || ("q" + idx);
      input.placeholder = "输入数值";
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
        setRunStatus("确认值必须是数字: " + raw, true);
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
      setRunStatus("确认失败: " + err.message + (err.code ? " (" + err.code + ")" : ""), true);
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
      setRunStatus("生成失败: " + err.message + (err.code ? " (" + err.code + ")" : ""), true);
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
    var bits = ["状态 " + res.state];
    if (res.outcome === "first_pass") bits.push("一次通过 first_pass");
    else if (res.outcome === "post_repair") bits.push("修复后通过 post_repair");
    else if (res.outcome === "needs_human") bits.push("NEEDS_HUMAN");
    else if (res.outcome === "param_edit") bits.push("0-LLM 改参");
    else if (res.outcome === "clarifying") bits.push("追问中");
    else if (res.outcome === "spec_invalid") bits.push("规格校验失败");
    if (res.version) bits.push("v" + res.version);
    bits.push("修复 " + (res.repair_rounds || 0) + " 轮");
    bits.push("LLM " + (res.llm_calls || 0) + " 次");
    bits.push("JSON修复 " + (res.json_repair_attempts || 0));
    if (res.error_code) bits.push("错误码 " + res.error_code);
    if (res.error_message) bits.push(res.error_message);
    setRunStatus(bits.join(" · "), ["NEEDS_HUMAN", "SPEC_INVALID"].indexOf(res.state) >= 0 || !!res.error_code);
  }

  function setRunStatus(text, isError) {
    var node = $("run-status");
    node.textContent = text || "";
    node.className = "status-line" + (isError ? " error" : "");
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
    $("params-source").textContent = spec && cur ? "(当前可用版本 v" + cur + " · 共 " + (spec.parameters || []).length + " 项)" : "";
    if (!spec || !Array.isArray(spec.parameters) || !spec.parameters.length) {
      list.appendChild(el("div", "muted small", "尚无 PartSpec"));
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
      if (!p.confirmed) badges.appendChild(el("span", "badge warn", "未确认"));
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
      foot.textContent = "name=" + p.name + " · 范围 " + fmtNum(p.min) + " – " + fmtNum(p.max) + " " + (p.unit || "mm");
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
        $("params-status").textContent = n ? "待应用 " + n + " 项改参（0-LLM）" : "";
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
    $("params-status").textContent = "0-LLM 重算中：写回 PartSpec → 语义校验 → 沙箱 → C1–C5 …";
    try {
      var res = await api(
        "/api/projects/" + encodeURIComponent(state.projectId) + "/params",
        jsonPost({ edits: edits })
      );
      state.pendingEdits = {};
      state.version = res.version || state.version;
      renderRunStatus(res);
      await loadProject(res.version || null);
      $("params-status").textContent = "已生成 v" + (res.version || "?") + "（0 次 LLM 调用）";
    } catch (err) {
      var extra = err.data && err.data.detail && err.data.detail.error_codes ? " [" + err.data.detail.error_codes.join(", ") + "]" : "";
      $("params-status").textContent = "改参被拒绝: " + err.message + extra + (err.code ? " (" + err.code + ")" : "");
      $("params-status").className = "status-line error";
    } finally {
      setBusy(false);
      $("btn-apply-params").disabled = Object.keys(state.pendingEdits).length === 0;
    }
  }

  function onResetParams() {
    state.pendingEdits = {};
    $("params-status").textContent = "";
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
      box.appendChild(el("div", "muted small", "该版本没有自检结果（生成/改参后出现）"));
      return;
    }
    var table = el("table", "checks");
    var thead = el("thead");
    var hr = el("tr");
    ["项", "标题", "结果", "期望", "实测", "容差", "方法"].forEach(function (h) {
      hr.appendChild(el("th", "", h));
    });
    thead.appendChild(hr);
    table.appendChild(thead);
    var tbody = el("tbody");
    checks.forEach(function (c) {
      var tr = el("tr", "check-row " + (c.status || ""));
      tr.appendChild(el("td", "check-id", c.id));
      var tdTitle = el("td", "check-title");
      tdTitle.appendChild(el("div", "", c.title || ""));
      var sev = el("span", "badge " + (c.severity === "gate" ? "gate" : "warning"), c.severity === "gate" ? "硬门禁 gate" : "仅告警 warning");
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
        el("div", "muted small note", "说明：C5-approx 为射线采样近似最小壁厚（approximate: true），只报 warning，不作合格门、不触发修复。")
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
    $("repair-count").textContent = doc ? "round=" + doc.round + " · " + rounds.length + " 轮" : "";
    if (!doc) {
      box.appendChild(el("div", "muted small", "该版本没有 repair_log.json"));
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
      box.appendChild(el("div", "muted small", "没有修复轮次（首轮即通过 / 或 0-LLM 改参）。"));
    }
    rounds.forEach(function (rec) {
      var card = el("details", "repair-round");
      if (rec.round === doc.round) card.open = true;
      var sum = el("summary");
      var ids = (rec.failed || []).map(function (f) { return f.id; }).join(",") || "—";
      sum.textContent = "第 " + rec.round + " 轮 · 失败项 " + ids + " · " + (rec.error_code || "—") + " · passed_after=" + rec.passed_after;
      card.appendChild(sum);
      var body = el("div", "repair-body");
      if (rec.failure_reason) body.appendChild(el("div", "small", "失败原因：" + rec.failure_reason));
      var failedUl = el("ul", "failed-list");
      (rec.failed || []).forEach(function (f) {
        var li = el("li", "small");
        li.textContent = f.id + " " + (f.title || "") + " — 期望 " + fmtVal(f.expected) + " / 实测 " + fmtVal(f.actual) + (f.message ? " · " + f.message : "");
        failedUl.appendChild(li);
      });
      if (failedUl.childNodes.length) body.appendChild(failedUl);
      if (rec.fix_summary) body.appendChild(el("div", "small", "修复说明：" + rec.fix_summary));
      body.appendChild(el("div", "mono small", "script sha256: " + shortSha(rec.script_sha256_before) + " → " + shortSha(rec.script_sha256_after)));
      body.appendChild(el("div", "mono small", "测量 before: " + measurementSummary(rec.measurement_before)));
      body.appendChild(el("div", "mono small", "测量 after : " + measurementSummary(rec.measurement_after)));
      if (rec.traceback_excerpt) {
        var pre = el("pre", "traceback", rec.traceback_excerpt);
        body.appendChild(pre);
      }
      card.appendChild(body);
      box.appendChild(card);
    });
    var raw = el("details", "raw-json");
    raw.appendChild(el("summary", "muted small", "查看 repair_log.json 原始 JSON"));
    raw.appendChild(el("pre", "json-pre", JSON.stringify(doc, null, 2)));
    box.appendChild(raw);
  }

  // ------------------------------------------------------------------ downloads
  function renderDownloads() {
    var box = $("download-links");
    clear(box);
    if (!state.projectId || !state.version) {
      box.appendChild(el("span", "muted small", "尚无版本"));
      return;
    }
    var pid = encodeURIComponent(state.projectId);
    var v = state.version;
    var base = "/api/projects/" + pid + "/versions/" + v + "/artifacts/";
    [
      ["step", "下载 STEP"],
      ["stl", "下载 STL"],
    ].forEach(function (pair) {
      var a = el("a", "dl-btn", pair[1]);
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
    note.textContent = "v" + v + " 产物（白名单下载；路径穿越会被 400/404 拒绝）";
    box.appendChild(note);
  }

  // ------------------------------------------------------------------ 3D viewer
  function renderViewerTitle() {
    var view = state.view;
    var title = $("viewer-title");
    if (!view) {
      title.textContent = "3D 预览 — 未加载";
      return;
    }
    var meta = view.meta || {};
    var bits = ["v" + view.version];
    if (meta.outcome) bits.push(meta.outcome);
    if (view.measure && view.measure.bbox_size) bits.push("bbox " + view.measure.bbox_size.map(fmtNum).join(" × ") + " mm");
    if (view.measure && typeof view.measure.volume === "number") bits.push("体积 " + fmtNum(view.measure.volume) + " mm³");
    title.textContent = "3D 预览 — " + bits.join(" · ");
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
        empty.classList.remove("hidden");
        empty.textContent = "v" + v + " 没有 STL 产物（构建失败的版本只保留脚本与检查记录）";
        stats.textContent = "";
        return;
      }
      var buf = await res.arrayBuffer();
      var info = state.viewer.loadStl(buf);
      empty.classList.add("hidden");
      stats.textContent =
        "三角面 " + info.triangles + " · bbox " + info.bbox.map(fmtNum).join(" × ") + " mm";
    } catch (err) {
      state.viewer.clear();
      empty.classList.remove("hidden");
      empty.textContent = "STL 预览加载失败: " + err.message;
      stats.textContent = "";
    }
  }

  function backendLabel() {
    var b = state.viewer && state.viewer.backend ? state.viewer.backend.name : "none";
    if (b === "webgl") return "渲染器 原生 WebGL · 离线（无 CDN）";
    if (b === "canvas2d") return "渲染器 Canvas 2D 兜底 · 离线";
    if (b === "three-vendored") return "渲染器 three.js（本地 vendored）";
    return "渲染器 " + b;
  }

  // ------------------------------------------------------------------ drawing intake (工程图 -> 3D)
  function base64ToArrayBuffer(b64) {
    var bin = atob(b64);
    var len = bin.length;
    var bytes = new Uint8Array(len);
    for (var i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
    return bytes.buffer;
  }

  function setDrawingStatus(text, isErr) {
    var node = $("drawing-status");
    if (!node) return;
    node.textContent = text || "";
    node.classList.toggle("err", !!isErr);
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
    return el("span", "badge " + m[0], m[1]);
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
    head.appendChild(el("span", "badge mut", r.live_vlm_call ? "live VLM 已调用" : "零 LLM/VLM 外呼"));
    box.appendChild(head);

    if (r.safe_gate && r.safe_gate.triggered) {
      var sg = el("div", "muted small");
      sg.style.marginTop = "6px";
      sg.appendChild(el("b", null, "safe_gate 拒猜拦截 — 未进入 drawing_to_spec / 建模 / 沙箱，无 spec_v1、无 3D"));
      box.appendChild(sg);
      box.appendChild(listBlock("拦截原因：", r.safe_gate.reasons || []));
      if (r.safe_gate.notes) box.appendChild(el("div", "muted small", "原始说明：" + r.safe_gate.notes));
      if ((r.open_questions || []).length) box.appendChild(listBlock("原始 open_questions（逐字）：", r.open_questions));
    }

    if (r.clarification && state.drawing.schema && r.status !== "clarified_ready" && r.status !== "ready") {
      box.appendChild(listBlock("open_questions（逐字，共 " + (r.open_questions || []).length + " 条；全部回答后才会构建）：", r.open_questions || []));
      (state.drawing.schema.controls || []).forEach(function (c) { box.appendChild(drawingControlHtml(c)); });
      var btn = el("button", "primary", "提交澄清并构建");
      btn.type = "button";
      btn.style.marginTop = "8px";
      btn.addEventListener("click", onDrawingClarify);
      box.appendChild(btn);
    } else if (r.status === "incomplete" || (r.remaining_count && r.remaining_count > 0)) {
      box.appendChild(listBlock("仍缺 " + r.remaining_count + " 条 open_questions 的回答（ready=false，无 3D）：", r.open_questions || []));
      if (state.drawing.schema) {
        (state.drawing.schema.controls || []).forEach(function (c) { box.appendChild(drawingControlHtml(c)); });
        var btn2 = el("button", "primary", "提交澄清并构建");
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
      ["参数", "值", "来源"].forEach(function (t) { th.appendChild(el("th", null, t)); });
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
        box.appendChild(el("div", "muted small build-error", "build_error: " + (b.error || "(no error detail)")));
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
        $("viewer-title").textContent = "3D 预览 — 工程图 " + (r.image_id || "") + (r.build && r.build.bbox_mm ? " · bbox " + r.build.bbox_mm.map(fmtNum).join(" × ") + " mm" : "");
        $("viewport-stats").textContent = "三角面 " + info.triangles + " · bbox " + info.bbox.map(fmtNum).join(" × ") + " mm";
        if (state.viewer.render) state.viewer.render();
      } catch (e) {
        setDrawingStatus("STL 预览加载失败: " + e.message, true);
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
    setDrawingStatus("上传中… 适配器=" + mode + (mode === "live" ? "（真联网 · 用本机 / .env 的 GEMINI_API_KEY；未配置 Key 会返回 503）" : "（replay/mock 零外呼）"), false);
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
        setDrawingStatus("提取失败" + (ecode ? " [" + ecode + "]" : "") + ": " + em, true);
        return;
      }
      state.drawing.sessionId = data.session_id;
      state.drawing.mode = data.mode;
      state.drawing.result = data;
      state.drawing.answers = {};
      state.drawing.answered = {};
      state.drawing.schema = data.clarification && data.clarification.schema ? data.clarification.schema : null;
      setDrawingStatus("完成：" + (data.status || "") + " · image_id=" + (data.image_id || ""), false);
      renderDrawingResult();
    } catch (err) {
      setDrawingStatus("提取失败: " + err.message, true);
    }
  }

  async function onDrawingClarify() {
    if (!state.drawing.sessionId || !state.drawing.schema) return;
    var answers = collectDrawingAnswers();
    state.drawing.answers = answers;
    setDrawingStatus("提交澄清（已回答 " + Object.keys(answers).length + " / " + (state.drawing.schema.controls || []).length + " 条）…", false);
    try {
      var res = await fetch("/api/v2/drawing/clarify", jsonPost({
        session_id: state.drawing.sessionId,
        answers: answers,
      }));
      var data = await res.json().catch(function () { return null; });
      if (!res.ok) {
        var em = (data && data.error && data.error.message) || ("HTTP " + res.status);
        setDrawingStatus("澄清失败: " + em, true);
        return;
      }
      var answered = {};
      (data.answered_control_ids || []).forEach(function (cid) { answered[cid] = true; });
      state.drawing.answered = answered;
      state.drawing.result = data;
      setDrawingStatus("澄清结果：" + (data.status || "") + " · ready=" + (data.ready ? "true" : "false"), false);
      renderDrawingResult();
    } catch (err) {
      setDrawingStatus("澄清失败: " + err.message, true);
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
      state.viewer.clear();
      $("viewport-empty").classList.remove("hidden");
      $("viewport-empty").textContent = "选择项目并生成，或点击左侧版本查看 3D 预览";
      $("viewport-stats").textContent = "";
    }
  }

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
        setRunStatus("新建项目失败: " + err.message, true);
      }
    });
    var drawingForm = $("drawing-form");
    if (drawingForm) drawingForm.addEventListener("submit", onDrawingExtract);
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
      $("btn-wireframe").textContent = state.wireframe ? "实体着色" : "线框";
    });
  }

  async function init() {
    try {
      state.viewer = new window.AISViewer($("viewport"));
    } catch (err) {
      $("viewport-empty").textContent = "3D 预览初始化失败: " + err.message;
      state.viewer = { loadStl: function () { throw err; }, clear: function () {}, setWireframe: function () {}, resetView: function () {}, render: function () {}, backend: { name: "none" } };
    }
    $("viewer-backend").textContent = backendLabel();
    bindEvents();
    await loadHealth();
    await refreshProjects();
    renderAll();
    if (state.viewer) state.viewer.render();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
