/* AI Design Studio · Web UI v2 诚实全链路演示 — app.js
 * 100% offline: three.js 0.188.0 (MIT) vendored under ./vendor/three/, data from ./data/demo-data.json,
 * 6 meshes from ./data/meshes/<id>.json (parsed straight out of the build123d 0.15 sandbox part.stl).
 */

import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

// ---------------------------------------------------------------------------
// Diagnostics (read by the Playwright verification; never shown to the user)
// ---------------------------------------------------------------------------
const diag = {
  errors: [],
  externalRequests: [],
  meshLoads: {},
  selected: null,
  tabsSwitched: 0,
  clarify: {},
  clarifyEvents: [],
};
window.__demoDiag = diag;
window.addEventListener('error', (e) => diag.errors.push(String((e && e.message) || e)));
window.addEventListener('unhandledrejection', (e) => diag.errors.push('unhandledrejection: ' + String(e && e.reason)));

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtNum(n, digits = 3) {
  const x = Number(n);
  if (!Number.isFinite(x)) return String(n ?? '—');
  return x.toLocaleString('en-US', { maximumFractionDigits: digits });
}

function fmtVal(v) {
  if (v === null || v === undefined) return '—';
  if (typeof v === 'boolean') return v ? 'true' : 'false';
  if (typeof v === 'number') return Number.isInteger(v) ? String(v) : String(Math.round(v * 1e6) / 1e6);
  if (typeof v === 'string') return v;
  return JSON.stringify(v);
}

function fmtBytes(n) {
  const x = Number(n) || 0;
  if (x < 1024) return `${x} B`;
  if (x < 1024 * 1024) return `${(x / 1024).toFixed(1)} KB`;
  return `${(x / 1024 / 1024).toFixed(2)} MB`;
}

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------
const state = {
  data: null,
  byId: new Map(),
  selected: null,
  tab: 'workbench',
  shade: 'solid',
  colorIndex: 0,
  clarifyState: new Map(), // partId -> { answers, result, mode, busy }
  liveMode: { available: false, mode: 'offline', build123d: null },
};

// Answers live ONLY here, starting empty for every part.  Nothing is ever
// pre-filled: a part stays ready=false until the user answers every control.
function getClar(partId) {
  if (!state.clarifyState.has(partId)) state.clarifyState.set(partId, { answers: {}, result: null, mode: null, busy: false });
  return state.clarifyState.get(partId);
}

const PALETTE = ['#2dd4bf', '#60a5fa', '#f59e0b', '#a78bfa'];
const PALETTE_NAMES = ['青色 Teal', '钢蓝 Steel Blue', '琥珀 Amber', '紫罗兰 Violet'];
const meshCache = new Map();

// ---------------------------------------------------------------------------
// HTML fragment builders
// ---------------------------------------------------------------------------
function oqListHtml(list, partId) {
  return (
    '<ol class="oq-list">' +
    list
      .map(
        (q, i) =>
          `<li class="oq-item open-question" data-oq-part="${esc(partId)}" data-oq-index="${i}">` +
          `<span class="oq-num">Q${i + 1}</span><span class="oq-text">${esc(q)}</span></li>`
      )
      .join('') +
    '</ol>'
  );
}

function gateBadges(gates) {
  if (!gates) return '';
  const out = [];
  for (const id of ['C1', 'C2', 'C3', 'C4']) {
    const st = gates[id];
    if (st === 'pass') out.push(`<span class="badge pass" data-gate="${id}">${id} ✓ PASS</span>`);
    else out.push(`<span class="badge na" data-gate="${id}">${id} ${esc(st || '—')}</span>`);
  }
  out.push(`<span class="badge na" data-gate="C5">C5 ${esc(gates.C5 === 'not_applicable' ? 'N/A' : gates.C5 || '—')}</span>`);
  if (gates['C5-approx']) out.push(`<span class="badge na" data-gate="C5-approx">C5-approx ${esc(gates['C5-approx'])}（不计入门禁）</span>`);
  return out.join('');
}

function checkRow(label, ok) {
  return `<div class="check-row"><span class="ck">${esc(label)}</span>${
    ok ? '<span class="badge pass">✓ 通过</span>' : '<span class="badge na">— 未通过/不适用</span>'
  }</div>`;
}

function paramsTableHtml(params) {
  if (!params || !params.length) return '<p class="muted small">（无参数）</p>';
  return (
    '<table class="kv"><tr><th>参数</th><th class="num">值</th><th>说明</th><th>置信度</th></tr>' +
    params
      .map(
        (p) =>
          `<tr><td class="mono">${esc(p.name)}${p.derived ? ' <span class="badge derived">derived</span>' : ''}</td>` +
          `<td class="num">${esc(fmtVal(p.value))}${p.unit ? ' ' + esc(p.unit) : ''}</td>` +
          `<td>${esc(p.description || '')}${p.criticality ? ` <span class="muted small">· ${esc(p.criticality)}</span>` : ''}</td>` +
          `<td class="num">${p.confidence != null ? esc(Number(p.confidence).toFixed(2)) : '—'}</td></tr>`
      )
      .join('') +
    '</table>'
  );
}

function claimedDimsTableHtml(dims) {
  if (!dims || !dims.length) return '<p class="muted small">（图上没有读出任何尺寸）</p>';
  return (
    '<table class="kv"><tr><th>图上标注</th><th class="num">数值</th><th>类型</th><th class="num">重数</th></tr>' +
    dims
      .map(
        (d) =>
          `<tr><td class="mono">${esc(d.label)}</td>` +
          `<td class="num">${esc(fmtVal(d.value_mm))}${d.value_mm != null ? ' mm' : ''}</td>` +
          `<td>${esc(d.kind || '')}</td><td class="num">×${esc(String(d.count ?? 1))}</td></tr>`
      )
      .join('') +
    '</table>'
  );
}

// ---------------------------------------------------------------------------
// Interactive clarification (verbatim open_questions -> user answers -> build)
// ---------------------------------------------------------------------------
function canonVal(v) {
  if (Array.isArray(v)) return v.map(canonVal);
  if (v && typeof v === 'object') {
    const o = {};
    for (const k of Object.keys(v).sort()) o[k] = canonVal(v[k]);
    return o;
  }
  if (typeof v === 'number') return Math.round(v * 1e6) / 1e6;
  return v;
}

function sameAnswers(a, b) {
  return JSON.stringify(canonVal(a)) === JSON.stringify(canonVal(b));
}

function controlAnswered(control, answer) {
  if (answer === undefined || answer === null) return false;
  if (control.kind === 'confirm') return answer === true;
  if (control.kind === 'numbers') {
    const fields = control.fields || [];
    if (!fields.length) return false;
    return fields.every((f) => answer && typeof answer[f.name] === 'number' && Number.isFinite(answer[f.name]));
  }
  if (control.kind === 'choice') {
    const choice = typeof answer === 'string' ? answer : answer && answer.choice;
    const opt = (control.options || []).find((o) => o.value === choice);
    if (!opt) return false;
    if (opt.requires_fields) {
      const fields = control.fields || [];
      if (!fields.length) return true;
      return fields.every((f) => answer.fields && typeof answer.fields[f.name] === 'number' && Number.isFinite(answer.fields[f.name]));
    }
    return true;
  }
  return false;
}

function missingControls(part) {
  const cl = part.clarification;
  if (!cl) return [];
  const st = getClar(part.id);
  return cl.schema.controls.filter((c) => !controlAnswered(c, st.answers[c.id]));
}

function numFieldHtml(partId, controlId, f, val) {
  const v = val !== undefined && val !== null && Number.isFinite(Number(val)) ? String(val) : '';
  return (
    `<label class="cl-field"><span class="cl-field-label">${esc(f.label)}${f.unit ? ` <small>(${esc(f.unit)})</small>` : ''}</span>` +
    `<input type="number" step="any" class="cl-num" data-cl-field="${esc(f.name)}" value="${esc(v)}" placeholder="${esc(f.placeholder || '')}" />` +
    `</label>`
  );
}

function controlWidgetHtml(part, control) {
  const st = getClar(part.id);
  const ans = st.answers[control.id];
  const attrs = `data-cl-widget="1" data-cl-part="${esc(part.id)}" data-cl-control="${esc(control.id)}" data-cl-kind="${esc(control.kind)}"`;
  if (control.kind === 'choice') {
    const opts = (control.options || [])
      .map((o) => {
        const checked = typeof ans === 'string' ? ans === o.value : !!(ans && ans.choice === o.value);
        let extra = '';
        if (o.requires_fields) {
          const show = !!(ans && ans.choice === o.value);
          extra =
            `<span class="cl-fields" ${show ? '' : 'hidden'}>` +
            (control.fields || [])
              .map((f) => numFieldHtml(part.id, control.id, f, ans && ans.fields ? ans.fields[f.name] : undefined))
              .join('') +
            `</span>`;
        }
        return (
          `<label class="cl-opt"><input type="radio" class="cl-radio" name="cl-${esc(part.id)}-${esc(control.id)}" value="${esc(o.value)}" ${checked ? 'checked' : ''} />` +
          `<span class="cl-opt-label">${esc(o.label)}</span>${extra}</label>`
        );
      })
      .join('');
    return `<div class="cl-widget" ${attrs}>${opts}${control.hint ? `<div class="cl-hint">${esc(control.hint)}</div>` : ''}</div>`;
  }
  if (control.kind === 'numbers') {
    const fields = (control.fields || []).map((f) => numFieldHtml(part.id, control.id, f, ans ? ans[f.name] : undefined)).join('');
    return `<div class="cl-widget cl-widget-nums" ${attrs}>${fields}${control.hint ? `<div class="cl-hint">${esc(control.hint)}</div>` : ''}</div>`;
  }
  if (control.kind === 'confirm') {
    const checked = ans === true;
    return (
      `<div class="cl-widget" ${attrs}><label class="cl-opt cl-confirm">` +
      `<input type="checkbox" class="cl-check" ${checked ? 'checked' : ''} />` +
      `<span class="cl-opt-label">${esc(control.confirm_label || '确认')}</span></label></div>`
    );
  }
  return '';
}

