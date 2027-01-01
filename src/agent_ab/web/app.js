// Agent A/B Workbench GUI. No build step, no external requests.
// Security: everything from the API (agent output, file contents, configs) is inserted as
// text via textContent, never as HTML.

const app = document.getElementById("app");
let pollTimer = null;

// --- helpers ------------------------------------------------------------------------

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "style" && typeof value === "object") Object.assign(el.style, value);
    else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
    else if (key === "value") el.value = value;
    else if (value === true) el.setAttribute(key, "");
    else el.setAttribute(key, String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

async function api(path, options = {}) {
  const init = { headers: { "Content-Type": "application/json" }, ...options };
  if (init.body && typeof init.body !== "string") init.body = JSON.stringify(init.body);
  const res = await fetch(path, init);
  let payload = null;
  try { payload = await res.json(); } catch { payload = null; }
  if (res.status === 401) showAuthHelp();
  if (!res.ok) {
    let detail = payload && payload.detail;
    if (Array.isArray(detail)) detail = detail.map((d) => `${(d.loc || []).join(".")}: ${d.msg}`).join("; ");
    throw new Error(detail || `${res.status} ${res.statusText}`);
  }
  return payload;
}

// Shown once when the API refuses the browser: it was opened without the token link.
function showAuthHelp() {
  if (document.getElementById("auth-help")) return;
  // On <body>, outside #app, so page re-renders don't remove it.
  document.body.append(h("div", { id: "auth-help", class: "card stack auth-help", role: "alert" },
    h("h2", {}, "Access token needed"),
    h("div", {}, "This workbench only answers browsers that opened the link printed by ", h("code", {}, "agent-ab serve"),
      " (it ends in ", h("code", {}, "/?token=…"), "). Open that link once and this page will work.")));
}

function toast(message, kind = "info") {
  const el = h("div", { class: `toast ${kind}` }, message);
  document.getElementById("toasts").append(el);
  setTimeout(() => el.remove(), kind === "error" ? 8000 : 4000);
}

const fmt = {
  pct: (v) => (v === null || v === undefined ? "—" : `${(v * 100).toFixed(1)}%`),
  ms: (v) => {
    if (v === null || v === undefined) return "—";
    if (v >= 60000) return `${(v / 60000).toFixed(1)} min`;
    if (v >= 1000) return `${(v / 1000).toFixed(2)} s`;
    return `${Math.round(v)} ms`;
  },
  num: (v, d = 2) => (v === null || v === undefined ? "—" : Number.isInteger(v) ? String(v) : v.toFixed(d)),
  time: (iso) => (iso ? new Date(iso).toLocaleString() : "—"),
  dur: (a, b) => (a && b ? fmt.ms(new Date(b) - new Date(a)) : "—"),
};

function metricFormat(name, unit) {
  if (unit === "ratio") return fmt.pct;
  if (unit === "ms" || name.endsWith("_ms")) return fmt.ms;
  return (v) => fmt.num(v);
}

function badge(text, kind) { return h("span", { class: `badge ${kind || text}` }, text); }

// Experiment card: which agent a variant runs (harness or adapter), where, and with which tools.
function agentCell(v) {
  if (!v.runnable) return h("span", { class: "muted", title: "No runner implementation yet" }, `${v.adapter} (not runnable)`);
  const name = v.harness || v.adapter;
  const where = v.sandbox && v.sandbox !== "local" ? badge(v.sandbox, "info") : null;
  const tools = v.tools ? h("div", { class: "muted small mono", title: v.tools_mode === "deny" ? "Tools switched off" : "Tools passed to the agent" },
    `${v.tools_mode === "deny" ? "deny " : ""}${v.tools.join(",") || "no tools"}`) : null;
  return h("div", {}, h("span", {}, name, " "), where, tools);
}
function statusBadge(status) { return badge(status, status); }
function successBadge(ok) { return ok ? badge("pass", "ok") : badge("fail", "error"); }

function parseHash() {
  const raw = location.hash.replace(/^#\/?/, "") || "experiments";
  const [path, query = ""] = raw.split("?");
  return { parts: path.split("/").filter(Boolean).map(decodeURIComponent), params: new URLSearchParams(query) };
}

// Element.replaceChildren turns null into the text "null"; drop empty children first.
function fill(el, ...children) {
  el.replaceChildren(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  return el;
}

function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }
function poll(fn, ms = 1500) { stopPolling(); pollTimer = setInterval(fn, ms); }

function pageHead(title, sub, ...actions) {
  return h("div", { class: "page-head" },
    h("div", {}, h("h1", {}, title), sub ? h("div", { class: "sub" }, sub) : null),
    h("div", { class: "row" }, actions));
}

let metricSpecs = null;
async function getMetricSpecs() {
  if (!metricSpecs) {
    const list = await api("/api/metrics");
    metricSpecs = Object.fromEntries(list.map((m) => [m.name, m]));
  }
  return metricSpecs;
}

// --- router -------------------------------------------------------------------------

async function route() {
  stopPolling();
  const { parts, params } = parseHash();
  const section = parts[0];
  document.querySelectorAll("[data-nav]").forEach((a) => {
    const match = a.dataset.nav === section || (section === "traces" && a.dataset.nav === "runs") || (section === "compare" && a.dataset.nav === "runs");
    a.classList.toggle("active", match);
    if (match) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  fill(app, h("div", { class: "muted" }, "Loading…"));
  try {
    if (section === "experiments") await renderExperiments();
    else if (section === "runs" && parts[1]) await renderRun(parts[1]);
    else if (section === "runs") await renderRuns();
    else if (section === "traces" && parts[1]) await renderTrace(parts[1]);
    else if (section === "compare" && parts[1] && parts[2]) await renderCompare(parts[1], parts[2]);
    else if (section === "playground") await renderPlayground(params);
    else if (section === "metrics") await renderMetrics();
    else fill(app, h("div", { class: "empty" }, "Page not found."));
  } catch (err) {
    fill(app, pageHead("Something went wrong"), h("div", { class: "card" }, h("pre", { class: "block" }, String(err.message || err))));
  }
  app.focus({ preventScroll: true });
}

// --- experiments --------------------------------------------------------------------

async function renderExperiments() {
  const experiments = await api("/api/experiments");
  const cards = experiments.map((exp) => {
    if (!exp.valid) {
      return h("div", { class: "card" },
        h("div", { class: "card-head" }, h("h2", {}, exp.id), badge("invalid", "error")),
        h("pre", { class: "block" }, exp.error));
    }
    const runnable = exp.variants.filter((v) => v.runnable);
    const form = h("div", { class: "stack", hidden: true });
    const variantBoxes = exp.variants.map((v) =>
      h("label", { class: "check" }, h("input", { type: "checkbox", value: v.id, checked: v.runnable, disabled: !v.runnable }), `${v.id} · ${v.label}`));
    const taskBoxes = exp.taskpack.tasks.map((t) => h("label", { class: "check" }, h("input", { type: "checkbox", value: t, checked: true }), t));
    const reps = h("input", { type: "number", min: 1, max: 100, value: exp.repetitions, "aria-label": "Repetitions" });
    const start = h("button", { class: "primary", onclick: async () => {
      const variants = variantBoxes.map((l) => l.querySelector("input")).filter((i) => i.checked).map((i) => i.value);
      const tasks = taskBoxes.map((l) => l.querySelector("input")).filter((i) => i.checked).map((i) => i.value);
      if (!variants.length || !tasks.length) { toast("Pick at least one variant and one task.", "error"); return; }
      start.disabled = true;
      try {
        const { run_id } = await api("/api/runs", { method: "POST", body: { experiment: exp.id, variants, task_ids: tasks, repetitions: Number(reps.value) } });
        toast(`Run started: ${run_id}`, "ok");
        location.hash = `#/runs/${encodeURIComponent(run_id)}`;
      } catch (err) { toast(err.message, "error"); start.disabled = false; }
    } }, "Start run");
    form.append(
      h("div", {}, h("h3", {}, "Variants"), h("div", { class: "row" }, variantBoxes)),
      h("div", {}, h("h3", {}, "Tasks"), h("div", { class: "row" }, taskBoxes)),
      h("div", { class: "fields" }, h("label", { class: "field" }, "Repetitions", reps), start),
    );
    const total = exp.variants.length * exp.taskpack.tasks.length * exp.repetitions;
    return h("div", { class: "card stack" },
      h("div", { class: "card-head" },
        h("div", {}, h("h2", {}, exp.name), h("div", { class: "muted small mono" }, `experiments/${exp.id}.yaml`)),
        h("div", { class: "row" }, exp.tags.map((t) => badge(t, "neutral")))),
      exp.description ? h("div", {}, exp.description) : null,
      h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, h("th", {}, "Variant"), h("th", {}, "Agent"), h("th", {}, "Prompt object"), h("th", {}, "Model"))),
        h("tbody", {}, exp.variants.map((v) => h("tr", {},
          h("td", {}, h("strong", {}, v.id), " ", h("span", { class: "muted" }, v.label),
            v.id === exp.baseline.primary_variant ? h("span", {}, " ", badge("baseline", "neutral")) : null,
            v.id === exp.baseline.candidate_variant ? h("span", {}, " ", badge("candidate", "info")) : null),
          h("td", {}, agentCell(v)),
          h("td", { class: "mono" }, v.prompt_object),
          h("td", { class: "mono" }, v.model)))))),
      exp.evaluators && exp.evaluators.length ? h("div", { class: "row", style: { flexWrap: "wrap", gap: "6px" } },
        h("span", { class: "muted small" }, "Evaluators:"),
        exp.evaluators.map((e) => h("span", { class: "badge neutral", title: e.judge ? `judge ${e.judge}${e.judge_local ? " (local)" : " (remote service)"}` : "no judge needed" },
          e.name, e.judge ? ` · ${e.judge}${e.judge_local ? "" : " ↗"}` : ""))) : null,
      h("div", { class: "muted small" }, `TaskPack ${exp.taskpack.id}: ${exp.taskpack.tasks.length} task(s) · ${exp.repetitions} repetition(s) · primary metric ${exp.primary_metric} · ${total} task runs per full run`),
      h("div", { class: "row" },
        h("button", { class: "primary", disabled: !runnable.length, title: runnable.length ? null : "No variant has a runnable adapter", onclick: () => { form.hidden = !form.hidden; } }, "Run…"),
        h("a", { class: "btn", href: `#/playground?exp=${encodeURIComponent(exp.id)}` }, "Open in Playground")),
      form);
  });
  fill(app, 
    pageHead("Experiments", "A/B experiment definitions found in experiments/*.yaml."),
    cards.length ? h("div", { class: "grid-cards" }, cards) : h("div", { class: "empty" }, "No experiments found."));
}

