'use strict';

/* RUA / CUA Console front end.
 * Every number shown in the report, commands and raw artifacts comes from the
 * JSON returned by the local backend (`/api/run` or `/api/runtime/run`).
 * The only static data here are display labels and the skill-id name table
 * copied from serve.py (ids 102/103 are intentionally shown as 未登记).
 */

const SCENARIOS = [
  { id: 'table', label: '目标在桌面', note: 'grasp → place；独立观测确认后完成' },
  { id: 'tray', label: '目标已到托盘', note: '无需执行动作；0 次派发，独立观测直接确认' },
  { id: 'hidden', label: '目标不可见', note: '允许一次试探 observe；重复无效则停止' },
  { id: 'wrong_action', label: '故障注入：未夹持先放置', note: '目标仍在桌面时提议 place，前置条件拒绝' },
  { id: 'claim', label: '故障注入：模型自称完成', note: '提议夹带 done 字段，策略校验拒绝' }
];

const SKILL_NAMES = {
  1: 'observe', 2: 'grasp', 3: 'place', 4: 'ask_confirm', 5: 'express',
  6: 'navigate', 7: 'open', 8: 'close', 9: 'stop', 101: 'cua_update_order'
};

const ARTIFACTS = [
  { key: 'workbench_report', label: 'Workbench JSON', title: 'workbench report（JSON）' },
  { key: 'agent_trace', label: 'AgentTrace NDJSON', title: 'agent trace（NDJSON，RoboTrace 的输入）' },
  { key: 'det_runtime', label: 'det runtime JSONL', title: 'det runtime 原始输出（JSONL）' },
  { key: 'robotrace_report', label: 'RoboTrace report', title: 'RoboTraceOpt 报告（纯文本）' },
  { key: 'perfetto', label: 'Perfetto JSON', title: 'Perfetto trace（JSON）' }
];

const EVIDENCE_FILTERS = [
  { id: 'all', label: '全部', test: () => true },
  { id: 'verified', label: '已验证', test: (c) => c.tone !== 'unverified' },
  { id: 'negative', label: '负结果', test: (c) => (c.tags || []).some((t) => String(t).includes('负结果')) },
  { id: 'unverified', label: '未验证', test: (c) => c.tone === 'unverified' }
];

const state = {
  health: null,
  scenario: 'table',
  view: null,
  integrated: null,
  queue: null,
  artifacts: [],
  activeArtifact: null,
  loading: false,
  pendingKind: null,
  evidence: null,
  evidenceFilter: 'all',
  copyStatus: ''
};

function $(id) { return document.getElementById(id); }

function esc(value) {
  return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[ch]));
}

function fmtMs(ns) {
  const n = Number(ns);
  return Number.isFinite(n) ? (n / 1e6).toFixed(3) + ' ms' : '—';
}

function fmtSpan(ns) {
  const n = Number(ns);
  if (!Number.isFinite(n)) return '—';
  if (n < 1000) return n + ' ns';
  if (n < 1e6) return (n / 1000).toFixed(2) + ' µs';
  return (n / 1e6).toFixed(2) + ' ms';
}

function fmtCount(value) {
  const n = Number(value);
  return Number.isFinite(n) ? n.toLocaleString('en-US') : '—';
}

function fmtDuration(ms) {
  const n = Number(ms);
  return Number.isFinite(n) ? n.toFixed(2) + ' ms' : '—';
}

function dataTable(cols, rows, cls) {
  const head = cols.map((c) => '<th scope="col">' + esc(c.label) + '</th>').join('');
  const body = rows.map((cells) => '<tr>' + cells.map((cell, i) =>
    '<td data-label="' + esc(cols[i].label) + '"><div class="cell">' + cell + '</div></td>'
  ).join('') + '</tr>').join('');
  return '<div class="table-wrap"><table class="rtable' + (cls ? ' ' + cls : '') + '"><thead><tr>' + head +
    '</tr></thead><tbody>' + body + '</tbody></table></div>';
}

function currentPayload() {
  if (state.view === 'integrated') return state.integrated;
  if (state.view === 'queue') return state.queue;
  return null;
}

function currentArtifact() {
  return state.artifacts.find((a) => a.key === state.activeArtifact) || null;
}

/* ---------- network ---------- */

async function requestJSON(url, init, options) {
  const allowNotOk = options && options.allowNotOk;
  let resp;
  try {
    resp = await fetch(url, init);
  } catch (err) {
    throw new Error('无法连接本地服务 ' + url + '（' + (err && err.message ? err.message : err) + '）');
  }
  const text = await resp.text();
  let payload = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch (err) {
      throw new Error('HTTP ' + resp.status + '：' + url + ' 的响应不是 JSON（' + text.slice(0, 140) + '）');
    }
  }
  if (!resp.ok) {
    throw new Error('HTTP ' + resp.status + '：' + (payload && payload.error ? payload.error : '请求失败'));
  }
  if (!allowNotOk && payload && payload.ok === false) {
    throw new Error(payload.error || '后端返回 ok=false');
  }
  return payload;
}

/* ---------- health & run status ---------- */