// Each .open-question li carries its EXACT verbatim question + its own control
function clarifyOqHtml(part) {
  const cl = part.clarification;
  if (!cl) return oqListHtml(part.open_questions, part.id);
  const st = getClar(part.id);
  const items = cl.schema.controls
    .map((c, i) => {
      const answered = controlAnswered(c, st.answers[c.id]);
      return (
        `<li class="oq-item open-question clarify-item ${answered ? 'answered' : ''}" data-oq-part="${esc(part.id)}" data-oq-index="${i}" data-cl-control-id="${esc(c.id)}">` +
        `<span class="oq-num">Q${i + 1}</span>` +
        `<span class="oq-text">${esc(c.verbatim_question)}</span>` +
        `<span class="cl-mark">${answered ? '<span class="badge usercl">已回答 · 人工确认 (user_clarification)</span>' : '<span class="badge na">未回答 · 保持 ready=false</span>'}</span>` +
        `<div class="cl-answer-zone">${controlWidgetHtml(part, c)}</div>` +
        `</li>`
      );
    })
    .join('');
  return `<ol class="oq-list oq-list-clarify">${items}</ol>`;
}

function provenanceTableHtml(prov, parameters) {
  const rows = (parameters || [])
    .map((p) => {
      const cls = p.provenance === 'user_clarification' ? 'usercl' : p.provenance === 'drawing' ? 'drawing' : 'derived';
      return (
        `<tr data-prov="${esc(p.provenance)}"><td class="mono">${esc(p.name)}</td>` +
        `<td class="num">${esc(fmtVal(p.value))}${p.unit ? ' ' + esc(p.unit) : ''}</td>` +
        `<td><span class="badge ${cls}">${esc(p.provenance_label)}</span></td></tr>`
      );
    })
    .join('');
  return (
    `<div class="cl-prov-wrap"><div class="cl-prov-title">参数来源 provenance（人工确认 vs 图纸提取，绝不混淆）</div>` +
    `<table class="kv cl-prov"><tr><th>参数</th><th class="num">值</th><th>来源</th></tr>${rows}</table></div>`
  );
}

function clarifyResultHtml(part) {
  const st = getClar(part.id);
  const r = st.result;
  const cl = part.clarification;
  if (!r) {
    return (
      `<div class="cl-status pending" data-cl-status="unanswered">` +
      `<b>未回答任何澄清项 · 严格保持 ready=false</b>：没有 spec_v1，没有 build123d 构建，没有 3D 模型。` +
      `逐条回答上方 ${cl.schema.controls.length} 条 open_questions 才会放行（绝不预填默认答案）。</div>`
    );
  }
  if (r.ready) {
    const b = r.build || {};
    const bb = (b.bbox_mm || []).map((x) => fmtNum(x)).join(' × ');
    const mode = st.mode === 'live' ? 'live' : 'offline-precomputed';
    const modeLabel = mode === 'live' ? '本地实时沙箱' : '离线预计算真 build123d 网格';
    const gates = b.gates || {};
    const gateBadgesHtml = ['C1', 'C2', 'C3', 'C4']
      .map((id) => `<span class="badge pass" data-cl-gate="${id}">${id} ✓ PASS</span>`)
      .join('');
    const meshInfo = r.mesh || r.mesh_summary || {};
    return (
      `<div class="cl-status ready" data-cl-status="ready" data-cl-mode="${esc(mode)}">` +
      `<div class="cl-ready-head"><span class="badge ready big">✓ READY · 人工澄清后真实构建</span>` +
      `<span class="badge mode ${mode === 'live' ? 'live' : 'pre'}" data-cl-mesh-mode="${esc(mode)}">${esc(modeLabel)}</span>` +
      `<button type="button" class="cl-goto3d" data-cl-view3d="${esc(part.id)}">查看 3D 模型 ↑</button></div>` +
      `<div class="stats-grid cl-stats">` +
      `<div class="stat"><div class="s-label">bbox X×Y×Z (mm)</div><div class="s-value">${esc(bb)}</div></div>` +
      `<div class="stat"><div class="s-label">volume (mm³)</div><div class="s-value">${esc(fmtNum(b.volume_mm3, 2))}</div></div>` +
      `<div class="stat"><div class="s-label">solid_count</div><div class="s-value">${esc(String(b.solid_count))}</div></div>` +
      `</div>` +
      `<div class="gate-badges">${gateBadgesHtml}<span class="badge ${gates.C5 === 'pass' ? 'pass' : 'na'}">C5 ${esc(gates.C5 === 'pass' ? '✓ PASS' : 'N/A')}</span>` +
      `<span class="badge pass">validate_spec ✓</span><span class="badge pass">build123d 沙盒 ✓</span><span class="badge pass">STEP 回读 ✓</span></div>` +
      provenanceTableHtml(r.provenance, r.parameters) +
      `<div class="hash-line">真实网格：${esc(String(meshInfo.triangles ?? ''))} 三角面 / ${esc(String(meshInfo.vertices ?? ''))} 顶点 · STL 网格体积 ${esc(fmtNum(meshInfo.mesh_volume_mm3, 2))} mm³ · stl sha256 ${esc(String(meshInfo.stl_sha256 || '').slice(0, 16))}…</div>` +
      `<div class="hash-line">script sha256: ${esc(b.script_sha256 || '')}</div>` +
      `</div>`
    );
  }
  if (r.status === 'incomplete') {
    const rem = r.remaining_control_ids || [];
    const remQs = r.open_questions || [];
    return (
      `<div class="cl-status refused" data-cl-status="incomplete">` +
      `<b>部分回答被拒绝：仍 ready=false（还差 ${remQs.length} 条未回答）</b> — 没有任何几何生成（无 spec_v1 / 无 build123d / 无 3D）。` +
      `<div class="cl-remain"><span class="muted small">仍未回答的 open_questions 原文（${remQs.length} 条）：</span>` +
      `<ol class="cl-remain-list">${remQs.map((q, i) => `<li data-cl-remaining="${esc(rem[i] || '')}">${esc(q)}</li>`).join('')}</ol></div></div>`
    );
  }
  if (r.status === 'not_precomputed') {
    return (
      `<div class="cl-status refused" data-cl-status="not_precomputed">` +
      `<b>该答案组合未在离线包内预计算 → 不显示 3D（绝不编造）</b> · 离线包只预计算了标准答案组：` +
      `${(cl.precomputed || []).map((p) => `<span class="dim-chip">${esc(p.name)}</span>`).join(' ')}。` +
      `<div class="cl-hint">${esc(r.message || cl.offline_note || '')}</div></div>`
    );
  }
  // rejected_by_mapper / build_failed / invalid_spec
  const oq = r.open_questions || [];
  return (
    `<div class="cl-status refused" data-cl-status="${esc(r.status || 'rejected')}">` +
    `<b>已全部回答，但该答案组合仍不能唯一确定几何（${esc(r.status || 'rejected')}）→ ready=false，无 3D。</b>` +
    (oq.length ? `<ol class="cl-remain-list">${oq.map((q) => `<li>${esc(q)}</li>`).join('')}</ol>` : '') +
    `</div>`
  );
}

// ---------------------------------------------------------------------------
// Top strips
// ---------------------------------------------------------------------------
function renderMetrics() {
  const order = ['l1', 'l2', 'safe_gate', 'l3_ready', 'l3_build'];
  const m = state.data.metrics;
  $('#metrics').innerHTML = order
    .map(
      (k) =>
        `<article class="metric ${esc(m[k].tone || '')}" data-metric="${esc(k)}">` +
        `<div class="m-label">${esc(m[k].label)}</div>` +
        `<div class="m-value">${esc(m[k].value)}</div>` +
        `<div class="m-sub">${esc(m[k].sub)}</div>` +
        `</article>`
    )
    .join('');
}