// --- runs list ----------------------------------------------------------------------

function primaryCells(summary) {
  if (!summary) return [h("td", { class: "num muted" }, "—"), h("td", { class: "num muted" }, "—"), h("td", { class: "num muted" }, "—")];
  const metric = summary.primary_metric;
  const b = summary.variants[summary.baseline_variant];
  const c = summary.variants[summary.candidate_variant];
  const bv = b && b.metrics[metric] ? b.metrics[metric].value : null;
  const cv = c && c.metrics[metric] ? c.metrics[metric].value : null;
  const spec = metricSpecs && metricSpecs[metric];
  const f = metricFormat(metric, spec && spec.unit);
  const delta = summary.primary_delta;
  return [
    h("td", { class: "num" }, b ? f(bv) : "—"),
    h("td", { class: "num" }, c ? f(cv) : "—"),
    h("td", { class: `num ${deltaClass(delta, spec && spec.direction)}` }, delta === null || delta === undefined ? "—" : signed(delta, f)),
  ];
}

// p-values keep their size: 0.0000019 must not print as 0.00.
function fmtP(p) { return p < 0.001 ? "<0.001" : Number(p.toPrecision(2)).toString(); }
function signed(delta, f) { return `${delta > 0 ? "+" : delta < 0 ? "−" : "±"}${f(Math.abs(delta))}`; }
function deltaClass(delta, direction) {
  if (!delta || direction === "observe") return "";
  const good = direction === "minimize" ? delta < 0 : delta > 0;
  return good ? "better" : "worse";
}

async function renderRuns() {
  await getMetricSpecs();
  const draw = async () => {
    const runs = await api("/api/runs");
    const rows = runs.map(({ info, summary }) => {
      const done = info.metadata.completed_task_runs || 0;
      const pct = info.planned_task_runs ? (100 * done) / info.planned_task_runs : 0;
      return h("tr", { class: "clickable", onclick: () => { location.hash = `#/runs/${encodeURIComponent(info.run_id)}`; } },
        h("td", {}, h("a", { href: `#/runs/${encodeURIComponent(info.run_id)}`, class: "mono" }, info.run_id)),
        h("td", {}, info.experiment, info.kind === "playground" ? h("span", {}, " ", badge("playground", "info")) : null),
        h("td", {}, statusBadge(info.status)),
        h("td", {}, h("div", { class: "row" }, h("div", { class: "progress", title: `${done}/${info.planned_task_runs}` }, h("span", { style: { width: `${pct}%` } })), h("span", { class: "muted small" }, `${done}/${info.planned_task_runs}`))),
        h("td", { class: "muted" }, fmt.time(info.started_at)),
        h("td", { class: "num" }, fmt.dur(info.started_at, info.ended_at)),
        ...primaryCells(summary));
    });
    const table = rows.length
      ? h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, h("th", {}, "Run"), h("th", {}, "Experiment"), h("th", {}, "Status"), h("th", {}, "Progress"), h("th", {}, "Started"), h("th", { class: "num" }, "Duration"), h("th", { class: "num" }, "Baseline"), h("th", { class: "num" }, "Candidate"), h("th", { class: "num" }, "Δ primary"))),
          h("tbody", {}, rows)))
      : h("div", { class: "empty" }, "No runs yet. Start one from Experiments.");
    fill(app, pageHead("Runs", "Experiment and Playground runs stored under runs/. Primary metric shown for baseline and candidate."), table);
    return runs.some((r) => r.active || r.info.status === "running" || r.info.status === "pending");
  };
  const active = await draw();
  if (active) poll(async () => { if (!(await draw())) stopPolling(); });
}

// --- run detail ---------------------------------------------------------------------