function renderHealth(health) {
  const listEl = $('health-list');
  const components = (health && health.components) || {};
  const fallbackNames = {
    workbench: 'Workbench · RobotUseAgent',
    det: 'det-embodied-rt · SkillRuntime',
    robotrace: 'RoboTraceOpt · rtopt_cli'
  };
  const known = Object.keys(fallbackNames).filter((k) => components[k]);
  const keys = known.concat(Object.keys(components).filter((k) => !known.includes(k)));
  if (!keys.length) {
    listEl.innerHTML = '<li class="health-item" data-component="health" data-ok="false"><span class="health-dot" aria-hidden="true"></span>' +
      '<span class="health-text"><span class="health-name">health.components 为空</span></span></li>';
  } else {
    listEl.innerHTML = keys.map((key) => {
      const comp = components[key] || {};
      const ok = comp.ok === true;
      const name = comp.label || fallbackNames[key] || key;
      const detail = (ok ? '就绪' : '不可用') + ' · ' + (comp.detail || '');
      return '<li class="health-item" data-component="' + esc(key) + '" data-ok="' + ok + '">' +
        '<span class="health-dot" aria-hidden="true"></span>' +
        '<span class="health-text"><span class="health-name">' + esc(name) + '</span>' +
        '<span class="health-detail mono" title="' + esc(comp.detail || '') + '">' + esc(detail) + '</span></span></li>';
    }).join('');
  }
  const meta = $('health-meta');
  if (health) {
    meta.innerHTML = 'health.ok=' + (health.ok ? 'true' : 'false') + ' · python ' + esc(health.python || '—') +
      ' · <span class="nowrap">' + esc(health.timestamp || '—') + '</span>';
  } else {
    meta.textContent = 'health: 请求失败';
  }
}

function setRunState(message, mode) {
  const el = $('run-state');
  el.textContent = message;
  el.dataset.state = mode || 'idle';
}

function setBusy(busy) {
  state.loading = busy;
  $('run-integrated').disabled = busy;
  $('run-queue').disabled = busy;
  $('run-integrated').textContent = busy && state.pendingKind === 'integrated' ? '运行中…' : '运行联动任务';
  $('run-queue').textContent = busy && state.pendingKind === 'queue' ? '运行中…' : '运行 CUA + RUA 队列用例';
  $('runbar').setAttribute('aria-busy', busy ? 'true' : 'false');
  $('report-body').setAttribute('aria-busy', busy ? 'true' : 'false');
}

function showError(message) {
  const box = $('error-box');
  if (!message) {
    box.hidden = true;
    box.textContent = '';
    return;
  }
  box.hidden = false;
  box.textContent = message;
}

/* ---------- scenario radio group ---------- */

function buildScenarios() {
  const box = $('scenario-options');
  box.innerHTML = SCENARIOS.map((s) =>
    '<label class="scenario-option" data-scenario="' + esc(s.id) + '">' +
      '<input type="radio" name="scenario" value="' + esc(s.id) + '"' + (s.id === state.scenario ? ' checked' : '') + '>' +
      '<span class="scenario-mark" aria-hidden="true"></span>' +
      '<span class="scenario-id">' + esc(s.id) + '</span>' +
      '<span class="scenario-copy"><span class="scenario-label">' + esc(s.label) + '</span>' +
      '<span class="scenario-note">' + esc(s.note) + '</span></span>' +
    '</label>'
  ).join('');
  box.addEventListener('change', (ev) => {
    const target = ev.target;
    if (!target || target.name !== 'scenario') return;
    state.scenario = target.value;
    const sc = SCENARIOS.find((s) => s.id === state.scenario);
    if (!state.loading && sc) {
      setRunState('已选择 ' + sc.id + '（' + sc.label + '）· 点击“运行联动任务”执行', 'idle');
    }
  });
}

function collectArtifacts(payload, view) {
  const source = (payload && payload.artifacts) || {};
  const defs = view === 'queue' ? ARTIFACTS.filter((d) => d.key === 'det_runtime') : ARTIFACTS;
  return defs.filter((d) => source[d.key] && typeof source[d.key].text === 'string').map((d) => ({
    key: d.key,
    label: d.label,
    title: d.title,
    filename: source[d.key].filename || d.key,
    mime: source[d.key].mime || 'text/plain',
    text: source[d.key].text
  }));
}

/* ---------- runs ---------- */

async function runIntegrated() {
  if (state.loading) return;
  const scenarioId = state.scenario;
  const sc = SCENARIOS.find((s) => s.id === scenarioId);
  state.pendingKind = 'integrated';
  showError(null);
  setBusy(true);
  setRunState('运行中：联动任务 ' + scenarioId + (sc ? '（' + sc.label + '）' : '') + '…', 'running');
  try {
    const payload = await requestJSON('/api/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scenario: scenarioId })
    });
    state.integrated = payload;
    state.view = 'integrated';
    state.artifacts = collectArtifacts(payload, 'integrated');
    state.activeArtifact = state.artifacts.some((a) => a.key === 'agent_trace')
      ? 'agent_trace'
      : (state.artifacts[0] ? state.artifacts[0].key : null);
    state.copyStatus = '';
    renderAll();
    const wb = payload.workbench || {};
    setRunState('完成：联动任务 ' + scenarioId + ' · ' + String(wb.outcome || '').toUpperCase() +
      ' · ' + fmtDuration(payload.duration_ms), 'ok');
  } catch (err) {
    showError('运行失败（POST /api/run，scenario=' + scenarioId + '）：' + err.message);
    setRunState('失败：联动任务 ' + scenarioId + ' 未完成', 'error');
  } finally {
    setBusy(false);
  }
}

async function runQueue() {
  if (state.loading) return;
  state.pendingKind = 'queue';
  showError(null);
  setBusy(true);
  setRunState('运行中：CUA + RUA 队列用例 cua-rua…', 'running');
  try {
    const payload = await requestJSON('/api/runtime/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scenario: 'cua-rua' })
    });
    state.queue = payload;
    state.view = 'queue';
    state.artifacts = collectArtifacts(payload, 'queue');
    state.activeArtifact = state.artifacts[0] ? state.artifacts[0].key : null;
    state.copyStatus = '';
    renderAll();
    const s = payload.summary || {};
    setRunState('完成：队列用例 cua-rua · #1 ' + s.cua_request + ' / #2 ' + s.rua_canceled +
      ' / #3 ' + s.rua_next + ' · ' + fmtDuration(payload.duration_ms), 'ok');
  } catch (err) {
    showError('运行失败（POST /api/runtime/run，scenario=cua-rua）：' + err.message);
    setRunState('失败：队列用例未完成', 'error');
  } finally {
    setBusy(false);
  }
}