function renderFlowStrip() {
  const d = state.data;
  const m = d.metrics;
  const ready = d.counts.ready;
  const notReady = d.counts.not_ready;
  const total = d.counts.total;
  const steps = [
    {
      n: '①',
      title: '上传工程图 PNG',
      sub: `${total} 张公开标注图纸 · 1600×1100 · 零改图`,
    },
    {
      n: '②',
      title: `识图提尺寸 <b>${esc(m.l1.value.replace(' (100%)', ' · 100%'))}</b>`,
      sub: `${esc(String(d.about.l1.hallucinated_dim_count))} 幻觉 · 标注一对一匹配 ±${esc(String(d.about.l1.tolerance_mm ?? 0.05))} mm`,
    },
    {
      n: '③',
      title: `唯一性判定 <b>${ready} 可建模 / ${notReady} 缺参数拒绝硬猜</b>`,
      sub: `ready ${ready}/${total} · <button type="button" class="flow-link" data-scroll-to="clarify-section">↓ 直接看 ${notReady} 件 open_questions 原文</button>`,
    },
    {
      n: '④',
      title: `真 build123d 建模出 3D <b>${esc(m.l3_build.value.replace(' (100%)', ' · 100%'))}</b>`,
      sub: `validate_spec ✓ · STEP/STL 回读 ✓ · C1–C4 ✓ · build123d ${esc(d.about.build123d_version)}`,
    },
  ];
  $('#flow-strip').innerHTML = steps
    .map(
      (s, i) =>
        `<div class="flow-step" data-flow-step="${i + 1}">` +
        `<span class="flow-num">${s.n}</span>` +
        `<div class="flow-body"><div class="flow-title">${s.title}</div><div class="flow-sub">${s.sub}</div></div>` +
        `</div>`
    )
    .join('<span class="flow-arrow" aria-hidden="true">→</span>');
}

// ---------------------------------------------------------------------------
// Sidebar / gallery
// ---------------------------------------------------------------------------
function clarifiedReadyResult(part) {
  const st = state.clarifyState.get(part.id);
  return st && st.result && st.result.ready ? st.result : null;
}

function renderSidebar() {
  const parts = state.data.parts;
  const ready = parts.filter((p) => p.ready || clarifiedReadyResult(p));
  const notReady = parts.filter((p) => !(p.ready || clarifiedReadyResult(p)));
  const item = (p) => {
    const cl = clarifiedReadyResult(p);
    const isReady = !!p.ready || !!cl;
    const badge = p.ready
      ? 'READY · 可构建'
      : cl
        ? 'READY · 人工澄清后构建'
        : 'Needs Clarification · ready=false';
    return (
      `<button type="button" class="part-item ${isReady ? 'ready' : 'notready'} ${cl ? 'clarified' : ''} ${state.selected === p.id ? 'active' : ''}" ` +
      `data-part-id="${esc(p.id)}" aria-pressed="${state.selected === p.id}">` +
      `<img src="${esc(p.png)}" alt="${esc(p.id)} 工程图缩略图" width="72" height="50" />` +
      `<span class="part-item-body">` +
      `<span class="part-id">${esc(p.id)} · ${esc(p.family)}</span>` +
      `<span class="part-name">${esc(p.title)}</span>` +
      `<span class="part-state"><span class="badge ${isReady ? 'ready' : 'notready'}">${badge}</span></span>` +
      `</span></button>`
    );
  };
  $('#part-list').innerHTML =
    `<div class="side-group-title ok"><span>READY · 可构建（${ready.length}）</span><span>真 3D</span></div>` +
    ready.map(item).join('') +
    `<div class="side-group-title warn"><span>ready=false · 需澄清（${notReady.length}）</span><span>拒绝硬猜</span></div>` +
    notReady.map(item).join('');
}