async function renderRun(runId) {
  const specs = await getMetricSpecs();
  const filters = { variant: "", task: "", outcome: "" };
  let sort = { key: null, dir: 1 };

  const draw = async () => {
    const data = await api(`/api/runs/${encodeURIComponent(runId)}`);
    const { info, summary, results } = data;
    const active = data.active || info.status === "running" || info.status === "pending";
    const done = info.metadata.completed_task_runs || 0;
    const variants = Object.keys(info.variants);
    const expId = info.metadata.experiment_id;

    const actions = [];
    if (active) actions.push(h("button", { class: "danger", onclick: async () => { await api(`/api/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST" }); toast("Cancelling after the current task…"); } }, "Cancel run"));
    else actions.push(h("button", { class: "danger", onclick: async () => {
      if (!confirmInline(actionsBox, "Delete this run and its traces?", async () => { await api(`/api/runs/${encodeURIComponent(runId)}`, { method: "DELETE" }); toast("Run deleted", "ok"); location.hash = "#/runs"; })) return;
    } }, "Delete"));
    if (expId) actions.push(h("a", { class: "btn", href: `#/experiments` }, "Experiments"));
    const actionsBox = h("div", { class: "row" }, actions);

    const head = h("div", { class: "page-head" },
      h("div", {},
        h("div", { class: "crumbs" }, h("a", { href: "#/runs" }, "Runs"), " / ", info.run_id),
        h("h1", {}, info.experiment, " ", statusBadge(info.status), info.kind === "playground" ? h("span", {}, " ", badge("playground", "info")) : null),
        h("div", { class: "sub" }, `Started ${fmt.time(info.started_at)} · ${fmt.dur(info.started_at, info.ended_at)} · ${done}/${info.planned_task_runs} task runs`)),
      actionsBox);

    const blocks = [head];
    if (active) blocks.push(h("div", { class: "card" }, h("div", { class: "row" }, h("strong", {}, "Running"), h("div", { class: "progress grow" }, h("span", { style: { width: `${info.planned_task_runs ? (100 * done) / info.planned_task_runs : 0}%` } })), h("span", { class: "muted" }, `${done} of ${info.planned_task_runs}`))));
    if (info.error) blocks.push(h("div", { class: "card" }, h("h2", {}, "Run error"), h("pre", { class: "block" }, info.error)));
    if (summary) blocks.push(summaryCard(summary, specs, variants));
    if (results.length) {
      blocks.push(matrixCard(info, results, variants));
      blocks.push(resultsCard(results, variants, filters, () => sort, (s) => { sort = s; draw(); }, draw));
    } else if (!active) blocks.push(h("div", { class: "empty" }, "This run has no task results."));
    fill(app, ...blocks);
    return active;
  };
  const active = await draw();
  if (active) poll(async () => { if (!(await draw())) { stopPolling(); toast("Run finished", "ok"); } });
}

function confirmInline(container, message, onYes) {
  const box = h("div", { class: "row" }, h("span", { class: "muted" }, message),
    h("button", { class: "danger small", onclick: async () => { try { await onYes(); } catch (err) { toast(err.message, "error"); } } }, "Yes, delete"),
    h("button", { class: "small", onclick: () => box.remove() }, "Keep"));
  container.append(box);
  return false;
}

function summaryCard(summary, specs, variants) {
  const base = summary.baseline_variant;
  const cand = summary.candidate_variant;
  const shown = variants.length ? variants : Object.keys(summary.variants);
  const compare = shown.includes(base) && shown.includes(cand);
  const names = Object.keys(summary.variants[shown[0]] ? summary.variants[shown[0]].metrics : {});
  const rows = names.map((name) => {
    const stored = (summary.variants[shown[0]] && summary.variants[shown[0]].metrics[name]) || {};
    const spec = specs[name] || { direction: stored.direction, unit: stored.unit };
    const f = metricFormat(name, spec.unit);
    const cells = shown.map((v) => {
      const m = summary.variants[v] && summary.variants[v].metrics[name];
      const title = m && m.value === null ? (m.errors ? `Evaluator failed on ${m.errors} task run(s); see the trace` : "Not computed for this run") : `n=${m ? m.n : 0}${m && m.errors ? `, ${m.errors} error(s)` : ""}`;
      return h("td", { class: "num", title }, m ? f(m.value) : "—", m && m.errors ? h("span", { class: "worse small" }, " !") : null);
    });
    let delta = null;
    const cmp = compare && summary.comparisons ? summary.comparisons[name] : null;
    if (compare) {
      const b = summary.variants[base].metrics[name];
      const c = summary.variants[cand].metrics[name];
      if (b && c && b.value !== null && c.value !== null) delta = c.value - b.value;
    }
    const interval = cmp && cmp.ci_low !== null && cmp.ci_low !== undefined
      ? `${signed(cmp.ci_low, f)} to ${signed(cmp.ci_high, f)}` : "—";
    const intervalTitle = cmp && cmp.method
      ? `${cmp.method === "paired" ? `paired over ${cmp.n_pairs} task runs` : "unpaired groups"}${cmp.p_value !== null && cmp.p_value !== undefined ? `; McNemar p = ${fmtP(cmp.p_value)}` : ""}`
      : "no interval: needs at least two task runs per variant";
    return h("tr", {},
      h("td", {}, name, name === summary.primary_metric ? h("span", {}, " ", badge("primary", "info")) : null),
      h("td", { class: "muted small" }, spec.direction || ""),
      cells,
      compare ? h("td", { class: `num ${deltaClass(delta, spec.direction)}` }, delta === null ? "—" : signed(delta, f)) : null,
      compare ? h("td", { class: "num muted small", title: intervalTitle }, interval,
        cmp && cmp.p_value !== null && cmp.p_value !== undefined ? ` · p ${fmtP(cmp.p_value)}` : "") : null);
  });
  const gates = shown.map((v) => {
    const vs = summary.variants[v];
    if (!vs || !vs.gates.length) return null;
    const status = vs.gates_status || (vs.gates_passed ? "pass" : "fail");
    const overall = { pass: badge("all passed", "ok"), fail: badge("failed", "error"), inconclusive: badge("inconclusive", "warn") }[status];
    return h("div", { class: "row" }, h("strong", {}, `${v} gates`), overall,
      vs.gates.map((g) => {
        const gs = g.status || (g.passed ? "pass" : "fail");
        const kind = { pass: "ok", fail: "error", inconclusive: "warn" }[gs];
        const needs = `${g.direction}: needs ${g.direction === "minimize" ? "≤" : "≥"} ${g.threshold}; n=${g.n || "?"}`;
        return h("span", { class: `badge ${kind}`, title: g.reason ? `${needs}. Inconclusive: ${g.reason}` : needs },
          `${g.metric} ${g.value === null ? "—" : fmt.num(g.value, 3)} ${g.direction === "minimize" ? "≤" : "≥"} ${g.threshold}${gs === "inconclusive" ? " ?" : ""}`);
      }));
  });
  return h("div", { class: "card stack" },
    h("div", { class: "card-head" }, h("h2", {}, "Variant comparison"),
      compare ? h("span", { class: "muted small" }, `Δ = ${cand} − ${base}. Green means better in the metric's direction.`) : null),
    h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Metric"), h("th", {}, "Goal"),
        shown.map((v) => h("th", { class: "num" }, `${v} · ${(summary.variants[v] && summary.variants[v].label) || ""}`)),
        compare ? h("th", { class: "num" }, "Δ") : null,
        compare ? h("th", { class: "num" }, `${Math.round((summary.confidence || 0.95) * 100)}% interval of Δ`) : null)),
      h("tbody", {}, rows))),
    gates.filter(Boolean));
}

function matrixCard(info, results, variants) {
  const tasks = [...new Set(results.map((r) => r.task_id))].sort();
  const cell = (task, variant) => {
    const rs = results.filter((r) => r.task_id === task && r.variant === variant);
    if (!rs.length) return h("td", { class: "cell muted" }, "—");
    const ok = rs.filter((r) => r.task_success).length;
    const cls = ok === rs.length ? "full" : ok === 0 ? "none" : "part";
    return h("td", { class: `cell ${cls}`, title: `${ok} of ${rs.length} repetitions passed` }, `${ok}/${rs.length}`);
  };
  const compareLink = (task) => {
    if (variants.length < 2) return null;
    const a = results.find((r) => r.task_id === task && r.variant === variants[0] && !r.task_success) || results.find((r) => r.task_id === task && r.variant === variants[0]);
    const b = results.find((r) => r.task_id === task && r.variant === variants[1]);
    return a && b ? h("a", { href: `#/compare/${a.trace_id}/${b.trace_id}` }, `Compare ${variants[0]} vs ${variants[1]}`) : null;
  };
  return h("div", { class: "card stack" },
    h("h2", {}, "Task outcomes"),
    h("div", { class: "table-wrap" }, h("table", { class: "matrix" },
      h("thead", {}, h("tr", {}, h("th", {}, "Task"), variants.map((v) => h("th", { class: "num" }, `${v} · ${info.variants[v]}`)), h("th", {}, ""))),
      h("tbody", {}, tasks.map((t) => h("tr", {}, h("td", {}, t), variants.map((v) => cell(t, v)), h("td", { class: "small" }, compareLink(t))))))));
}

function resultsCard(results, variants, filters, getSort, setSort, redraw) {
  const tasks = [...new Set(results.map((r) => r.task_id))].sort();
  const select = (key, label, options) => h("label", { class: "field" }, label,
    h("select", { onchange: (e) => { filters[key] = e.target.value; redraw(); } },
      h("option", { value: "" }, "All"), options.map((o) => h("option", { value: o, selected: filters[key] === o }, o))));
  let rows = results.filter((r) => (!filters.variant || r.variant === filters.variant) && (!filters.task || r.task_id === filters.task) &&
    (!filters.outcome || (filters.outcome === "failed" ? !r.task_success : r.task_success)));
  const sort = getSort();
  if (sort.key) rows = [...rows].sort((a, b) => ((a[sort.key] ?? -1) - (b[sort.key] ?? -1)) * sort.dir);
  const th = (label, key) => h("th", { class: key ? "sortable num" : "", onclick: key ? () => setSort({ key, dir: sort.key === key ? -sort.dir : -1 }) : null, "aria-sort": sort.key === key ? (sort.dir > 0 ? "ascending" : "descending") : null }, label, sort.key === key ? (sort.dir > 0 ? " ↑" : " ↓") : "");
  return h("div", { class: "card stack" },
    h("div", { class: "card-head" }, h("h2", {}, `Task runs (${rows.length} of ${results.length})`),
      h("div", { class: "fields" }, select("variant", "Variant", variants), select("task", "Task", tasks), select("outcome", "Outcome", ["failed", "passed"]))),
    h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Task"), h("th", {}, "Variant"), h("th", { class: "num" }, "Rep"), h("th", {}, "Result"), h("th", { class: "num" }, "Validators"),
        th("Latency", "latency_ms"), th("Steps", "step_count"), th("Tokens", "input_tokens"), h("th", {}, "Notes"))),
      h("tbody", {}, rows.map((r) => {
        const scored = r.validators.filter((v) => v.outcome !== "skipped");
        const passed = scored.filter((v) => v.outcome === "pass").length;
        const notes = r.error || r.validators.filter((v) => v.outcome === "fail").map((v) => `${v.type}(${v.path}): ${v.detail}`).join("; ") || (r.safety_notes || []).join("; ");
        return h("tr", { class: "clickable", onclick: () => { location.hash = `#/traces/${r.trace_id}`; } },
          h("td", {}, h("a", { href: `#/traces/${r.trace_id}` }, r.task_id)),
          h("td", {}, r.variant),
          h("td", { class: "num" }, r.repetition),
          h("td", {}, successBadge(r.task_success)),
          h("td", { class: "num" }, `${passed}/${scored.length}`),
          h("td", { class: "num" }, fmt.ms(r.latency_ms)),
          h("td", { class: "num" }, r.step_count),
          h("td", { class: "num" }, r.input_tokens === null ? "—" : (r.input_tokens || 0) + (r.output_tokens || 0)),
          h("td", { class: "small muted" }, notes));
      })))));
}