/* ---------- render: run meta ---------- */

function renderMeta() {
  const p = currentPayload();
  const note = $('report-view-note');
  if (!p) {
    $('meta-view').textContent = '—';
    $('meta-run-id').textContent = '—';
    $('meta-started').textContent = '—';
    $('meta-duration').textContent = '—';
    $('meta-ok').textContent = '—';
    $('meta-ok').removeAttribute('data-state');
    note.textContent = '尚未运行';
    $('raw-note').textContent = '尚未运行';
    return;
  }
  if (state.view === 'integrated') {
    const sc = p.scenario || {};
    $('meta-view').textContent = '联动任务 · ' + (sc.id || '—');
    $('meta-run-id').textContent = p.run_id || '—';
    $('meta-run-id').setAttribute('data-run-id', p.run_id || '');
    note.textContent = '当前查看：联动任务 · ' + (sc.id || '—') + '（' + (sc.label || '') + '）· run_id ' + (p.run_id || '—');
    $('raw-note').textContent = '当前查看：联动任务 · ' + (sc.id || '—') + ' · 5 个原始产物 tab';
  } else {
    $('meta-view').textContent = '队列用例 · ' + (p.scenario || 'cua-rua');
    $('meta-run-id').textContent = '—（该接口不返回 run_id）';
    $('meta-run-id').setAttribute('data-run-id', '');
    note.textContent = '当前查看：队列用例 · ' + (p.scenario || 'cua-rua') + '（仅 det-embodied-rt，不经过 Workbench / RoboTrace）';
    $('raw-note').textContent = '当前查看：队列用例 · ' + (p.scenario || 'cua-rua') + ' · 1 个原始产物 tab + stdin 命令';
  }
  $('meta-started').textContent = p.started_at || '—';
  $('meta-duration').textContent = fmtDuration(p.duration_ms);
  $('meta-ok').textContent = p.ok ? 'ok' : 'failed';
  $('meta-ok').setAttribute('data-state', p.ok ? 'ok' : 'bad');
}

/* ---------- render: 01 Workbench ---------- */

function kv(label, value) {
  return '<span class="kv"><span class="micro">' + esc(label) + '</span><b>' + esc(value) + '</b></span>';
}

function outcomeBadgeClass(outcome) {
  if (outcome === 'verified_complete') return 'ok';
  if (outcome === 'rejected') return 'bad';
  if (outcome === 'no_progress') return 'warn';
  return 'neutral';
}

function outcomeLabel(outcome) {
  if (outcome === 'verified_complete') return '验证完成';
  if (outcome === 'rejected') return '已拒绝';
  if (outcome === 'no_progress') return '无进展';
  return '未归类结局';
}