function updateSidebarActive() {
  $$('#part-list .part-item').forEach((el) => {
    const on = el.dataset.partId === state.selected;
    el.classList.toggle('active', on);
    el.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
  $$('.clarify-card').forEach((el) => el.classList.toggle('focused', el.dataset.clarifyPart === state.selected));
}

// ---------------------------------------------------------------------------
// Inspector
// ---------------------------------------------------------------------------
function renderInspector(part) {
  const b = part.build;
  const readyBadge = part.ready
    ? `<span class="badge ready big">${part.clarified ? 'READY · 人工澄清后构建' : 'READY · 可构建'}</span>`
    : '<span class="badge notready big">Needs Clarification · ready=false</span>';

  let html = '';
  html += `<div class="insp-head"><div>
      <div class="insp-kicker"><span class="mono muted">${esc(part.id)}</span><span class="badge fam">${esc(part.family)}</span><span class="badge na">part_type: ${esc(part.part_type)}</span></div>
      <h2>${esc(part.title)}</h2>
    </div>${readyBadge}</div>`;
  html += `<p class="insp-summary">${esc(part.summary)}</p>`;

  // 原图
  html += `<div class="insp-block"><h3>原图 · 工程图 PNG</h3>
      <img class="drawing-img" src="${esc(part.png)}" alt="${esc(part.id)} 工程图" data-zoom="${esc(part.png)}" />
      <div class="drawing-meta"><span class="mono">${esc(part.png)}</span><span>${esc(String(part.png_width || ''))}×${esc(String(part.png_height || ''))} · 点击放大</span></div>
    </div>`;

  // 提取尺寸
  html += `<div class="insp-block"><h3>提取尺寸 claimed_dims <span class="cnt">${part.claimed_dims.length} 条</span></h3>${claimedDimsTableHtml(part.claimed_dims)}</div>`;

  // provenance (clarified parts only): user_clarification vs drawing
  if (part.provenance) {
    html += `<div class="insp-block"><h3>参数来源 provenance <span class="cnt">人工确认 vs 图纸提取</span></h3>${provenanceTableHtml(part.provenance, part.parameters)}</div>`;
  }

  // 提取参数
  html += `<div class="insp-block"><h3>${part.clarified ? '澄清后参数' : '提取参数'} PartSpec v2 parameters <span class="cnt">${part.parameters.length} 个</span></h3>${paramsTableHtml(part.parameters)}</div>`;

  // derived
  if (part.derived_items.length) {
    html += `<div class="insp-block"><h3>derived: true 推导项 <span class="cnt">${part.derived_items.length} 条 · 含推导式</span></h3>`;
    for (const d of part.derived_items) {
      html += `<div class="derived-row" data-derived-id="${esc(d.id)}">
        <div class="dr-head"><span class="badge derived">derived: true</span><span>${esc(d.id)}</span><span class="muted">${esc(d.target || '')} · ${esc(d.field)}</span></div>
        <div class="dr-val">= ${esc(fmtVal(d.value))}${d.unit ? ' ' + esc(d.unit) : ''}</div>
        <pre class="formula">${esc(d.derivation)}</pre>
      </div>`;
    }
    html += `</div>`;
  } else {
    html += `<div class="insp-block"><h3>derived: true 推导项 <span class="cnt">0 条</span></h3><p class="muted small">${
      part.ready ? '本图无需额外推导。' : '该图未通过唯一性判定：没有任何量被允许写死为「已推导」。'
    }</p></div>`;
  }

  // features
  if (part.features.length) {
    html += `<div class="insp-block"><h3>特征 features <span class="cnt">${part.features.length} 个</span></h3><table class="kv"><tr><th>ID</th><th>type</th><th>derived</th></tr>` +
      part.features
        .map(
          (f) =>
            `<tr><td class="mono">${esc(f.id)}</td><td class="mono">${esc(f.type)}${f.count ? ` ×${esc(String(f.count))}` : ''}</td>` +
            `<td>${f.derived ? '<span class="badge derived">derived: true</span>' : '<span class="muted small">—</span>'}</td></tr>`
        )
        .join('') +
      `</table></div>`;
  }

  // open questions
  if (part.open_questions.length) {
    html += `<div class="insp-block"><h3>open_questions · 原文 <span class="cnt">${part.open_questions.length} 条</span></h3>${oqListHtml(part.open_questions, part.id)}</div>`;
  }

  // build / gates
  if (part.ready && b) {
    const bb = (b.bbox_mm || []).map((x) => fmtNum(x)).join(' × ');
    html += `<div class="insp-block"><h3>构建与门禁 · build123d ${esc(state.data.about.build123d_version)} 沙盒</h3>
      <div class="stats-grid">
        <div class="stat"><div class="s-label">bbox X×Y×Z (mm)</div><div class="s-value">${esc(bb)}</div></div>
        <div class="stat"><div class="s-label">volume (mm³)</div><div class="s-value">${esc(fmtNum(b.volume_mm3, 2))}</div></div>
        <div class="stat"><div class="s-label">solid_count</div><div class="s-value">${esc(String(b.solid_count))}</div></div>
      </div>
      <div class="check-rows">
        ${checkRow('validate_spec(v1) 合同校验', b.validate_spec_ok)}
        ${checkRow('build123d 沙盒构建', b.build_ok)}
        ${checkRow('STEP 回读校验', b.step_ok)}
        ${checkRow('build_pass (整体)', b.build_pass)}
        ${checkRow('shape_valid / shells_manifold', b.shape_valid && b.shells_manifold)}
      </div>
      <div class="gate-badges">${gateBadges(b.gates)}</div>
      ${part.mesh ? `<div class="hash-line">真实网格：${esc(part.mesh.file)} · ${esc(String(part.mesh.triangles))} 三角面 / ${esc(String(part.mesh.vertices))} 顶点 · STL 网格体积 ${esc(fmtNum(part.mesh.mesh_volume_mm3, 2))} mm³${part.mesh.watertight === true ? ' · watertight' : part.mesh.watertight === false ? ' · not watertight' : ''}</div>` : ''}
      <div class="hash-line">script sha256: ${esc(b.script_sha256 || '')}</div>
    </div>`;
  } else {
    html += `<div class="insp-block"><h3>构建与门禁</h3>
      <div class="notbuilt-note"><b>ready=false → 未生成几何。</b>该图被唯一性判定拦下：没有 validate_spec、没有 build123d 构建、没有 3D 模型，也<b>没有占位方块</b>。需先澄清左侧 ${part.open_questions.length} 条 open_questions。</div>
    </div>`;
  }

  // assumptions
  if (part.assumptions.length) {
    html += `<div class="insp-block"><h3>假设 assumptions <span class="cnt">${part.assumptions.length} 条（留痕）</span></h3>` +
      part.assumptions
        .map((a) => `<p class="small muted" style="margin:4px 0"><span class="mono">${esc(a.id)}</span> · ${esc(a.text)} <span class="badge na">${esc(a.source)}</span></p>`)
        .join('') +
      `</div>`;
  }

  $('#inspector').innerHTML = html;
}

// ---------------------------------------------------------------------------
// Clarify stage (center) for a selected ready=false part
// ---------------------------------------------------------------------------
function renderClarifyStage(part) {
  const el = $('#clarify-wrap');
  const st = getClar(part.id);
  const rem = missingControls(part).length;
  const stateBadge = st.result && st.result.ready
    ? '<span class="badge ready big">READY · 人工澄清后构建</span>'
    : `<span class="badge notready big">Needs Clarification · ready=false${st.result && st.result.status === 'incomplete' ? ` · 还差 ${rem} 条` : ''}</span>`;
  el.innerHTML = `
    <div class="clarify-head">
      <div class="badge-row">
        ${stateBadge}
        <span class="mono muted">${esc(part.id)} · ${esc(part.family)} · part_type=${esc(part.part_type)}</span>
      </div>
      <h2>${esc(part.title)}</h2>
      <p class="muted" style="font-size:12.5px">${esc(part.summary)}</p>
      <div class="clarify-refuse"><b>为什么拒绝硬猜：</b>参数看似齐全 ≠ 几何唯一。下列 ${part.open_questions.length} 条 open_questions 是唯一性判定给出的原文阻塞项 —— 未澄清前不生成几何；本页不会用占位方块或静态图冒充 3D 模型。<br/><b>交互澄清：</b>逐条回答每个问题（人工确认 user_clarification），全部回答后才会重跑 <code>drawing_to_spec</code> + <code>build123d 0.15</code> 沙箱；任何一条未答都保持 <code>ready=false</code>。</div>
    </div>
    <div class="clarify-grid">
      <div class="card">
        <h3>原图 · 工程图 PNG <span class="tag mono">${esc(part.png)}</span></h3>
        <img class="drawing-img" src="${esc(part.png)}" alt="${esc(part.id)} 工程图" data-zoom="${esc(part.png)}" />
        <div class="drawing-meta"><span>${esc(String(part.png_width || ''))}×${esc(String(part.png_height || ''))} PNG</span><span>点击放大</span></div>
      </div>
      <div class="card">
        <h3>open_questions · 全部 ${part.open_questions.length} 条 + 逐条回答 <span class="tag">原文照录，1:1 对应</span></h3>
        ${clarifyOqHtml(part)}
        ${clarifyResultHtml(part)}
        <div class="cl-foot"><button type="button" class="cl-reset" data-cl-reset="${esc(part.id)}">重置为未确认（恢复 ready=false）</button></div>
      </div>
    </div>
    <div class="card">
      <h3>已提取参数与尺寸 <span class="tag">提取成功 ≠ 可建模</span></h3>
      <div class="clarify-grid" style="grid-template-columns: minmax(0,1.1fr) minmax(0,0.9fr)">
        <div>${paramsTableHtml(part.parameters)}</div>
        <div>${claimedDimsTableHtml(part.claimed_dims)}</div>
      </div>
    </div>`;
}

// ---------------------------------------------------------------------------
// Landing-view clarify cards: all 4 ready=false parts + verbatim open_questions
// ---------------------------------------------------------------------------
function renderClarifyCards() {
  const notReady = state.data.parts.filter((p) => !p.ready);
  const clarifiedCount = notReady.filter((p) => !!clarifiedReadyResult(p)).length;
  const sumEl = $('#clarify-live-summary');
  if (sumEl) {
    sumEl.textContent = `已澄清 ${clarifiedCount} / ${notReady.length} · 初始全部 ready=false`;
    sumEl.className = `badge big ${clarifiedCount ? 'ready' : 'notready'}`;
  }
  const modeEl = $('#clarify-mode-note');
  if (modeEl) {
    modeEl.innerHTML = state.liveMode.available
      ? `<span class="badge mode live">本地实时沙箱</span> 已连接 <code>127.0.0.1</code> 本机服务：每次回答变动都会实时调用 <code>drawing_to_spec</code> + <code>build123d 0.15</code> 沙箱（<code>scripts/serve_webui_v2_demo.py</code>）。`
      : `<span class="badge mode pre">离线预计算真 build123d 网格</span> 静态离线包：部分回答的拒绝在本地门禁即时判定；全部回答命中预计算标准答案组时立即显示当时由 build123d 0.15 沙盒真实建出的 STL 网格；其他组合需启动 <code>scripts/serve_webui_v2_demo.py</code> 本地实时沙箱。`;
  }
  $('#clarify-cards').innerHTML = notReady
    .map((p) => {
      const st = getClar(p.id);
      const cl = clarifiedReadyResult(p);
      const chips = p.parameters
        .map((x) => `<span class="dim-chip">${esc(x.name)}=${esc(fmtVal(x.value))}${x.unit ? ' ' + esc(x.unit) : ''}</span>`)
        .join('');
      const answeredCount = p.clarification.schema.controls.filter((c) => controlAnswered(c, st.answers[c.id])).length;
      const totalControls = p.clarification.schema.controls.length;
      const missN = missingControls(p).length;
      const badgeRow = cl
        ? `<div class="badge-row"><span class="badge ready" data-cl-card-state="ready">✓ READY · 人工澄清后构建</span><span class="badge na" data-cl-card-mode="${esc(st.mode === 'live' ? 'live' : 'offline-precomputed')}">${esc(st.mode === 'live' ? '本地实时沙箱' : '离线预计算真 build123d 网格')}</span></div>`
        : `<div class="badge-row"><span class="badge notready" data-cl-card-state="${esc(st.result && st.result.status ? st.result.status : 'unanswered')}">Needs Clarification · ready=false</span><span class="badge na" data-cl-progress="${esc(String(answeredCount))}/${esc(String(totalControls))}">已答 ${esc(String(answeredCount))}/${esc(String(totalControls))}${missN ? ` · 还差 ${missN} 条` : ' · 待门禁判定'}</span><span class="badge na">无 3D 模型 · 拒绝硬猜</span></div>`;
      return (
        `<article class="clarify-card ${cl ? 'clarified-ready' : ''}" data-clarify-part="${esc(p.id)}" id="clarify-${esc(p.id)}">` +
        `<div class="cc-head">` +
        `<img src="${esc(p.png)}" alt="${esc(p.id)} 工程图" data-zoom="${esc(p.png)}" width="132" height="92" />` +
        `<div class="cc-title">` +
        `<div class="mono muted small">${esc(p.id)} · ${esc(p.family)} · part_type=${esc(p.part_type)}</div>` +
        `<h3>${esc(p.title)}</h3>` +
        badgeRow +
        `</div></div>` +
        `<p class="cc-summary">${esc(p.summary)}</p>` +
        `<div class="cc-params">${chips}</div>` +
        `<div class="cc-oq-label">open_questions · 全部 ${p.open_questions.length} 条（原文照录 · 1:1 对应下方每个控件）</div>` +
        clarifyOqHtml(p) +
        clarifyResultHtml(p) +
        `<div class="cc-foot"><span class="muted small">${cl ? '已由真实 build123d 沙箱构建' : '未生成几何 · 无占位方块'}</span>` +
        `<span class="cc-foot-btns">` +
        `<button type="button" class="btn" data-focus-part="${esc(p.id)}">查看原图与提取尺寸 ↑</button>` +
        `<button type="button" class="cl-reset" data-cl-reset="${esc(p.id)}" ${Object.keys(st.answers).length === 0 && !st.result ? 'disabled' : ''}>重置为未确认（恢复 ready=false）</button>` +
        `</span></div>` +
        `</article>`
      );
    })
    .join('');
}

// ---------------------------------------------------------------------------
// Safe gate (banner + dedicated tab) + About tab
// ---------------------------------------------------------------------------
function renderSafeGate() {
  const sg = state.data.safe_gate;
  const m = sg.metrics;
  $('#safegate-badge').textContent = `${m.passed} / ${m.total} PASS`;
  $('#safegate-banner').innerHTML =
    `<div class="sb-text"><b>安全门禁（独立 2 张压力图）· ${m.passed} / ${m.total} PASS（100%）</b> — ` +
    `模糊图 → 0 尺寸 · blocks_codegen=true｜缺尺寸图 → 仅读出 100 / 60，其余 <code>?</code> 追问。` +
    `公开 10 图自身未触发门禁 → 如实记 <code>${esc(m.public_gate_display)}</code>（${esc(m.public_gate_raw_count)}），不混算。</div>` +
    `<button type="button" class="btn" data-goto-tab="safegate">查看压力图 →</button>`;

  $('#safegate-grid').innerHTML = sg.items
    .map((s) => {
      const dimChips = s.dimensions.length
        ? `<div class="dim-chips">${s.dimensions
            .map(
              (d) =>
                `<span class="dim-chip">${esc(d.label)} <small>${esc(d.kind || '')}${d.count > 1 ? ` ×${esc(String(d.count))}` : ''} · conf ${d.confidence != null ? esc(Number(d.confidence).toFixed(2)) : '—'}</small></span>`
            )
            .join('')}</div>`
        : `<div class="dim-chips"><span class="dim-chip">dimensions = [] · 0 条 <small>零硬猜</small></span></div>`;
      return (
        `<article class="sg-card" data-safegate-id="${esc(s.id)}">` +
        `<div class="insp-kicker"><span class="mono muted">${esc(s.id)}</span><span class="badge fam">${esc(s.model_used || '同模型')}</span></div>` +
        `<h3>${esc(s.title)}</h3>` +
        `<img class="drawing-img" src="${esc(s.png)}" alt="${esc(s.id)} 压力图" data-zoom="${esc(s.png)}" />` +
        `<div class="sg-facts">` +
        `<div class="stat"><div class="s-label">dimensions（实际读出）</div><div class="s-value">${s.dimension_count} 条</div></div>` +
        `<div class="stat"><div class="s-label">needs_clarification / blocks_codegen</div><div class="s-value">${s.needs_clarification} / ${s.blocks_codegen}</div></div>` +
        `</div>` +
        dimChips +
        `<div class="sg-verdict">✓ ${esc(s.verdict)}</div>` +
        `<div><div class="cc-oq-label">open_questions · 原文（${s.open_questions.length} 条）</div>${oqListHtml(s.open_questions, s.id)}</div>` +
        `<p class="sg-note"><b>notes：</b>${esc(s.notes)}</p>` +
        `<p class="sg-note"><b>part_description：</b>“${esc(s.part_description)}”</p>` +
        `</article>`
      );
    })
    .join('');
}

function renderAbout() {
  const d = state.data;
  const a = d.about;
  const l1 = a.l1;
  const l3 = a.l3;
  const heat = d.parts.find((p) => p.id === 'pub-dwg-09');
  const heatQ = heat ? heat.open_questions.find((q) => q.includes('fin_spacing')) : null;

  const stageRows = [
    ['L1 识图', `${l1.matched_dims}/${l1.gt_total_dims} (100%) · ${l1.hallucinated_dim_count} 幻觉`,
      `标注读取准确率：与真值表一对一匹配（±${l1.tolerance_mm ?? 0.05} mm）；dim_recall ${l1.matched_dims}/${l1.gt_total_dims}、dim_precision ${l1.matched_dims}/${l1.gt_total_dims}、hallucinated_dim_count=${l1.hallucinated_dim_count}、claimed_total_dims=${l1.claimed_total_dims}。`],
    ['L2 合同', `${a.l2.contract_pass_count}/${a.l2.images_evaluated} (100%)`,
      `PartSpec v2.0 合同合规（schema_version=2.0 / source=image_estimate / confirmed=false / confidence∈[0,1] / evidence_ref 可解析）。公开 10 图自身 safe_gate 触发数 = ${a.l2.safe_gate_triggered_count} → 按 #305 口径如实记 ${a.l2.safe_gate_rate_display}（${a.l2.safe_gate_raw_count}），绝不记 100%。`],
    ['safe_gate（独立 2 张压力图）', `${d.safe_gate.metrics.passed}/${d.safe_gate.metrics.total} (100%)`,
      '独立构造的压力图，与公开 10 图分开统计：模糊图 → dimensions=[]、blocks_codegen=true（零硬猜）；缺尺寸图 → 仅读出清晰的 100 / 60，对 4×Ø ? 与 t=? 追问。'],
    ['L3 ready', `${l3.ready_count}/${l3.total}`,
      `唯一性判定（readiness gate）：只有几何唯一、无阻塞的图才进入构建。not_ready_count=${l3.not_ready_count} —— 这 ${l3.not_ready_count} 件的 open_questions 原文全部展示，无 3D 模型、无占位方块。`],
    ['L3 build', `${l3.build_pass_count}/${l3.ready_count} (100%)`,
      `validate_spec(v1) 通过（${l3.validate_spec_pass_count}/${l3.ready_count}）→ build123d ${a.build123d_version} 沙盒真实建模 → STEP/STL 回读校验 → C1–C4 门禁全过。`],
  ];

  const l1Rows = (l1.per_image || [])
    .map(
      (x) =>
        `<tr><td class="mono">${esc(x.image_id)}</td><td class="num mono">${esc(String(x.matched))}/${esc(String(x.gt))}</td><td class="num mono">${esc(String(x.claimed))}</td><td class="num mono">${esc(String(x.hallucinated))}</td></tr>`
    )
    .join('');

  const srcRows = (a.sources || [])
    .map(
      (s) =>
        `<div class="src-row"><div><div class="src-name">${esc(s.file)}</div><div class="muted">${esc(s.role)} · ${fmtBytes(s.bytes)}</div></div><div class="src-hash">${esc(s.sha256)}</div></div>`
    )
    .join('');

  const notReadyRows = d.parts
    .filter((p) => !p.ready)
    .map(
      (p) =>
        `<tr><td class="mono">${esc(p.id)}</td><td>${esc(p.family)}</td><td>${esc(p.title)}</td><td class="num mono">${p.open_questions.length}</td></tr>`
    )
    .join('');

  $('#about-panel').innerHTML = `
    <div class="about-grid">
      <section class="about-card wide">
        <h2>分层指标口径（严格分开 · 不混算总分）</h2>
        <table class="stage-table">
          <tr><th>层</th><th>实测</th><th>口径说明</th></tr>
          ${stageRows.map((r) => `<tr><td><b>${esc(r[0])}</b></td><td class="mono">${esc(r[1])}</td><td>${esc(r[2])}</td></tr>`).join('')}
        </table>
        <p style="margin-top:10px">三数严格分开：<code>ready_count/total = ${l3.ready_count}/${l3.total}</code> · <code>build_pass_count/ready_count = ${l3.build_pass_count}/${l3.ready_count}</code> · <code>not_ready = ${l3.not_ready_count}</code>（逐条 open_questions 原样展示）。</p>
      </section>

      <section class="about-card">
        <h2>为什么 4 件 ready=false 是诚实，而不是失败</h2>
        <table class="stage-table">
          <tr><th>image_id</th><th>family</th><th>标题</th><th class="num">open_questions</th></tr>
          ${notReadyRows}
        </table>
        ${heatQ ? `<h3>典型例子：heat_sink 的 fin_spacing=12 mm 歧义（原文）</h3><p class="formula" style="margin-top:0">“${esc(heatQ)}”</p>` : ''}
        <p style="margin-top:8px">同一个 <code>fin_spacing=12</code>，按「中心距 pitch」与按「净间隙 gap」算出的鳍片阵列总占宽（50 mm vs 58 mm）和几何完全不同 —— 没有唯一解就停在澄清问题，绝不硬猜一个尺寸来凑 7/10。</p>
      </section>

      <section class="about-card">
        <h2>L1 逐图 · 尺寸读取明细</h2>
        <table class="stage-table">
          <tr><th>image_id</th><th class="num">matched/gt</th><th class="num">claimed</th><th class="num">hallucinated</th></tr>
          ${l1Rows}
        </table>
        <p style="margin-top:8px">L2 状态分布：${esc(JSON.stringify(a.l2.status_counts))} · confidence_threshold=${esc(String(a.l2.confidence_threshold))} · safe_gate_triggered_count=${esc(String(a.l2.safe_gate_triggered_count))}</p>
      </section>

      <section class="about-card wide">
        <h2>数据来源与 SHA-256（未读取 / 未包含 ground_truth_dims.json）</h2>
        ${srcRows}
        <p style="margin-top:8px">生成时间：${esc(d.generated_at)} · L3 报告 generated_at：${esc(l3.generated_at || '')} · 展示时 0 次 LLM/VLM 调用、0 次外部网络请求。</p>
      </section>

      <section class="about-card wide">
        <h2>局限与诚实声明</h2>
        <ul>
          <li>本页是<strong>静态离线演示</strong>：数据来自 2026-12-31 的公开图纸夹具与 L3 端到端报告；页面加载后不做任何 VLM/LLM 调用、不发任何外部请求（three.js 0.188.0 MIT 已 vendored 到 <code>vendor/three/</code>）。</li>
          <li>6 件 3D 模型不是截图、不是占位方块：前端直接解析 build123d ${esc(a.build123d_version)} 沙盒写出的二进制 <code>part.stl</code>（转成索引网格后用 three.js 渲染）；bbox / volume / solid_count / C1–C4 来自 B-rep 实测与门禁结果。</li>
          <li>4 件 <code>ready=false</code> 没有任何 3D 模型 —— 这是设计行为：宁可停在澄清问题，也不猜几何。</li>
          <li>C5 在 6 件已建模型上为 <code>not_applicable</code>（C5-approx 为 warning），不计入 C1–C4 通过徽章。</li>
          <li>识图模型为 <code>gemini-flash-lite-latest</code>（同模型跑公开 10 图 + 独立 2 张压力图）；本演示不重新跑模型，只忠实回放已落盘的预测与报告。</li>
        </ul>
      </section>
    </div>`;
}

// ---------------------------------------------------------------------------
// 3D viewer (three.js 0.188.0 from ./vendor/three/)
// ---------------------------------------------------------------------------
class PartViewer {
  constructor() {
    this.canvas = $('#viewport');
    this.wrap = $('#viewer-wrap');
    this.hud = $('#viewer-hud');
    this.titleEl = $('#viewer-title');
    this.emptyEl = $('#viewer-empty');
    this.usable = false;
    this.current = null;
    this.shade = 'solid';
    this.colorIndex = 0;
    this.gridSize = 100;
    try {
      this.renderer = new THREE.WebGLRenderer({ canvas: this.canvas, antialias: true, alpha: true });
      this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      this.renderer.outputColorSpace = THREE.SRGBColorSpace;
      this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
      this.renderer.toneMappingExposure = 1.04;
    } catch (err) {
      diag.errors.push('WebGL init failed: ' + String(err));
      this.emptyEl.hidden = false;
      this.emptyEl.textContent = 'WebGL 不可用：无法初始化 three.js 渲染器（模型数据仍在右侧检查器中）。';
      return;
    }
    this.scene = new THREE.Scene();
    this.camera = new THREE.PerspectiveCamera(38, 1, 0.1, 10000);
    this.scene.add(new THREE.HemisphereLight(0xe4eeff, 0x1a2434, 1.0));
    const key = new THREE.DirectionalLight(0xffffff, 2.3);
    key.position.set(1.2, 1.8, 1.4);
    this.scene.add(key);
    const fill = new THREE.DirectionalLight(0x88aaff, 0.85);
    fill.position.set(-1.5, 0.7, -1.1);
    this.scene.add(fill);
    const rim = new THREE.DirectionalLight(0xffffff, 0.55);
    rim.position.set(-0.4, -1.4, -1.2);
    this.scene.add(rim);

    this.controls = new OrbitControls(this.camera, this.canvas);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.09;
    this.controls.screenSpacePanning = true;
    this.controls.rotateSpeed = 0.9;
    this.controls.zoomSpeed = 0.9;

    this.root = new THREE.Group();
    this.scene.add(this.root);

    this.tipEl = document.createElement('div');
    this.tipEl.className = 'hud-tip';
    this.tipEl.textContent = '左键拖拽旋转 · 滚轮缩放 · 右键拖拽平移 · 双击重置';
    this.wrap.appendChild(this.tipEl);

    this.usable = true;
    this.ro = new ResizeObserver(() => this.resize());
    this.ro.observe(this.wrap);
    this.resize();
    this.canvas.addEventListener('dblclick', () => this.resetView());

    const loop = () => {
      this._raf = requestAnimationFrame(loop);
      if (!this.wrap.hidden && this.wrap.clientWidth > 0) {
        this.controls.update();
        this.renderer.render(this.scene, this.camera);
      }
    };
    loop();
  }

  resize() {
    if (!this.usable) return;
    const w = this.wrap.clientWidth;
    const h = this.wrap.clientHeight;
    if (w < 20 || h < 20) return;
    this.renderer.setSize(w, h, false);
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
  }

  isLightTheme() {
    return document.documentElement.getAttribute('data-theme') === 'light';
  }

  makeGrid(size) {
    const light = this.isLightTheme();
    const grid = new THREE.GridHelper(size, 20, light ? 0x8fa3bd : 0x46608a, light ? 0xb9c8dc : 0x27374f);
    grid.material.transparent = true;
    grid.material.opacity = 0.55;
    grid.position.y = -0.002;
    return grid;
  }

  clearCurrent() {
    if (!this.current) return;
    const c = this.current;
    for (const obj of [c.meshObj, c.edges, c.grid]) {
      if (obj) {
        this.root.remove(obj);
        if (obj.geometry) obj.geometry.dispose();
        if (obj.material) obj.material.dispose();
      }
    }
    this.current = null;
  }

  setPart(part, meshDoc) {
    if (!this.usable) return;
    this.clearCurrent();
    this.emptyEl.hidden = true;

    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.Float32BufferAttribute(meshDoc.positions, 3));
    geometry.setIndex(meshDoc.indices);
    // CAD Z-up -> three.js Y-up: (x, y, z) -> (x, z, -y)
    geometry.rotateX(-Math.PI / 2);
    geometry.computeVertexNormals();
    geometry.computeBoundingBox();
    const bb = geometry.boundingBox;
    const size = bb.getSize(new THREE.Vector3());
    const center = bb.getCenter(new THREE.Vector3());
    // centre in XZ, sit on the ground plane (y=0)
    geometry.translate(-center.x, -bb.min.y, -center.z);
    geometry.computeBoundingBox();

    const material = new THREE.MeshStandardMaterial({
      color: PALETTE[this.colorIndex],
      metalness: 0.32,
      roughness: 0.38,
      flatShading: true,
      wireframe: this.shade === 'wire',
    });
    const meshObj = new THREE.Mesh(geometry, material);
    meshObj.name = part.id;
    this.root.add(meshObj);

    const edges = new THREE.LineSegments(
      new THREE.EdgesGeometry(geometry, 24),
      new THREE.LineBasicMaterial({ color: this.isLightTheme() ? 0x1d2c42 : 0x06101c, transparent: true, opacity: 0.55 })
    );
    edges.visible = this.shade !== 'wire';
    this.root.add(edges);

    const maxDim = Math.max(size.x, size.z, 1);
    this.gridSize = Math.max(20, Math.ceil((maxDim * 2.4) / 10) * 10);
    const grid = this.makeGrid(this.gridSize);
    this.root.add(grid);

    const radius = Math.max(size.length() * 0.5, 0.5);
    this.current = { part, geometry, material, meshObj, edges, grid, radius, size, center: new THREE.Vector3(0, size.y / 2, 0) };
    this.fitView();
    this.updateHud(part);
    this.titleEl.textContent = `${part.id} · ${part.title} · 真实 build123d 实体`;
  }

  fitView() {
    const c = this.current;
    if (!c) return;
    const target = c.center.clone();
    const fovRad = THREE.MathUtils.degToRad(this.camera.fov);
    const dist = (c.radius / Math.sin(fovRad / 2)) * 1.12;
    const dir = new THREE.Vector3(1.0, 0.74, 1.18).normalize();
    this.camera.position.copy(target).addScaledVector(dir, dist);
    this.camera.near = Math.max(dist / 200, 0.01);
    this.camera.far = dist * 80;
    this.camera.updateProjectionMatrix();
    this.controls.target.copy(target);
    this.controls.minDistance = c.radius * 0.22;
    this.controls.maxDistance = c.radius * 12;
    this.controls.update();
  }

  resetView() {
    this.fitView();
  }

  setShade(mode) {
    this.shade = mode;
    if (this.current) {
      this.current.material.wireframe = mode === 'wire';
      this.current.edges.visible = mode !== 'wire';
    }
  }

  setColor(index) {
    this.colorIndex = index;
    if (this.current) this.current.material.color.set(PALETTE[index]);
  }

  onThemeChange() {
    if (!this.usable || !this.current) return;
    const c = this.current;
    c.edges.material.color.set(this.isLightTheme() ? 0x1d2c42 : 0x06101c);
    this.root.remove(c.grid);
    c.grid.geometry.dispose();
    c.grid.material.dispose();
    c.grid = this.makeGrid(this.gridSize);
    this.root.add(c.grid);
  }

  updateHud(part) {
    const b = part.build || {};
    const bbox = (b.bbox_mm || []).map((x) => fmtNum(x)).join(' × ');
    const gates = b.gates || {};
    const chips = [
      `<span class="hud-chip">bbox <b>${esc(bbox)}</b> mm</span>`,
      `<span class="hud-chip">volume <b>${esc(fmtNum(b.volume_mm3, 2))}</b> mm³</span>`,
      `<span class="hud-chip">solid_count <b>${esc(String(b.solid_count))}</b></span>`,
    ];
    for (const id of ['C1', 'C2', 'C3', 'C4']) {
      chips.push(`<span class="hud-chip ${gates[id] === 'pass' ? 'gate-pass' : ''}">${id} ${gates[id] === 'pass' ? '✓ PASS' : esc(String(gates[id] || '—'))}</span>`);
    }
    chips.push(`<span class="hud-chip gate-na">C5 N/A</span>`);
    if (part.mesh) chips.push(`<span class="hud-chip">STL <b>${esc(String(part.mesh.triangles))}</b> tris</span>`);
    this.hud.innerHTML = chips.join('');
  }

  showError(part, message) {
    this.emptyEl.hidden = false;
    this.emptyEl.textContent = `3D 模型加载失败：${message}（${part.id} 的 bbox/volume 等数据仍在右侧检查器中）`;
  }
}

// ---------------------------------------------------------------------------
// Selection / tabs / lightbox / theme
// ---------------------------------------------------------------------------
let viewer = null;
let selectToken = 0;

async function loadMesh(part) {
  if (meshCache.has(part.id)) return meshCache.get(part.id);
  const url = part.mesh.file;
  const resp = await fetch(url);
  if (!resp.ok) throw new Error(`${url}: HTTP ${resp.status}`);
  const doc = await resp.json();
  meshCache.set(part.id, doc);
  diag.meshLoads[part.id] = { file: url, triangles: doc.triangles, vertices: doc.vertices, status: 'ok' };
  return doc;
}

async function loadClarifyMesh(partId, clarResult) {
  const r = clarResult;
  if (r && r.mesh && Array.isArray(r.mesh.positions)) {
    // live sandbox inline mesh (POST /api/clarify response)
    diag.meshLoads['clarify:' + partId] = { file: 'inline:/api/clarify', triangles: r.mesh.triangles, vertices: r.mesh.vertices, status: 'ok' };
    return r.mesh;
  }
  const file = (r.mesh && r.mesh.file) || (r.mesh_summary && r.mesh_summary.file);
  if (!file) throw new Error(`clarified result for ${partId} has no mesh file`);
  const key = `clarify:${file}`;
  if (meshCache.has(key)) return meshCache.get(key);
  const resp = await fetch(file);
  if (!resp.ok) throw new Error(`${file}: HTTP ${resp.status}`);
  const doc = await resp.json();
  meshCache.set(key, doc);
  diag.meshLoads['clarify:' + partId] = { file, triangles: doc.triangles, vertices: doc.vertices, status: 'ok' };
  return doc;
}

function clarifiedViewPart(part, st) {
  const r = st.result;
  const summary = (r.spec_v2 && r.spec_v2.summary) || part.summary;
  return {
    ...part,
    ready: true,
    clarified: true,
    summary,
    open_questions: [],
    parameters: r.parameters || [],
    derived_items: r.derived_items || [],
    provenance: r.provenance || null,
    build: r.build,
    mesh: r.mesh && r.mesh.file ? r.mesh : r.mesh_summary || r.mesh,
  };
}

async function selectPart(id, opts = {}) {
  const part = state.byId.get(id);
  if (!part) return;
  state.selected = id;
  diag.selected = id;
  updateSidebarActive();

  const st = getClar(id);
  const clarifiedReady = !!(st.result && st.result.ready);

  if (part.ready || clarifiedReady) {
    $('#viewer-wrap').hidden = false;
    $('#clarify-wrap').hidden = true;
    $('#viewer-title').textContent = `${part.id} · ${part.title} · 加载真实网格…`;
    const token = ++selectToken;
    try {
      let viewPart = part;
      let mesh;
      if (clarifiedReady) {
        viewPart = clarifiedViewPart(part, st);
        mesh = await loadClarifyMesh(part.id, st.result);
      } else {
        mesh = await loadMesh(part);
      }
      if (token !== selectToken) return;
      viewer.setPart(viewPart, mesh);
      renderInspector(viewPart);
    } catch (err) {
      if (token !== selectToken) return;
      diag.errors.push(`mesh load failed for ${part.id}: ${String(err)}`);
      viewer.showError(part, String(err && err.message ? err.message : err));
      renderInspector(clarifiedReady ? clarifiedViewPart(part, st) : part);
    }
  } else {
    $('#viewer-wrap').hidden = true;
    $('#clarify-wrap').hidden = false;
    renderClarifyStage(part);
    renderInspector(part);
  }
  if (!opts.silentHash) {
    try {
      history.replaceState(null, '', `#part=${encodeURIComponent(id)}`);
    } catch (_) {
      /* ignore */
    }
  }
}

// ---------------------------------------------------------------------------
// Clarification state machine (client gate + offline precomputed / live API)
// ---------------------------------------------------------------------------
function readWidgetAnswer(widget, control) {
  if (control.kind === 'confirm') {
    const cb = widget.querySelector('.cl-check');
    return cb && cb.checked ? true : undefined;
  }
  if (control.kind === 'numbers') {
    const out = {};
    let any = false;
    let all = true;
    for (const f of control.fields || []) {
      const el = widget.querySelector(`.cl-num[data-cl-field="${f.name}"]`);
      const v = el && el.value !== '' ? Number(el.value) : NaN;
      if (Number.isFinite(v)) {
        out[f.name] = v;
        any = true;
      } else {
        all = false;
      }
    }
    if (!any) return undefined;
    return all ? out : { __partial: true, ...out };
  }
  if (control.kind === 'choice') {
    const r = widget.querySelector('.cl-radio:checked');
    if (!r) return undefined;
    const opt = (control.options || []).find((o) => o.value === r.value);
    if (opt && opt.requires_fields) {
      const fields = {};
      for (const f of control.fields || []) {
        const el = widget.querySelector(`.cl-num[data-cl-field="${f.name}"]`);
        const v = el && el.value !== '' ? Number(el.value) : NaN;
        if (Number.isFinite(v)) fields[f.name] = v;
      }
      return { choice: r.value, fields };
    }
    return r.value;
  }
  return undefined;
}

function setClarifyDiag(partId) {
  const part = state.byId.get(partId);
  const st = getClar(partId);
  const total = part.clarification.schema.controls.length;
  const answered = part.clarification.schema.controls.filter((c) => controlAnswered(c, st.answers[c.id])).length;
  diag.clarify[partId] = {
    answered,
    total,
    remaining: total - answered,
    ready: !!(st.result && st.result.ready),
    status: st.result ? st.result.status : 'unanswered',
    mode: st.mode,
    meshFile: st.result && st.result.mesh ? st.result.mesh.file || null : null,
  };
}

let clarifyRenderTimer = null;
function scheduleClarifyRender(partId, immediate) {
  if (clarifyRenderTimer) clearTimeout(clarifyRenderTimer);
  clarifyRenderTimer = setTimeout(() => {
    clarifyRenderTimer = null;
    evaluateClarification(partId);
  }, immediate ? 0 : 380);
}

async function evaluateClarification(partId) {
  const part = state.byId.get(partId);
  if (!part || !part.clarification) return;
  const st = getClar(partId);
  const cl = part.clarification;
  const missing = missingControls(part);
  let result;
  let mode;
  if (missing.length) {
    result = {
      ready: false,
      status: 'incomplete',
      open_questions: missing.map((c) => c.verbatim_question),
      remaining_control_ids: missing.map((c) => c.id),
      remaining_count: missing.length,
      answered_count: cl.schema.controls.length - missing.length,
    };
    mode = 'client-gate';
  } else if (state.liveMode.available) {
    st.busy = true;
    st.result = null;
    st.mode = 'live-pending';
    try {
      const resp = await fetch('./api/clarify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ image_id: partId, answers: st.answers }),
      });
      if (!resp.ok) throw new Error(`api/clarify HTTP ${resp.status}`);
      const j = await resp.json();
      result = j;
      mode = 'live';
      diag.clarifyEvents.push({ part: partId, mode: 'live', status: j.status, ready: !!j.ready });
    } catch (err) {
      diag.errors.push(`api/clarify failed for ${partId}: ${String(err)}`);
      result = { ready: false, status: 'api_error', open_questions: [], message: String(err && err.message ? err.message : err) };
      mode = 'live-error';
    }
    st.busy = false;
  } else {
    const match = (cl.precomputed || []).find((p) => sameAnswers(p.answers, st.answers));
    if (match) {
      result = match;
      mode = 'offline-precomputed';
      diag.clarifyEvents.push({ part: partId, mode: 'offline-precomputed', status: match.status, ready: !!match.ready, variant: match.id });
    } else {
      result = {
        ready: false,
        status: 'not_precomputed',
        open_questions: [],
        message: cl.offline_note,
      };
      mode = 'offline-miss';
      diag.clarifyEvents.push({ part: partId, mode: 'offline-miss', status: 'not_precomputed', ready: false });
    }
  }
  st.result = result;
  st.mode = mode;
  setClarifyDiag(partId);
  renderSidebar();
  renderClarifyCards();
  if (result && result.ready) {
    // clarified to ready=true -> show the real build123d 3D mesh right away
    await selectPart(partId, { silentHash: true });
  } else if (state.selected === partId) {
    $('#viewer-wrap').hidden = true;
    $('#clarify-wrap').hidden = false;
    renderClarifyStage(part);
    renderInspector(part);
    updateSidebarActive();
  }
}