// --- trace viewer -------------------------------------------------------------------

const KIND_LABEL = { task_run: "task", setup_workspace: "setup", agent_session: "agent", llm_call: "llm", tool_call: "tool", shell_action: "shell", desktop_action: "desktop", validator: "check", scoring: "score", evaluator: "metric", other: "group" };

function buildTree(spans) {
  const byParent = new Map();
  for (const s of spans) {
    const key = s.parent_span_id || "__root__";
    if (!byParent.has(key)) byParent.set(key, []);
    byParent.get(key).push(s);
  }
  for (const list of byParent.values()) list.sort((a, b) => new Date(a.start_time) - new Date(b.start_time));
  return byParent;
}

function spanDuration(s) { return new Date(s.end_time) - new Date(s.start_time); }

async function renderTrace(traceId) {
  const { trace, result } = await api(`/api/traces/${encodeURIComponent(traceId)}`);
  const run = await api(`/api/runs/${encodeURIComponent(trace.run_id)}`).catch(() => null);
  const spans = trace.spans;
  const byParent = buildTree(spans);
  const root = spans.find((s) => !s.parent_span_id);
  const t0 = new Date(root.start_time).getTime();
  const total = Math.max(1, new Date(root.end_time).getTime() - t0);
  const collapsed = new Set();
  const kinds = [...new Set(spans.map((s) => s.kind))];
  const hiddenKinds = new Set();
  let errorsOnly = false;
  let mode = "tree";
  let selected = (spans.find((s) => s.status === "error" && s.kind !== "task_run" && s.kind !== "other") || root).span_id;

  const listBox = h("div", { class: "spans", role: "tree", "aria-label": "Spans" });
  const detailBox = h("div", { class: "card detail-pane" });

  const rowFor = (s, depth) => {
    const children = byParent.get(s.span_id) || [];
    const start = new Date(s.start_time).getTime() - t0;
    const dur = spanDuration(s);
    const isCollapsed = collapsed.has(s.span_id);
    const toggle = children.length && mode === "tree"
      ? h("button", { class: "toggle", "aria-label": isCollapsed ? "Expand" : "Collapse", onclick: (e) => { e.stopPropagation(); isCollapsed ? collapsed.delete(s.span_id) : collapsed.add(s.span_id); drawList(); } }, isCollapsed ? "▸" : "▾")
      : h("span", { class: "toggle" }, "");
    return h("div", {
      class: `span-row ${s.status === "error" ? "err" : ""}`, role: "treeitem", tabindex: 0,
      "aria-selected": s.span_id === selected ? "true" : "false", "aria-level": depth + 1,
      onclick: () => { selected = s.span_id; drawList(); drawDetail(); },
      onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); selected = s.span_id; drawList(); drawDetail(); } },
    },
      h("div", { class: "span-name", style: { paddingLeft: `${mode === "tree" ? depth * 16 : 0}px` } }, toggle,
        h("span", { class: `tag k-${s.kind}` }, KIND_LABEL[s.kind] || s.kind),
        h("span", { class: "label", title: s.name }, s.name),
        s.status === "error" ? h("span", { class: "badge error", title: s.status_message || "" }, "error") : null),
      h("div", { class: "track", "aria-hidden": "true" }, h("div", { class: `bar k-${s.kind}`, style: { left: `${(100 * start) / total}%`, width: `${Math.max(0.4, (100 * dur) / total)}%` } })),
      h("div", { class: "dur" }, fmt.ms(dur)));
  };

  const visible = (s) => !hiddenKinds.has(s.kind) && (!errorsOnly || s.status === "error");

  const drawList = () => {
    const rows = [];
    if (mode === "tree") {
      const walk = (s, depth) => {
        if (visible(s) || s === root) rows.push(rowFor(s, depth));
        if (!collapsed.has(s.span_id)) for (const c of byParent.get(s.span_id) || []) walk(c, depth + 1);
      };
      walk(root, 0);
    } else {
      [...spans].filter(visible).sort((a, b) => spanDuration(b) - spanDuration(a)).forEach((s) => rows.push(rowFor(s, 0)));
    }
    fill(listBox, 
      h("div", { class: "spans-head" }, h("span", {}, mode === "tree" ? "Span" : "Span (slowest first)"), h("span", {}, `Timeline · ${fmt.ms(total)}`), h("span", { style: { textAlign: "right" } }, "Duration")),
      ...rows);
  };

  const drawDetail = () => {
    const s = spans.find((x) => x.span_id === selected) || root;
    fill(detailBox, ...spanDetail(s, t0, trace));
  };

  const chips = kinds.map((k) => h("button", { class: "chip", "aria-pressed": "true", onclick: (e) => {
    hiddenKinds.has(k) ? hiddenKinds.delete(k) : hiddenKinds.add(k);
    e.currentTarget.setAttribute("aria-pressed", hiddenKinds.has(k) ? "false" : "true"); drawList();
  } }, KIND_LABEL[k] || k));
  const errChip = h("button", { class: "chip", "aria-pressed": "false", onclick: (e) => { errorsOnly = !errorsOnly; e.currentTarget.setAttribute("aria-pressed", String(errorsOnly)); drawList(); } }, "errors only");
  const modeChip = h("button", { class: "chip", "aria-pressed": "false", onclick: (e) => { mode = mode === "tree" ? "slowest" : "tree"; e.currentTarget.setAttribute("aria-pressed", String(mode === "slowest")); drawList(); } }, "sort by duration");

  const siblings = run ? run.results.filter((r) => r.task_id === result.task_id && r.trace_id !== traceId) : [];
  const compareSelect = siblings.length
    ? h("select", { "aria-label": "Compare with", onchange: (e) => { if (e.target.value) location.hash = `#/compare/${traceId}/${e.target.value}`; } },
        h("option", { value: "" }, "Compare with…"),
        siblings.map((r) => h("option", { value: r.trace_id }, `${r.variant} rep ${r.repetition} · ${r.task_success ? "pass" : "fail"}`)))
    : null;
  const expId = run && run.info.metadata.experiment_id;
  const pgHref = expId ? `#/playground?exp=${encodeURIComponent(expId)}&variant=${encodeURIComponent(trace.variant)}&task=${encodeURIComponent(trace.task_id)}&trace=${traceId}` : null;

  fill(app, 
    h("div", { class: "page-head" },
      h("div", {},
        h("div", { class: "crumbs" }, h("a", { href: "#/runs" }, "Runs"), " / ", h("a", { href: `#/runs/${encodeURIComponent(trace.run_id)}` }, trace.run_id), " / trace"),
        h("h1", {}, `${trace.task_id} · ${trace.variant}`, " ", successBadge(result.task_success)),
        h("div", { class: "sub" }, `${trace.variant_label || ""} · repetition ${trace.repetition} · ${result.model || ""} · ${result.prompt_object || ""}`)),
      h("div", { class: "row" },
        compareSelect,
        pgHref ? h("a", { class: "btn", href: pgHref }, "Open in Playground") : null,
        h("a", { class: "btn", href: `/api/traces/${traceId}/export`, download: "" }, "Export JSON"))),
    h("div", { class: "stats" },
      stat("Latency", fmt.ms(result.latency_ms)),
      stat("Validators", `${result.validators.filter((v) => v.outcome === "pass").length}/${result.validators.filter((v) => v.outcome !== "skipped").length}`),
      stat("Steps", result.step_count),
      stat("Tool calls", `${result.tool_call_count}${result.tool_error_count ? ` (${result.tool_error_count} err)` : ""}`),
      stat("Tokens", result.input_tokens === null ? "—" : `${result.input_tokens} in / ${result.output_tokens ?? 0} out`),
      stat("Safety", result.safety_violations ? `${result.safety_violations} issue(s)` : "none detected")),
    result.error ? h("div", { class: "card", style: { marginTop: "16px" } }, h("h2", {}, "Agent error"), h("pre", { class: "block" }, result.error)) : null,
    metricScoresCard(result.metric_scores || {}),
    result.safety_notes && result.safety_notes.length ? h("div", { class: "card", style: { marginTop: "16px" } }, h("h2", {}, "Safety findings (detected, not enforced)"), h("ul", {}, result.safety_notes.map((n) => h("li", {}, n)))) : null,
    h("div", { class: "row", style: { margin: "16px 0 10px" } }, h("span", { class: "muted small" }, "Show:"), chips, errChip, modeChip),
    h("div", { class: "trace-layout" }, listBox, detailBox));
  drawList();
  drawDetail();
}