function renderWorkbench(wb, runtime) {
  const outcome = String(wb.outcome || '');
  const reason = String(wb.reason || '');
  const steps = Array.isArray(wb.steps) ? wb.steps : [];
  const execActions = Array.isArray(wb.executor_actions) ? wb.executor_actions : [];
  const obs = wb.observation || null;
  const traceEvents = wb.trace && Array.isArray(wb.trace.events) ? wb.trace.events : [];

  let html = '<div class="verdict-line">' +
    '<span class="badge badge-' + outcomeBadgeClass(outcome) + '" data-outcome="' + esc(outcome) + '">' + esc(outcome.toUpperCase()) + '</span>' +
    '<span class="verdict-cn">' + esc(outcomeLabel(outcome)) + '</span>' +
    '<span class="reason">reason <b data-reason="' + esc(reason) + '">' + esc(reason) + '</b></span>' +
    '</div>' +
    '<p class="detail">' + esc(wb.detail || '—') + '</p>' +
    '<p class="goal-line micro">goal <span class="mono">' + esc(wb.goal || '—') + '</span> · provider <span class="mono">' +
      esc(wb.provider_model || '—') + '</span> · run_id <span class="mono">' + esc(wb.run_id || '—') + '</span></p>';

  const metric = (label, value, key) =>
    '<div class="metric"><dt>' + esc(label) + '</dt><dd data-metric="' + esc(key) + '">' + esc(value) + '</dd></div>';
  html += '<dl class="metrics">' +
    metric('decisions', wb.decisions, 'decisions') +
    metric('tool_calls', wb.tool_calls, 'tool_calls') +
    metric('independent_observations', wb.independent_observations, 'independent_observations') +
    metric('provider_calls', wb.provider_calls, 'provider_calls') +
    metric('completed', String(wb.completed), 'completed') +
    metric('verification_status', wb.verification_status, 'verification_status') +
    '</dl>';

  const stepsMeta = 'executor_actions: ' + JSON.stringify(execActions) +
    ' · steps: ' + (steps.length ? steps.length + ' 条已派发' : '[]（0 次派发）');
  html += '<div class="subblock"><div class="subhead"><h4>已派发动作（steps）</h4><span class="micro">' + esc(stepsMeta) + '</span></div>';
  if (steps.length) {
    const rows = steps.map((s) => {
      const o = s.observation_after || null;
      return [
        '<span class="num">#' + esc(s.decision) + '</span>',
        '<span class="strong">' + esc(s.action_type) + '</span><span class="cell-sub">' + esc(s.action_id) + '</span>',
        '<span>' + esc(s.target_id) + '</span><span class="cell-sub">parameters ' + esc(JSON.stringify(s.parameters || {})) + '</span>',
        '<span class="' + (s.execution_state === 'succeeded' ? 'state-ok' : 'state-bad') + '">' + esc(s.execution_state) + '</span>' +
          '<span class="cell-sub">' + esc(s.detail) + '</span>',
        '<span class="' + (s.succeeded ? 'bool-true' : 'bool-false') + '">' + esc(String(s.succeeded)) + '</span>',
        o ? ('<span>location <b>' + esc(o.location === null ? 'null' : o.location) + '</b></span>' +
             '<span class="cell-sub">visible ' + esc(String(o.visible)) + ' · confidence ' + esc(o.confidence) + '</span>')
          : '<span class="muted">无观测</span>'
      ];
    });
    html += dataTable([
      { label: '#' }, { label: 'action_type' }, { label: 'target_id / parameters' },
      { label: 'execution_state' }, { label: 'succeeded' }, { label: 'observation_after' }
    ], rows, 'steps-table');
  } else {
    html += '<div class="zero-box" data-steps-zero="true">' +
      '<p class="zero-title">0 次派发 · steps 为空（steps: []）</p>' +
      '<p>tool_calls: ' + esc(wb.tool_calls) + ' · executor_actions: ' + esc(JSON.stringify(execActions)) +
        ' · 已派发动作 0 条；没有动作进入执行器与 det 运行时。</p>' +
      '<p>原因（reason）：<code>' + esc(reason) + '</code> — ' + esc(wb.detail || '—') + '</p>' +
      '</div>';
  }
  html += '</div>';

  html += '<div class="subblock"><div class="subhead"><h4>独立观测</h4><span class="micro">observation · verification_status: ' +
    esc(wb.verification_status || '—') + '</span></div>';
  if (obs) {
    html += '<div class="obs-line">' +
      kv('target_id', obs.target_id) +
      kv('location', obs.location === null ? 'null' : obs.location) +
      kv('visible', String(obs.visible)) +
      kv('confidence', obs.confidence) +
      kv('independent_observations', wb.independent_observations) +
      '</div>';
  } else {
    html += '<p class="muted">observation 为空（wb.observation = null）</p>';
  }
  html += '</div>';

  const groups = new Map();
  traceEvents.forEach((ev, index) => {
    const key = ev.step_id || '—';
    if (!groups.has(key)) {
      groups.set(key, { step_id: key, action_id: ev.action_id || '—', phases: [], min: Infinity, max: -Infinity, order: index });
    }
    const g = groups.get(key);
    g.phases.push(ev);
    if (g.action_id === '—' && ev.action_id) g.action_id = ev.action_id;
    const ts = Number(ev.ts_ns);
    const end = Number(ev.end_ns);
    if (Number.isFinite(ts)) g.min = Math.min(g.min, ts);
    if (Number.isFinite(end)) g.max = Math.max(g.max, end);
  });
  const ordered = Array.from(groups.values()).sort((a, b) => (a.min - b.min) || (a.order - b.order));
  html += '<div class="subblock"><div class="subhead"><h4>Workbench phase trace 摘要</h4><span class="micro">workbench.trace.events · ' +
    traceEvents.length + ' 条事件 · ' + ordered.length + ' 个 step_id（按 ts_ns 排序）</span></div>';
  if (ordered.length) {
    const rows = ordered.map((g) => {
      const chips = g.phases.slice().sort((a, b) => Number(a.ts_ns) - Number(b.ts_ns)).map((p) => {
        const dur = Number(p.end_ns) - Number(p.ts_ns);
        return '<span class="phase-chip" data-phase="' + esc(p.phase) + '">' + esc(p.phase) +
          '<span class="dur">' + esc(fmtSpan(dur)) + '</span></span>';
      }).join('');
      return [
        '<span class="strong">' + esc(g.step_id) + '</span>',
        '<span class="muted">' + esc(g.action_id) + '</span>',
        chips,
        '<span class="muted">' + esc(fmtSpan(g.max - g.min)) + '</span>'
      ];
    });
    html += dataTable([
      { label: 'step_id' }, { label: 'action_id' }, { label: 'phases（present · dur_ns → 时长）' }, { label: 'elapsed · 观测跨度' }
    ], rows, 'trace-table');
  } else {
    html += '<p class="placeholder">trace.events 为空。</p>';
  }
  html += '</div>';

  return html;
}

/* ---------- render: 02 det-embodied-rt ---------- */

function kindClass(kind) {
  const k = String(kind || '');
  if (k === 'Completed') return 'ok';
  if (k === 'RejectedDuplicate' || k === 'Canceled' || k === 'Failed' || k === 'Rejected' || k === 'Expired') return 'bad';
  if (k.startsWith('Cancel')) return 'warn';
  return 'neutral';
}

function stateClass(value) {
  const v = String(value || '');
  if (v === 'Completed') return 'ok';
  if (v === 'Canceled' || v === 'Failed' || v === 'Rejected' || v === 'Expired') return 'bad';
  if (v === 'Running' || v === 'CancelRequested' || v === 'Pending') return 'warn';
  return 'neutral';
}

function domainClass(domain) {
  const d = String(domain || '');
  if (d === 'ComputerUse') return 'domain-cua';
  if (d === 'RobotUse') return 'domain-rua';
  return '';
}

function domainTag(domain) {
  const d = String(domain || '');
  const cls = domainClass(d);
  return '<span class="' + cls + '">' + esc(d || '—') + '</span>';
}

function eventsTableHTML(events) {
  const rows = events.map((e) => [
    '<span class="num">' + esc(e.seq) + '</span>',
    '<span>' + esc(fmtMs(e.at_ns)) + '</span><span class="cell-sub">at_ns ' + esc(e.at_ns) + '</span>',
    '#' + esc(e.request_id),
    domainTag(e.domain),
    '<span class="chip chip-' + kindClass(e.kind) + '" data-kind="' + esc(e.kind) + '">' + esc(e.kind) + '</span>',
    esc(e.code)
  ]);
  return dataTable([
    { label: 'seq' }, { label: 'at_ns → ms' }, { label: 'request_id' }, { label: 'domain' }, { label: 'kind' }, { label: 'code' }
  ], rows, 'events-table');
}