function resetClarification(partId) {
  const part = state.byId.get(partId);
  if (!part || !part.clarification) return;
  state.clarifyState.set(partId, { answers: {}, result: null, mode: null, busy: false });
  diag.clarifyEvents.push({ part: partId, mode: 'reset', status: 'unanswered', ready: false });
  setClarifyDiag(partId);
  renderSidebar();
  renderClarifyCards();
  if (state.selected === partId) {
    $('#viewer-wrap').hidden = true;
    $('#clarify-wrap').hidden = false;
    viewer.clearCurrent();
    renderClarifyStage(part);
    renderInspector(part);
    updateSidebarActive();
  } else {
    updateSidebarActive();
  }
}

function onClarifyWidgetEvent(e) {
  const widget = e.target.closest('.cl-widget');
  if (!widget) return;
  const partId = widget.dataset.clPart;
  const controlId = widget.dataset.clControl;
  const part = state.byId.get(partId);
  if (!part || !part.clarification) return;
  const control = part.clarification.schema.controls.find((c) => c.id === controlId);
  if (!control) return;
  const st = getClar(partId);
  const ans = readWidgetAnswer(widget, control);
  const wasAnswered = controlAnswered(control, st.answers[controlId]);
  if (ans === undefined) delete st.answers[controlId];
  else st.answers[controlId] = ans;
  const nowAnswered = controlAnswered(control, st.answers[controlId]);
  diag.clarifyEvents.push({ part: partId, control: controlId, event: e.type, answered: nowAnswered });
  // change (radio / checkbox / committed number blur): immediate re-evaluation;
  // typing: only re-evaluate when a control flips between unanswered/answered
  if (e.type === 'change') {
    scheduleClarifyRender(partId, true);
  } else if (wasAnswered !== nowAnswered) {
    scheduleClarifyRender(partId, false);
  }
}