function metricScoresCard(scores) {
  const names = Object.keys(scores);
  if (!names.length) return null;
  return h("div", { class: "card", style: { marginTop: "16px" } },
    h("h2", {}, "Metric scores"),
    h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Metric"), h("th", { class: "num" }, "Score"), h("th", {}, "Outcome"), h("th", {}, "Reason"))),
      h("tbody", {}, names.map((name) => {
        const m = scores[name];
        const outcome = m.error ? badge("error", "error") : m.skipped ? badge("skipped", "neutral") : m.passed === null || m.passed === undefined ? badge("scored", "info") : successBadge(m.passed);
        return h("tr", {},
          h("td", { class: "mono" }, name),
          h("td", { class: "num" }, m.value === null || m.value === undefined ? "—" : fmt.num(m.value, 3)),
          h("td", {}, outcome),
          h("td", { class: "muted small" }, m.error || m.skipped || m.reason || ""));
      })))));
}

function stat(label, value) { return h("div", { class: "stat" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value)); }

function jsonBlock(value) { return h("pre", { class: "block" }, typeof value === "string" ? value : JSON.stringify(value, null, 2)); }
function section(title, ...body) { return h("div", { class: "section" }, h("h3", {}, title), body); }

function spanDetail(s, t0, trace) {
  const d = s.detail || {};
  const out = [
    h("div", { class: "card-head" }, h("div", {}, h("span", { class: `tag k-${s.kind}` }, s.kind), " ", h("h2", { style: { display: "inline" } }, s.name)), s.status === "error" ? badge("error", "error") : badge(s.status, s.status === "ok" ? "ok" : "neutral")),
    h("dl", { class: "kv" },
      h("dt", {}, "Starts at"), h("dd", {}, `+${fmt.ms(new Date(s.start_time) - t0)}`),
      h("dt", {}, "Duration"), h("dd", {}, fmt.ms(spanDuration(s))),
      s.status_message ? [h("dt", {}, "Status"), h("dd", {}, s.status_message)] : null),
  ];
  if (d.type === "llm_call") {
    out.push(section("Model", h("dl", { class: "kv" },
      h("dt", {}, "Model"), h("dd", {}, `${d.provider || ""}/${d.model || ""}`),
      h("dt", {}, "Tokens"), h("dd", {}, `${d.input_tokens ?? "—"} in · ${d.output_tokens ?? "—"} out`),
      h("dt", {}, "Stop reason"), h("dd", {}, d.stop_reason || "—"))));
    if (d.input_messages && d.input_messages.length) out.push(section(`Input messages (${d.input_messages.length})`, d.input_messages.map((m) => h("div", { class: "msg" }, h("div", { class: "role" }, m.role), h("pre", { class: "block" }, m.content)))));
    if (s.attributes.thinking_preview) out.push(section("Reasoning", jsonBlock(s.attributes.thinking_preview)));
    out.push(section("Output", jsonBlock(d.output_preview || "(none captured)")));
    if (d.parameters && Object.keys(d.parameters).length) out.push(section("Parameters", jsonBlock(d.parameters)));
  } else if (d.type === "tool_call") {
    out.push(section("Tool", h("dl", { class: "kv" }, h("dt", {}, "Name"), h("dd", {}, d.tool_name), d.canonical_name && d.canonical_name !== d.tool_name ? [h("dt", {}, "Workbench name"), h("dd", {}, d.canonical_name)] : null, d.tool_call_id ? [h("dt", {}, "Call id"), h("dd", { class: "mono" }, d.tool_call_id)] : null, h("dt", {}, "Error"), h("dd", {}, d.is_error ? "yes" : "no"))));
    out.push(section("Arguments", jsonBlock(d.arguments)));
    out.push(section("Result", jsonBlock(d.result_preview ?? "(none)")));
  } else if (d.type === "validator") {
    out.push(section("Check", h("dl", { class: "kv" },
      h("dt", {}, "Type"), h("dd", {}, d.validator_type), h("dt", {}, "Path"), h("dd", { class: "mono" }, d.path || "—"),
      h("dt", {}, "Outcome"), h("dd", {}, badge(d.outcome, d.outcome === "pass" ? "ok" : d.outcome === "fail" ? "error" : "neutral")))));
    out.push(section("Expected", jsonBlock(d.expected ?? "—")), section("Observed", jsonBlock(d.observed ?? "—")));
    out.push(workspaceFiles(trace.trace_id));
  } else if (d.type === "setup_workspace") {
    out.push(section("Workspace", h("dl", { class: "kv" }, h("dt", {}, "Fixture"), h("dd", { class: "mono" }, d.fixture), h("dt", {}, "Path"), h("dd", { class: "mono" }, d.workspace_path))));
    out.push(section(`Initial files (${d.files.length})`, jsonBlock(d.files.join("\n") || "(empty)")));
  } else if (d.type === "agent_session") {
    const a = s.attributes || {};
    const where = a.sandbox === "docker" ? `docker · ${a.image || ""}` : a.sandbox === "kubernetes" ? `kubernetes · ${a.namespace || ""}/${a.pod || ""}` : (a.sandbox || "local");
    out.push(section("Session", h("dl", { class: "kv" },
      h("dt", {}, "Adapter"), h("dd", {}, a.harness ? `${d.adapter} · harness ${a.harness}` : d.adapter),
      h("dt", {}, "Runs in"), h("dd", { class: "mono" }, where),
      a.tools ? h("dt", {}, "Tools") : null, a.tools ? h("dd", { class: "mono" }, `${a.tools.join(", ")}${a.tools_native ? `  →  ${a.tools_native.join(",") || "none"}` : ""}`) : null,
      h("dt", {}, "Model"), h("dd", {}, `${d.provider || ""}/${d.model || ""}`),
      h("dt", {}, "Exit code"), h("dd", {}, d.exit_code ?? "—"), h("dt", {}, "Timed out"), h("dd", {}, d.timed_out ? "yes" : "no"))));
    if (d.argv && d.argv.length) out.push(section("Command", jsonBlock(d.argv.join(" "))));
    out.push(section("Final output", jsonBlock(d.output_preview || "(none)")));
    if (d.stderr_preview) out.push(section("Stderr (tail)", jsonBlock(d.stderr_preview)));
  } else if (d.type === "scoring") {
    out.push(section("Score", h("dl", { class: "kv" }, h("dt", {}, "Task success"), h("dd", {}, successBadge(d.task_success)),
      Object.entries(d.metrics).map(([k, v]) => [h("dt", {}, k), h("dd", {}, v === null ? "—" : String(typeof v === "number" ? fmt.num(v, 3) : v))]))));
  } else if (d.type === "evaluator") {
    const outcome = d.error ? badge("error", "error") : d.skipped ? badge("skipped", "neutral") : d.passed === null || d.passed === undefined ? badge("scored", "info") : successBadge(d.passed);
    out.push(section("Metric", h("dl", { class: "kv" },
      h("dt", {}, "Metric"), h("dd", { class: "mono" }, d.metric),
      h("dt", {}, "Engine"), h("dd", {}, d.engine === "llm_judge" ? "custom LLM judge (G-Eval)" : d.engine === "code" ? "custom code" : "deepeval"),
      h("dt", {}, "Judge"), h("dd", { class: "mono" }, d.judge || "none"),
      h("dt", {}, "Score"), h("dd", {}, d.score === null || d.score === undefined ? "—" : fmt.num(d.score, 3)),
      h("dt", {}, "Threshold"), h("dd", {}, d.threshold === null || d.threshold === undefined ? "—" : String(d.threshold)),
      h("dt", {}, "Outcome"), h("dd", {}, outcome),
      d.cached ? [h("dt", {}, "Source"), h("dd", {}, "judge cache (same inputs scored before)")] : null)));
    if (d.skipped) out.push(section("Not applicable", jsonBlock(d.skipped)));
    if (d.error) out.push(section("Error", jsonBlock(d.error)));
    if (d.reason) out.push(section("Reason", jsonBlock(d.reason)));
  } else if (d.type) {
    out.push(section("Detail", jsonBlock(d)));
  }
  if (s.kind === "task_run") out.push(section("Trace attributes", jsonBlock(trace.attributes)));
  const attrs = Object.entries(s.attributes).filter(([k]) => k !== "thinking_preview");
  if (attrs.length) out.push(section("Attributes", jsonBlock(Object.fromEntries(attrs))));
  if (s.events.length) out.push(section("Events", jsonBlock(s.events)));
  return out;
}