function resultsTableHTML(results) {
  const rows = results.map((r) => {
    const name = SKILL_NAMES[r.skill_id];
    return [
      '<span class="num">#' + esc(r.request_id) + '</span>',
      esc(r.skill_id),
      name ? esc(name) : '<span class="muted">未登记</span>',
      domainTag(r.domain),
      '<span class="chip chip-' + stateClass(r.state) + '" data-request-id="' + esc(r.request_id) +
        '" data-state="' + esc(r.state) + '" data-cancel-cause="' + esc(r.cancel_cause) + '">' + esc(r.state) + '</span>',
      esc(r.result_code),
      '<span>' + esc(fmtMs(r.finished_ns)) + '</span><span class="cell-sub">finished_ns ' + esc(r.finished_ns) + '</span>',
      r.cancel_cause && r.cancel_cause !== 'None' ? '<span class="cancel-cause">' + esc(r.cancel_cause) + '</span>' : '<span class="muted">None</span>'
    ];
  });
  return dataTable([
    { label: 'request_id' }, { label: 'skill_id' }, { label: 'skill 名称' }, { label: 'domain' }, { label: 'state' },
    { label: 'result_code' }, { label: 'finished_ns → ms' }, { label: 'cancel_cause' }
  ], rows, 'results-table');
}

function fact(label, value, key, cls) {
  return '<span class="fact"' + (key ? ' data-fact="' + esc(key) + '"' : '') + '><span class="micro">' + esc(label) +
    '</span> <b' + (cls ? ' class="' + cls + '"' : '') + '>' + esc(value) + '</b></span>';
}

function runtimeZeroBox(events, results, starts, stdinLines) {
  return '<div class="zero-box zero-runtime" data-runtime-zero="true">' +
    '<p class="zero-title">本次没有动作进入运行时（0 requests）</p>' +
    '<p>events: ' + events.length + ' · results: ' + results.length + ' · starts: ' + esc(starts === undefined ? '—' : starts) +
      ' · stdin: ' + esc(stdinLines === null || stdinLines === undefined ? '—' : stdinLines) +
      ' 行 → 后端未启动 det_rt_skill_runner，也没有事件与终态记录。</p>' +
    '</div>';
}

function runtimeTables(events, results) {
  let html = '';
  if (events.length) {
    html += '<div class="subblock"><div class="subhead"><h4>事件（events）</h4><span class="micro">runtime.events · ' +
      events.length + ' 条 · at_ns ÷ 1,000,000 = ms</span></div>' + eventsTableHTML(events) + '</div>';
  }
  if (results.length) {
    html += '<div class="subblock"><div class="subhead"><h4>终态结果（results）</h4><span class="micro">runtime.results · ' +
      results.length + ' 条 · skill 名称按 serve.py 的 SKILL_IDS 对照，102 / 103 未登记</span></div>' + resultsTableHTML(results) + '</div>';
  }
  return html;
}

function renderRuntimeIntegrated(payload) {
  const rt = payload.runtime || {};
  const events = Array.isArray(rt.events) ? rt.events : [];
  const results = Array.isArray(rt.results) ? rt.results : [];
  const detCmd = (payload.commands || []).find((c) => c.component === 'det-embodied-rt') || null;
  const stdinLines = detCmd && Number.isFinite(Number(detCmd.stdin_lines)) ? Number(detCmd.stdin_lines) : null;
  const rcOk = rt.returncode === 0;
  let html = '<div class="mode-line"><span class="mode-tag">当前查看：联动任务</span>' +
    '<span class="micro">Workbench steps → RUA SkillRequests → det_rt_skill_runner（stdin 逐行）</span></div>';
  html += '<div class="fact-line">' +
    fact('rc', rt.returncode, 'rc', rcOk ? 'fact-ok' : 'fact-bad') +
    fact('events', events.length, 'events') +
    fact('results', results.length, 'results') +
    fact('starts', rt.starts, 'starts') +
    fact('cancel_requests', rt.cancel_requests, 'cancel_requests') +
    fact('stdin', stdinLines === null ? '—' : stdinLines + ' 行', 'stdin') +
    '</div>';
  if (!events.length && !results.length) {
    html += '<div class="subblock">' + runtimeZeroBox(events, results, rt.starts, stdinLines) + '</div>';
  } else {
    html += runtimeTables(events, results);
  }
  return html;
}

function renderRuntimeQueue(payload) {
  const events = Array.isArray(payload.events) ? payload.events : [];
  const results = Array.isArray(payload.results) ? payload.results : [];
  const cmds = Array.isArray(payload.commands) ? payload.commands : [];
  const detCmd = cmds.find((c) => c.component === 'det-embodied-rt') || cmds[0] || {};
  const lines = Array.isArray(payload.command_lines) ? payload.command_lines : [];
  const summary = payload.summary || {};
  const rc = detCmd.returncode;
  const rcOk = rc === 0;
  let html = '<div class="mode-line"><span class="mode-tag">当前查看：队列用例</span>' +
    '<span class="micro">cua-rua · 后端固定命令经 stdin 交给 det_rt_skill_runner（不经过 Workbench / RoboTrace）</span></div>';
  html += '<div class="fact-line">' +
    fact('rc', rc, 'rc', rcOk ? 'fact-ok' : 'fact-bad') +
    fact('events', events.length, 'events') +
    fact('results', results.length, 'results') +
    fact('stdin', lines.length + ' 行', 'stdin') +
    fact('summary.cua_request', summary.cua_request === undefined ? '—' : summary.cua_request, 'summary-cua-request') +
    fact('summary.rua_canceled', summary.rua_canceled === undefined ? '—' : summary.rua_canceled, 'summary-rua-canceled') +
    fact('summary.rua_next', summary.rua_next === undefined ? '—' : summary.rua_next, 'summary-rua-next') +
    '</div>';
  if (!events.length && !results.length) {
    html += '<div class="subblock">' + runtimeZeroBox(events, results, undefined, lines.length) + '</div>';
  } else {
    html += runtimeTables(events, results);
  }
  return html;
}