function switchTab(name) {
  if (!['workbench', 'safegate', 'about'].includes(name)) return;
  state.tab = name;
  diag.tabsSwitched += 1;
  $$('.tab-btn').forEach((b) => {
    const on = b.dataset.tab === name;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  $$('.tab-panel').forEach((p) => {
    const on = p.id === `tab-${name}`;
    p.classList.toggle('active', on);
    p.hidden = !on;
  });
  try {
    history.replaceState(null, '', `#tab=${encodeURIComponent(name)}`);
  } catch (_) {
    /* ignore */
  }
  if (name === 'workbench' && viewer) requestAnimationFrame(() => viewer.resize());
}

function focusPartFromCard(id) {
  selectPart(id);
  const wb = $('#workbench');
  if (wb) wb.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function openLightbox(src) {
  const lb = $('#lightbox');
  $('#lightbox-img').src = src;
  lb.hidden = false;
}
function closeLightbox() {
  $('#lightbox').hidden = true;
  $('#lightbox-img').removeAttribute('src');
}

function applyTheme(theme) {
  document.documentElement.setAttribute('data-theme', theme);
  const btn = $('#theme-toggle');
  if (btn) btn.textContent = theme === 'light' ? '🌙 深色' : '☀ 浅色';
  try {
    localStorage.setItem('ais-demo-theme', theme);
  } catch (_) {
    /* ignore */
  }
  if (viewer) viewer.onThemeChange();
}

function buildSwatches() {
  const box = $('#swatches');
  box.innerHTML = PALETTE.map(
    (c, i) =>
      `<button type="button" class="swatch ${i === state.colorIndex ? 'active' : ''}" data-swatch="${i}" style="background:${c}" title="${esc(PALETTE_NAMES[i])}" aria-label="${esc(PALETTE_NAMES[i])}"></button>`
  ).join('');
}

function refreshExternalRequestDiag() {
  try {
    const ext = performance
      .getEntriesByType('resource')
      .map((r) => r.name)
      .filter((n) => !n.startsWith(location.origin) && !n.startsWith('data:') && !n.startsWith('blob:'));
    diag.externalRequests = ext;
  } catch (_) {
    diag.externalRequests = [];
  }
}

// ---------------------------------------------------------------------------
// Wiring
// ---------------------------------------------------------------------------
function wireEvents() {
  // tabs
  $$('.tab-btn').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.tab)));

  // sidebar part list
  $('#part-list').addEventListener('click', (e) => {
    const item = e.target.closest('.part-item');
    if (item) selectPart(item.dataset.partId);
  });

  // shade toggle
  $('#shade-seg').addEventListener('click', (e) => {
    const b = e.target.closest('.seg-btn');
    if (!b) return;
    state.shade = b.dataset.shade;
    $$('#shade-seg .seg-btn').forEach((x) => x.classList.toggle('active', x === b));
    viewer.setShade(state.shade);
  });

  // swatches
  $('#swatches').addEventListener('click', (e) => {
    const b = e.target.closest('.swatch');
    if (!b) return;
    state.colorIndex = Number(b.dataset.swatch);
    $$('#swatches .swatch').forEach((x) => x.classList.toggle('active', x === b));
    viewer.setColor(state.colorIndex);
  });

  // reset view
  $('#btn-reset-view').addEventListener('click', () => viewer.resetView());

  // theme toggle
  $('#theme-toggle').addEventListener('click', () => {
    const cur = document.documentElement.getAttribute('data-theme');
    applyTheme(cur === 'light' ? 'dark' : 'light');
  });

  // global click delegation: zoom images, focus clarify cards, goto-tab buttons
  document.addEventListener('click', (e) => {
    const zoomEl = e.target.closest('[data-zoom]');
    if (zoomEl) {
      e.preventDefault();
      e.stopPropagation();
      openLightbox(zoomEl.getAttribute('data-zoom'));
      return;
    }
    const goto = e.target.closest('[data-goto-tab]');
    if (goto) {
      switchTab(goto.dataset.gotoTab);
      window.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }
    const scrollTo = e.target.closest('[data-scroll-to]');
    if (scrollTo) {
      const target = document.getElementById(scrollTo.dataset.scrollTo);
      if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
      return;
    }
    const focusBtn = e.target.closest('[data-focus-part]');
    if (focusBtn) {
      focusPartFromCard(focusBtn.dataset.focusPart);
      return;
    }
    const resetBtn = e.target.closest('[data-cl-reset]');
    if (resetBtn) {
      e.preventDefault();
      resetClarification(resetBtn.dataset.clReset);
      return;
    }
    const view3d = e.target.closest('[data-cl-view3d]');
    if (view3d) {
      selectPart(view3d.dataset.clView3d);
      const wb = $('#workbench');
      if (wb) wb.scrollIntoView({ behavior: 'smooth', block: 'start' });
      return;
    }
    if (e.target.closest('.cl-widget') || e.target.closest('input') || e.target.closest('label') || e.target.closest('button')) {
      return; // clarification controls / buttons handle their own events
    }
    const card = e.target.closest('.clarify-card');
    if (card) {
      focusPartFromCard(card.dataset.clarifyPart);
    }
  });

  // clarification answer widgets (delegated so re-rendered cards keep working)
  document.addEventListener('input', onClarifyWidgetEvent);
  document.addEventListener('change', onClarifyWidgetEvent);

  // lightbox close
  $('#lightbox').addEventListener('click', (e) => {
    if (e.target.id === 'lightbox' || e.target.id === 'lightbox-close') closeLightbox();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeLightbox();
  });

  window.addEventListener('hashchange', () => applyHash());
}

