/* AI Design Studio — Phase 2 / Phase 3 / Phase 4 可切换面板（零依赖、纯 DOM、零外部 CDN）
 *
 * 在原有三栏建模工作台（app.js）之上挂载 6 个已验收后端面板：
 *   ② 工程顾问      GET  /api/v2/engineering/materials · POST /api/v2/engineering/analyze
 *   ③ 多方案对比     GET  /api/v2/variants/families     · POST /api/v2/variants/compare
 *   ④ 装配干涉检查   POST /api/v2/assembly/interference
 *   ⑤ 二维工程图SVG  POST /api/v2/drawing/svg
 *   ⑥ BOM 物料清单   POST /api/v2/assembly/bom（JSON + CSV UTF-8 BOM 下载）
 *   ⑦ CAD 桥接       GET  /api/v2/bridge/status · POST /api/v2/bridge/plan ·
 *                    POST /api/v2/bridge/export-bundle（dry-run 脚本包 .zip 下载）
 *
 * ⑦ CAD 桥接诚实口径（绝不暗示本机 SolidWorks / AutoCAD 可用）：
 *   - 顶部常驻红色横幅「未连接本机 CAD（仅 dry-run 计划与脚本导出）」；
 *   - 每张目标卡片显式显示 available=false 与「不可用 / 未连接」徽章 + reasons[]；
 *   - 执行按钮永远禁用（BRIDGE_DISABLED 默认关闭），从不伪造成功、不显示绿灯。
 *
 * 透明口径：
 *   - advisor 未实现项（fea_stress / interference_check / cost_estimate）诚实显示
 *     unavailable，数值列写「—（不编 0）」，绝不给假数字；
 *   - 多方案对比显式显示权重覆盖率（如 8/11）、excluded unavailable 项与 honesty_note，
 *     并提示「加强筋方案总分略低 ≠ 带筋更差」（不含 FEA 刚度/强度结论）；
 *   - 干涉检查显式显示 contact 容差 CONTACT_TOLERANCE_MM = 0.05 mm，min_clearance_mm
 *     显示原始真值（+40.03 mm 时 0.03 mm，绝不钳成 0）；
 *   - BOM 显式说明 total_mass_range_known_g 为包络极值（非统计置信区间），
 *     incomplete_items_count 行缺数据留空不编 0 g。
 */