/* ---------- render: 03 RoboTraceOpt ---------- */

function renderRobotrace(rbt) {
  const rc = rbt.returncode;
  const stats = rbt.stats || {};
  const ok = rbt.ok === true && rc === 0;
  const report = typeof rbt.report === 'string' ? rbt.report : '';
  const reportLines = report ? report.split('\n').length : 0;
  return '<div class="verdict-line">' +
      '<span class="badge badge-' + (ok ? 'ok' : 'bad') + '" data-rc="' + esc(rc) + '">rc=' + esc(rc) + '</span>' +
      '<span class="facts-inline">' +
        '<span class="fact" data-stat="events"><span class="micro">events</span> <b>' + esc(stats.events === null || stats.events === undefined ? '—' : stats.events) + '</b></span>' +
        '<span class="fact" data-stat="runs"><span class="micro">runs</span> <b>' + esc(stats.runs === null || stats.runs === undefined ? '—' : stats.runs) + '</b></span>' +
        '<span class="fact" data-stat="steps"><span class="micro">steps</span> <b>' + esc(stats.steps === null || stats.steps === undefined ? '—' : stats.steps) + '</b></span>' +
      '</span>' +
    '</div>' +
    '<p class="phase-note">RoboTrace CLI 真实解析 Workbench 的 AgentTrace NDJSON；未测阶段保持 <code>missing</code>，不做因果归因。</p>' +
    (rbt.stderr ? '<div class="subblock"><div class="subhead"><h4>stderr</h4></div><pre class="report-pre">' + esc(rbt.stderr) + '</pre></div>' : '') +
    '<details class="report-details" open><summary>robotrace.report 原始文本（CLI stdout，' + reportLines + ' 行）</summary>' +
      '<pre class="report-pre" id="robotrace-report" tabindex="0">' + esc(report || '（空）') + '</pre></details>';
}

function unavailableHTML(kind) {
  if (kind === 'workbench') {
    return '<p class="placeholder" data-unavailable="workbench">当前查看的是队列用例（cua-rua）。POST /api/runtime/run 只调用 det-embodied-rt，本次没有 Workbench 决策、门禁或观测记录。选择上方任一联动场景并点击“运行联动任务”可查看 01 / 03 阶段。</p>';
  }
  return '<p class="placeholder" data-unavailable="robotrace">当前查看的是队列用例（cua-rua）。本次只调用 det-embodied-rt，没有 AgentTrace NDJSON，也没有 RoboTraceOpt 报告；页面不沿用上一次联动任务的旧数据。点击“运行联动任务”可重新生成。</p>';
}

/* ---------- render: report / commands / artifacts ---------- */

function renderReport() {
  const wbBox = $('workbench-body');
  const rtBox = $('runtime-body');
  const trBox = $('robotrace-body');
  if (state.view === 'integrated' && state.integrated) {
    const p = state.integrated;
    wbBox.innerHTML = renderWorkbench(p.workbench || {}, p.runtime || {});
    rtBox.innerHTML = renderRuntimeIntegrated(p);
    trBox.innerHTML = renderRobotrace(p.robotrace || {});
  } else if (state.view === 'queue' && state.queue) {
    wbBox.innerHTML = unavailableHTML('workbench');
    rtBox.innerHTML = renderRuntimeQueue(state.queue);
    trBox.innerHTML = unavailableHTML('robotrace');
  } else {
    wbBox.innerHTML = '<p class="placeholder">等待运行…</p>';
    rtBox.innerHTML = '<p class="placeholder">等待运行…</p>';
    trBox.innerHTML = '<p class="placeholder">等待运行…</p>';
  }
}

function renderCommands() {
  const p = currentPayload();
  const box = $('commands-list');
  if (!p) {
    box.innerHTML = '<p class="placeholder">等待运行…</p>';
    return;
  }
  const cmds = Array.isArray(p.commands) ? p.commands : [];
  let html = '<ol class="cmd-list">' + cmds.map((c) => {
    const ok = c.returncode === 0;
    const sub = [];
    if (Number.isFinite(Number(c.stdin_lines))) sub.push('stdin ' + c.stdin_lines + ' 行');
    if (c.binary) sub.push('binary: ' + c.binary);
    return '<li class="cmd-item" data-component="' + esc(c.component) + '">' +
      '<div class="cmd-head"><span class="cmd-name">' + esc(c.component) + '</span>' +
      '<span class="chip chip-' + (ok ? 'ok' : 'bad') + '">rc=' + esc(c.returncode) + '</span></div>' +
      '<pre class="cmd-argv">' + esc((c.argv || []).join(' ')) + '</pre>' +
      (sub.length ? '<p class="micro cmd-sub">' + esc(sub.join(' · ')) + '</p>' : '') +
      '</li>';
  }).join('') + '</ol>';
  if (state.view === 'queue') {
    const lines = Array.isArray(p.command_lines) ? p.command_lines : [];
    html += '<details class="stdin-details" open><summary>queue stdin 命令（command_lines · ' + lines.length + ' 行）</summary>' +
      '<pre class="cmd-argv">' + esc(lines.join('\n')) + '</pre></details>';
  }
  box.innerHTML = html;
}