function workspaceFiles(traceId) {
  const box = h("div", { class: "section" }, h("h3", {}, "Final workspace"), h("div", { class: "muted small" }, "Loading…"));
  api(`/api/traces/${traceId}/files`).then((res) => {
    if (!res.available) { fill(box, h("h3", {}, "Final workspace"), h("div", { class: "muted small" }, "Not kept for this run (see artifacts settings).")); return; }
    const viewer = h("div", {});
    fill(box, h("h3", {}, `Final workspace (${res.files.length} files)`),
      h("div", { class: "file-list" }, res.files.map((f) => h("button", { onclick: async () => {
        const file = await api(`/api/traces/${traceId}/files?path=${encodeURIComponent(f)}`);
        fill(viewer, h("div", { class: "muted small mono", style: { margin: "8px 0 4px" } }, f + (file.truncated ? " (truncated)" : "")), jsonBlock(file.content));
      } }, f))), viewer);
  }).catch((err) => fill(box, h("h3", {}, "Final workspace"), h("div", { class: "muted small" }, err.message)));
  return box;
}

// --- compare ------------------------------------------------------------------------

async function renderCompare(a, b) {
  const [left, right] = await Promise.all([api(`/api/traces/${a}`), api(`/api/traces/${b}`)]);
  const side = ({ trace, result }, other) => {
    const byParent = buildTree(trace.spans);
    const root = trace.spans.find((s) => !s.parent_span_id);
    const rows = [];
    const walk = (s, depth) => { rows.push([s, depth]); for (const c of byParent.get(s.span_id) || []) walk(c, depth + 1); };
    walk(root, 0);
    const otherVal = Object.fromEntries(other.result.validators.map((v) => [`${v.type}:${v.path}`, v.outcome]));
    return h("div", { class: "card stack" },
      h("div", { class: "side-head" },
        h("div", {}, h("h2", {}, `${trace.variant} · ${trace.variant_label || ""}`), h("div", { class: "muted small" }, `${result.model || ""} · ${result.prompt_object || ""} · rep ${trace.repetition}`)),
        h("div", { class: "row" }, successBadge(result.task_success), h("a", { class: "btn small", href: `#/traces/${trace.trace_id}` }, "Open trace"))),
      h("div", { class: "stats" }, stat("Latency", fmt.ms(result.latency_ms)), stat("Steps", result.step_count), stat("Tool calls", result.tool_call_count),
        stat("Tokens", result.input_tokens === null ? "—" : (result.input_tokens || 0) + (result.output_tokens || 0))),
      section("Validators", h("table", {}, h("tbody", {}, result.validators.map((v) => {
        const differs = otherVal[`${v.type}:${v.path}`] && otherVal[`${v.type}:${v.path}`] !== v.outcome;
        return h("tr", {}, h("td", {}, v.type), h("td", { class: "mono small" }, v.path || ""), h("td", {}, badge(v.outcome, v.outcome === "pass" ? "ok" : v.outcome === "fail" ? "error" : "neutral"), differs ? h("span", { class: "changed" }, " differs") : null), h("td", { class: "muted small" }, v.detail || ""));
      })))),
      section("Steps", h("div", { class: "flat-spans" }, rows.map(([s, depth]) =>
        h("div", {}, h("span", { style: { paddingLeft: `${depth * 14}px` } }, h("span", { class: `tag k-${s.kind}` }, KIND_LABEL[s.kind] || s.kind), " ", h("span", { class: s.status === "error" ? "worse" : "" }, s.name)), h("span", { class: "dur" }, fmt.ms(spanDuration(s))))))),
      section("Final output", jsonBlock(result.final_output || "(none)")));
  };
  fill(app, 
    h("div", { class: "page-head" }, h("div", {},
      h("div", { class: "crumbs" }, h("a", { href: "#/runs" }, "Runs"), " / ", h("a", { href: `#/runs/${encodeURIComponent(left.trace.run_id)}` }, left.trace.run_id), " / compare"),
      h("h1", {}, `Compare: ${left.trace.task_id}`),
      h("div", { class: "sub" }, "Side-by-side traces. Validators whose outcome differs between the two are marked."))),
    h("div", { class: "compare" }, side(left, right), side(right, left)));
}

// --- playground ---------------------------------------------------------------------

