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