function renderTabs() {
  const tabsEl = $('artifact-tabs');
  if (!state.artifacts.length) {
    tabsEl.innerHTML = '<span class="micro">本次响应没有可显示的原始产物</span>';
    return;
  }
  tabsEl.innerHTML = state.artifacts.map((a) =>
    '<button type="button" class="tab" role="tab" id="tab-' + esc(a.key) + '" data-artifact="' + esc(a.key) + '"' +
    ' aria-selected="' + (a.key === state.activeArtifact) + '" tabindex="' + (a.key === state.activeArtifact ? '0' : '-1') + '"' +
    ' title="' + esc(a.title) + '">' + esc(a.label) + '</button>'
  ).join('');
}

function setCopyStatus(message, status) {
  state.copyStatus = message || '';
  const el = $('copy-status');
  el.textContent = state.copyStatus;
  if (status) el.dataset.state = status;
  else el.removeAttribute('data-state');
}

function updateTabs() {
  const tabsEl = $('artifact-tabs');
  Array.from(tabsEl.querySelectorAll('[role="tab"]')).forEach((btn) => {
    const selected = btn.dataset.artifact === state.activeArtifact;
    btn.setAttribute('aria-selected', String(selected));
    btn.tabIndex = selected ? 0 : -1;
  });
}

function renderActiveArtifact() {
  updateTabs();
  const art = currentArtifact();
  const copyBtn = $('copy-artifact');
  const dlBtn = $('download-artifact');
  copyBtn.disabled = !art;
  dlBtn.disabled = !art;
  if (!art) {
    $('artifact-file').textContent = '—';
    $('artifact-text').textContent = '—';
    $('artifact-text').removeAttribute('data-artifact');
    setCopyStatus('', null);
    return;
  }
  const text = art.text;
  const lines = text === '' ? 0 : text.replace(/\n$/, '').split('\n').length;
  $('artifact-file').textContent = art.filename + ' · ' + art.mime + ' · ' + lines + ' 行 · ' + fmtCount(text.length) + ' 字符 · 来自后端 artifacts.' + art.key;
  $('artifact-text').textContent = text !== '' ? text : '（空：后端返回 0 字符，' + art.filename + ' 无输出）';
  $('artifact-text').setAttribute('data-artifact', art.key);
  $('artifact-text').scrollTop = 0;
  setCopyStatus(state.copyStatus || '', state.copyStatus ? 'ok' : null);
  if (!state.copyStatus) {
    $('copy-status').textContent = '';
    $('copy-status').removeAttribute('data-state');
  }
}

function selectArtifact(key) {
  if (!state.artifacts.some((a) => a.key === key)) return;
  state.activeArtifact = key;
  state.copyStatus = '';
  renderActiveArtifact();
}