(function () {
  "use strict";

  var P = {
    tab: "workbench",
    materialsDoc: null,
    familiesDoc: null,
    projects: [],
    versionsByProject: {},
    ready: false,
    itf: { rows: [], result: null, busy: false },
    bom: { rows: [], result: null, busy: false },
    adv: { result: null, busy: false },
    cmp: { result: null, busy: false },
    drw: { result: null, busy: false },
    bridge: { status: null, plan: null, planKey: "", busy: false },
    tpl: { doc: null, detail: null, selected: "", kb: null, kbCat: "", busy: false },
    est: { cost: null, fea: null, stress: null, matrix: null, busy: false },
    tol: { rows: [], fits: null, stack: null, busy: false },
    rend: { status: null, plan: null, planBody: null, busy: false },
  };

  function $(id) {
    return document.getElementById(id);
  }

  function mk(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function wipe(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function fmtNum(v) {
    if (typeof v !== "number" || !isFinite(v)) {
      return v === undefined || v === null ? "—" : String(v);
    }
    if (v === 0) return "0";
    if (Math.abs(v - Math.round(v)) < 1e-9) return String(Math.round(v));
    return String(Math.round(v * 1000) / 1000);
  }

  // 原始真值：保留到 1e-6，只去尾部多余的 0，不做钳制（0.03 永远显示 0.03）
  function fmtFine(v) {
    if (typeof v !== "number" || !isFinite(v)) {
      return v === undefined || v === null ? "—" : String(v);
    }
    if (v === 0) return "0";
    return String(Math.round(v * 1e6) / 1e6);
  }

  function fmtVec(v, digits) {
    if (!Array.isArray(v)) return v === undefined || v === null ? "—" : String(v);
    return "[" + v.map(function (x) {
      return typeof x === "number" ? (digits === undefined ? fmtNum(x) : fmtNum(x)) : String(x);
    }).join(", ") + "]";
  }

  function fmtRange(r) {
    if (!Array.isArray(r) || r.length < 2) return "—";
    return fmtNum(r[0]) + " – " + fmtNum(r[1]);
  }

  function shortPath(p) {
    if (!p) return "—";
    var s = String(p);
    return s.length > 46 ? "…" + s.slice(s.length - 45) : s;
  }

  function badge(status) {
    var map = {
      pass: ["pass", "pass"],
      warn: ["warn", "warn"],
      info: ["info", "info"],
      unavailable: ["unavail", "unavailable · 未实现"],
      interference: ["fail", "interference · 穿透干涉"],
      contact: ["contact", "contact · 贴合/容差内"],
      clear: ["pass", "clear · 间隙安全"],
      passed: ["pass", "passed"],
      failed: ["fail", "failed"],
      ok: ["pass", "ok"],
      incomplete: ["warn", "incomplete · 缺数据"],
      complete: ["pass", "complete"],
    };
    var m = map[status] || ["mut", status || "—"];
    return mk("span", "badge " + m[0], m[1]);
  }

  async function callJson(path, opts) {
    var res = await fetch(path, opts);
    var data = null;
    try {
      data = await res.json();
    } catch (e) {
      data = null;
    }
    if (!res.ok) {
      var d = (data && data.error) || {};
      if (!d.message && data && data.detail && typeof data.detail === "object") d = data.detail;
      var msg = d.message || (typeof data === "string" ? data : "") || res.statusText || ("HTTP " + res.status);
      var err = new Error(msg);
      err.code = d.code || null;
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function postEnts(body) {
    return {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    };
  }

  function setStatus(id, text, isErr) {
    var node = $(id);
    if (!node) return;
    node.textContent = text || "";
    node.className = "status-line" + (isErr ? " error" : "");
  }

  function kvGrid(pairs) {
    var box = mk("div", "kv");
    pairs.forEach(function (pair) {
      if (!pair) return;
      box.appendChild(mk("div", "kk", pair[0]));
      var vv = mk("div", "vv");
      if (pair[1] instanceof Node) vv.appendChild(pair[1]);
      else vv.textContent = pair[1] === undefined || pair[1] === null ? "—" : String(pair[1]);
      box.appendChild(vv);
    });
    return box;
  }

  function kpiStrip(items) {
    var strip = mk("div", "kpi-strip");
    items.forEach(function (it) {
      var k = mk("div", "kpi");
      k.appendChild(mk("div", "k", it[0]));
      k.appendChild(mk("div", "v" + (it[3] ? " " + it[3] : ""), it[1]));
      if (it[2]) k.appendChild(mk("div", "s", it[2]));
      strip.appendChild(k);
    });
    return strip;
  }

  function banner(cls, title, bodyNodes) {
    var b = mk("div", "banner" + (cls ? " " + cls : ""));
    if (title) b.appendChild(mk("div", "banner-title", title));
    (bodyNodes || []).forEach(function (n) {
      if (typeof n === "string") b.appendChild(mk("div", null, n));
      else if (n) b.appendChild(n);
    });
    return b;
  }

  function table(cols, rows, rowCls) {
    var wrap = mk("div", "table-wrap");
    var t = mk("table", "data");
    var thead = mk("thead");
    var hr = mk("tr");
    cols.forEach(function (c) {
      var th = mk("th", (c.num ? "num " : "") + (c.cls || ""), c.label !== undefined ? c.label : c);
      hr.appendChild(th);
    });
    thead.appendChild(hr);
    t.appendChild(thead);
    var tb = mk("tbody");
    rows.forEach(function (r, i) {
      var tr = mk("tr", rowCls ? rowCls(r, i) : "");
      r.forEach(function (cell, ci) {
        var isNum = cols[ci] && cols[ci].num;
        var td = mk("td", (isNum ? "num " : "") + (cols[ci] && cols[ci].cls ? cols[ci].cls : ""));
        if (cell instanceof Node) td.appendChild(cell);
        else td.textContent = cell === undefined || cell === null ? "—" : String(cell);
        tr.appendChild(td);
      });
      tb.appendChild(tr);
    });
    t.appendChild(tb);
    wrap.appendChild(t);
    return wrap;
  }

  // ------------------------------------------------------------------ tabs
  function switchTab(name) {
    P.tab = name;
    var btns = document.querySelectorAll("#tabbar .tab-btn");
    for (var i = 0; i < btns.length; i++) {
      var on = btns[i].getAttribute("data-tab") === name;
      btns[i].classList.toggle("active", on);
      btns[i].setAttribute("aria-selected", on ? "true" : "false");
    }
    var pages = document.querySelectorAll("[data-tab-page]");
    for (var j = 0; j < pages.length; j++) {
      pages[j].classList.toggle("hidden", pages[j].getAttribute("data-tab-page") !== name);
    }
    if (name === "workbench") {
      try { window.dispatchEvent(new Event("resize")); } catch (e) { /* noop */ }
    }
  }

  function bindTabs() {
    var btns = document.querySelectorAll("#tabbar .tab-btn");
    for (var i = 0; i < btns.length; i++) {
      (function (btn) {
        btn.addEventListener("click", function () {
          switchTab(btn.getAttribute("data-tab"));
        });
      })(btns[i]);
    }
  }

  // ------------------------------------------------------------------ shared data
  function option(value, label) {
    var o = document.createElement("option");
    o.value = value;
    o.textContent = label;
    return o;
  }

  function versionsOf(pid) {
    return P.versionsByProject[pid] || [];
  }

  function projectVersionOptions(select, opts) {
    opts = opts || {};
    wipe(select);
    if (opts.allowEmpty) select.appendChild(option("", opts.allowEmpty));
    var count = 0;
    P.projects.forEach(function (p) {
      var pv = versionsOf(p.project_id);
      pv.forEach(function (m) {
        var v = m.version;
        var label = (p.title || p.project_id) + " (" + p.project_id + ") · v" + v;
        if (m.status) label += " · " + m.status;
        select.appendChild(option(p.project_id + "::" + v, label));
        count++;
      });
    });
    if (!count && !opts.allowEmpty) select.appendChild(option("", "— 尚无已存项目版本 —"));
  }

  function fillMaterialSelect(select, firstLabel, preferred) {
    wipe(select);
    if (firstLabel) select.appendChild(option("", firstLabel));
    var mats = (P.materialsDoc && P.materialsDoc.materials) || [];
    mats.forEach(function (m) {
      select.appendChild(option(m.id, m.name + " (" + m.id + ") · " + fmtNum(m.density_g_cm3) + " g/cm³"));
    });
    if (preferred && mats.some(function (m) { return m.id === preferred; })) {
      select.value = preferred;
    }
  }

  function materialById(id) {
    var mats = (P.materialsDoc && P.materialsDoc.materials) || [];
    for (var i = 0; i < mats.length; i++) {
      if (mats[i].id === id) return mats[i];
    }
    return null;
  }

  async function loadSharedData() {
    try {
      var mats = await callJson("/api/v2/engineering/materials");
      P.materialsDoc = mats;
    } catch (err) {
      P.materialsDoc = null;
    }
    try {
      var fams = await callJson("/api/v2/variants/families");
      P.familiesDoc = fams;
    } catch (err) {
      P.familiesDoc = null;
    }
    try {
      var projs = await callJson("/api/projects");
      P.projects = projs.projects || [];
      for (var i = 0; i < P.projects.length; i++) {
        var pid = P.projects[i].project_id;
        try {
          var vs = await callJson("/api/projects/" + encodeURIComponent(pid) + "/versions");
          P.versionsByProject[pid] = vs.versions || [];
        } catch (e) {
          P.versionsByProject[pid] = [];
        }
      }
    } catch (err) {
      P.projects = [];
    }

    // advisor controls
    projectVersionOptions($("adv-project"));
    fillMaterialSelect($("adv-material"), null, "aluminum_6061_t6");
    renderAdvisorMaterialInfo();

    // compare controls
    var famSel = $("cmp-family");
    wipe(famSel);
    var famsList = (P.familiesDoc && P.familiesDoc.families) || [];
    famsList.forEach(function (f) {
      famSel.appendChild(option(f.family, f.title + " (" + f.family + ") · " + f.variants.length + " 套"));
    });
    fillMaterialSelect($("cmp-material"), "自动（按 goal / 材料库默认）", null);
    renderCompareVariantChecks();

    // drawing controls
    projectVersionOptions($("drw-project"));
    fillMaterialSelect($("drw-material"), "— 不指定材料（mass = N/A）—", "aluminum_6061_t6");

    // bridge controls (Phase 4) + honest status probe
    projectVersionOptions($("bridge-project"));
    bridgeSyncControls(true);
    await loadBridgeStatus();

    // default part rows
    var firstKey = null;
    for (var a = 0; a < P.projects.length && !firstKey; a++) {
      var pv = versionsOf(P.projects[a].project_id);
      if (pv.length) {
        var latest = pv.slice().sort(function (x, y) { return y.version - x.version; })[0];
        firstKey = { project: P.projects[a].project_id, version: latest.version };
      }
    }
    if (!P.itf.rows.length) {
      P.itf.rows.push(defaultItfRow(firstKey, "A", 0));
      P.itf.rows.push(defaultItfRow(firstKey, "B", 0));
      renderInterferenceRows();
    }
    if (!P.bom.rows.length) {
      var matsList = (P.materialsDoc && P.materialsDoc.materials) || [];
      P.bom.rows.push(defaultBomRow(firstKey, "A", matsList[0] ? matsList[0].id : ""));
      P.bom.rows.push(defaultBomRow(firstKey, "B", ""));
      renderBomRows();
    }
    P.ready = true;
  }

  // ================================================================== ② ADVISOR
  function renderAdvisorMaterialInfo() {
    var host = $("adv-material-info");
    if (!host) return;
    wipe(host);
    var sel = $("adv-material");
    var m = sel ? materialById(sel.value) : null;
    if (!m) {
      host.appendChild(mk("div", "muted small", "材料库未加载"));
      return;
    }
    var labels = (P.materialsDoc && P.materialsDoc.process_labels) || {};
    host.appendChild(mk("div", "mi-name", m.name + " · " + m.name_en));
    host.appendChild(kvGrid([
      ["典型密度", fmtNum(m.density_g_cm3) + " g/cm³"],
      ["密度参考区间", "[" + fmtRange(m.density_range_g_cm3) + "] g/cm³"],
      ["不确定度", m.density_uncertainty],
      ["典型工艺", (m.typical_processes || []).map(function (p) { return (labels[p] || p) + " (" + p + ")"; }).join("、")],
      ["类别", m.category],
    ]));
    if (m.advantages && m.advantages.length) {
      host.appendChild(mk("div", "muted small", "优点："));
      var ul1 = mk("ul");
      m.advantages.forEach(function (s) { ul1.appendChild(mk("li", "small", s)); });
      host.appendChild(ul1);
    }
    if (m.limitations && m.limitations.length) {
      host.appendChild(mk("div", "muted small", "局限："));
      var ul2 = mk("ul");
      m.limitations.forEach(function (s) { ul2.appendChild(mk("li", "small", s)); });
      host.appendChild(ul2);
    }
    host.appendChild(mk("div", "muted small note", m.disclaimer || ""));
  }

  function advisorItemRow(it) {
    var valText;
    if (it.status === "unavailable") {
      valText = "—（不编 0）";
    } else if (Array.isArray(it.value)) {
      valText = fmtVec(it.value) + (it.unit ? " " + it.unit : "");
    } else if (typeof it.value === "boolean") {
      valText = it.value ? "true" : "false";
    } else if (it.value === null || it.value === undefined) {
      valText = "—";
    } else {
      valText = fmtNum(it.value) + (it.unit ? " " + it.unit : "");
    }

    var msgBox = mk("div");
    msgBox.appendChild(mk("div", null, it.message || ""));
    if (it.status === "unavailable") {
      msgBox.appendChild(mk("div", "muted small", "未实现项诚实标 unavailable：不计 0 分、不生成任何编造数字。"));
    }
    if (it.uncertainty) msgBox.appendChild(mk("div", "muted small", "不确定性：" + it.uncertainty));
    if (it.basis) msgBox.appendChild(mk("div", "muted small", "依据：" + it.basis));
    if (it.assumptions && it.assumptions.length) {
      var d = mk("details");
      d.appendChild(mk("summary", "muted small", "显式假设 (" + it.assumptions.length + ")"));
      var ul = mk("ul");
      it.assumptions.forEach(function (s) { ul.appendChild(mk("li", "small", s)); });
      d.appendChild(ul);
      msgBox.appendChild(d);
    }
    return [it.id, it.title || "", badge(it.status), valText, msgBox];
  }

  function renderAdvisorResult(rep) {
    var host = $("adv-result");
    wipe(host);
    var geo = rep.geometry || {};
    var mat = rep.material || {};
    var proc = rep.process || {};
    var items = rep.items || {};
    var sum = rep.summary || {};

    host.appendChild(kpiStrip([
      ["体积 volume", geo.volume_mm3 !== undefined && geo.volume_mm3 !== null ? fmtNum(geo.volume_mm3) + " mm³" : "—", geo.volume_cm3 !== undefined && geo.volume_cm3 !== null ? fmtNum(geo.volume_cm3) + " cm³ · 来源 " + (geo.source || "—") : ""],
      ["表面积 surface area", geo.surface_area_mm2 !== undefined && geo.surface_area_mm2 !== null ? fmtNum(geo.surface_area_mm2) + " mm²" : "—", ""],
      ["质心 center of mass", Array.isArray(geo.center_of_mass_mm) ? fmtVec(geo.center_of_mass_mm) + " mm" : "—", ""],
      ["包络 bbox", Array.isArray(geo.bbox_size_mm) ? geo.bbox_size_mm.map(fmtNum).join(" × ") + " mm" : "—", ""],
      ["典型质量 mass", items.mass_g && items.mass_g.value !== null && items.mass_g.value !== undefined ? fmtNum(items.mass_g.value) + " g" : "—", items.mass_g && items.mass_g.details && items.mass_g.details.range_g ? "密度参考区间对应 " + fmtRange(items.mass_g.details.range_g) + " g" : ""],
      ["材料 / 密度", mat.name ? mat.name : "—", mat.density_g_cm3 !== undefined ? "典型 " + fmtNum(mat.density_g_cm3) + " g/cm³ · 区间 [" + fmtRange(mat.density_range_g_cm3) + "] g/cm³" : ""],
    ]));

    var procLine = "工艺：" + (proc.resolved_label || proc.resolved || "—") + " (requested=" + (proc.requested || "—") + ") · " + (proc.basis || "");
    var counts = sum.counts || {};
    host.appendChild(banner("info", rep.module + " · " + rep.title, [
      procLine,
      "汇总：共 " + (sum.item_count || 0) + " 项 — pass " + (counts.pass || 0) + " / warn " + (counts.warn || 0) + " / info " + (counts.info || 0) + " / unavailable " + (counts.unavailable || 0),
      rep.disclaimer || "",
    ]));

    if (Array.isArray(sum.unavailable) && sum.unavailable.length) {
      host.appendChild(banner("warn", "诚实 unavailable（不计 0 分、不编数字）", [
        "未实现 / 无数据源项：" + sum.unavailable.join("、") + "。这些项在下方表中数值列为「—（不编 0）」，不参与任何打分或排序。",
      ]));
    }

    host.appendChild(mk("h3", null, "工程计算与可制造性检查项（" + Object.keys(items).length + " 项）"));
    var rows = Object.keys(items).map(function (k) { return items[k]; });
    host.appendChild(table(
      [
        { label: "item id" },
        { label: "检查项" },
        { label: "状态" },
        { label: "值", cls: "nowrap" },
        { label: "结论 / 依据 / 显式假设" },
      ],
      rows.map(advisorItemRow),
      function (r) {
        return (r[2] && r[2].textContent && r[2].textContent.indexOf("unavailable") >= 0) ? "row-unavailable" : "";
      }
    ));

    var det = mk("details");
    det.appendChild(mk("summary", "muted small", "几何实测明细（watertight / shape_valid / holes / overhang / consistency）"));
    det.appendChild(mk("div", "kv"));
    var dg = mk("div");
    dg.style.marginTop = "6px";
    dg.appendChild(kvGrid([
      ["geometry.status", geo.status || "—"],
      ["geometry.source", geo.source || "—"],
      ["watertight", String(geo.watertight)],
      ["shape_valid", String(geo.shape_valid)],
      ["solid_count", geo.solid_count === undefined ? "—" : String(geo.solid_count)],
      ["孔洞数量 holes", geo.holes ? String(geo.holes.length) : "—"],
      ["圆角半径 fillets", geo.fillet_radii && geo.fillet_radii.length ? geo.fillet_radii.map(fmtNum).join(", ") : "—"],
      ["悬垂面积占比", geo.overhang ? fmtNum((geo.overhang.overhang_area_fraction || 0) * 100) + " %" : "—"],
      ["step vs stl 体积相对差", geo.consistency ? String(geo.consistency.step_vs_stl_volume_rel_diff) : "—"],
    ]));
    det.appendChild(dg);
    host.appendChild(det);
  }

  async function onAdvisorRun() {
    if (P.adv.busy) return;
    if (!P.materialsDoc) {
      setStatus("adv-status", "材料库未加载，请刷新页面重试", true);
      return;
    }
    var key = $("adv-project").value;
    var body = {
      material_id: $("adv-material").value || null,
      process: $("adv-process").value || "auto",
    };
    if (key && key.indexOf("::") > 0) {
      var parts = key.split("::");
      body.project_id = parts[0];
      body.version = parseInt(parts[1], 10);
    }
    var mtext = ($("adv-measurement").value || "").trim();
    if (mtext) {
      try {
        body.measurement = JSON.parse(mtext);
      } catch (e) {
        setStatus("adv-status", "measurement JSON 解析失败：" + e.message, true);
        return;
      }
    }
    if (!body.project_id && !body.measurement) {
      setStatus("adv-status", "请选择已存项目版本，或填写 measurement JSON（含 volume_mm3 / bbox_size_mm）", true);
      return;
    }
    P.adv.busy = true;
    $("adv-run").disabled = true;
    setStatus("adv-status", "分析中：真实 B-rep / 网格实测 + 可制造性检查 …", false);
    try {
      var rep = await callJson("/api/v2/engineering/analyze", postEnts(body));
      P.adv.result = rep;
      renderAdvisorResult(rep);
      setStatus("adv-status", "完成：geometry=" + ((rep.geometry && rep.geometry.status) || "—") + " · 汇总 " + JSON.stringify((rep.summary && rep.summary.counts) || {}), false);
    } catch (err) {
      setStatus("adv-status", "分析失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
      var host = $("adv-result");
      wipe(host);
      host.appendChild(banner("fail", "工程分析未完成（诚实报错，不用假数字凑报告）", [
        "错误码 " + (err.code || "—") + " · HTTP " + (err.status || "—"),
        err.message,
      ]));
    } finally {
      P.adv.busy = false;
      $("adv-run").disabled = false;
    }
  }

  // ================================================================== ③ COMPARE
  function renderCompareVariantChecks() {
    var host = $("cmp-variants");
    if (!host) return;
    wipe(host);
    var famSel = $("cmp-family");
    var famsList = (P.familiesDoc && P.familiesDoc.families) || [];
    var fam = null;
    for (var i = 0; i < famsList.length; i++) {
      if (famsList[i].family === famSel.value) fam = famsList[i];
    }
    if (!fam) {
      host.appendChild(mk("span", "muted small", "方案族未加载"));
      $("cmp-family-summary").textContent = "";
      return;
    }
    $("cmp-family-summary").textContent = fam.summary || "";
    fam.variants.forEach(function (v, idx) {
      var lab = mk("label", "variant-check");
      var cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = true;
      cb.value = v.variant_id;
      cb.setAttribute("data-variant", v.variant_id);
      lab.appendChild(cb);
      lab.appendChild(document.createTextNode(v.label));
      lab.title = v.description || "";
      host.appendChild(lab);
      if (idx === 0) host.setAttribute("data-family", fam.family);
    });
  }

  function compareVariantIds() {
    var boxes = document.querySelectorAll("#cmp-variants input[type=checkbox]");
    var out = [];
    for (var i = 0; i < boxes.length; i++) {
      if (boxes[i].checked) out.push(boxes[i].value);
    }
    return out;
  }

  function renderCompareResult(res) {
    var host = $("cmp-result");
    wipe(host);
    var variants = res.variants || [];
    var tableRows = res.comparison_table || [];
    var ranking = res.ranking || [];

    host.appendChild(banner("info", res.family_title + " · 目标 " + res.goal_label + " (" + res.goal + ")", [
      res.family_summary || "",
      "材料：" + (res.material_id || "—") + " · 工艺请求：" + (res.process_requested || "—") + " · " + (res.variant_count || variants.length) + " 套方案（" + variants.map(function (v) { return v.variant_id; }).join(" / ") + "）",
      "defaults_applied：" + ((res.defaults_applied || []).join("；") || "无"),
    ]));

    // 读分提醒（防止把 gusset 分数略低读成「带筋更差」）
    host.appendChild(banner("warn", "读分提醒（必须连同覆盖率与 unavailable 说明一起读）", [
      "total_score 只覆盖可验证的几何 / 工艺项；FEA 应力刚度（fea_stress）、装配干涉（interference_check）、成本估算（cost_estimate）三项为 unavailable，已从分母排除、不计 0 分。",
      "结构加强方案（如带三角形加强筋 gusset / 加凸台 boss）若总分略低于基准方案，只代表材料效率 / 工艺分上的差异，不能读作「带筋更差」；本评分不含任何刚度 / 强度结论。",
    ]));

    host.appendChild(banner("pass", "honesty_note（后端原文）", [res.honesty_note || "—"]));

    var rankWrap = mk("div", "rank-list");
    ranking.forEach(function (r) {
      var card = mk("div", "rank-card");
      card.appendChild(mk("div", "r-top", "#" + r.rank + " · " + r.label));
      card.appendChild(mk("div", "r-score", fmtNum(r.total_score)));
      var sub = mk("div", "muted small", "透明总分 total_score · " + (r.status || "—"));
      card.appendChild(sub);
      var cov = null;
      for (var i = 0; i < tableRows.length; i++) {
        if (tableRows[i].variant_id === r.variant_id) cov = tableRows[i];
      }
      if (cov && cov.coverage_label) card.appendChild(mk("div", "muted small", cov.coverage_label));
      rankWrap.appendChild(card);
    });
    host.appendChild(rankWrap);

    // 并排对比表
    var cols = [{ label: "指标" }].concat(tableRows.map(function (v) { return { label: v.label }; }));
    function row(label, fn) {
      return [label].concat(tableRows.map(fn));
    }
    var rows = [
      row("状态 status", function (v) { return badge(v.status); }),
      row("体积 volume (mm³)", function (v) { return fmtNum(v.volume_mm3); }),
      row("体积 volume (cm³)", function (v) { return fmtNum(v.volume_cm3); }),
      row("典型质量 mass (g)", function (v) { return fmtNum(v.mass_g); }),
      row("质量区间 mass_range (g)", function (v) { return fmtRange(v.mass_range_g); }),
      row("表面积 surface_area (mm²)", function (v) { return fmtNum(v.surface_area_mm2); }),
      row("包络 bbox (mm)", function (v) { return Array.isArray(v.bbox_size_mm) ? v.bbox_size_mm.map(fmtNum).join(" × ") : "—"; }),
      row("质心 center_of_mass (mm)", function (v) { return fmtVec(v.center_of_mass_mm); }),
      row("孔数 / 凸台数", function (v) { return (v.hole_count !== undefined ? v.hole_count : "—") + " / " + (v.boss_count !== undefined ? v.boss_count : "—"); }),
      row("透明总分 total_score", function (v) { return fmtNum(v.total_score); }),
      row("权重覆盖率 coverage", function (v) { return v.coverage_label || "—"; }),
      row("excluded unavailable", function (v) { return (v.excluded_unavailable_item_ids || []).join(", ") || "—"; }),
      row("warnings", function (v) { return (v.warnings || []).join(", ") || "—"; }),
    ];
    host.appendChild(mk("h3", null, "多方案并排对比（实测值，来自真实 build123d 沙箱）"));
    host.appendChild(table(cols, rows, function (r) {
      if (r[0] === "透明总分 total_score") return "row-ok";
      return "";
    }));

    // 逐项透明打分矩阵
    var firstScoring = variants.length ? variants[0].scoring : null;
    if (firstScoring && Array.isArray(firstScoring.items)) {
      var ids = firstScoring.items.map(function (it) { return it.id; });
      var sCols = [
        { label: "item id" },
        { label: "评分项" },
        { label: "类别" },
        { label: "advisor 状态" },
        { label: "配置权重", num: true },
        { label: "有效权重(归一化)", num: true },
        { label: "计入分母" },
      ].concat(variants.map(function (v) { return { label: v.variant_id + " 得分", num: true }; }));

      var sRows = [];
      ids.forEach(function (iid) {
        var base = null;
        for (var k = 0; k < firstScoring.items.length; k++) {
          if (firstScoring.items[k].id === iid) base = firstScoring.items[k];
        }
        var scores = [];
        variants.forEach(function (v) {
          var sc = v.scoring || {};
          var found = null;
          (sc.items || []).forEach(function (it) { if (it.id === iid) found = it; });
          if (!found) { scores.push("—"); return; }
          if (found.advisor_status === "unavailable") scores.push("unavailable · 排除，不计 0");
          else if (found.score === null || found.score === undefined) scores.push("信息项 · 仅展示");
          else scores.push(fmtNum(found.score));
        });
        var rr = [
          iid,
          base.title || "",
          base.category || "",
          badge(base.advisor_status),
          fmtNum(base.weight_configured),
          fmtNum(base.weight_effective),
          base.included_in_denominator ? "是" : "否",
        ].concat(scores);
        sRows.push(rr);
      });
      host.appendChild(mk("h3", null, "透明打分逐项摊开（权重 / 归一化 / 各类方案得分；unavailable 项从分母排除）"));
      host.appendChild(table(sCols, sRows, function (r) {
        return r[3] && r[3].textContent && r[3].textContent.indexOf("unavailable") >= 0 ? "row-unavailable" : "";
      }));
      if (firstScoring.weight_normalization) {
        var wn = firstScoring.weight_normalization;
        host.appendChild(banner("", "权重重归一化", [
          "可用计分项原始权重和 = " + fmtNum(wn.raw_weight_sum_scored_available) + "；unavailable 项原始权重和 = " + fmtNum(wn.raw_weight_sum_unavailable_excluded) + "（已排除）；归一化后有效权重和 = " + fmtNum(wn.normalized_effective_weight_sum),
          wn.note || "",
        ]));
      }

      var ex = firstScoring.excluded_unavailable_items || [];
      if (ex.length) {
        var box = banner("warn", "被排除的 unavailable 项（excluded_unavailable_items）", [
          "以下项 status=unavailable：不计 0 分、不计入分母；剩余有效权重已归一化。",
        ]);
        var ul = mk("ul", "excluded-list");
        ex.forEach(function (e) {
          var li = mk("li", "small");
          li.textContent = e.id + " · " + e.title + " · 配置权重 " + fmtNum(e.configured_weight) + " · " + e.message + " · [" + e.policy + "]";
          ul.appendChild(li);
        });
        box.appendChild(ul);
        host.appendChild(box);
      }
    }

    // 每套方案细节卡片
    variants.forEach(function (v) {
      var card = mk("div", "card");
      card.style.marginBottom = "8px";
      card.appendChild(mk("h2", null, v.label + " · workspace " + (v.workspace_id || "—") + " / " + (v.version_id || "v1")));
      card.appendChild(mk("div", "small", v.description || ""));
      var ul = mk("ul");
      (v.topology_features || []).forEach(function (f) { ul.appendChild(mk("li", "small", f)); });
      card.appendChild(ul);
      card.appendChild(kvGrid([
        ["workspace_id", v.workspace_id || "—"],
        ["version_id", v.version_id || "—"],
        ["status", (v.status || "—") + " · build_error: " + (v.build_error || "无")],
        ["step_path", shortPath(v.artifacts && v.artifacts.step_path)],
        ["stl_path", shortPath(v.artifacts && v.artifacts.stl_path)],
        ["覆盖率 coverage", v.coverage ? v.coverage.label + "（ratio=" + v.coverage.ratio + "）" : "—"],
      ]));
      host.appendChild(card);
    });

    if (res.distinctness) {
      host.appendChild(banner("", "结构真的不同（distinctness）", [
        "all_volumes_distinct_gt_1pct = " + String(res.distinctness.all_volumes_distinct_gt_1pct) + " · 体积顺序（低→高）：" + (res.distinctness.volume_order_low_to_high || []).join(" → "),
        "两两体积相对差：" + JSON.stringify(res.distinctness.volume_pairwise_rel_diff || {}),
        "两两表面积相对差：" + JSON.stringify(res.distinctness.surface_area_pairwise_rel_diff || {}),
        res.distinctness.note || "",
      ]));
    }
  }

  async function onCompareRun() {
    if (P.cmp.busy) return;
    var family = $("cmp-family").value;
    if (!family) {
      setStatus("cmp-status", "请选择方案族", true);
      return;
    }
    var ids = compareVariantIds();
    if (ids.length < 2) {
      setStatus("cmp-status", "至少勾选 2 套结构方案才能对比（当前 " + ids.length + " 套）", true);
      return;
    }
    var body = {
      family: family,
      goal: $("cmp-goal").value || "balanced",
      material_id: $("cmp-material").value || null,
      process: $("cmp-process").value || null,
      variants: ids,
    };
    P.cmp.busy = true;
    $("cmp-run").disabled = true;
    setStatus("cmp-status", "真实 build123d 沙箱建模中（" + ids.length + " 套方案，约 10–60 秒）…", false);
    try {
      var res = await callJson("/api/v2/variants/compare", postEnts(body));
      P.cmp.result = res;
      renderCompareResult(res);
      setStatus("cmp-status", "完成：" + res.variant_count + " 套方案 · 排名 #1 " + ((res.ranking && res.ranking[0] && res.ranking[0].label) || "—"), false);
    } catch (err) {
      setStatus("cmp-status", "对比失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
      var host = $("cmp-result");
      wipe(host);
      host.appendChild(banner("fail", "多方案对比未完成（诚实返回，不伪造结果）", [
        "错误码 " + (err.code || "—") + " · HTTP " + (err.status || "—"),
        err.message,
      ]));
    } finally {
      P.cmp.busy = false;
      $("cmp-run").disabled = false;
    }
  }

  // ================================================================== shared parts rows
  function rowId(idx) {
    return idx < 26 ? String.fromCharCode(65 + idx) : "P" + (idx + 1);
  }

  function defaultItfRow(firstKey, name, tx) {
    return {
      name: name,
      source: "version",
      project: firstKey ? firstKey.project : "",
      version: firstKey ? firstKey.version : "",
      step: "",
      tx: tx || 0, ty: 0, tz: 0,
      rx: 0, ry: 0, rz: 0,
    };
  }

  function defaultBomRow(firstKey, name, materialId) {
    return {
      name: name,
      part_number: "PN-" + name,
      source: "version",
      project: firstKey ? firstKey.project : "",
      version: firstKey ? firstKey.version : "",
      step: "",
      material: materialId || "",
      quantity: 1,
      notes: "",
    };
  }

  function makeSelect(field, options) {
    var sel = document.createElement("select");
    options.forEach(function (o) {
      sel.appendChild(option(o[0], o[1]));
    });
    sel.setAttribute("data-f", field);
    return sel;
  }

  function numInput(field, value, step) {
    var inp = document.createElement("input");
    inp.type = "number";
    inp.step = step || "any";
    inp.className = "num-mini";
    inp.value = value === undefined || value === null ? 0 : value;
    inp.setAttribute("data-f", field);
    return inp;
  }

  function textInput(field, value, placeholder) {
    var inp = document.createElement("input");
    inp.type = "text";
    inp.value = value || "";
    inp.placeholder = placeholder || "";
    inp.setAttribute("data-f", field);
    return inp;
  }

  function fieldWrap(label, node, cls) {
    var lab = mk("label", "field" + (cls ? " " + cls : ""));
    lab.appendChild(mk("span", null, label));
    lab.appendChild(node);
    return lab;
  }

  function attachRowTracking(card, row, onUpdate) {
    var inputs = card.querySelectorAll("[data-f]");
    for (var i = 0; i < inputs.length; i++) {
      (function (inp) {
        var evName = inp.tagName === "SELECT" ? "change" : "input";
        inp.addEventListener(evName, function () {
          var f = inp.getAttribute("data-f");
          if (inp.type === "number") {
            var n = Number(inp.value);
            row[f] = isFinite(n) ? n : 0;
          } else {
            row[f] = inp.value;
          }
          if (onUpdate) onUpdate();
        });
      })(inputs[i]);
    }
  }

  // ================================================================== ④ INTERFERENCE
  function renderInterferenceRows() {
    var host = $("itf-parts");
    if (!host) return;
    wipe(host);
    P.itf.rows.forEach(function (row, idx) {
      var card = mk("div", "part-row-card");
      card.setAttribute("data-row", String(idx));
      var head = mk("div", "part-row-head");
      head.appendChild(mk("span", "part-row-title", "零件 " + rowId(idx) + (row.name ? " · " + row.name : "")));
      var rm = mk("button", "tool mini-btn", "移除");
      rm.type = "button";
      rm.disabled = P.itf.rows.length <= 1;
      rm.addEventListener("click", function () {
        P.itf.rows.splice(idx, 1);
        renderInterferenceRows();
      });
      head.appendChild(rm);
      card.appendChild(head);

      var grid = mk("div", "part-row-grid");
      grid.appendChild(fieldWrap("名称 name", textInput("name", row.name, "如 base / moved")));
      var srcSel = makeSelect("source", [["version", "已存项目版本"], ["step", "STEP 路径"]]);
      srcSel.value = row.source || "version";
      srcSel.addEventListener("change", function () {
        row.source = srcSel.value;
        renderInterferenceRows();
      });
      grid.appendChild(fieldWrap("来源", srcSel));

      if ((row.source || "version") === "version") {
        var psel = document.createElement("select");
        psel.setAttribute("data-f", "project");
        P.projects.forEach(function (p) {
          psel.appendChild(option(p.project_id, (p.title || p.project_id) + " (" + p.project_id + ")"));
        });
        if (!psel.options.length) psel.appendChild(option("", "— 无已存项目 —"));
        if (row.project) psel.value = row.project;
        if (!psel.value && psel.options.length) row.project = psel.value;
        psel.addEventListener("change", function () {
          row.project = psel.value;
          var vs = versionsOf(row.project);
          row.version = vs.length ? vs[vs.length - 1].version : "";
          renderInterferenceRows();
        });
        grid.appendChild(fieldWrap("项目 project_id", psel));

        var vsel = document.createElement("select");
        vsel.setAttribute("data-f", "version");
        var vs2 = versionsOf(row.project);
        vs2.forEach(function (m) {
          vsel.appendChild(option(String(m.version), "v" + m.version + (m.status ? " · " + m.status : "")));
        });
        if (!vs2.length) vsel.appendChild(option("", "— 无版本 —"));
        if (row.version !== "" && row.version !== undefined && row.version !== null) vsel.value = String(row.version);
        if (!vsel.value && vsel.options.length) row.version = vsel.options[0].value;
        vsel.addEventListener("change", function () { row.version = vsel.value; });
        grid.appendChild(fieldWrap("版本 version", vsel));
      } else {
        grid.appendChild(fieldWrap("STEP 路径 step_path", textInput("step", row.step, "/abs/path/part.step"), "wide2"));
      }
      card.appendChild(grid);

      card.appendChild(mk("div", "transform-label", "平移 translation (mm)：x / y / z　·　旋转 rotation_deg (°)：rx / ry / rz　（旋转顺序 Rz @ Ry @ Rx，再平移）"));
      var tgrid = mk("div", "part-row-grid");
      tgrid.appendChild(fieldWrap("tx", numInput("tx", row.tx)));
      tgrid.appendChild(fieldWrap("ty", numInput("ty", row.ty)));
      tgrid.appendChild(fieldWrap("tz", numInput("tz", row.tz)));
      tgrid.appendChild(fieldWrap("rx", numInput("rx", row.rx)));
      tgrid.appendChild(fieldWrap("ry", numInput("ry", row.ry)));
      tgrid.appendChild(fieldWrap("rz", numInput("rz", row.rz)));
      card.appendChild(tgrid);

      host.appendChild(card);
      attachRowTracking(card, row, function () {
        var t = head.querySelector(".part-row-title");
        if (t) t.textContent = "零件 " + rowId(idx) + (row.name ? " · " + row.name : "");
      });
    });
  }

  function applyItfPreset(tx) {
    if (P.itf.rows.length < 2) {
      P.itf.rows.push(defaultItfRow(P.itf.rows[0], "B", 0));
    }
    P.itf.rows[1].tx = tx;
    renderInterferenceRows();
    setStatus("itf-status", "已将零件 B 的平移 tx 设为 +" + tx + " mm（点击「运行干涉检查」）", false);
  }

  function collectInterferencePayload() {
    var parts = [];
    P.itf.rows.forEach(function (row, idx) {
      var id = rowId(idx);
      var item = {
        part_id: id,
        name: row.name || id,
        transform: {
          translation: [Number(row.tx) || 0, Number(row.ty) || 0, Number(row.tz) || 0],
          rotation_deg: [Number(row.rx) || 0, Number(row.ry) || 0, Number(row.rz) || 0],
        },
      };
      if ((row.source || "version") === "version") {
        item.project_id = row.project;
        item.version = parseInt(row.version, 10);
      } else {
        item.step_path = (row.step || "").trim();
      }
      parts.push(item);
    });
    return parts;
  }

  function renderInterferenceResult(rep) {
    var host = $("itf-result");
    wipe(host);
    var sum = rep.summary || {};
    var tol = rep.tolerances || {};
    var pairs = rep.pairs || [];
    var parts = rep.parts || [];

    var resBadgeCls = sum.result === "pass" ? "pass" : sum.result === "interference" ? "fail" : "warn";
    var resLabel = sum.result === "pass" ? "pass · 通过（零干涉）" : sum.result === "interference" ? "interference · 检测到穿透干涉" : sum.result === "incomplete" ? "incomplete · 存在 unavailable（不可判通过）" : (sum.result || "—");

    host.appendChild(kpiStrip([
      ["汇总结果 result", resLabel, "passed=" + String(sum.passed) + " · interference_free=" + String(sum.interference_free) + " · complete=" + String(sum.complete), resBadgeCls],
      ["干涉对 interference", sum.interference_count, "穿透深度 > 0 / 重叠体积 > 阈值"],
      ["接触对 contact", sum.contact_count, "最小距离 ≤ " + fmtFine(tol.contact_tolerance_mm) + " mm"],
      ["安全间隙 clear", sum.clear_count, "AABB 预筛跳过 " + (sum.aabb_pruned_count || 0) + " 对"],
      ["不可判 unavailable", sum.unavailable_count, "缺 STEP / 求交失败，不计通过"],
      ["零件 / 零件对", (sum.part_count !== undefined ? sum.part_count : "—") + " / " + (sum.pair_count !== undefined ? sum.pair_count : "—"), "narrow_phase_executed=" + (sum.narrow_phase_executed_count || 0)],
    ]));

    host.appendChild(banner("warn", "接触容差 CONTACT_TOLERANCE_MM = " + fmtFine(tol.contact_tolerance_mm) + " mm（显示原始真值，绝不钳成 0）", [
      "判定规则：OCCT B-rep 布尔求交重叠体积 > " + fmtFine(tol.overlap_volume_threshold_mm3) + " mm³ → interference（穿透）；否则按 B-rep 最小距离：≤ " + fmtFine(tol.contact_tolerance_mm) + " mm → contact（贴合或容差内微间隙，不是干涉）；> " + fmtFine(tol.contact_tolerance_mm) + " mm → clear（安全间隙）。",
      "contact 的最小间隙 min_clearance_mm 显示接口返回的原始真值：40 mm 长基准件平移 +40.03 mm 时显示 0.03 mm（不钳成 0，也不改写成 0.05）。",
      "其他容差：AABB 候选容差 " + fmtFine(tol.aabb_candidate_tolerance_mm) + " mm · 重叠体积阈值 " + fmtFine(tol.overlap_volume_threshold_mm3) + " mm³ · 旋转顺序 " + (tol.rotation_order || "—"),
    ]));

    host.appendChild(mk("h3", null, "每对零件检查结果（" + pairs.length + " 对）"));
    var pCols = [
      { label: "零件 A" },
      { label: "零件 B" },
      { label: "broad_phase" },
      { label: "narrow_phase" },
      { label: "status" },
      { label: "穿透深度 penetration_depth_mm", num: true },
      { label: "重叠体积 overlap_volume_mm3", num: true },
      { label: "最小间隙 min_clearance_mm（原始真值）", num: true },
      { label: "方法 / 原因" },
    ];
    var pRows = pairs.map(function (pr) {
      var clearanceText = "—";
      if (pr.min_clearance_mm !== null && pr.min_clearance_mm !== undefined) {
        clearanceText = fmtFine(pr.min_clearance_mm);
      }
      var clrCell = mk("span", null, clearanceText);
      if (pr.status === "contact" && typeof pr.min_clearance_mm === "number" && pr.min_clearance_mm > 0) {
        clrCell.title = "原始值 min_clearance_mm = " + String(pr.min_clearance_mm) + " mm（未钳 0）";
      }
      var clearTd = mk("div");
      clearTd.appendChild(clrCell);
      if (pr.status === "contact" && typeof pr.min_clearance_mm === "number") {
        var note = mk("div", "muted small");
        note.textContent = pr.min_clearance_mm > 0
          ? "原始真值 " + fmtFine(pr.min_clearance_mm) + " mm（在 " + fmtFine(tol.contact_tolerance_mm) + " mm 容差内，未钳 0）"
          : "贴合 0 mm";
        clearTd.appendChild(note);
      }
      return [
        (pr.part_a || "—") + (pr.part_a_name ? " · " + pr.part_a_name : ""),
        (pr.part_b || "—") + (pr.part_b_name ? " · " + pr.part_b_name : ""),
        pr.broad_phase || "—",
        String(pr.narrow_phase_executed),
        badge(pr.status),
        pr.penetration_depth_mm === null || pr.penetration_depth_mm === undefined ? "—" : fmtFine(pr.penetration_depth_mm) + " mm",
        pr.overlap_volume_mm3 === null || pr.overlap_volume_mm3 === undefined ? "—" : fmtNum(pr.overlap_volume_mm3) + " mm³",
        clearTd,
        (pr.status === "unavailable" ? "【unavailable】" + (pr.reason || "") + " · " : "") + (pr.method || "—"),
      ];
    });
    host.appendChild(table(pCols, pRows, function (r) {
      if (r[4] && r[4].textContent && r[4].textContent.indexOf("interference") >= 0) return "row-fail";
      if (r[4] && r[4].textContent && r[4].textContent.indexOf("unavailable") >= 0) return "row-unavailable";
      if (r[4] && r[4].textContent && r[4].textContent.indexOf("contact") >= 0) return "row-ok";
      return "";
    }));

    if (Array.isArray(sum.warnings) && sum.warnings.length) {
      var wb = banner("warn", "warnings（后端原文）", []);
      var wul = mk("ul");
      sum.warnings.forEach(function (w) { wul.appendChild(mk("li", "small", w)); });
      wb.appendChild(wul);
      host.appendChild(wb);
    }

    host.appendChild(mk("h3", null, "参与检查的零件（" + parts.length + " 个）"));
    var partCols = [
      { label: "part_id" },
      { label: "名称" },
      { label: "geometry_source" },
      { label: "geometry_available" },
      { label: "world AABB size (mm)" },
      { label: "体积 volume_mm3", num: true },
      { label: "transform (translation mm / rotation °)" },
    ];
    var partRows = parts.map(function (p) {
      var tr = (p.transform && p.transform.translation) || [0, 0, 0];
      var rr = (p.transform && p.transform.rotation_deg) || [0, 0, 0];
      return [
        p.part_id,
        p.name || "—",
        p.geometry_source || "—",
        String(p.geometry_available),
        p.world_aabb && p.world_aabb.size ? p.world_aabb.size.map(fmtNum).join(" × ") : "—",
        p.volume_mm3 === null || p.volume_mm3 === undefined ? "—" : fmtNum(p.volume_mm3),
        "t=" + fmtVec(tr) + " · r=" + fmtVec(rr),
      ];
    });
    host.appendChild(table(partCols, partRows, function (r) {
      return r[3] === "false" ? "row-unavailable" : "";
    }));

    host.appendChild(mk("div", "muted small note", rep.disclaimer || ""));
  }

  async function onInterferenceRun() {
    if (P.itf.busy) return;
    var parts = collectInterferencePayload();
    if (!parts.length) {
      setStatus("itf-status", "至少需要一个零件", true);
      return;
    }
    for (var i = 0; i < parts.length; i++) {
      if (parts[i].project_id !== undefined && (!parts[i].project_id || !isFinite(parts[i].version))) {
        setStatus("itf-status", "零件 " + parts[i].part_id + " 缺少项目版本；请选择项目与版本", true);
        return;
      }
      if (parts[i].step_path !== undefined && !parts[i].step_path) {
        setStatus("itf-status", "零件 " + parts[i].part_id + " 缺少 STEP 路径", true);
        return;
      }
    }
    P.itf.busy = true;
    $("itf-run").disabled = true;
    setStatus("itf-status", "干涉检查中：AABB 预筛 + OCCT B-rep 求交 / 最小距离 …", false);
    try {
      var rep = await callJson("/api/v2/assembly/interference", postEnts({ parts: parts }));
      P.itf.result = rep;
      renderInterferenceResult(rep);
      setStatus("itf-status", "完成：result=" + ((rep.summary && rep.summary.result) || "—") + " · counts=" + JSON.stringify((rep.summary && rep.summary.counts) || {}), false);
    } catch (err) {
      setStatus("itf-status", "干涉检查失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
      var host = $("itf-result");
      wipe(host);
      host.appendChild(banner("fail", "干涉检查未完成（诚实报错）", [
        "错误码 " + (err.code || "—") + " · HTTP " + (err.status || "—"),
        err.message,
      ]));
    } finally {
      P.itf.busy = false;
      $("itf-run").disabled = false;
    }
  }

  // ================================================================== ⑤ DRAWING SVG
  function renderDrawingResult(res) {
    var host = $("drw-svg-host");
    wipe(host);
    var svgText = res.svg || "";
    var parsed = null;
    try {
      var doc = new DOMParser().parseFromString(svgText, "image/svg+xml");
      if (doc && doc.documentElement && doc.documentElement.nodeName.toLowerCase() === "svg") {
        parsed = document.importNode(doc.documentElement, true);
      }
    } catch (e) {
      parsed = null;
    }
    if (parsed) {
      parsed.removeAttribute("width");
      parsed.removeAttribute("height");
      parsed.removeAttribute("style");
      host.appendChild(parsed);
    } else {
      host.appendChild(mk("div", "status-line error", "SVG 解析失败（后端返回的 svg 字段为空或不是合法 XML）"));
    }

    var meta = $("drw-meta");
    wipe(meta);
    meta.appendChild(mk("h3", null, "工程图元数据"));
    meta.appendChild(kvGrid([
      ["module", res.module + " · " + res.title],
      ["part_name", res.part_name || "—"],
      ["drawing_number", res.drawing_number || "—"],
      ["材料 material", (res.material_name || "N/A") + (res.material_id ? " (" + res.material_id + ")" : "")],
      ["密度 / 质量", res.density_g_cm3 !== null && res.density_g_cm3 !== undefined ? fmtNum(res.density_g_cm3) + " g/cm³ · 典型 " + fmtNum(res.mass_g) + " g" : "N/A（未指定材料）"],
      ["质量区间", res.mass_range_g ? fmtRange(res.mass_range_g) + " g" : "—"],
      ["投影法 projection", res.projection_label || "—"],
      ["比例 scale", (res.scale_label || "—") + " (scale=" + fmtNum(res.scale) + ", source=" + (res.scale_source || "—") + ")"],
      ["图幅 page", (res.page || "—") + " · " + (res.page_size_mm ? res.page_size_mm.join(" × ") + " mm" : "")],
      ["日期 date", res.date || "—"],
      ["视图边数", "visible " + res.visible_edge_count_total + " · hidden " + res.hidden_edge_count_total],
      ["svg_bytes", res.svg_bytes + " bytes"],
      ["投影方法", res.view_projection_method || "—"],
    ]));

    meta.appendChild(mk("h3", null, "视图（真实 OCCT HLRBRep 投影）"));
    meta.appendChild(table(
      [
        { label: "view" },
        { label: "可见边", num: true },
        { label: "隐藏边", num: true },
        { label: "投影尺寸 (mm)" },
        { label: "图纸上尺寸 (mm)" },
      ],
      (res.views || []).map(function (v) {
        return [
          (v.name || "—") + " · " + (v.label || ""),
          v.visible_edge_count,
          v.hidden_edge_count,
          Array.isArray(v.projected_bbox_mm) ? v.projected_bbox_mm.map(fmtNum).join(" × ") : "—",
          Array.isArray(v.projected_bbox_sheet_mm) ? v.projected_bbox_sheet_mm.map(fmtNum).join(" × ") : "—",
        ];
      })
    ));

    meta.appendChild(mk("h3", null, "尺寸标注（由投影轮廓实测，不硬编码）"));
    meta.appendChild(table(
      [
        { label: "id / 标注" },
        { label: "视图" },
        { label: "方向" },
        { label: "数值 (mm)", num: true },
        { label: "图纸长度 (mm)", num: true },
        { label: "value_text" },
      ],
      (res.dimensions || []).map(function (d) {
        return [
          d.id + " · " + (d.label || ""),
          d.view || "—",
          d.orientation || "—",
          fmtNum(d.value_mm),
          fmtNum(d.sheet_extent_mm),
          d.value_text,
        ];
      })
    ));

    var geo = res.geometry || {};
    meta.appendChild(mk("h3", null, "几何实测"));
    meta.appendChild(kvGrid([
      ["volume_mm3", geo.volume_mm3 !== undefined ? fmtNum(geo.volume_mm3) : "—"],
      ["surface_area_mm2", geo.surface_area_mm2 !== undefined ? fmtNum(geo.surface_area_mm2) : "—"],
      ["bbox_size_mm", Array.isArray(geo.bbox_size_mm) ? geo.bbox_size_mm.map(fmtNum).join(" × ") : "—"],
      ["solid_count", geo.solid_count === undefined ? "—" : String(geo.solid_count)],
      ["geometry source", geo.source || "—"],
    ]));
    if (Array.isArray(res.warnings) && res.warnings.length) {
      var wb = banner("warn", "warnings", []);
      var ul = mk("ul");
      res.warnings.forEach(function (w) { ul.appendChild(mk("li", "small", w)); });
      wb.appendChild(ul);
      meta.appendChild(wb);
    }
  }

  function downloadBlob(blob, filename) {
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 4000);
  }

  async function onDrawingRun() {
    if (P.drw.busy) return;
    var source = $("drw-source").value;
    var body = {
      part_name: ($("drw-part-name").value || "").trim() || null,
      material_id: $("drw-material").value || null,
      projection: $("drw-projection").value || "third",
      include_iso: !!$("drw-include-iso").checked,
      page: $("drw-page").value || "A3",
      drawing_number: ($("drw-number").value || "").trim() || null,
    };
    var scaleRaw = $("drw-scale").value;
    body.scale = scaleRaw === "auto" ? "auto" : Number(scaleRaw);
    if (source === "version") {
      var key = $("drw-project").value;
      if (!key || key.indexOf("::") < 0) {
        setStatus("drw-status", "请选择已存项目版本", true);
        return;
      }
      var pp = key.split("::");
      body.project_id = pp[0];
      body.version = parseInt(pp[1], 10);
    } else {
      var sp = ($("drw-step").value || "").trim();
      if (!sp) {
        setStatus("drw-status", "请填写 STEP 路径", true);
        return;
      }
      body.step_path = sp;
    }
    P.drw.busy = true;
    $("drw-run").disabled = true;
    $("drw-download").disabled = true;
    setStatus("drw-status", "生成中：OCC import STEP → HLRBRep 三视图投影 → 自动尺寸 / 标题栏 → SVG …", false);
    try {
      var res = await callJson("/api/v2/drawing/svg", postEnts(body));
      P.drw.result = res;
      renderDrawingResult(res);
      $("drw-download").disabled = false;
      setStatus("drw-status", "完成：scale " + res.scale_label + " · " + res.projection_label + " · visible " + res.visible_edge_count_total + " / hidden " + res.hidden_edge_count_total + " 边 · svg " + res.svg_bytes + " bytes", false);
    } catch (err) {
      setStatus("drw-status", "生成失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
      var host = $("drw-svg-host");
      wipe(host);
      host.appendChild(mk("div", "status-line error", "工程图未生成：" + err.message + (err.code ? " (" + err.code + ")" : "")));
      var meta = $("drw-meta");
      wipe(meta);
      meta.appendChild(banner("fail", "二维工程图 SVG 生成失败（诚实报错）", [
        "错误码 " + (err.code || "—") + " · HTTP " + (err.status || "—"),
        err.message,
      ]));
    } finally {
      P.drw.busy = false;
      $("drw-run").disabled = false;
    }
  }

  function onDrawingDownload() {
    var res = P.drw.result;
    if (!res || !res.svg) return;
    var name = "drawing_" + (res.part_name || "part") + "_" + (res.drawing_number || "AIS") + ".svg";
    downloadBlob(new Blob([res.svg], { type: "image/svg+xml;charset=utf-8" }), name);
    setStatus("drw-status", "已下载 SVG：" + name + "（" + res.svg_bytes + " bytes）", false);
  }

  // ================================================================== ⑥ BOM
  function renderBomRows() {
    var host = $("bom-parts");
    if (!host) return;
    wipe(host);
    P.bom.rows.forEach(function (row, idx) {
      var card = mk("div", "part-row-card");
      card.setAttribute("data-row", String(idx));
      var head = mk("div", "part-row-head");
      head.appendChild(mk("span", "part-row-title", "BOM 行 " + (idx + 1) + (row.part_number ? " · " + row.part_number : "")));
      var rm = mk("button", "tool mini-btn", "移除");
      rm.type = "button";
      rm.disabled = P.bom.rows.length <= 1;
      rm.addEventListener("click", function () {
        P.bom.rows.splice(idx, 1);
        renderBomRows();
      });
      head.appendChild(rm);
      card.appendChild(head);

      var grid = mk("div", "part-row-grid");
      grid.appendChild(fieldWrap("名称 name", textInput("name", row.name, "如 安装板")));
      grid.appendChild(fieldWrap("件号 part_number", textInput("part_number", row.part_number, "如 P-100")));
      var srcSel = makeSelect("source", [["version", "已存项目版本"], ["step", "STEP 路径"]]);
      srcSel.value = row.source || "version";
      srcSel.addEventListener("change", function () {
        row.source = srcSel.value;
        renderBomRows();
      });
      grid.appendChild(fieldWrap("来源", srcSel));
      if ((row.source || "version") === "version") {
        var psel = document.createElement("select");
        psel.setAttribute("data-f", "project");
        P.projects.forEach(function (p) {
          psel.appendChild(option(p.project_id, (p.title || p.project_id) + " (" + p.project_id + ")"));
        });
        if (!psel.options.length) psel.appendChild(option("", "— 无已存项目 —"));
        if (row.project) psel.value = row.project;
        if (!psel.value && psel.options.length) row.project = psel.value;
        psel.addEventListener("change", function () {
          row.project = psel.value;
          var vs = versionsOf(row.project);
          row.version = vs.length ? vs[vs.length - 1].version : "";
          renderBomRows();
        });
        grid.appendChild(fieldWrap("项目 project_id", psel));

        var vsel = document.createElement("select");
        vsel.setAttribute("data-f", "version");
        var vs2 = versionsOf(row.project);
        vs2.forEach(function (m) {
          vsel.appendChild(option(String(m.version), "v" + m.version + (m.status ? " · " + m.status : "")));
        });
        if (!vs2.length) vsel.appendChild(option("", "— 无版本 —"));
        if (row.version !== "" && row.version !== undefined && row.version !== null) vsel.value = String(row.version);
        if (!vsel.value && vsel.options.length) row.version = vsel.options[0].value;
        vsel.addEventListener("change", function () { row.version = vsel.value; });
        grid.appendChild(fieldWrap("版本 version", vsel));
      } else {
        grid.appendChild(fieldWrap("STEP 路径 step_path", textInput("step", row.step, "/abs/path/part.step"), "wide2"));
      }

      var msel = document.createElement("select");
      msel.setAttribute("data-f", "material_id");
      msel.appendChild(option("", "— 缺材料（保留空，不编 0 g）—"));
      ((P.materialsDoc && P.materialsDoc.materials) || []).forEach(function (m) {
        msel.appendChild(option(m.id, m.name + " (" + m.id + ")"));
      });
      if (row.material) msel.value = row.material;
      msel.addEventListener("change", function () { row.material = msel.value; });
      grid.appendChild(fieldWrap("材料 material_id", msel));

      grid.appendChild(fieldWrap("数量 quantity", numInput("quantity", row.quantity, "1")));
      grid.appendChild(fieldWrap("工艺备注 spec_notes", textInput("notes", row.notes, "可选，如 阳极氧化")));
      card.appendChild(grid);

      host.appendChild(card);
      attachRowTracking(card, row, function () {
        var t = head.querySelector(".part-row-title");
        if (t) t.textContent = "BOM 行 " + (idx + 1) + (row.part_number ? " · " + row.part_number : "");
      });
    });
  }

  function collectBomPayload() {
    var parts = [];
    P.bom.rows.forEach(function (row, idx) {
      var item = {
        part_id: "bom-" + (idx + 1),
        name: row.name || row.part_number || "part-" + (idx + 1),
        part_number: (row.part_number || "").trim() || ("PN-" + (idx + 1)),
        quantity: Number(row.quantity) > 0 ? Math.floor(Number(row.quantity)) : 1,
      };
      if (row.material) item.material_id = row.material;
      if (row.notes) item.spec_notes = row.notes;
      if ((row.source || "version") === "version") {
        item.project_id = row.project;
        item.version = parseInt(row.version, 10);
      } else {
        item.step_path = (row.step || "").trim();
      }
      parts.push(item);
    });
    return parts;
  }

  function renderBomResult(bom) {
    var host = $("bom-result");
    wipe(host);
    var inc = bom.incomplete_items_count || 0;

    host.appendChild(kpiStrip([
      ["状态 status", bom.status === "complete" ? "complete" : "incomplete", "total_rows=" + bom.total_rows + " · total_quantity=" + bom.total_quantity, bom.status === "complete" ? "good" : "warnv"],
      ["已知总重 total_mass_known_g", fmtNum(bom.total_mass_known_g) + " g", "只累加完整行（不含 incomplete 行）"],
      ["总重区间 total_mass_range_known_g", bom.total_mass_range_known_g ? fmtRange(bom.total_mass_range_known_g) + " g" : "—", "包络极值（非统计置信区间）"],
      ["缺数据项 incomplete_items_count", String(inc), inc ? "缺数据行：" + (bom.incomplete_part_numbers || []).join(", ") : "全部行完整", inc ? "warnv" : "good"],
      ["已知总体积 total_volume_known_mm3", fmtNum(bom.total_volume_known_mm3) + " mm³", ""],
    ]));

    host.appendChild(banner("info", "总重区间口径说明（total_mass_range_known_g）", [
      "total_mass_range_known_g = 按各完整行材料密度参考区间 min / max 分别累加的包络极值，非统计置信区间；typical（total_mass_known_g）用典型密度计算，故可能不在区间正中。",
      "缺数据（缺几何 / 未知材料 / 缺 material_id）的行：质量留空不编 0 g，不计入 total_mass_known_g，单列于 incomplete_items_count = " + inc + (inc ? "（" + (bom.incomplete_part_numbers || []).join(", ") + "）" : "") + "。",
    ]));

    if (Array.isArray(bom.warnings) && bom.warnings.length) {
      var wb = banner("warn", "warnings（后端原文）", []);
      var wul = mk("ul");
      bom.warnings.forEach(function (w) { wul.appendChild(mk("li", "small", w)); });
      wb.appendChild(wul);
      host.appendChild(wb);
    }

    host.appendChild(mk("h3", null, "BOM 明细表（同件号 + 同材料 + 同几何合并累加数量）"));
    var cols = [
      { label: "No." },
      { label: "件号 part_number" },
      { label: "名称" },
      { label: "材料" },
      { label: "数量", num: true },
      { label: "单件体积 mm³", num: true },
      { label: "包络 bbox mm" },
      { label: "单件质量 g", num: true },
      { label: "小计质量 g", num: true },
      { label: "小计区间 g" },
      { label: "来源几何" },
      { label: "状态" },
      { label: "说明 notes / 缺数据原因" },
    ];
    var rows = (bom.rows || []).map(function (r) {
      var unitMass = r.unit_mass_g === null || r.unit_mass_g === undefined ? "—（留空，不编 0）" : fmtNum(r.unit_mass_g);
      var subMass = r.subtotal_mass_g === null || r.subtotal_mass_g === undefined ? "—（留空，不编 0）" : fmtNum(r.subtotal_mass_g);
      var subRange = r.subtotal_mass_range_g ? fmtRange(r.subtotal_mass_range_g) : "—";
      var statusCell = badge(r.status);
      var note = r.notes || r.process_note || "—";
      var massRangeNote = r.unit_mass_range_g ? "单件区间 " + fmtRange(r.unit_mass_range_g) + " g" : "";
      if (massRangeNote) note = note + " · " + massRangeNote;
      return [
        r.row_no,
        r.part_number,
        r.name || "—",
        r.material_name ? r.material_name + " (" + r.material_id + ")" : "—（无材料）",
        r.quantity,
        r.unit_volume_mm3 === null || r.unit_volume_mm3 === undefined ? "—" : fmtNum(r.unit_volume_mm3),
        Array.isArray(r.bbox_size_mm) ? r.bbox_size_mm.map(fmtNum).join(" × ") : "—",
        unitMass,
        subMass,
        subRange,
        r.geometry_source || "—",
        statusCell,
        note,
      ];
    });
    host.appendChild(table(cols, rows, function (r) {
      if (r[11] && r[11].textContent && r[11].textContent.indexOf("incomplete") >= 0) return "row-unavailable";
      return "";
    }));

    if (inc > 0) {
      var incBox = banner("warn", "incomplete 行明细（缺数据原因，质量留空不编 0 g）", []);
      var ul = mk("ul", "excluded-list");
      (bom.rows || []).forEach(function (r) {
        if (r.status !== "ok") {
          ul.appendChild(mk("li", "small", "行 " + r.row_no + " · " + r.part_number + " · " + (r.name || "") + " · unit_mass_g=" + String(r.unit_mass_g) + " · " + (r.notes || "缺数据")));
        }
      });
      incBox.appendChild(ul);
      host.appendChild(incBox);
    }
    host.appendChild(mk("div", "muted small note", bom.disclaimer || ""));
  }

  async function onBomRun() {
    if (P.bom.busy) return;
    var parts = collectBomPayload();
    for (var i = 0; i < parts.length; i++) {
      if (parts[i].project_id !== undefined && (!parts[i].project_id || !isFinite(parts[i].version))) {
        setStatus("bom-status", "第 " + (i + 1) + " 行缺少项目版本；请选择项目与版本", true);
        return;
      }
      if (parts[i].step_path !== undefined && !parts[i].step_path) {
        setStatus("bom-status", "第 " + (i + 1) + " 行缺少 STEP 路径", true);
        return;
      }
    }
    P.bom.busy = true;
    $("bom-run").disabled = true;
    $("bom-csv").disabled = true;
    setStatus("bom-status", "计算中：真实 STEP/STL 实测体积 × 材料密度库 → BOM 汇总 …", false);
    try {
      var bom = await callJson("/api/v2/assembly/bom", postEnts({ parts: parts, format: "json" }));
      P.bom.result = bom;
      renderBomResult(bom);
      $("bom-csv").disabled = false;
      setStatus("bom-status", "完成：status=" + bom.status + " · total_mass_known_g=" + fmtNum(bom.total_mass_known_g) + " g · incomplete_items_count=" + bom.incomplete_items_count, false);
    } catch (err) {
      setStatus("bom-status", "BOM 生成失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
      var host = $("bom-result");
      wipe(host);
      host.appendChild(banner("fail", "BOM 未生成（诚实报错）", [
        "错误码 " + (err.code || "—") + " · HTTP " + (err.status || "—"),
        err.message,
      ]));
    } finally {
      P.bom.busy = false;
      $("bom-run").disabled = false;
    }
  }

  async function onBomCsv() {
    if (!P.bom.result) return;
    var parts = collectBomPayload();
    setStatus("bom-status", "导出 CSV（UTF-8 BOM）…", false);
    try {
      var res = await fetch("/api/v2/assembly/bom", postEnts({ parts: parts, format: "csv" }));
      if (!res.ok) {
        var j = await res.json().catch(function () { return null; });
        var em = (j && j.error && j.error.message) || ("HTTP " + res.status);
        setStatus("bom-status", "CSV 导出失败：" + em, true);
        return;
      }
      var buf = await res.arrayBuffer();
      var bytes = new Uint8Array(buf);
      var hasBom = bytes.length >= 3 && bytes[0] === 0xEF && bytes[1] === 0xBB && bytes[2] === 0xBF;
      downloadBlob(new Blob([buf], { type: "text/csv;charset=utf-8" }), "bom.csv");
      setStatus("bom-status", "已下载 bom.csv（" + bytes.length + " bytes · UTF-8 BOM " + (hasBom ? "✓ EF BB BF" : "✗ 缺少 BOM") + "）", false);
    } catch (err) {
      setStatus("bom-status", "CSV 导出失败：" + err.message, true);
    }
  }

  // ================================================================== ⑦ CAD BRIDGE (Phase 4)
  // 诚实口径：绝不暗示本机 SolidWorks / AutoCAD 可用；无绿灯样式；执行按钮永远禁用。
  function bridgeTargetName(target) {
    return target === "solidworks" ? "SolidWorks" : (target === "autocad" ? "AutoCAD" : String(target || "—"));
  }

  function bridgeActionOptions(target) {
    if (target === "autocad") {
      return [
        ["open_drawing", "open_drawing（打开 DXF/DWG 图纸）"],
        ["export_pdf", "export_pdf（导出 PDF）"],
      ];
    }
    return [
      ["import_step", "import_step（导入 STEP）"],
      ["export_pdf", "export_pdf（导出 PDF）"],
      ["open_drawing", "open_drawing（打开工程图）"],
    ];
  }

  function bridgeSourceOptions(target) {
    if (target === "autocad") {
      return [["drawing", "DXF / DWG 图纸路径 source_path"]];
    }
    return [
      ["version", "已存项目版本（STEP）"],
      ["step", "STEP 文件路径 step_path"],
    ];
  }

  function bridgeSyncSourceField() {
    var source = $("bridge-source").value;
    var isVersion = source === "version";
    $("bridge-project-field").classList.toggle("hidden", !isVersion);
    $("bridge-path-field").classList.toggle("hidden", isVersion);
    var target = $("bridge-target").value;
    $("bridge-path-label").textContent = target === "autocad"
      ? "DXF / DWG 文件绝对路径 source_path"
      : "STEP 文件绝对路径 step_path";
    $("bridge-path").placeholder = target === "autocad"
      ? "/absolute/path/to/drawing.dxf（或 .dwg）"
      : "/absolute/path/to/part.step";
  }

  function bridgeSyncControls(reset) {
    if (!$("bridge-target")) return;
    var target = $("bridge-target").value;

    var actSel = $("bridge-action");
    var prevAct = reset ? null : actSel.value;
    var acts = bridgeActionOptions(target);
    wipe(actSel);
    acts.forEach(function (o) { actSel.appendChild(option(o[0], o[1])); });
    if (prevAct && acts.some(function (o) { return o[0] === prevAct; })) actSel.value = prevAct;

    var srcSel = $("bridge-source");
    var prevSrc = reset ? null : srcSel.value;
    var srcs = bridgeSourceOptions(target);
    wipe(srcSel);
    srcs.forEach(function (o) { srcSel.appendChild(option(o[0], o[1])); });
    if (prevSrc && srcs.some(function (o) { return o[0] === prevSrc; })) srcSel.value = prevSrc;

    bridgeSyncSourceField();
    bridgeMarkDirty();
  }

  function collectBridgePayload() {
    var target = $("bridge-target").value;
    var action = $("bridge-action").value;
    var source = $("bridge-source").value;
    var body = { target: target, action: action };
    if (source === "version") {
      var key = $("bridge-project").value;
      if (!key || key.indexOf("::") < 0) {
        var e1 = new Error("请选择已存项目版本（需要已生成 STEP 的版本）");
        e1.code = "NO_PROJECT_VERSION";
        throw e1;
      }
      var pp = key.split("::");
      body.project_id = pp[0];
      body.version = parseInt(pp[1], 10);
    } else {
      var path = ($("bridge-path").value || "").trim();
      if (!path) {
        var e2 = new Error(source === "step" ? "请填写 STEP 文件的绝对路径" : "请填写 DXF / DWG 图纸文件的绝对路径");
        e2.code = "NO_PATH";
        throw e2;
      }
      if (source === "step") body.step_path = path;
      else body.source_path = path;
    }
    return body;
  }

  function bridgeMarkDirty() {
    var btn = $("bridge-bundle-btn");
    if (!btn) return;
    var key = "";
    try { key = JSON.stringify(collectBridgePayload()); } catch (e) { key = ""; }
    var same = !!P.bridge.plan && !!key && key === P.bridge.planKey;
    btn.disabled = !same;
    if (P.bridge.plan && !same) {
      setStatus("bridge-status-line", "输入已变更：请重新点击「生成 dry-run 计划」后再导出脚本包。", false);
    }
  }

  function renderBridgeTargetCard(target, cap, st) {
    var available = !!(cap && cap.available);
    var card = mk("div", "bridge-target-card" + (available ? " probe-only" : ""));
    var head = mk("div", "bridge-target-head");
    head.appendChild(mk("span", "bridge-target-name", bridgeTargetName(target) + " · " + ((cap && cap.prog_id) || "—")));
    head.appendChild(mk("span", available ? "bridge-badge-warn" : "bridge-badge-off",
      available ? "探测到 COM 环境（尚未验证连接 · 执行默认关闭）" : "不可用 / 未连接"));
    card.appendChild(head);
    card.appendChild(kvGrid([
      ["available", String(available)],
      ["连接状态", available ? "未验证连接（执行默认关闭）" : "不可用 / 未连接"],
      ["reasons[]", (cap && cap.reasons && cap.reasons.length) ? cap.reasons.join(", ") : "(none)"],
      ["execution_enabled", String(!!(st && st.execution_enabled))],
      ["agent_enabled", String(!!(st && st.agent_enabled))],
      ["pywin32_available", String(!!(cap && cap.pywin32_available))],
      ["installed", String(!!(cap && cap.installed))],
      ["registry_progid_found", cap ? String(cap.registry_progid_found) : "—"],
      ["process_running", cap ? String(cap.process_running) : "—"],
      ["requires_real_machine_verification", String(!!(cap && cap.requires_real_machine_verification))],
    ]));
    var chips = mk("div", "reason-chips");
    var reasons = (cap && cap.reasons) || [];
    reasons.forEach(function (r) { chips.appendChild(mk("span", "reason-chip", r)); });
    card.appendChild(chips);
    if (cap && cap.honesty_note) card.appendChild(mk("div", "muted small bridge-honesty-note", cap.honesty_note));
    return card;
  }

  function renderBridgeStatus(st) {
    var anyAvail = !!(st && st.any_target_available);
    var summary = $("bridge-status-summary");
    if (summary) {
      summary.textContent = anyAvail ? "探测到 COM 环境（尚未验证连接 · 执行默认关闭）" : "未连接 / 不可用";
      summary.className = anyAvail ? "bridge-badge-warn" : "bridge-badge-off";
    }
    var meta = $("bridge-status-meta");
    if (meta) {
      wipe(meta);
      var plat = (st && st.platform) || {};
      var rows = [
        ["platform", String(plat.platform || "—") + (plat.is_windows ? "（Windows）" : "（非 Windows）")],
        ["execution_enabled", String(!!(st && st.execution_enabled))],
        ["agent_enabled", String(!!(st && st.agent_enabled))],
        ["any_target_available", String(anyAvail)],
        ["requires_real_machine_verification", String(!!(st && st.requires_real_machine_verification))],
        ["probe_mode", String((st && st.probe_mode) || "—")],
      ];
      var agent = (st && st.agent) || null;
      if (agent) {
        rows.push(["agent.bind_host", String(agent.bind_host)]);
        rows.push(["agent.auto_start", String(!!agent.auto_start)]);
        rows.push(["agent.listens_on_network", String(!!agent.listens_on_network)]);
      }
      rows.forEach(function (pair) {
        var sp = mk("span", "bridge-meta-item");
        sp.appendChild(mk("span", null, pair[0] + ": "));
        sp.appendChild(mk("b", null, pair[1]));
        meta.appendChild(sp);
      });
    }
    var host = $("bridge-targets");
    if (host) {
      wipe(host);
      ["solidworks", "autocad"].forEach(function (t) {
        var cap = (st && st.targets && st.targets[t]) || null;
        host.appendChild(renderBridgeTargetCard(t, cap, st));
      });
    }
    var note = $("bridge-status-note");
    if (note) note.textContent = (st && st.honesty_note) || "";
  }

  async function loadBridgeStatus() {
    if (!$("bridge-status-summary")) return;
    $("bridge-status-summary").textContent = "探测中…";
    $("bridge-status-summary").className = "bridge-badge-off";
    try {
      var st = await callJson("/api/v2/bridge/status");
      P.bridge.status = st;
      renderBridgeStatus(st);
      setStatus("bridge-status-line", "本机探测完成：未连接 / 不可用（execution_enabled=" + String(!!st.execution_enabled) + " · agent_enabled=" + String(!!st.agent_enabled) + "）；仅可生成 dry-run 计划与脚本包。", false);
    } catch (err) {
      P.bridge.status = null;
      $("bridge-status-summary").textContent = "探测失败";
      setStatus("bridge-status-line", "读取桥接状态失败：" + err.message, true);
    }
  }

  function renderBridgePlan(res) {
    var host = $("bridge-result");
    wipe(host);
    var src = res.source || {};
    host.appendChild(banner("warn", "dry-run 计划（executed=false · 未执行任何 CAD · 需真机验证）", [
      "target=" + res.target + " · 源 " + (src.filename || "—") + " · 签名 " + (src.signature_checked || "—") + " · geometry_verified=false",
      "machine_can_execute=" + String(!!res.machine_can_execute) + " · blocked_reasons: " + ((res.blocked_reasons && res.blocked_reasons.length) ? res.blocked_reasons.join(", ") : "(none)"),
      res.honesty_note || "",
    ]));
    host.appendChild(kpiStrip([
      ["target", res.target, "dry_run=true", ""],
      ["executed", String(!!res.executed), "零假成功", res.executed ? "bad" : "warnv"],
      ["operations", String((res.operations || []).length), "dry-run 步骤", ""],
      ["machine_can_execute", String(!!res.machine_can_execute), "未连接本机 CAD", res.machine_can_execute ? "warnv" : "bad"],
    ]));
    var opsBox = mk("div", "bridge-ops");
    (res.operations || []).forEach(function (op, idx) {
      var card = mk("div", "bridge-op-card");
      var h = mk("div", "bridge-op-head");
      h.appendChild(mk("span", "bridge-op-title", "Operation " + (idx + 1) + "/" + res.operations.length + ": " + op.action));
      h.appendChild(mk("span", "badge warn", "dry_run · 未执行"));
      h.appendChild(mk("span", "muted small", "language=" + (op.language || "—")));
      card.appendChild(h);
      card.appendChild(mk("div", "muted small", op.verification_note || "需真机验证"));
      var ol = mk("ol", "bridge-steps");
      (op.steps || []).forEach(function (s) { ol.appendChild(mk("li", "small", s)); });
      card.appendChild(ol);
      var bits = [];
      if (op.api_calls && op.api_calls.length) bits.push("api_calls: " + op.api_calls.join(", "));
      if (op.commands && op.commands.length) bits.push("commands: " + op.commands.join(", "));
      if (op.output_path) bits.push("output_path: " + op.output_path);
      if (bits.length) card.appendChild(mk("div", "muted small mono bridge-op-meta", bits.join(" · ")));
      card.appendChild(mk("div", "transform-label", "脚本代码预览（dry-run 草案，未执行）"));
      var pre = mk("pre", "code-preview");
      if (idx === 0) pre.id = "bridge-script-preview";
      pre.textContent = op.primary_script || "";
      card.appendChild(pre);
      var scripts = op.scripts || {};
      Object.keys(scripts).forEach(function (lang) {
        if (scripts[lang] === op.primary_script) return;
        var det = document.createElement("details");
        det.appendChild(mk("summary", null, "其他脚本草案：" + lang));
        var p2 = mk("pre", "code-preview");
        p2.textContent = scripts[lang];
        det.appendChild(p2);
        card.appendChild(det);
      });
      opsBox.appendChild(card);
    });
    host.appendChild(opsBox);
    var note = mk("div", "banner info");
    note.appendChild(mk("div", "banner-title", "脚本包说明"));
    note.appendChild(mk("div", "small", "点击「一键导出 dry-run 脚本包 (.zip)」调用 POST /api/v2/bridge/export-bundle：包内脚本用 <SOURCE_PATH> / <OUTPUT_PATH> 占位符，不含 token / 密钥 / 本机绝对路径；需在真机替换占位符后再验证。"));
    host.appendChild(note);
  }

  async function onBridgePlan() {
    if (P.bridge.busy) return;
    var body;
    try {
      body = collectBridgePayload();
    } catch (err) {
      setStatus("bridge-status-line", err.message, true);
      return;
    }
    P.bridge.busy = true;
    $("bridge-plan-btn").disabled = true;
    $("bridge-bundle-btn").disabled = true;
    wipe($("bridge-notice"));
    setStatus("bridge-status-line", "生成 dry-run 计划中（POST /api/v2/bridge/plan，不执行任何 CAD）…", false);
    try {
      var res = await callJson("/api/v2/bridge/plan", postEnts(body));
      P.bridge.plan = res;
      P.bridge.planKey = JSON.stringify(body);
      renderBridgePlan(res);
      $("bridge-bundle-btn").disabled = false;
      var acts = (res.operations || []).map(function (o) { return o.action; }).join(", ");
      setStatus("bridge-status-line", "完成：target=" + res.target + " · actions=" + acts + " · executed=false · dry_run=true（未执行任何 CAD）", false);
    } catch (err) {
      P.bridge.plan = null;
      P.bridge.planKey = "";
      $("bridge-bundle-btn").disabled = true;
      setStatus("bridge-status-line", "生成失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
      var host = $("bridge-result");
      wipe(host);
      host.appendChild(banner("fail", "dry-run 计划生成失败（诚实报错，未执行任何 CAD）", [
        "错误码 " + (err.code || "—") + " · HTTP " + (err.status || "—"),
        err.message,
      ]));
    } finally {
      P.bridge.busy = false;
      $("bridge-plan-btn").disabled = false;
    }
  }

  function renderBridgeBundleNotice(fname, size, entries) {
    var host = $("bridge-notice");
    if (!host) return;
    wipe(host);
    host.appendChild(banner("info", "已导出 dry-run 脚本包：" + fname, [
      "大小 " + size + " bytes · 条目：" + entries.join(", "),
      "包内只有 dry-run 草案文本 / 脚本，不含 token、密钥或本机绝对路径；<SOURCE_PATH> / <OUTPUT_PATH> 需在真机替换后再核对。",
    ]));
  }

  async function onBridgeBundle() {
    if (P.bridge.busy) return;
    var body;
    try {
      body = collectBridgePayload();
    } catch (err) {
      setStatus("bridge-status-line", err.message, true);
      return;
    }
    P.bridge.busy = true;
    $("bridge-bundle-btn").disabled = true;
    setStatus("bridge-status-line", "打包 dry-run 脚本包中（POST /api/v2/bridge/export-bundle，零执行）…", false);
    try {
      var res = await fetch("/api/v2/bridge/export-bundle", postEnts(body));
      if (!res.ok) {
        var j = await res.json().catch(function () { return null; });
        var em = (j && j.error && j.error.message) || ("HTTP " + res.status);
        var ec = (j && j.error && j.error.code) || "";
        var err = new Error(em);
        err.code = ec;
        err.status = res.status;
        throw err;
      }
      var blob = await res.blob();
      var cd = res.headers.get("Content-Disposition") || "";
      var m = /filename="([^"]+)"/.exec(cd);
      var fname = m ? m[1] : ("bridge_bundle_" + body.target + ".zip");
      var entries = (res.headers.get("X-Bridge-Bundle-Entries") || "").split(",").filter(function (x) { return !!x; });
      downloadBlob(blob, fname);
      renderBridgeBundleNotice(fname, blob.size, entries);
      setStatus("bridge-status-line", "已导出 dry-run 脚本包：" + fname + "（" + blob.size + " bytes · " + entries.length + " 个文件：" + entries.join(", ") + " · executed=false）", false);
    } catch (err2) {
      setStatus("bridge-status-line", "导出失败：" + err2.message + (err2.code ? " (" + err2.code + ")" : ""), true);
    } finally {
      P.bridge.busy = false;
      bridgeMarkDirty();
    }
  }

  // ================================================================== ⑧ TEMPLATES & KNOWLEDGE BASE (B3)
  function numVal(id) {
    var node = $(id);
    if (!node) return null;
    var v = node.value;
    if (v === "" || v === null || v === undefined) return null;
    var n = Number(v);
    return isFinite(n) ? n : null;
  }

  function renderTemplateList() {
    var host = $("tpl-list");
    if (!host) return;
    wipe(host);
    var doc = P.tpl.doc;
    var list = (doc && doc.templates) || [];
    $("tpl-count").textContent = list.length + " 个模板";
    if (!list.length) {
      host.appendChild(mk("div", "muted small", "暂无模板"));
      return;
    }
    list.forEach(function (t) {
      var item = mk("button", "tpl-item" + (P.tpl.selected === t.id ? " active" : ""));
      item.type = "button";
      item.setAttribute("data-tpl-id", t.id);
      item.appendChild(mk("div", "tpl-item-name", t.name + "（" + t.id + "）"));
      item.appendChild(mk("div", "tpl-item-sub", (t.name_en || "") + " · " + ((t.process_tags || []).join(", "))));
      item.appendChild(mk("div", "tpl-item-desc", t.summary || ""));
      item.addEventListener("click", function () { loadTemplateDetail(t.id); });
      host.appendChild(item);
    });
  }

  async function loadTemplates(keepSelection) {
    try {
      var doc = await callJson("/api/v2/templates");
      P.tpl.doc = doc;
      if (!keepSelection || !P.tpl.selected) {
        P.tpl.selected = (doc.templates && doc.templates[0] && doc.templates[0].id) || "";
      }
      renderTemplateList();
      setStatus("tpl-status", "已加载 " + doc.count + " 个参数化模板（" + (doc.title || "part_templates") + "）", false);
      if (P.tpl.selected) await loadTemplateDetail(P.tpl.selected);
    } catch (err) {
      P.tpl.doc = null;
      wipe($("tpl-list"));
      $("tpl-list").appendChild(banner("fail", "模板列表加载失败", [err.message + (err.code ? " (" + err.code + ")" : "")]));
      setStatus("tpl-status", "加载失败：" + err.message, true);
    }
  }

  async function loadTemplateDetail(id) {
    P.tpl.selected = id;
    var buttons = document.querySelectorAll("#tpl-list .tpl-item");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].classList.toggle("active", buttons[i].getAttribute("data-tpl-id") === id);
    }
    setStatus("tpl-status", "加载模板详情 " + id + " …", false);
    try {
      var d = await callJson("/api/v2/templates/" + encodeURIComponent(id));
      P.tpl.detail = d;
      renderTemplateDetail(d);
      var ad = d.analytic_default || {};
      setStatus("tpl-status", "模板 " + id + " 默认参数已解析试算：bbox " + fmtVec(ad.bbox_size_mm) + " mm · volume " + fmtNum(ad.volume_mm3) + " mm³（纯数学预览，不含建模）", false);
    } catch (err) {
      setStatus("tpl-status", "模板详情加载失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
    }
  }

  function renderTemplateDetail(d) {
    var host = $("tpl-detail");
    wipe(host);
    var t = d.template || {};
    host.appendChild(banner("info", "模板 " + (t.name || "") + "（" + (t.id || "") + "）", [
      t.description || t.summary || "",
      "解析预览为纯数学值、不含建模（analytic_default 仅用于默认参数核对）；真实建模校验走 build_template，越界或跨参数冲突会返回结构化错误、不静默修数。",
    ]));
    host.appendChild(kpiStrip([
      ["template_id", t.id || "—", t.name_en || "", ""],
      ["process_tags", (t.process_tags || []).join(", ") || "—", "适用工艺", ""],
      ["expected_solid_count", String(d.expected_solid_count), "期望实体数", ""],
      ["analytic volume mm³", fmtNum((d.analytic_default || {}).volume_mm3), "纯数学解析预览", ""],
    ]));
    host.appendChild(mk("div", "tpl-section-title", "参数 schema（" + ((t.parameters || []).length) + " 项）"));
    var prow = (t.parameters || []).map(function (p) {
      return [p.name, p.label || "—", p.type || "—", p.unit || "—", fmtNum(p.default), fmtNum(p.min), fmtNum(p.max), p.description || ""];
    });
    host.appendChild(table([
      { label: "参数名" }, { label: "标签" }, { label: "类型" }, { label: "单位" },
      { label: "默认", num: true }, { label: "min", num: true }, { label: "max", num: true }, { label: "说明" },
    ], prow));
    host.appendChild(mk("div", "tpl-section-title", "跨参数约束（" + ((t.constraints || []).length) + " 条）"));
    if ((t.constraints || []).length) {
      var crow = t.constraints.map(function (c) { return [c.id || "—", c.expr || "—", c.message || ""]; });
      host.appendChild(table([{ label: "constraint_id" }, { label: "表达式" }, { label: "原因" }], crow));
    } else {
      host.appendChild(mk("div", "muted small", "无跨参数约束。"));
    }
    host.appendChild(mk("div", "tpl-section-title", "默认参数 default_params（GET /api/v2/templates/" + (t.id || "") + "）"));
    var dp = [];
    var defs = d.default_params || {};
    Object.keys(defs).forEach(function (k) { dp.push([k, fmtNum(defs[k])]); });
    host.appendChild(kvGrid(dp));
    host.appendChild(mk("div", "tpl-section-title", "一键校验 / 试算提示"));
    var ad = d.analytic_default || {};
    host.appendChild(banner("warn", "校验 / 试算提示（默认参数解析核对，不是真机建模）", [
      "bbox " + fmtVec(ad.bbox_size_mm) + " mm · volume " + fmtNum(ad.volume_mm3) + " mm³ · solid_count " + fmtNum(ad.solid_count),
      d.note || "",
    ]));
    var recheck = mk("button", "tool", "重新校验 / 试算默认参数");
    recheck.type = "button";
    recheck.addEventListener("click", function () { loadTemplateDetail(t.id); });
    host.appendChild(recheck);
    host.appendChild(mk("div", "tpl-section-title", "工程说明"));
    var ul = mk("ul", "tpl-notes");
    (t.engineering_notes || []).forEach(function (n) { ul.appendChild(mk("li", null, n)); });
    host.appendChild(ul);
  }

  async function loadKb(cat) {
    P.tpl.kbCat = cat || "";
    var buttons = document.querySelectorAll("#kb-filters .kb-filter");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].classList.toggle("active", buttons[i].getAttribute("data-kb-cat") === P.tpl.kbCat);
    }
    var url = "/api/v2/knowledge-base/rules" + (P.tpl.kbCat ? "?category=" + encodeURIComponent(P.tpl.kbCat) : "");
    setStatus("kb-status", "加载工程规则知识库" + (P.tpl.kbCat ? "（category=" + P.tpl.kbCat + "）" : "（全部）") + " …", false);
    try {
      var doc = await callJson(url);
      P.tpl.kb = doc;
      renderKb(doc);
      setStatus("kb-status", "已加载 " + doc.count + " 条规则（全库 " + doc.total_rules + " 条，可机检 " + doc.checkable_count + " 条）" + (P.tpl.kbCat ? " · 过滤 category=" + P.tpl.kbCat : ""), false);
    } catch (err) {
      setStatus("kb-status", "知识库加载失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
    }
  }

  function renderKb(doc) {
    var host = $("kb-result");
    wipe(host);
    $("kb-summary").textContent = "当前 " + doc.count + " 条 / 全库 " + doc.total_rules + " 条 · 可机检 " + doc.checkable_count + " 条";
    $("kb-disclaimer").textContent = "⚠ " + (doc.disclaimer || "") + " " + (doc.note || "");
    var rows = (doc.rules || []).map(function (r) {
      var sevCls = r.severity === "critical" ? "fail" : (r.severity === "warn" ? "warn" : "info");
      var sev = mk("span", "badge " + sevCls, r.severity || "—");
      return [r.rule_id, sev, r.category || "—", r.title || "—", r.condition_summary || "—", r.recommended_range || "—", r.checkable ? "可机检" : "参考"];
    });
    host.appendChild(table([
      { label: "rule_id" }, { label: "severity" }, { label: "category" }, { label: "标题" },
      { label: "触发条件" }, { label: "推荐范围" }, { label: "机检" },
    ], rows));
  }

  // ================================================================== ⑨ ESTIMATE & COMPARE (B5/B6)
  function renderCostResult(res) {
    var host = $("cost-result");
    wipe(host);
    host.appendChild(banner("warn", "公开经验参考估算 · 非实时商业报价", [
      res.disclaimer || "",
      "is_estimate=" + String(!!res.is_estimate) + " · is_price_quote=" + String(!!res.is_price_quote) + " · basis=" + (res.basis || "—") + " · currency=" + (res.currency || "—"),
      (res.process_label || res.process || "") + " · material " + (res.material_id || "—") + " · quantity " + fmtNum(res.quantity),
    ]));
    var uc = res.unit_cost || {};
    var tc = res.total_cost || {};
    host.appendChild(kpiStrip([
      ["单件参考 mid (CNY)", fmtNum(uc.mid), "min " + fmtNum(uc.min) + " – max " + fmtNum(uc.max), ""],
      ["总价参考 mid (CNY)", fmtNum(tc.mid), "min " + fmtNum(tc.min) + " – max " + fmtNum(tc.max), ""],
      ["工艺 process", res.process_label || res.process || "—", "quantity " + fmtNum(res.quantity), ""],
      ["非实时商业报价", "is_price_quote=false", "公开经验参考估算", "warnv"],
    ]));
    var bd = res.breakdown || {};
    var pu = bd.per_unit || {};
    host.appendChild(mk("div", "tpl-section-title", "分项 breakdown.per_unit（CNY）"));
    var puRows = [];
    Object.keys(pu).forEach(function (k) {
      var v = pu[k] || {};
      puRows.push([k, fmtNum(v.min), fmtNum(v.mid), fmtNum(v.max)]);
    });
    host.appendChild(table([{ label: "分项" }, { label: "min", num: true }, { label: "mid", num: true }, { label: "max", num: true }], puRows));
    var ot = bd.one_time || {};
    if (Object.keys(ot).length) {
      host.appendChild(mk("div", "tpl-section-title", "一次性费用 breakdown.one_time（CNY）"));
      var otRows = [];
      Object.keys(ot).forEach(function (k) {
        var v = ot[k] || {};
        otRows.push([k, fmtNum(v.min), fmtNum(v.mid), fmtNum(v.max)]);
      });
      host.appendChild(table([{ label: "一次性分项" }, { label: "min", num: true }, { label: "mid", num: true }, { label: "max", num: true }], otRows));
    }
    var inter = bd.intermediate || {};
    if (Object.keys(inter).length) {
      host.appendChild(mk("div", "tpl-section-title", "中间量 breakdown.intermediate"));
      var ikv = [];
      Object.keys(inter).forEach(function (k) {
        var v = inter[k] || {};
        ikv.push(["intermediate." + k, "min " + fmtNum(v.min) + " / mid " + fmtNum(v.mid) + " / max " + fmtNum(v.max)]);
      });
      host.appendChild(kvGrid(ikv));
    }
    host.appendChild(mk("div", "tpl-section-title", "假设 assumptions"));
    var ul = mk("ul", "tpl-notes");
    (res.assumptions || []).forEach(function (a) { ul.appendChild(mk("li", null, a)); });
    host.appendChild(ul);
    host.appendChild(mk("div", "tpl-section-title", "不确定性 uncertainty / 来源 source_note"));
    host.appendChild(kvGrid([["uncertainty", res.uncertainty || "—"], ["source_note", res.source_note || "—"], ["formula", bd.formula || "—"]]));
  }

  async function onCostRun() {
    if (P.est.busy) return;
    var body = {
      process: $("cost-process").value,
      material_id: $("cost-material").value,
      volume_mm3: numVal("cost-volume"),
      surface_area_mm2: numVal("cost-surface"),
      quantity: Math.max(1, Math.round(numVal("cost-qty") || 1)),
    };
    var bx = numVal("cost-bx");
    var by = numVal("cost-by");
    var bz = numVal("cost-bz");
    if (bx !== null && by !== null && bz !== null) body.bbox_size_mm = [bx, by, bz];
    if (body.process === "fdm_3d_print") {
      body.infill_fraction = 0.2;
      body.shell_thickness_mm = 1.2;
    }
    P.est.busy = true;
    $("cost-run").disabled = true;
    setStatus("cost-status", "估算中：POST /api/v2/engineering/cost-estimate …", false);
    try {
      var res = await callJson("/api/v2/engineering/cost-estimate", postEnts(body));
      P.est.cost = res;
      renderCostResult(res);
      setStatus("cost-status", "完成：" + (res.process_label || res.process) + " · 单件 mid " + fmtNum((res.unit_cost || {}).mid) + " " + (res.currency || "CNY") + "（公开经验参考估算，非实时商业报价）", false);
    } catch (err) {
      setStatus("cost-status", "估算失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
    } finally {
      P.est.busy = false;
      $("cost-run").disabled = false;
    }
  }

  async function loadFeaStatus() {
    var host = $("fea-status");
    if (!host) return;
    try {
      var st = await callJson("/api/v2/engineering/fea-status");
      P.est.fea = st;
      wipe(host);
      var avail = !!st.available;
      host.appendChild(banner(avail ? "info" : "warn", "FEA 求解器探测：available=" + String(avail) + " · fea_executed=" + String(!!st.fea_executed) + " · reasons: " + ((st.reasons || []).join(", ") || "(none)"), [
        "诚实口径：本系统只探测求解器可执行文件是否存在，尚未接入 3D 网格划分/求解管线，绝不冒充已执行有限元分析。",
        st.execution_note || "",
        st.disclaimer || "",
      ]));
      var chips = mk("div", "reason-chips");
      (st.reasons || []).forEach(function (r) { chips.appendChild(mk("span", "reason-chip", r)); });
      host.appendChild(chips);
    } catch (err) {
      wipe(host);
      host.appendChild(banner("fail", "FEA 探测失败", [err.message + (err.code ? " (" + err.code + ")" : "")]));
    }
  }

  function renderStressResult(res) {
    var host = $("stress-result");
    wipe(host);
    host.appendChild(banner("warn", "一阶梁理论解析参考 · 未执行 3D 有限元网格求解", [
      res.disclaimer || "",
      "status=" + (res.status || "—") + " · solver=" + (res.solver || "—") + " · is_estimate=" + String(!!res.is_estimate) + " · fea_executed=" + String(!!res.fea_executed) + " · fea_solver_available=" + String(!!res.fea_solver_available),
    ]));
    var r = res.results || {};
    var sfCls = (r.safety_factor !== null && r.safety_factor !== undefined && r.safety_factor < 1) ? "bad" : "good";
    host.appendChild(kpiStrip([
      ["最大应力 MPa", fmtNum(r.max_stress_mpa), r.stress_type || "", ""],
      [r.deflection_label || "最大挠度 mm", fmtNum(r.max_deflection_mm), "mm", ""],
      ["安全系数 safety_factor", fmtNum(r.safety_factor), "对比强度参考值", sfCls],
      ["assessment", res.assessment || "—", res.load_case_type || "", ""],
    ]));
    var mr = res.material_reference || {};
    host.appendChild(kvGrid([
      ["status / solver", (res.status || "—") + " / " + (res.solver || "—")],
      ["max_bending_moment_nmm", fmtNum(r.max_bending_moment_nmm)],
      ["stress_type", r.stress_type || "—"],
      ["axial_direction", r.axial_direction || "—"],
      ["material", (mr.name || "—") + " · E=" + fmtNum(mr.youngs_modulus_mpa) + " MPa · 强度参考=" + fmtNum(mr.strength_mpa) + " MPa"],
    ]));
    if ((res.warnings || []).length) {
      var wb = mk("div", "banner warn");
      wb.appendChild(mk("div", "banner-title", "警告 warnings"));
      res.warnings.forEach(function (w) { wb.appendChild(mk("div", null, "· " + w)); });
      host.appendChild(wb);
    }
    host.appendChild(mk("div", "tpl-section-title", "假设 assumptions"));
    var ul = mk("ul", "tpl-notes");
    (res.assumptions || []).forEach(function (a) { ul.appendChild(mk("li", null, a)); });
    host.appendChild(ul);
    host.appendChild(mk("div", "tpl-section-title", "不确定性 / 结论"));
    host.appendChild(kvGrid([["uncertainty", res.uncertainty || "—"], ["message", res.message || "—"]]));
  }

  async function onStressRun() {
    if (P.est.busy) return;
    var body = {
      load_case: {
        type: $("stress-type").value,
        load_n: numVal("stress-load"),
        length_mm: numVal("stress-length"),
        section: { type: "rectangle", b_mm: numVal("stress-b"), h_mm: numVal("stress-h") },
        material_id: $("stress-material").value,
      },
    };
    P.est.busy = true;
    $("stress-run").disabled = true;
    setStatus("stress-status", "计算中：POST /api/v2/engineering/analytical-stress（一阶解析公式，非 3D FEA）…", false);
    try {
      var res = await callJson("/api/v2/engineering/analytical-stress", postEnts(body));
      P.est.stress = res;
      renderStressResult(res);
      var r = res.results || {};
      setStatus("stress-status", "完成：" + (res.load_case_type || "") + " 名义最大应力 " + fmtNum(r.max_stress_mpa) + " MPa · 安全系数 " + fmtNum(r.safety_factor) + "（analytical_estimate，未执行 3D 有限元网格求解）", false);
    } catch (err) {
      setStatus("stress-status", "计算失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
    } finally {
      P.est.busy = false;
      $("stress-run").disabled = false;
    }
  }

  function renderMatrixResult(d) {
    var host = $("mx-result");
    wipe(host);
    var proc = d.process || {};
    host.appendChild(banner("info", "多方案对比矩阵 · " + (d.family_title || d.family) + "（" + d.family + "）· goal=" + (d.goal || "—"), [
      "材料 " + (d.material_id || "—") + " · 工艺 " + (proc.resolved || "—") + "（" + (proc.label || "—") + "） · 统一数量 quantity=" + fmtNum(d.quantity) + " · goal_label=" + (d.goal_label || "—"),
      (d.disclaimers || {}).general || "",
    ]));
    var variants = d.variants || [];
    var paretoFront = variants.filter(function (v) { return (v.pareto || {}).is_pareto_optimal; }).map(function (v) { return v.variant_id; });
    var cov0 = (variants[0] || {}).coverage_ratio || {};
    host.appendChild(kpiStrip([
      ["方案数", String(d.variant_count || variants.length), "真实 build123d 建模", ""],
      ["覆盖率 coverage_ratio", cov0.fraction || "—", "权重 " + fmtNum(cov0.available_weight) + "/" + fmtNum(cov0.total_weight) + " = " + fmtNum(cov0.ratio), ""],
      ["帕累托前沿", paretoFront.join(", ") || "—", "is_pareto_optimal=true", ""],
      ["common_score", "见下表", "公平对比：只按共同可用指标", "warnv"],
    ]));
    var rows = variants.map(function (v) {
      var p = v.pareto || {};
      var pBadge = mk("span", "badge " + (p.is_pareto_optimal ? "pass" : "mut"), p.is_pareto_optimal ? "帕累托前沿" : "被支配");
      var dom = (p.dominated_by || []).join(", ");
      var m = v.metrics || {};
      var dl = v.delta_vs_baseline || {};
      return [
        v.variant_id + " · " + (v.label || ""),
        fmtNum(v.total_score),
        fmtNum(v.common_score),
        (v.coverage_ratio || {}).fraction || "—",
        pBadge,
        dom || "—",
        fmtNum(m.mass_g),
        fmtNum(m.cost_mid_cny),
        fmtNum(m.total_cost_mid_cny),
        dl.is_baseline ? "基线" : (dl.mass_delta_pct === null || dl.mass_delta_pct === undefined ? "—" : fmtNum(dl.mass_delta_pct) + "%"),
        dl.is_baseline ? "基线" : (dl.cost_mid_delta_pct === null || dl.cost_mid_delta_pct === undefined ? "—" : fmtNum(dl.cost_mid_delta_pct) + "%"),
      ];
    });
    host.appendChild(table([
      { label: "方案 variant" }, { label: "total_score", num: true }, { label: "common_score", num: true }, { label: "覆盖率" },
      { label: "帕累托" }, { label: "dominated_by" }, { label: "质量 g", num: true }, { label: "单件成本 mid CNY", num: true },
      { label: "总价 mid CNY", num: true }, { label: "Δ质量", num: true }, { label: "Δ成本", num: true },
    ], rows));
    if (d.partial_coverage_warning && d.partial_coverage_warning.present) {
      host.appendChild(banner("warn", "部分覆盖警告 partial_coverage_warning", [
        d.partial_coverage_warning.message || "",
        "共同可用指标 common_metric_keys: " + ((d.common_metric_keys || []).join(", ") || "—"),
      ]));
    }
    host.appendChild(banner("warn", "诚实声明 honesty_note（带筋低分 ≠ 带筋更差）", [d.honesty_note || ""]));
    var notes = d.honesty_notes || [];
    if (notes.length) {
      var ul = mk("ul", "tpl-notes");
      notes.forEach(function (n) { ul.appendChild(mk("li", null, n)); });
      host.appendChild(ul);
    }
    var dis = d.disclaimers || {};
    host.appendChild(mk("div", "tpl-section-title", "声明 disclaimers"));
    host.appendChild(kvGrid([
      ["cost", dis.cost || "—"],
      ["stress", dis.stress || "—"],
      ["coverage", "unavailable 项从分母排除、绝不按 0 分计；每方案覆盖率如 7/13 见上表。"],
    ]));
  }

  async function onMatrixRun(preset) {
    if (P.est.busy) return;
    var body = { family: preset.family, goal: preset.goal, quantity: preset.qty };
    P.est.busy = true;
    var btns = document.querySelectorAll("#matrix-card .mx-preset");
    for (var i = 0; i < btns.length; i++) btns[i].disabled = true;
    setStatus("mx-status", "计算中：POST /api/v2/variants/compare-matrix（" + body.family + " · " + body.goal + " · q=" + body.quantity + "，真实 build123d 沙箱建模约数秒）…", false);
    try {
      var d = await callJson("/api/v2/variants/compare-matrix", postEnts(body));
      P.est.matrix = d;
      renderMatrixResult(d);
      var front = (d.variants || []).filter(function (v) { return (v.pareto || {}).is_pareto_optimal; }).map(function (v) { return v.variant_id; });
      setStatus("mx-status", "完成：" + d.family + " · goal=" + d.goal + " · quantity=" + d.quantity + " · 帕累托前沿 [" + front.join(", ") + "] · honesty_note 已展示", false);
    } catch (err) {
      setStatus("mx-status", "对比失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
    } finally {
      P.est.busy = false;
      for (var j = 0; j < btns.length; j++) btns[j].disabled = false;
    }
  }

  // ================================================================== ⑩ TOLERANCE & FITS (B7)
  async function loadIsoFits(fit, diameterText) {
    var url = "/api/v2/assembly/iso-fits";
    var qs = [];
    if (fit) qs.push("fit=" + encodeURIComponent(fit));
    if (diameterText !== null && diameterText !== undefined && String(diameterText).trim() !== "") {
      var dv = Number(diameterText);
      if (!isFinite(dv)) {
        setStatus("fit-status", "直径必须是数字", true);
        return;
      }
      qs.push("diameter_mm=" + encodeURIComponent(String(dv)));
    }
    if (qs.length) url += "?" + qs.join("&");
    setStatus("fit-status", "查询中：GET " + url + " …", false);
    try {
      var doc = await callJson(url);
      P.tol.fits = doc;
      renderIsoFits(doc);
      setStatus("fit-status", "完成：返回 " + doc.count + " 条 ISO 286 配合记录（" + (doc.source_note || "ISO 286 公开常用参考值，离线整理未联网复核") + "）", false);
    } catch (err) {
      setStatus("fit-status", "查询失败：" + err.message + (err.code ? " (" + err.code + ")" : "") + "（诚实报错，不外推未收录直径）", true);
      var host = $("fit-result");
      wipe(host);
      host.appendChild(banner("fail", "ISO 286 配合查询失败（诚实报错）", [
        "错误码 " + (err.code || "—") + " · HTTP " + (err.status || "—"),
        err.message,
      ]));
    }
  }

  function renderIsoFits(doc) {
    var host = $("fit-result");
    wipe(host);
    $("fit-count").textContent = "当前 " + doc.count + " 条 · 可用配合 " + ((doc.fits_available || []).join(", ")) + " · 轴径段 " + ((doc.diameter_steps || []).map(function (s) { return s.label; }).join(" / "));
    $("fit-source-note").textContent = "⚠ " + (doc.source_note || "ISO 286 公开常用参考值，离线整理未联网复核") + " — " + (doc.disclaimer || "");
    var rows = (doc.fits || []).map(function (f) {
      var ftCls = f.fit_type === "clearance" ? "info" : (f.fit_type === "transition" ? "warn" : "fail");
      var hole = (f.hole_grade || "") + " · ES " + fmtNum(f.hole_es_um) + " / EI " + fmtNum(f.hole_ei_um) + " μm";
      var shaft = (f.shaft_grade || "") + " · es " + fmtNum(f.shaft_es_um) + " / ei " + fmtNum(f.shaft_ei_um) + " μm";
      return [f.fit, f.diameter_step, hole, shaft, fmtNum(f.clearance_min_um), fmtNum(f.clearance_max_um), fmtNum(f.clearance_min_mm) + " – " + fmtNum(f.clearance_max_mm) + " mm", mk("span", "badge " + ftCls, f.fit_type || "—"), f.source_note || ""];
    });
    host.appendChild(table([
      { label: "配合 fit" }, { label: "直径段" }, { label: "孔 (H)" }, { label: "轴" },
      { label: "最小间隙 μm", num: true }, { label: "最大间隙 μm", num: true }, { label: "间隙区间 mm" }, { label: "类型" }, { label: "source_note" },
    ], rows));
    if ((doc.warnings || []).length) {
      var wb = mk("div", "banner warn");
      wb.appendChild(mk("div", "banner-title", "警告 warnings"));
      doc.warnings.forEach(function (w) { wb.appendChild(mk("div", null, typeof w === "string" ? w : JSON.stringify(w))); });
      host.appendChild(wb);
    }
  }

  function defaultTolRow(idx) {
    return { name: "dim_" + (idx + 1), nominal_mm: 10, plus_tol_mm: 0.1, minus_tol_mm: 0.1, sign: 1, distribution: "normal", cpk: 1 };
  }

  function renderTolRows() {
    var host = $("tol-rows");
    if (!host) return;
    wipe(host);
    P.tol.rows.forEach(function (row, idx) {
      var card = mk("div", "tol-row-card");
      card.setAttribute("data-tol-row", String(idx));
      var head = mk("div", "tol-row-head");
      head.appendChild(mk("span", "tol-row-title", "尺寸 #" + (idx + 1)));
      var rm = mk("button", "tool mini-btn", "删除");
      rm.type = "button";
      rm.setAttribute("data-remove-idx", String(idx));
      if (P.tol.rows.length <= 1) rm.disabled = true;
      rm.addEventListener("click", function () {
        if (P.tol.rows.length <= 1) return;
        P.tol.rows.splice(idx, 1);
        renderTolRows();
      });
      head.appendChild(rm);
      card.appendChild(head);
      var grid = mk("div", "tol-row-grid");
      grid.appendChild(fieldWrap("名称 name", textInput("name", row.name, "尺寸名")));
      grid.appendChild(fieldWrap("公称 nominal_mm", numInput("nominal_mm", row.nominal_mm, "0.001")));
      grid.appendChild(fieldWrap("上偏差 +mm", numInput("plus_tol_mm", row.plus_tol_mm, "0.0001")));
      grid.appendChild(fieldWrap("下偏差 −mm", numInput("minus_tol_mm", row.minus_tol_mm, "0.0001")));
      grid.appendChild(fieldWrap("方向 sign", makeSelect("sign", [["1", "+1（增环）"], ["-1", "−1（减环）"]])));
      grid.appendChild(fieldWrap("分布 distribution", makeSelect("distribution", [["normal", "normal"], ["uniform", "uniform"], ["custom", "custom"]])));
      grid.appendChild(fieldWrap("cpk", numInput("cpk", row.cpk, "0.1")));
      card.appendChild(grid);
      var sels = card.querySelectorAll("select[data-f]");
      for (var s = 0; s < sels.length; s++) {
        var f = sels[s].getAttribute("data-f");
        sels[s].value = String(row[f] !== undefined && row[f] !== null ? row[f] : sels[s].value);
      }
      attachRowTracking(card, row, null);
      host.appendChild(card);
    });
  }

  async function onTolRun() {
    if (P.tol.busy) return;
    var dims = P.tol.rows.map(function (r, i) {
      var d = {
        name: String(r.name || "").trim() || ("dim_" + (i + 1)),
        nominal_mm: Number(r.nominal_mm),
        plus_tol_mm: Number(r.plus_tol_mm),
        minus_tol_mm: Number(r.minus_tol_mm),
        sign: Number(r.sign),
        distribution: r.distribution || "normal",
      };
      if (d.distribution === "normal" || d.distribution === "custom") d.cpk = Number(r.cpk);
      return d;
    });
    var body = { dimensions: dims, sigma_level: numVal("tol-sigma") === null ? 3.0 : numVal("tol-sigma") };
    var tmin = numVal("tol-tmin");
    var tmax = numVal("tol-tmax");
    if (tmin !== null) body.target_min_mm = tmin;
    if (tmax !== null) body.target_max_mm = tmax;
    P.tol.busy = true;
    $("tol-run").disabled = true;
    setStatus("tol-status", "计算中：POST /api/v2/assembly/tolerance-stack …", false);
    try {
      var res = await callJson("/api/v2/assembly/tolerance-stack", postEnts(body));
      P.tol.stack = res;
      renderTolResult(res);
      setStatus("tol-status", "完成：WC 区间 [" + fmtFine(res.wc_min_mm) + ", " + fmtFine(res.wc_max_mm) + "] mm · RSS 区间 [" + fmtFine(res.rss_min_mm) + ", " + fmtFine(res.rss_max_mm) + "] mm · WC " + (res.wc_pass === null ? "未判定" : (res.wc_pass ? "通过" : "失败")) + " · RSS " + (res.rss_pass === null ? "未判定" : (res.rss_pass ? "通过" : "失败")), false);
    } catch (err) {
      setStatus("tol-status", "计算失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
    } finally {
      P.tol.busy = false;
      $("tol-run").disabled = false;
    }
  }

  function renderTolResult(res) {
    var host = $("tol-result");
    wipe(host);
    host.appendChild(banner("warn", "1D 公差尺寸链栈 · Worst-Case 极值法 + RSS 统计法", [
      res.disclaimer || "",
      "sigma_level=" + fmtNum(res.sigma_level) + " · dimension_count=" + fmtNum(res.dimension_count) + " · nominal_gap_mm=" + fmtFine(res.nominal_gap_mm) + " · eccentric_offset_mm=" + fmtFine(res.eccentric_offset_mm),
    ]));
    var wcPass = res.wc_pass;
    var rssPass = res.rss_pass;
    var wcCls = wcPass === null ? "warnv" : (wcPass ? "good" : "bad");
    var rssCls = rssPass === null ? "warnv" : (rssPass ? "good" : "bad");
    var tc = res.target_check || {};
    host.appendChild(kpiStrip([
      ["Worst-Case 区间 mm", "[" + fmtFine(res.wc_min_mm) + ", " + fmtFine(res.wc_max_mm) + "]", "wc_tol_mm=" + fmtFine(res.wc_tol_mm), wcCls],
      ["RSS 区间 mm", "[" + fmtFine(res.rss_min_mm) + ", " + fmtFine(res.rss_max_mm) + "]", "rss_tol_mm=" + fmtFine(res.rss_tol_mm), rssCls],
      ["WC 判定 wc_pass", wcPass === null ? "未设目标" : (wcPass ? "通过" : "失败"), "Worst-Case 极值法", wcCls],
      ["RSS 判定 rss_pass", rssPass === null ? "未设目标" : (rssPass ? "通过" : "失败"), "RSS 统计法", rssCls],
      ["越界估算 ppm", fmtNum(res.estimated_out_of_spec_ppm), res.ppm_basis || "", "warnv"],
    ]));
    if (tc.requested) {
      host.appendChild(banner(wcPass ? "info" : "fail", "目标判定 target_check：目标 [" + fmtFine(tc.target_min_mm) + ", " + fmtFine(tc.target_max_mm) + "] mm → WC " + (tc.wc_pass ? "通过" : "失败") + " / RSS " + (tc.rss_pass ? "通过" : "失败"), [
        "wc_pass=" + String(tc.wc_pass) + " · rss_pass=" + String(tc.rss_pass) + " · wc_margin_mm=" + fmtFine(tc.wc_margin_mm) + " · rss_margin_mm=" + fmtFine(tc.rss_margin_mm),
        "estimated_out_of_spec_ppm=" + fmtNum(tc.estimated_out_of_spec_ppm) + "（" + (tc.ppm_basis || res.ppm_basis || "基于独立正态假设的统计参考估算") + "，非合格率承诺）",
        tc.ppm_method || "",
      ]));
    }
    host.appendChild(mk("div", "tpl-section-title", "贡献度（WC 极值占比 / RSS 方差占比，合计 100%）"));
    var contrib = mk("div", "contrib-list");
    (res.dimensions || []).forEach(function (d) {
      var row = mk("div", "contrib-row");
      row.appendChild(mk("div", "contrib-name", d.name + " · sign " + fmtNum(d.sign) + " · " + d.distribution + " · σ=" + fmtFine(d.sigma_mm) + " mm"));
      [["WC 贡献", "wc", d.wc_contribution_pct], ["RSS 贡献", "rss", d.rss_contribution_pct]].forEach(function (spec) {
        var line = mk("div", "contrib-line");
        line.appendChild(mk("span", "contrib-label", spec[0]));
        var bar = mk("div", "contrib-bar");
        var fill = mk("div", "contrib-fill " + spec[1]);
        fill.style.width = Math.max(0, Math.min(100, Number(spec[2]) || 0)) + "%";
        bar.appendChild(fill);
        line.appendChild(bar);
        line.appendChild(mk("span", "contrib-pct", fmtNum(spec[2]) + "%"));
        row.appendChild(line);
      });
      contrib.appendChild(row);
    });
    host.appendChild(contrib);
    host.appendChild(mk("div", "tpl-section-title", "尺寸明细"));
    var rows = (res.dimensions || []).map(function (d) {
      return [d.name, fmtNum(d.sign), fmtFine(d.nominal_mm), fmtFine(d.plus_tol_mm), fmtFine(d.minus_tol_mm), fmtFine(d.mid_mm), fmtFine(d.half_mm), fmtFine(d.sigma_mm), fmtNum(d.wc_contribution_pct) + "%", fmtNum(d.rss_contribution_pct) + "%"];
    });
    host.appendChild(table([
      { label: "名称" }, { label: "sign", num: true }, { label: "nominal", num: true }, { label: "+", num: true }, { label: "−", num: true },
      { label: "mid", num: true }, { label: "half", num: true }, { label: "σ", num: true }, { label: "WC %", num: true }, { label: "RSS %", num: true },
    ], rows));
    host.appendChild(mk("div", "tpl-section-title", "假设 assumptions"));
    var ul = mk("ul", "tpl-notes");
    (res.assumptions || []).forEach(function (a) { ul.appendChild(mk("li", null, a)); });
    host.appendChild(ul);
  }

  // ================================================================== ⑪ RENDER / BLENDER & GLB (B4/B2)
  function renderRenderStatus(st) {
    var bl = (st && st.blender) || {};
    var avail = !!bl.available;
    var summary = $("render-status-summary");
    if (summary) {
      summary.textContent = avail ? "检测到 Blender 运行时（仅 dry-run，不执行渲染）" : "未安装 / 不可用";
      summary.className = avail ? "render-badge-warn" : "render-badge-off";
    }
    var meta = $("render-status-meta");
    if (meta) {
      wipe(meta);
      var items = [
        ["available", String(avail)],
        ["executable", String(bl.executable || "null")],
        ["version", String(bl.version || "null")],
        ["execution_enabled", String(!!(st && st.execution_enabled))],
        ["execution_switch_enabled", String(!!(st && st.execution_switch_enabled))],
        ["has_rendered_output", String(!!(st && st.has_rendered_output))],
        ["minimum_supported_version", String(bl.minimum_supported_version || "—")],
      ];
      items.forEach(function (pair) {
        var sp = mk("span", "bridge-meta-item");
        sp.appendChild(mk("span", null, pair[0] + ": "));
        sp.appendChild(mk("b", null, pair[1]));
        meta.appendChild(sp);
      });
    }
    var reasons = $("render-reasons");
    if (reasons) {
      wipe(reasons);
      (bl.reasons || []).forEach(function (r) { reasons.appendChild(mk("span", "reason-chip", r)); });
    }
    var note = $("render-status-note");
    if (note) note.textContent = ((bl.honesty_note || "") + " " + ((st && st.honesty_note) || "")).trim();
    var title = $("render-honest-title");
    if (title) {
      title.textContent = avail
        ? "检测到 Blender 运行时（仅 dry-run 计划与工程包 · 未在真机 Blender 运行，不产生渲染图 / 视频）"
        : "⚠ 未安装 Blender（仅 dry-run 工程包导出）· 未在真机 Blender 运行，不产生渲染图 / 视频";
    }
    var execBtn = $("render-exec-btn");
    if (execBtn) {
      execBtn.disabled = true;
      execBtn.setAttribute("aria-disabled", "true");
    }
  }

  async function loadRenderStatus() {
    if (!$("render-status-summary")) return;
    $("render-status-summary").textContent = "探测中…";
    $("render-status-summary").className = "render-badge-off";
    try {
      var st = await callJson("/api/v2/render/status");
      P.rend.status = st;
      renderRenderStatus(st);
      var bl = st.blender || {};
      setStatus("render-status-line", "本机探测完成：" + (bl.available ? "检测到 Blender（仅 dry-run）" : "未安装 Blender（available=false · reasons: " + ((bl.reasons || []).join(", ")) + "）") + " · execution_enabled=" + String(!!st.execution_enabled), false);
    } catch (err) {
      P.rend.status = null;
      $("render-status-summary").textContent = "探测失败";
      setStatus("render-status-line", "读取 Blender 状态失败：" + err.message, true);
    }
  }

  function collectRenderPayload() {
    var preset = $("render-preset").value;
    var animKind = $("render-animation").value;
    var body = {
      preset: preset,
      source_file: ($("render-source").value || "").trim() || "part.glb",
      mode: $("render-mode").value || "preview",
    };
    if (preset === "turntable") {
      body.frames = Math.max(2, Math.round(numVal("render-frames") || 48));
      if (animKind === "turntable") body.animation = { type: "turntable", turns: 1.0 };
      else if (animKind === "camera_orbit") body.animation = { type: "camera_orbit", target: [0, 0, 0], radius: 0.2, elevation_deg: 25 };
    }
    return body;
  }

  function renderRenderPlan(res) {
    var host = $("render-result");
    wipe(host);
    var sc = res.scene || {};
    var rd = sc.render || {};
    host.appendChild(banner("warn", "dry-run 渲染计划（未在真机 Blender 运行 · dry_run=true · executed=false · has_rendered_output=false）", [
      res.honesty_note || "",
      "mode=" + (res.mode || "—") + " · scene_id=" + (sc.scene_id || "—") + " · script_sha256=" + (res.script_sha256 || "—"),
    ]));
    host.appendChild(kpiStrip([
      ["scene_id", sc.scene_id || "—", "preset 场景", ""],
      ["engine", rd.engine || "—", "output " + (rd.output_format || "—"), ""],
      ["frames", fmtNum(rd.frame_start) + " – " + fmtNum(rd.frame_end), "fps " + fmtNum(rd.fps) + " · " + fmtNum(rd.resolution_x) + "×" + fmtNum(rd.resolution_y), ""],
      ["动画轨道", String((res.animation_tracks || []).length), "keyframes 采样", ""],
      ["executed", String(!!res.executed), "未在真机 Blender 运行", res.executed ? "bad" : "warnv"],
    ]));
    var assets = sc.assets || [];
    host.appendChild(kvGrid([
      ["资产 assets", assets.length ? assets.map(function (a) { return a.asset_id + " · " + (a.source_file || "—") + " · " + (a.material || "—"); }).join(" ; ") : "(无资产)"],
      ["相机 camera", (sc.camera || {}).id || "—"],
      ["灯光 lights", String((sc.lights || []).length) + " 盏"],
      ["samples", fmtNum(rd.samples)],
    ]));
    var ss = res.sampling_summary || [];
    host.appendChild(mk("div", "tpl-section-title", "关键帧采样摘要 sampling_summary（纯数学采样）"));
    if (ss.length) {
      var srows = ss.map(function (t) {
        var frames = (t.samples || []).map(function (s) { return fmtNum(s.frame); }).join(", ");
        var first = (t.samples || [])[0] || {};
        return [t.track_id, t.target_id, fmtNum(t.keyframe_count), fmtNum(t.frame_start) + " – " + fmtNum(t.frame_end), frames, fmtVec(first.rotation_deg)];
      });
      host.appendChild(table([{ label: "track_id" }, { label: "target_id" }, { label: "keyframes", num: true }, { label: "帧范围" }, { label: "采样帧" }, { label: "首采样 rotation_deg" }], srows));
    } else {
      host.appendChild(mk("div", "muted small", "无动画轨道（静帧计划）。"));
    }
    host.appendChild(mk("div", "tpl-section-title", "bpy 脚本草案预览（未在真机 Blender 运行 · 需本机 Blender 4.2+ 真机执行）"));
    var pre = mk("pre", "code-preview", res.script || "");
    pre.id = "render-script-preview";
    host.appendChild(pre);
    host.appendChild(mk("div", "muted small", "真机执行方式：blender --background --python render_scene.py（本面板不运行 Blender、不产生任何渲染图 / 视频）。"));
  }

  async function onRenderPlan() {
    if (P.rend.busy) return;
    var body = collectRenderPayload();
    P.rend.busy = true;
    $("render-plan-btn").disabled = true;
    $("render-bundle-btn").disabled = true;
    setStatus("render-status-line", "生成 dry-run 渲染计划中（POST /api/v2/render/plan，未执行 Blender）…", false);
    try {
      var res = await callJson("/api/v2/render/plan", postEnts(body));
      P.rend.plan = res;
      P.rend.planBody = body;
      renderRenderPlan(res);
      $("render-bundle-btn").disabled = false;
      setStatus("render-status-line", "完成：dry-run 计划（scene_id=" + ((res.scene || {}).scene_id || "—") + " · executed=false · dry_run=true · 未在真机 Blender 运行）", false);
    } catch (err) {
      setStatus("render-status-line", "计划生成失败：" + err.message + (err.code ? " (" + err.code + ")" : ""), true);
    } finally {
      P.rend.busy = false;
      $("render-plan-btn").disabled = false;
    }
  }

  async function onRenderBundle() {
    if (P.rend.busy) return;
    var body = P.rend.planBody || collectRenderPayload();
    P.rend.busy = true;
    $("render-bundle-btn").disabled = true;
    setStatus("render-status-line", "打包 Blender 工程包中（POST /api/v2/render/export-bundle，dry-run，未执行 Blender）…", false);
    try {
      var res = await fetch("/api/v2/render/export-bundle", postEnts(body));
      if (!res.ok) {
        var j = await res.json().catch(function () { return null; });
        var em = (j && j.error && j.error.message) || ("HTTP " + res.status);
        var ec = (j && j.error && j.error.code) || "";
        var err = new Error(em);
        err.code = ec;
        err.status = res.status;
        throw err;
      }
      var blob = await res.blob();
      var cd = res.headers.get("Content-Disposition") || "";
      var m = /filename="([^"]+)"/.exec(cd);
      var fname = m ? m[1] : "ais_render_bundle.zip";
      var entries = (res.headers.get("X-AIS-Render-Bundle-Entries") || "").split(",").filter(function (x) { return !!x; });
      downloadBlob(blob, fname);
      var host = $("render-notice");
      wipe(host);
      host.appendChild(banner("info", "已导出 Blender 工程包（dry-run）：" + fname, [
        "大小 " + blob.size + " bytes · 条目：" + entries.join(", "),
        "X-AIS-Render-Executed: " + (res.headers.get("X-AIS-Render-Executed") || "false") + " · X-AIS-Render-Has-Output: " + (res.headers.get("X-AIS-Render-Has-Output") || "false") + " · SHA-256: " + (res.headers.get("X-AIS-Render-Bundle-Sha256") || "—"),
        "包内仅有 scene_manifest.json / render_scene.py / README_BLENDER.txt（dry-run 草案），不含任何渲染图 / 视频，也不含本机绝对路径或密钥。",
      ]));
      setStatus("render-status-line", "已导出 dry-run 工程包：" + fname + "（" + blob.size + " bytes · " + entries.length + " 个文件：" + entries.join(", ") + " · executed=false）", false);
    } catch (err2) {
      setStatus("render-status-line", "导出失败：" + err2.message + (err2.code ? " (" + err2.code + ")" : ""), true);
    } finally {
      P.rend.busy = false;
      $("render-bundle-btn").disabled = !P.rend.plan;
    }
  }

  async function onGlbRun() {
    if (P.rend.busy) return;
    var source = $("glb-source").value;
    var body = {
      material: $("glb-material").value,
      unit_scale: Number($("glb-unit").value),
    };
    if (source === "fixture") {
      body.fixture = $("glb-fixture").value;
    } else {
      var key = $("glb-project").value;
      if (!key || key.indexOf("::") < 0) {
        setStatus("glb-status", "请选择已存项目版本（含 STEP/STL）", true);
        return;
      }
      var pp = key.split("::");
      body.project_id = pp[0];
      body.version = parseInt(pp[1], 10);
    }
    P.rend.busy = true;
    $("glb-run").disabled = true;
    setStatus("glb-status", "导出 GLB 中（POST /api/v2/export/glb，真实 STEP/STL → glTF 2.0 Binary）…", false);
    try {
      var res = await fetch("/api/v2/export/glb", postEnts(body));
      if (!res.ok) {
        var j = await res.json().catch(function () { return null; });
        var em = (j && j.error && j.error.message) || ("HTTP " + res.status);
        var ec = (j && j.error && j.error.code) || "";
        var err = new Error(em);
        err.code = ec;
        err.status = res.status;
        throw err;
      }
      var blob = await res.blob();
      var cd = res.headers.get("Content-Disposition") || "";
      var m = /filename="([^"]+)"/.exec(cd);
      var fname = m ? m[1] : "part.glb";
      downloadBlob(blob, fname);
      var meta = [
        ["bytes", res.headers.get("X-AIS-GLB-Bytes") || String(blob.size)],
        ["sha256", res.headers.get("X-AIS-GLB-Sha256") || "—"],
        ["vertices", res.headers.get("X-AIS-GLB-Vertices") || "—"],
        ["triangles", res.headers.get("X-AIS-GLB-Triangles") || "—"],
        ["material", res.headers.get("X-AIS-GLB-Material") || "—"],
        ["bbox_mm", res.headers.get("X-AIS-GLB-Bbox-Mm") || "—"],
      ];
      var host = $("glb-result");
      wipe(host);
      host.appendChild(banner("info", "已导出 GLB：" + fname, ["glTF 2.0 Binary · 真实几何导出（POST /api/v2/export/glb）"]));
      host.appendChild(kvGrid(meta));
      setStatus("glb-status", "已导出 GLB：" + fname + "（" + blob.size + " bytes · " + (res.headers.get("X-AIS-GLB-Triangles") || "—") + " 三角面）", false);
    } catch (err2) {
      setStatus("glb-status", "导出失败：" + err2.message + (err2.code ? " (" + err2.code + ")" : ""), true);
    } finally {
      P.rend.busy = false;
      $("glb-run").disabled = false;
    }
  }

  async function loadB8Data() {
    fillMaterialSelect($("cost-material"), null, "aluminum_6061_t6");
    fillMaterialSelect($("stress-material"), null, "aluminum_6061_t6");
    projectVersionOptions($("glb-project"), { allowEmpty: "— 选择已存项目版本 —" });
    if (!P.tol.rows.length) {
      P.tol.rows.push({ name: "bushing_bore_d", nominal_mm: 12.0, plus_tol_mm: 0.018, minus_tol_mm: 0, sign: 1, distribution: "normal", cpk: 1 });
      P.tol.rows.push({ name: "shaft_journal_d1", nominal_mm: 12.0, plus_tol_mm: 0, minus_tol_mm: 0.011, sign: -1, distribution: "normal", cpk: 1 });
    }
    renderTolRows();
    await Promise.all([loadTemplates(false), loadKb(""), loadFeaStatus(), loadRenderStatus(), loadIsoFits("", null)]);
  }

  function bindB8Controls() {
    $("tpl-refresh").addEventListener("click", function () { loadTemplates(true); });
    var kbf = document.querySelectorAll("#kb-filters .kb-filter");
    for (var i = 0; i < kbf.length; i++) {
      (function (btn) {
        btn.addEventListener("click", function () { loadKb(btn.getAttribute("data-kb-cat")); });
      })(kbf[i]);
    }
    $("cost-run").addEventListener("click", onCostRun);
    $("stress-run").addEventListener("click", onStressRun);
    var mxb = document.querySelectorAll("#matrix-card .mx-preset");
    for (var m = 0; m < mxb.length; m++) {
      (function (btn) {
        btn.addEventListener("click", function () {
          onMatrixRun({
            family: btn.getAttribute("data-family"),
            goal: btn.getAttribute("data-goal"),
            qty: parseInt(btn.getAttribute("data-qty"), 10) || 1,
          });
        });
      })(mxb[m]);
    }
    $("fit-run").addEventListener("click", function () { loadIsoFits($("fit-select").value, $("fit-diameter").value); });
    $("fit-all").addEventListener("click", function () {
      $("fit-select").value = "";
      loadIsoFits("", null);
    });
    $("tol-add-row").addEventListener("click", function () {
      P.tol.rows.push(defaultTolRow(P.tol.rows.length));
      renderTolRows();
    });
    $("tol-run").addEventListener("click", onTolRun);
    $("render-refresh").addEventListener("click", loadRenderStatus);
    $("render-plan-btn").addEventListener("click", onRenderPlan);
    $("render-bundle-btn").addEventListener("click", onRenderBundle);
    $("render-exec-btn").addEventListener("click", function () {
      setStatus("render-status-line", "执行渲染永久禁用：本机未安装 Blender，执行接口默认 403 RENDER_DISABLED / 无 Blender 503 BLENDER_UNAVAILABLE；绝不伪造渲染结果。", true);
    });
    $("glb-source").addEventListener("change", function () {
      var isFixture = $("glb-source").value === "fixture";
      $("glb-fixture-field").classList.toggle("hidden", !isFixture);
      $("glb-project-field").classList.toggle("hidden", isFixture);
    });
    $("glb-run").addEventListener("click", onGlbRun);
  }

  // ================================================================== bind & init
  function bindControls() {
    $("adv-run").addEventListener("click", onAdvisorRun);
    $("adv-material").addEventListener("change", renderAdvisorMaterialInfo);

    $("cmp-family").addEventListener("change", function () {
      renderCompareVariantChecks();
      $("cmp-result").innerHTML = "";
      var ph = mk("div", "placeholder muted", "选择方案族与 goal 后点击「生成并对比」。");
      $("cmp-result").appendChild(ph);
    });
    $("cmp-run").addEventListener("click", onCompareRun);

    $("itf-add-row").addEventListener("click", function () {
      var last = P.itf.rows[P.itf.rows.length - 1];
      P.itf.rows.push(defaultItfRow(last ? { project: last.project, version: last.version } : null, "", 0));
      renderInterferenceRows();
    });
    $("itf-run").addEventListener("click", onInterferenceRun);
    var presets = document.querySelectorAll("#tab-interference .preset");
    for (var i = 0; i < presets.length; i++) {
      (function (btn) {
        btn.addEventListener("click", function () {
          applyItfPreset(Number(btn.getAttribute("data-tx")));
        });
      })(presets[i]);
    }

    $("drw-source").addEventListener("change", function () {
      var isStep = $("drw-source").value === "step";
      $("drw-project-field").classList.toggle("hidden", isStep);
      $("drw-step-field").classList.toggle("hidden", !isStep);
    });
    $("drw-run").addEventListener("click", onDrawingRun);
    $("drw-download").addEventListener("click", onDrawingDownload);

    $("bom-add-row").addEventListener("click", function () {
      var last = P.bom.rows[P.bom.rows.length - 1];
      P.bom.rows.push(defaultBomRow(last ? { project: last.project, version: last.version } : null, rowId(P.bom.rows.length), ""));
      renderBomRows();
    });
    $("bom-run").addEventListener("click", onBomRun);
    $("bom-csv").addEventListener("click", onBomCsv);

    // ⑦ CAD 桥接（Phase 4）：执行按钮永远禁用（BRIDGE_DISABLED），仅 dry-run 计划 + 脚本包
    $("bridge-target").addEventListener("change", function () { bridgeSyncControls(false); });
    $("bridge-source").addEventListener("change", function () { bridgeSyncSourceField(); bridgeMarkDirty(); });
    $("bridge-action").addEventListener("change", bridgeMarkDirty);
    $("bridge-project").addEventListener("change", bridgeMarkDirty);
    $("bridge-path").addEventListener("input", bridgeMarkDirty);
    $("bridge-plan-btn").addEventListener("click", onBridgePlan);
    $("bridge-bundle-btn").addEventListener("click", onBridgeBundle);
    $("bridge-refresh").addEventListener("click", loadBridgeStatus);
    $("bridge-exec-btn").addEventListener("click", function () {
      setStatus("bridge-status-line", "执行默认关闭（403 BRIDGE_DISABLED）：本面板不会执行任何 CAD 操作，仅提供 dry-run 计划与脚本包。", true);
    });
  }

  async function init() {
    bindTabs();
    bindControls();
    await loadSharedData();
    bindB8Controls();
    await loadB8Data();
    window.__AIS_PANELS_READY__ = true;
  }

  // Expose minimal navigation API for the four-pane workbench (quick templates + workspace dock).
  window.AISPanels = {
    switchTab: switchTab,
    openTemplate: function (id) {
      switchTab("templates");
      if (!P.tpl.doc) {
        loadTemplates(true).then(function () {
          if (id) return loadTemplateDetail(id);
        });
      } else if (id) {
        return loadTemplateDetail(id);
      }
    }
  };

  document.addEventListener("DOMContentLoaded", init);
})();