async function renderPlayground(params) {
  const experiments = (await api("/api/experiments")).filter((e) => e.valid && e.variants.some((v) => v.runnable));
  if (!experiments.length) { fill(app, pageHead("Playground"), h("div", { class: "empty" }, "No experiment has a runnable variant.")); return; }
  const expId = params.get("exp") && experiments.some((e) => e.id === params.get("exp")) ? params.get("exp") : experiments[0].id;
  const detail = await api(`/api/experiments/${encodeURIComponent(expId)}`);
  const card = detail.card;
  const runnable = card.variants.filter((v) => v.runnable);
  const variantId = runnable.some((v) => v.id === params.get("variant")) ? params.get("variant") : runnable[0].id;
  const tasks = detail.taskpack.tasks;
  const taskId = tasks.some((t) => t.id === params.get("task")) ? params.get("task") : tasks[0].id;
  const sourceTraceId = params.get("trace");
  const prompt = detail.prompts[variantId];
  const variant = detail.config.agents[variantId];
  const original = {
    messages: prompt.messages.map((m) => ({ role: m.role, content: m.content })),
    model: { ...(variant.model_override || prompt.model) },
    parameters: { ...prompt.parameters },
    toolPolicy: {},
    timeout: detail.config.limits.max_seconds_per_task,
  };
  const state = JSON.parse(JSON.stringify(original));
  const registryModels = detail.config.playground.local_model_registry.models || [];
  const task = tasks.find((t) => t.id === taskId);

  const go = (changes) => {
    const q = new URLSearchParams({ exp: expId, variant: variantId, task: taskId, ...changes });
    if (!("trace" in changes) && sourceTraceId && !changes.exp && !changes.variant && !changes.task) q.set("trace", sourceTraceId);
    for (const [k, v] of [...q.entries()]) if (!v) q.delete(k);
    location.hash = `#/playground?${q.toString()}`;
  };

  // selectors
  const selectors = h("div", { class: "fields" },
    h("label", { class: "field" }, "Experiment", h("select", { onchange: (e) => go({ exp: e.target.value, variant: "", task: "", trace: "" }) }, experiments.map((e) => h("option", { value: e.id, selected: e.id === expId }, e.name)))),
    h("label", { class: "field" }, "Variant", h("select", { onchange: (e) => go({ variant: e.target.value, trace: "" }) }, runnable.map((v) => h("option", { value: v.id, selected: v.id === variantId }, `${v.id} · ${v.label} (${v.adapter})`)))),
    h("label", { class: "field" }, "Task", h("select", { onchange: (e) => go({ task: e.target.value, trace: "" }) }, tasks.map((t) => h("option", { value: t.id, selected: t.id === taskId }, t.id)))));

  // messages editor
  const msgBox = h("div", { class: "stack" });
  const drawMessages = () => {
    msgBox.replaceChildren(...state.messages.map((m, i) => h("div", { class: "msg-editor" },
      h("div", { class: "row" },
        h("select", { "aria-label": `Message ${i + 1} role`, onchange: (e) => { m.role = e.target.value; markChanged(); } }, ["system", "developer", "user", "assistant"].map((r) => h("option", { value: r, selected: m.role === r }, r))),
        h("button", { class: "ghost small", onclick: () => { state.messages.splice(i, 1); drawMessages(); markChanged(); }, disabled: state.messages.length <= 1 }, "Remove")),
      h("textarea", { rows: Math.min(14, Math.max(3, m.content.split("\n").length + 1)), "aria-label": `Message ${i + 1} content`, oninput: (e) => { m.content = e.target.value; markChanged(); } }, m.content))),
      h("div", { class: "row" },
        h("button", { class: "small", onclick: () => { state.messages.push({ role: "user", content: "" }); drawMessages(); markChanged(); } }, "Add message"),
        h("span", { class: "muted small" }, "Variables: {task_query}, {workspace_path}")));
  };

  // model & params
  const modelName = h("input", { value: state.model.name, list: "model-options", "aria-label": "Model name", oninput: (e) => { state.model.name = e.target.value; markChanged(); }, style: { width: "220px" } });
  const modelOptions = h("datalist", { id: "model-options" }, [...new Set([original.model.name, ...registryModels])].map((m) => h("option", { value: m })));
  const num = (label, key, step, min, max) => h("label", { class: "field" }, label,
    h("input", { type: "number", step, min, max, value: state.parameters[key] ?? "", oninput: (e) => { state.parameters[key] = e.target.value === "" ? null : Number(e.target.value); markChanged(); } }));
  const timeout = h("input", { type: "number", min: 1, max: 3600, value: state.timeout, oninput: (e) => { state.timeout = Number(e.target.value); markChanged(); } });
  const reps = h("input", { type: "number", min: 1, max: 20, value: 1, "aria-label": "Repetitions" });

  // tool policy
  const toolRows = (prompt.tools || []).map((t) => h("div", { class: "tool-row" },
    h("div", {}, h("strong", {}, t.name), h("span", { class: "muted small" }, ` ${t.kind} · default ${t.enabled ? t.policy : "disabled"}`)),
    h("select", { "aria-label": `Policy for ${t.name}`, onchange: (e) => { if (e.target.value) state.toolPolicy[t.name] = e.target.value; else delete state.toolPolicy[t.name]; markChanged(); } },
      h("option", { value: "" }, "keep default"), h("option", { value: "allow" }, "allow"), h("option", { value: "read_only" }, "read only"), h("option", { value: "require_confirmation" }, "require confirmation"), h("option", { value: "block" }, "block"))));

  const changedNote = h("span", { class: "changed" });
  const edits = () => {
    const out = {};
    if (JSON.stringify(state.messages) !== JSON.stringify(original.messages)) out.messages = state.messages;
    if (state.model.name !== original.model.name) out.model = { ...original.model, name: state.model.name };
    if (JSON.stringify(state.parameters) !== JSON.stringify(original.parameters)) out.parameters = state.parameters;
    if (Object.keys(state.toolPolicy).length) {
      const tp = { allow_tools: [], block_tools: [], require_confirmation: [], read_only_tools: [] };
      for (const [name, policy] of Object.entries(state.toolPolicy)) {
        ({ allow: tp.allow_tools, block: tp.block_tools, require_confirmation: tp.require_confirmation, read_only: tp.read_only_tools })[policy].push(name);
      }
      out.tool_policy = tp;
    }
    if (state.timeout !== original.timeout) out.timeout_seconds = state.timeout;
    return out;
  };
  const markChanged = () => {
    const n = Object.keys(edits()).length;
    changedNote.textContent = n ? `${n} setting group(s) changed from ${variantId}` : "";
  };

  // results
  const resultsBox = h("div", { class: "stack" });
  const sourceBox = h("div", {});
  let lastRun = null;
  if (sourceTraceId) {
    api(`/api/traces/${sourceTraceId}`).then(({ result }) => {
      fill(sourceBox, h("div", { class: "card" }, h("h2", {}, "Source run"), resultSummary(result), h("a", { href: `#/traces/${sourceTraceId}` }, "Open source trace")));
    }).catch(() => {});
  }

  const runButton = h("button", { class: "primary", onclick: async () => {
    runButton.disabled = true;
    try {
      const { run_id } = await api("/api/playground/runs", { method: "POST", body: { experiment: expId, variant: variantId, task_id: taskId, repetitions: Number(reps.value), edits: edits(), source_trace_id: sourceTraceId } });
      lastRun = run_id;
      watchRun(run_id);
    } catch (err) { toast(err.message, "error"); runButton.disabled = false; }
  } }, "Run task");

  const watchRun = (runId) => {
    const tick = async () => {
      const data = await api(`/api/runs/${encodeURIComponent(runId)}`);
      const active = data.active || ["running", "pending"].includes(data.info.status);
      fill(resultsBox, h("div", { class: "card stack" },
        h("div", { class: "card-head" }, h("h2", {}, "Playground result"), statusBadge(data.info.status)),
        active ? h("div", { class: "row" }, h("div", { class: "progress grow" }, h("span", { style: { width: `${data.info.planned_task_runs ? (100 * (data.info.metadata.completed_task_runs || 0)) / data.info.planned_task_runs : 0}%` } })), h("span", { class: "muted small" }, "Running… real agents can take minutes.")) : null,
        data.results.map((r) => h("div", { class: "stack" }, resultSummary(r), h("div", { class: "row" },
          h("a", { class: "btn small", href: `#/traces/${r.trace_id}` }, "Open trace"),
          sourceTraceId ? h("a", { class: "btn small", href: `#/compare/${sourceTraceId}/${r.trace_id}` }, "Compare with source") : null))),
        data.info.error ? h("pre", { class: "block" }, data.info.error) : null,
        active ? h("button", { class: "danger small", onclick: () => api(`/api/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST" }) }, "Cancel") : null));
      if (!active) { stopPolling(); runButton.disabled = false; }
    };
    tick();
    poll(tick, 1200);
  };

  // save candidate & view
  const newVariant = h("input", { value: "C", "aria-label": "New variant key", style: { width: "80px" } });
  const newLabel = h("input", { value: `${variant.label}_pg`, "aria-label": "Label" });
  const promptId = h("input", { value: `${prompt.id}_pg`, "aria-label": "Prompt id", style: { width: "260px" } });
  const saveResult = h("div", {});
  const saveCandidate = h("button", { onclick: async () => {
    try {
      const res = await api("/api/playground/candidates", { method: "POST", body: { experiment: expId, base_variant: variantId, new_variant: newVariant.value.trim(), label: newLabel.value.trim(), prompt_id: promptId.value.trim(), edits: edits() } });
      fill(saveResult, h("div", { class: "card" }, h("div", {}, "Saved prompt ", h("code", {}, res.prompt_path)), h("div", {}, "New experiment ", h("code", {}, res.experiment_path)),
        h("a", { class: "btn small", href: `#/experiments` }, "View in Experiments")));
      toast("Candidate saved", "ok");
    } catch (err) { toast(err.message, "error"); }
  } }, "Save as candidate variant");
  const viewName = h("input", { value: `${variantId}-${taskId}`, "aria-label": "View name" });
  const viewsBox = h("div", {});
  const drawViews = async () => {
    const views = await api("/api/playground/views");
    fill(viewsBox, views.length ? h("table", {}, h("tbody", {}, views.map((v) => h("tr", {},
      h("td", {}, h("strong", {}, v.name)), h("td", { class: "muted small" }, `${v.experiment} · ${v.variant} · ${v.task_id}`), h("td", { class: "muted small" }, fmt.time(v.saved_at)),
      h("td", {}, h("div", { class: "row" },
        h("button", { class: "small", onclick: () => { sessionStorage.setItem("pg-view", JSON.stringify(v)); go({ exp: v.experiment, variant: v.variant, task: v.task_id, trace: v.last_trace_id || "" }); } }, "Load"),
        h("button", { class: "ghost small", onclick: async () => { await api(`/api/playground/views/${encodeURIComponent(v.name)}`, { method: "DELETE" }); drawViews(); } }, "Delete"))))))) : h("div", { class: "muted small" }, "No saved views."));
  };
  const saveView = h("button", { onclick: async () => {
    try {
      let lastTrace = null;
      if (lastRun) { const r = await api(`/api/runs/${encodeURIComponent(lastRun)}`); lastTrace = r.results[0] ? r.results[0].trace_id : null; }
      await api("/api/playground/views", { method: "POST", body: { name: viewName.value.trim(), experiment: expId, variant: variantId, task_id: taskId, edits: edits(), last_run_id: lastRun, last_trace_id: lastTrace || sourceTraceId } });
      toast("View saved", "ok"); drawViews();
    } catch (err) { toast(err.message, "error"); }
  } }, "Save view");

  // apply a loaded view's edits
  const pending = sessionStorage.getItem("pg-view");
  if (pending) {
    sessionStorage.removeItem("pg-view");
    const v = JSON.parse(pending);
    if (v.experiment === expId && v.variant === variantId) {
      const e = v.edits || {};
      if (e.messages) state.messages = e.messages.map((m) => ({ role: m.role, content: m.content }));
      if (e.model) state.model.name = e.model.name;
      if (e.parameters) state.parameters = { ...state.parameters, ...e.parameters };
      if (e.timeout_seconds) state.timeout = e.timeout_seconds;
      if (e.tool_policy) for (const [key, policy] of [["allow_tools", "allow"], ["block_tools", "block"], ["require_confirmation", "require_confirmation"], ["read_only_tools", "read_only"]]) for (const n of e.tool_policy[key] || []) state.toolPolicy[n] = policy;
      modelName.value = state.model.name;
      timeout.value = state.timeout;
      toast(`Loaded view ${v.name}`, "ok");
    }
  }

  drawMessages();
  markChanged();
  drawViews();
  const adapterNote = variant.adapter === "generic_cli" || variant.adapter === "openclaw_cli"
    ? `This variant runs a real CLI agent${variant.harness ? ` (${variant.harness} harness)` : ""}${variant.sandbox && variant.sandbox !== "local" ? ` in a ${variant.sandbox} sandbox` : ""}. Model changes reach it through {model} in the command; tool policy edits change the tools it is given. Generation parameters are recorded but the agent may ignore them.`
    : variant.adapter === "mock" ? "Mock adapter: outcomes are deterministic per prompt, model, and parameters, so edits change results reproducibly." : "";

  fill(app, 
    pageHead("Playground", "Edit one variant's prompt, model, parameters, or tool policy and replay a single task.", changedNote),
    h("div", { class: "card stack" }, selectors,
      h("div", {}, h("h3", {}, "Task query"), h("div", {}, task.query)),
      adapterNote ? h("div", { class: "muted small" }, adapterNote) : null),
    h("div", { class: "pg-layout", style: { marginTop: "16px" } },
      h("div", { class: "stack" },
        h("div", { class: "card" }, h("h2", {}, `Messages · ${prompt.id}@v${prompt.version}`), msgBox),
        h("div", { class: "card stack" }, h("h2", {}, "Model and parameters"),
          h("div", { class: "fields" }, h("label", { class: "field" }, `Model (${state.model.provider})`, modelName, modelOptions), num("Temperature", "temperature", 0.05, 0, 2), num("Top p", "top_p", 0.05, 0, 1), num("Max tokens", "max_tokens", 64, 1, 200000),
            h("label", { class: "field" }, "Timeout (s)", timeout))),
        toolRows.length ? h("div", { class: "card" }, h("h2", {}, "Tool policy"), toolRows) : null),
      h("div", { class: "stack" },
        h("div", { class: "card stack" }, h("h2", {}, "Replay"),
          h("div", { class: "fields" }, h("label", { class: "field" }, "Repetitions", reps), runButton,
            h("button", { class: "ghost", onclick: () => { Object.assign(state, JSON.parse(JSON.stringify(original))); modelName.value = state.model.name; timeout.value = state.timeout; drawMessages(); markChanged(); renderPlayground(params); } }, "Reset edits"))),
        sourceBox,
        resultsBox,
        h("div", { class: "card stack" }, h("h2", {}, "Save candidate"),
          h("div", { class: "muted small" }, "Writes a new PromptObject to prompts/ and a copy of this experiment with the new variant as candidate. The original experiment file is not changed."),
          h("div", { class: "fields" }, h("label", { class: "field" }, "Variant key", newVariant), h("label", { class: "field" }, "Label", newLabel), h("label", { class: "field" }, "Prompt id", promptId)),
          h("div", {}, saveCandidate), saveResult),
        h("div", { class: "card stack" }, h("h2", {}, "Saved views"),
          h("div", { class: "fields" }, h("label", { class: "field" }, "Name", viewName), saveView), viewsBox))));
}

function resultSummary(r) {
  const scored = r.validators.filter((v) => v.outcome !== "skipped");
  return h("div", { class: "stack" },
    h("div", { class: "row" }, successBadge(r.task_success), h("span", { class: "muted small" }, `${r.variant} · ${r.task_id} · rep ${r.repetition} · ${r.model || ""}`)),
    h("div", { class: "stats" }, stat("Validators", `${scored.filter((v) => v.outcome === "pass").length}/${scored.length}`), stat("Latency", fmt.ms(r.latency_ms)), stat("Steps", r.step_count)),
    r.error ? h("pre", { class: "block" }, r.error) : null,
    h("table", {}, h("tbody", {}, r.validators.map((v) => h("tr", {}, h("td", {}, v.type), h("td", { class: "mono small" }, v.path || ""), h("td", {}, badge(v.outcome, v.outcome === "pass" ? "ok" : v.outcome === "fail" ? "error" : "neutral")), h("td", { class: "muted small" }, v.detail || ""))))));
}

// --- metrics ------------------------------------------------------------------------

async function renderMetrics() {
  const list = await api("/api/metrics");
  const filter = h("input", { placeholder: "Filter metrics…", "aria-label": "Filter metrics", style: { width: "260px" } });
  const body = h("tbody", {});
  const draw = () => {
    const q = filter.value.toLowerCase();
    body.replaceChildren(...list.filter((m) => !q || m.name.includes(q) || m.category.includes(q) || (m.description || "").toLowerCase().includes(q)).map((m) => h("tr", {},
      h("td", { class: "mono" }, m.name), h("td", {}, m.category), h("td", {}, m.direction), h("td", {}, m.unit || "—"),
      h("td", {}, m.source === "deepeval" ? (m.computed ? badge(m.needs_judge ? "needs judge" : "no judge", m.needs_judge ? "info" : "ok") : badge("install eval extra", "neutral")) : m.computed ? badge("computed", "ok") : badge("not yet", "neutral")),
      h("td", { class: "muted" }, m.description))));
  };
  filter.addEventListener("input", draw);
  draw();
  fill(app, pageHead("Metrics", "Built-in metrics are derived by the runner from validators, spans, and timings. deepeval.* metrics are off-the-shelf; select them in an experiment's metrics, and define custom.* metrics there as Python code or an LLM-judge rubric.", filter),
    h("div", { class: "table-wrap", style: { maxHeight: "none" } }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Name"), h("th", {}, "Category"), h("th", {}, "Goal"), h("th", {}, "Unit"), h("th", {}, "Runner"), h("th", {}, "Description"))), body)));
}

// --- boot ---------------------------------------------------------------------------

async function health() {
  const dot = document.getElementById("health-dot");
  const text = document.getElementById("health-text");
  try {
    const status = await api("/api/health");
    if (status.authorized === false) {
      dot.className = "dot bad"; text.textContent = "Connected, no access token";
      showAuthHelp();
    } else {
      dot.className = "dot ok"; text.textContent = "Local server connected";
      const banner = document.getElementById("auth-help");
      if (banner) { banner.remove(); route(); }  // access came back (token opened in another tab)
    }
  } catch {
    dot.className = "dot bad"; text.textContent = "Server unreachable";
  }
}

window.addEventListener("hashchange", route);
health();
setInterval(health, 15000);
route();