function initArtifactEvents() {
  const tabsEl = $('artifact-tabs');
  tabsEl.addEventListener('click', (ev) => {
    const btn = ev.target.closest('[role="tab"]');
    if (btn) selectArtifact(btn.dataset.artifact);
  });
  tabsEl.addEventListener('keydown', (ev) => {
    const btns = Array.from(tabsEl.querySelectorAll('[role="tab"]'));
    if (!btns.length) return;
    const current = btns.findIndex((b) => b.dataset.artifact === state.activeArtifact);
    let next = -1;
    if (ev.key === 'ArrowRight') next = (current + 1) % btns.length;
    else if (ev.key === 'ArrowLeft') next = (current - 1 + btns.length) % btns.length;
    else if (ev.key === 'Home') next = 0;
    else if (ev.key === 'End') next = btns.length - 1;
    if (next < 0) return;
    ev.preventDefault();
    selectArtifact(btns[next].dataset.artifact);
    const focused = tabsEl.querySelector('[data-artifact="' + btns[next].dataset.artifact + '"]');
    if (focused) focused.focus();
  });

  $('copy-artifact').addEventListener('click', async () => {
    const art = currentArtifact();
    if (!art) return;
    if (!art.text) {
      setCopyStatus('当前产物为空（0 字符），没有可复制的内容。', 'error');
      return;
    }
    let copied = false;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(art.text);
        copied = true;
      }
    } catch (err) {
      copied = false;
    }
    if (!copied) {
      const ta = document.createElement('textarea');
      ta.value = art.text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.top = '-1000px';
      ta.style.left = '0';
      document.body.appendChild(ta);
      ta.select();
      try { copied = document.execCommand('copy'); } catch (err) { copied = false; }
      ta.remove();
    }
    if (copied) setCopyStatus('已复制 ' + art.filename + '（' + fmtCount(art.text.length) + ' 字符）', 'ok');
    else setCopyStatus('复制失败：浏览器拒绝写入剪贴板；可使用“下载”保存 ' + art.filename, 'error');
  });

  $('download-artifact').addEventListener('click', () => {
    const art = currentArtifact();
    if (!art) return;
    const blob = new Blob([art.text], { type: art.mime || 'text/plain' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = art.filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
    setCopyStatus('已触发下载 ' + art.filename + '（' + fmtCount(art.text.length) + ' 字符）', 'ok');
  });
}

function renderRaw() {
  renderCommands();
  renderTabs();
  renderActiveArtifact();
}

function renderAll() {
  renderMeta();
  renderReport();
  renderRaw();
}

/* ---------- evidence ---------- */

function evidenceToneClass(tone) {
  if (tone === 'verify') return 'ok';
  if (tone === 'warn') return 'warn';
  return 'neutral';
}

function renderEvidence(data) {
  state.evidence = data;
  const cards = Array.isArray(data.cards) ? data.cards : [];
  $('evidence-scope').textContent = data.scope || '';
  const filterBox = $('evidence-filters');
  filterBox.innerHTML = '<span class="micro">筛选</span>' + EVIDENCE_FILTERS.map((f) => {
    const count = cards.filter(f.test).length;
    return '<button type="button" class="filter-btn" data-filter="' + f.id + '" aria-pressed="' +
      (f.id === state.evidenceFilter) + '">' + esc(f.label) + '<span class="filter-count">' + count + '</span></button>';
  }).join('');

  const list = $('evidence-list');
  if (!cards.length) {
    list.innerHTML = '<p class="placeholder">evidence.cards 为空。</p>';
  } else {
    list.innerHTML = cards.map((c, index) => {
      const stats = Array.isArray(c.stats) ? c.stats : [];
      const statsHtml = stats.length ? '<dl class="ev-stats">' + stats.map((s) =>
        '<div class="ev-stat"><dt><span class="ev-stat-val">' + esc(s.value) + '</span>' +
        (s.unit ? ' <span class="ev-stat-unit">' + esc(s.unit) + '</span>' : '') + '</dt>' +
        '<dd>' + esc(s.label) + '</dd></div>'
      ).join('') + '</dl>' : '';
      const tags = Array.isArray(c.tags) ? c.tags : [];
      return '<details class="evidence-item" data-id="' + esc(c.id) + '" data-tone="' + esc(c.tone || '') + '">' +
        '<summary>' +
          '<span class="ev-idx mono"><span class="ev-caret" aria-hidden="true">+</span><span>' + String(index + 1).padStart(2, '0') + '</span></span>' +
          '<span class="ev-main"><span class="ev-kicker">' + esc(c.kicker || '') + '</span>' +
            '<span class="ev-title">' + esc(c.title || '') + '</span></span>' +
          '<span class="ev-verdict"><span class="tone-dot tone-' + evidenceToneClass(c.tone) + '" aria-hidden="true"></span>' +
            '<span>' + esc(c.verdict || '') + '</span></span>' +
        '</summary>' +
        '<div class="ev-body">' +
          statsHtml +
          '<p class="ev-text">' + esc(c.body || '') + '</p>' +
          (c.caveat ? '<p class="ev-caveat"><span class="micro">边界</span> ' + esc(c.caveat) + '</p>' : '') +
          (tags.length ? '<p class="ev-tags">' + tags.map((t) => '<span class="tag">' + esc(t) + '</span>').join('') + '</p>' : '') +
          '<p class="ev-source"><span class="micro">来源</span> <span class="mono">' + esc(c.source || '—') + '</span>' +
            (c.sourceLabel ? ' · ' + esc(c.sourceLabel) : '') + '</p>' +
          (c.link ? '<p class="ev-link"><a href="' + esc(c.link) + '">打开相关本地记录：' + esc(c.sourceLabel || c.link) + '</a></p>' : '') +
        '</div>' +
      '</details>';
    }).join('');
  }

  const docs = Array.isArray(data.docLinks) ? data.docLinks : [];
  $('evidence-docs').innerHTML = docs.length ? docs.map((d) =>
    '<span class="doc-link"><a href="' + esc(d.href) + '">' + esc(d.label) + '</a><span class="mono">' + esc(d.note || '') + '</span></span>'
  ).join('') : '';

  applyEvidenceFilter();
}

function applyEvidenceFilter() {
  if (!state.evidence) return;
  const cards = Array.isArray(state.evidence.cards) ? state.evidence.cards : [];
  const active = EVIDENCE_FILTERS.find((f) => f.id === state.evidenceFilter) || EVIDENCE_FILTERS[0];
  const matchById = new Map(cards.map((c) => [c.id, active.test(c)]));
  let shown = 0;
  Array.from($('evidence-list').querySelectorAll('details.evidence-item')).forEach((el) => {
    const match = matchById.get(el.dataset.id) !== false;
    el.hidden = !match;
    if (match) shown += 1;
  });
  Array.from($('evidence-filters').querySelectorAll('.filter-btn')).forEach((btn) => {
    btn.setAttribute('aria-pressed', String(btn.dataset.filter === active.id));
  });
  $('evidence-count').textContent = '显示 ' + shown + ' / ' + cards.length + ' 条 · 归档日期 ' + (state.evidence.captured || '—');
}

async function loadEvidence() {
  try {
    const data = await requestJSON('/api/evidence', undefined, { allowNotOk: true });
    renderEvidence(data || {});
  } catch (err) {
    $('evidence-scope').textContent = '实验记录读取失败（GET /api/evidence）：' + err.message + '。主控制台其他功能不受影响。';
    $('evidence-list').innerHTML = '<p class="placeholder">无法读取 data/evidence.json 或 /api/evidence。</p>';
  }
}

function initEvidenceEvents() {
  $('evidence-filters').addEventListener('click', (ev) => {
    const btn = ev.target.closest('.filter-btn');
    if (!btn) return;
    state.evidenceFilter = btn.dataset.filter;
    applyEvidenceFilter();
  });
}

/* ---------- boot ---------- */

async function init() {
  buildScenarios();
  initArtifactEvents();
  initEvidenceEvents();
  loadEvidence();

  $('run-integrated').addEventListener('click', runIntegrated);
  $('run-queue').addEventListener('click', runQueue);

  let healthOk = false;
  try {
    const health = await requestJSON('/api/health', undefined, { allowNotOk: true });
    state.health = health;
    renderHealth(health);
    healthOk = !!(health && health.ok === true);
  } catch (err) {
    renderHealth(null);
    showError('健康检查失败（GET /api/health）：' + err.message + '。请确认已用仓库 venv 启动 serve.py。');
    setRunState('健康检查失败：未自动运行；修复后点击“运行联动任务”', 'error');
    setBusy(false);
    return;
  }

  if (healthOk) {
    await runIntegrated();
  } else {
    setBusy(false);
    setRunState('健康检查未通过（health.ok=false）：未自动运行；请查看上方组件状态后点击“运行联动任务”', 'error');
  }
}

document.addEventListener('DOMContentLoaded', init);