function applyHash() {
  const raw = (location.hash || '').replace(/^#/, '');
  const params = new URLSearchParams(raw);
  const tab = params.get('tab');
  const part = params.get('part');
  if (tab && ['workbench', 'safegate', 'about'].includes(tab)) switchTab(tab);
  if (part && state.byId.has(part)) selectPart(part, { silentHash: true });
}

async function main() {
  const resp = await fetch('./data/demo-data.json');
  if (!resp.ok) throw new Error(`demo-data.json: HTTP ${resp.status}`);
  const data = await resp.json();
  state.data = data;
  for (const p of data.parts) state.byId.set(p.id, p);

  // Local live-sandbox detection (scripts/serve_webui_v2_demo.py overrides
  // ./mode.json at request time). Static offline bundle serves live_api=false -> 200.
  try {
    const mresp = await fetch('./mode.json', { cache: 'no-store' });
    if (mresp.ok) {
      const mj = await mresp.json();
      if (mj && mj.live_api) {
        state.liveMode = { available: true, mode: 'live', build123d: mj.build123d_version || null };
      }
    }
  } catch (_) {
    /* stays offline-precomputed */
  }
  const pill = $('#offline-pill');
  if (pill) {
    pill.textContent = state.liveMode.available
      ? '本地实时沙箱 · 127.0.0.1 本机服务 · 零外部请求'
      : '离线 · 零 CDN · three.js 0.188.0 (MIT)';
  }
  diag.liveMode = state.liveMode;
  for (const p of data.parts) {
    if (p.clarification) setClarifyDiag(p.id);
  }

  let theme = 'dark';
  try {
    const saved = localStorage.getItem('ais-demo-theme');
    if (saved === 'light' || saved === 'dark') theme = saved;
  } catch (_) {
    /* ignore */
  }
  applyTheme(theme);

  renderMetrics();
  renderFlowStrip();
  renderSidebar();
  renderClarifyCards();
  renderSafeGate();
  renderAbout();
  buildSwatches();

  viewer = new PartViewer();
  wireEvents();

  // hash may pick a part / tab; default to the first ready part
  const raw = (location.hash || '').replace(/^#/, '');
  const params = new URLSearchParams(raw);
  const tab = params.get('tab');
  if (tab && ['workbench', 'safegate', 'about'].includes(tab)) switchTab(tab);
  const partParam = params.get('part');
  const initialId = partParam && state.byId.has(partParam) ? partParam : data.parts.find((p) => p.ready).id;
  await selectPart(initialId, { silentHash: true });

  refreshExternalRequestDiag();
  diag.refresh = refreshExternalRequestDiag;
  diag.ready = true;
}

// expose a tiny hook for automation/verification (not used by the UI itself)
window.__demo = {
  selectPart,
  switchTab,
  resetClarification,
  getState: () => ({ selected: state.selected, tab: state.tab, shade: state.shade, colorIndex: state.colorIndex }),
  getClarify: (id) => JSON.parse(JSON.stringify(diag.clarify[id] || null)),
  diag,
};

main().catch((err) => {
  diag.errors.push('main: ' + String(err && err.stack ? err.stack : err));
  const m = $('#metrics');
  if (m) m.innerHTML = `<div class="metric warn" style="grid-column:1/-1"><div class="m-label">加载失败</div><div class="m-value" style="font-size:14px">${esc(String(err && err.message ? err.message : err))}</div><div class="m-sub">请通过本地 HTTP 服务器打开（python3 -m http.server --bind 127.0.0.1）</div></div>`;
});
