const state = {
  dbId: "ecommerce",
  dbMeta: null,
  schema: null,
  lastSpec: null,
  lastPrompt: "",
  lastRows: [],
  lastColumns: [],
  lastSql: "",
  lastDiffMeta: null,
  page: 1,
  pageSize: 25,
  viewMode: "table",
  chartInfo: null,
  whatIfControls: [],
  whatIfOverrides: {},
  llmConfig: null,
  erZoom: 1.0,
  erPan: { x: 0, y: 0 },
  erPositions: {},
};

const $ = (id) => document.getElementById(id);

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  if (!res.ok) {
    throw new Error((await res.text()) || `HTTP ${res.status}`);
  }
  return res.json();
}

function initTheme() {
  const saved = localStorage.getItem("qc_theme") || "light";
  applyTheme(saved);
}

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  localStorage.setItem("qc_theme", theme);
  $("themeLabel").textContent = theme === "dark" ? "Light" : "Dark";
  $("themeIcon").textContent = theme === "dark" ? "\u2600" : "\u263E";
  if (state.viewMode === "chart" && state.chartInfo?.suitable) {
    drawChart();
  }
}

async function init() {
  initTheme();
  await loadDatabases();
  bindEvents();
  syncEditorHighlight();
}

async function loadDatabases(selectId = null) {
  const data = await api("/api/databases");
  const select = $("dbSelect");
  select.innerHTML = "";
  for (const db of data.databases) {
    const opt = document.createElement("option");
    opt.value = db.id;
    opt.textContent = db.name;
    select.appendChild(opt);
  }
  if (selectId && data.databases.some((d) => d.id === selectId)) {
    state.dbId = selectId;
  } else if (data.databases.length && !data.databases.some((d) => d.id === state.dbId)) {
    state.dbId = data.databases[0].id;
  }
  select.value = state.dbId;
  await loadSchema(state.dbId);
}

async function loadSchema(dbId) {
  const data = await api(`/api/schema/${encodeURIComponent(dbId)}`);
  state.schema = data.schema;
  state.dbMeta = data.database;
  state.lastSpec = null;
  state.erPositions = {};
  $("dbDescription").textContent = data.database.description || "";
  $("dbTypeBadge").textContent = `${(data.database.db_type || "sqlite").toUpperCase()} \u2022 ${data.schema.tables.length} tables`;
  renderSchemaTree(data.schema);
  renderStarterChips(data.database.suggested_queries || data.database.starter_prompts || []);
  renderErDiagram(data.schema);
}

function renderSchemaTree(schema) {
  $("sidebarTableCount").textContent = schema.tables.length;
  const tree = $("schemaTree");
  tree.innerHTML = "";
  for (const tbl of schema.tables) {
    const card = document.createElement("div");
    card.className = "schema-table";
    const head = document.createElement("div");
    head.className = "schema-table-head";
    head.innerHTML = `<span>${escapeHtml(tbl.name)}</span><span class="badge">${tbl.row_count}</span>`;
    const colsWrap = document.createElement("div");
    colsWrap.className = "schema-cols";
    for (const c of tbl.columns) {
      const row = document.createElement("div");
      row.className = "schema-col";
      const pkBadge = c.is_pk ? '<span class="col-pk">PK</span>' : "";
      row.title = `Click to preview ${tbl.name}` + (c.stats ? ` | Median: ${c.stats.median}, P75: ${c.stats.p75}` : "");
      row.innerHTML = `<span>${pkBadge}${escapeHtml(c.name)}</span><span class="col-tag">${escapeHtml(c.type)}</span>`;
      row.addEventListener("click", () => {
        switchView("viewExplorer");
        previewTable(tbl.name);
      });
      colsWrap.appendChild(row);
    }
    head.addEventListener("click", () => colsWrap.classList.toggle("hidden"));
    card.appendChild(head);
    card.appendChild(colsWrap);
    tree.appendChild(card);
  }
}

function renderStarterChips(prompts) {
  const wrap = $("starterChips");
  wrap.innerHTML = "";
  for (const p of prompts) {
    const btn = document.createElement("button");
    btn.className = "chip";
    btn.textContent = p;
    btn.addEventListener("click", () => {
      $("nlInput").value = p;
      syncPromptClearBtn();
      $("followupToggle").checked = false;
      runNLQuery();
    });
    wrap.appendChild(btn);
  }
}

/* ---------- SQL Syntax Highlighting & Line Numbers ---------- */

function highlightSqlHtml(sql) {
  const escaped = escapeHtml(sql);
  const kwPattern = /\b(SELECT|FROM|WHERE|JOIN|LEFT|RIGHT|INNER|OUTER|ON|AS|AND|OR|NOT|IN|IS|NULL|GROUP|BY|HAVING|ORDER|ASC|DESC|LIMIT|OFFSET|DISTINCT|WITH|UNION|CASE|WHEN|THEN|ELSE|END|BETWEEN|LIKE|COUNT|SUM|AVG|MIN|MAX|ROUND|LOWER|UPPER|strftime)\b/gi;
  return escaped
    .replace(/(--[^\n]*)/g, '<span class="tok-com">$1</span>')
    .replace(/(&#39;[^&#]*&#39;|'[^']*')/g, '<span class="tok-str">$1</span>')
    .replace(/\b(\d+(?:\.\d+)?)\b/g, '<span class="tok-num">$1</span>')
    .replace(kwPattern, '<span class="tok-kw">$1</span>') + "\n";
}

function syncEditorHighlight() {
  const val = $("sqlEditor").value;
  const lines = val ? val.split("\n").length : 1;
  $("sqlGutter").textContent = Array.from({ length: lines }, (_, i) => i + 1).join("\n");
  $("sqlHighlight").innerHTML = highlightSqlHtml(val);
}

function formatSqlText(sql) {
  const keywords = ["WITH", "SELECT", "FROM", "LEFT JOIN", "INNER JOIN", "JOIN", "WHERE", "GROUP BY", "HAVING", "ORDER BY", "LIMIT"];
  let out = sql.replace(/\s+/g, " ").trim();
  for (const kw of keywords) {
    out = out.replace(new RegExp(`\\b${kw}\\b`, "gi"), `\n${kw}`);
  }
  return out.trim().replace(/\n+/g, "\n");
}

/* ---------- Query Execution & NL2SQL ---------- */

async function runNLQuery() {
  const prompt = $("nlInput").value.trim();
  if (!prompt) return;

  setAskLoading(true);
  try {
    const res = await api("/api/nl2sql", {
      method: "POST",
      body: JSON.stringify({
        db_id: state.dbId,
        prompt,
        prev_spec: $("followupToggle").checked ? state.lastSpec : null,
        llm_config: state.llmConfig,
      }),
    });
    state.lastPrompt = prompt;
    renderQueryResponse(prompt, res);
  } catch (err) {
    showError(err.message);
  } finally {
    setAskLoading(false);
  }
}

function setAskLoading(loading) {
  $("btnAsk").disabled = loading;
  $("askSpinner").classList.toggle("hidden", !loading);
  $("askBtnLabel").textContent = loading ? "Generating..." : "Generate & Run";
}

async function runCustomSql() {
  const sql = $("sqlEditor").value.trim();
  if (!sql) return;
  $("explainBox").classList.add("hidden");
  const res = await api("/api/execute", {
    method: "POST",
    body: JSON.stringify({
      db_id: state.dbId,
      sql,
      question: state.lastPrompt || "(Edited SQL)",
    }),
  });
  renderSafety(res.safety, res.latency_ms);
  $("studioSection").classList.remove("hidden");
  if (res.error) {
    showError(res.error);
    renderPerf(false, 0, res.latency_ms || 0);
    return;
  }
  hideError();
  state.lastRows = res.rows || [];
  state.lastColumns = res.columns || [];
  state.lastSql = res.sql;
  state.lastDiffMeta = null;
  state.chartInfo = res.chart_info || null;
  state.page = 1;

  renderPerf(true, state.lastRows.length, res.latency_ms);
  renderTablePage();
  setupChartFromInfo(state.chartInfo);
  renderPlanTab([], res.safety?.query_plan || []);
  $("tabResultCount").textContent = state.lastRows.length;
}

function renderQueryResponse(prompt, res) {
  $("sqlSection").classList.remove("hidden");
  $("studioSection").classList.remove("hidden");
  $("explainBox").classList.add("hidden");

  $("sqlEditor").value = res.sql || "";
  syncEditorHighlight();

  state.lastSql = res.sql || "";
  state.lastSpec = res.spec || null;
  state.lastRows = res.rows || [];
  state.lastColumns = res.columns || [];
  state.lastDiffMeta = null;
  state.chartInfo = res.chart_info || null;
  state.whatIfControls = res.what_if_controls || [];
  state.whatIfOverrides = {};
  state.page = 1;

  renderSafety(res.safety, res.latency_ms);
  renderClarification(res.clarification || null);
  renderProvenance(prompt, res.provenance || []);
  renderReverseEnglish(res.reverse_english || "");

  if (res.error) {
    showError(res.error);
    renderPerf(false, 0, res.latency_ms || 0);
  } else {
    hideError();
    renderPerf(true, state.lastRows.length, res.latency_ms || 0);
  }

  renderTablePage();
  setupChartFromInfo(state.chartInfo);
  $("tabResultCount").textContent = state.lastRows.length;

  renderWhyNotCandidates(res.why_not_candidates || { excluded: [], near_misses: [] });
  renderWhatIfControls(state.whatIfControls);
  renderPlanTab(res.join_path_summary || [], res.safety?.query_plan || []);
}

function renderSafety(safety, latencyMs) {
  if (!safety) return;
  const badge = $("safetyBadge");
  badge.textContent = safety.safe ? "READ-ONLY" : "BLOCKED";
  badge.className = safety.safe ? "status-pill status-ok" : "status-pill status-blocked";
  $("complexityBadge").textContent = safety.complexity || "LOW";
  $("latencyBadge").textContent = `${latencyMs ?? 0} ms`;
}

function renderPerf(ok, rowCount, latencyMs) {
  const st = $("perfStatus");
  st.textContent = ok ? "SUCCESS" : "FAILED";
  st.className = ok ? "status-pill status-ok" : "status-pill status-error";
  $("perfRows").textContent = `${rowCount} row(s)`;
  $("perfTime").textContent = `${latencyMs ?? 0} ms`;
  $("perfDb").textContent = state.dbMeta ? `${state.dbMeta.name} (${(state.dbMeta.db_type || "sqlite").toUpperCase()})` : "";
}

function showError(msg) {
  $("errorText").textContent = msg;
  $("fixSuggestionBox").classList.add("hidden");
  $("errorBanner").classList.remove("hidden");
}

function hideError() {
  $("errorBanner").classList.add("hidden");
  $("fixSuggestionBox").classList.add("hidden");
}

async function autoFixSql() {
  const sql = $("sqlEditor").value.trim();
  const err = $("errorText").textContent.trim();
  if (!sql || !err) return;
  const res = await api("/api/fix-sql", {
    method: "POST",
    body: JSON.stringify({ db_id: state.dbId, sql, error_message: err, llm_config: state.llmConfig }),
  });
  const box = $("fixSuggestionBox");
  box.classList.remove("hidden");
  if (!res.can_fix) {
    box.innerHTML = `<strong>Diagnosis:</strong> ${escapeHtml(res.cause)}<div class="muted small" style="margin-top:4px">${escapeHtml(res.explanation)}</div>`;
    return;
  }
  box.innerHTML = `
    <div><strong>Cause:</strong> ${escapeHtml(res.cause)}</div>
    <div class="small muted" style="margin-top:3px"><strong>Proposed Fix:</strong> ${escapeHtml(res.explanation)}</div>
    <pre class="fix-sql-preview">${escapeHtml(res.corrected_sql)}</pre>
    <div class="action-group">
      <button id="btnApplySuggestedFix" class="btn btn-sm btn-primary">Apply &amp; Run Corrected SQL</button>
      <button id="btnLoadSuggestedFix" class="btn btn-sm btn-default">Load into Editor Only</button>
    </div>
  `;
  $("btnLoadSuggestedFix").addEventListener("click", () => {
    $("sqlEditor").value = res.corrected_sql;
    syncEditorHighlight();
    hideError();
  });
  $("btnApplySuggestedFix").addEventListener("click", () => {
    $("sqlEditor").value = res.corrected_sql;
    syncEditorHighlight();
    runCustomSql();
  });
}

async function explainCurrentSql() {
  const sql = $("sqlEditor").value.trim();
  if (!sql) return;
  const res = await api("/api/explain-sql", {
    method: "POST",
    body: JSON.stringify({ db_id: state.dbId, sql, llm_config: state.llmConfig }),
  });
  $("explainSummary").textContent = res.summary || "";
  $("explainClauses").innerHTML = (res.clauses || [])
    .map(
      (c) => `
      <div class="explain-row">
        <div><strong>${escapeHtml(c.clause)}</strong> <code>${escapeHtml(c.sql)}</code></div>
        <div class="small muted">${escapeHtml(c.explanation)}</div>
      </div>`
    )
    .join("");
  $("explainBox").classList.remove("hidden");
}

function renderProvenance(prompt, spans) {
  const box = $("provenanceContainer");
  if (!spans.length) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  const sorted = [...spans].sort((a, b) => a.start - b.start);
  let html = "";
  let cursor = 0;
  for (const sp of sorted) {
    if (sp.start < cursor) continue;
    html += escapeHtml(prompt.slice(cursor, sp.start));
    html += `<span class="prov-token" data-role="${sp.role}" data-sql="${escapeHtml(sp.sql_clause)}" data-note="${escapeHtml(sp.note || sp.sql_clause)}">${escapeHtml(prompt.slice(sp.start, sp.end))}</span>`;
    cursor = sp.end;
  }
  html += escapeHtml(prompt.slice(cursor));
  $("provenanceStrip").innerHTML = html;
  $("provenanceNote").textContent = "";

  $("provenanceStrip").querySelectorAll(".prov-token").forEach((el) => {
    el.addEventListener("mouseenter", () => {
      $("provenanceNote").textContent = `${el.dataset.sql}${el.dataset.note && el.dataset.note !== el.dataset.sql ? "  (" + el.dataset.note + ")" : ""}`;
    });
  });
}

function renderReverseEnglish(text) {
  const box = $("reverseEnglishBox");
  if (!text) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  $("reverseEnglishText").innerHTML = escapeHtml(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
}

/* ---------- Paginated Table Rendering ---------- */

function renderTablePage(overrideRows = null, diffMeta = null) {
  const rowsAll = overrideRows ?? state.lastRows;
  const cols = state.lastColumns;
  const thead = $("resultsTable").querySelector("thead");
  const tbody = $("resultsTable").querySelector("tbody");
  thead.innerHTML = "";
  tbody.innerHTML = "";

  if (!rowsAll.length && !(diffMeta && diffMeta.removed_rows?.length)) {
    $("emptyResultsMsg").classList.remove("hidden");
    $("paginationBar").classList.add("hidden");
    return;
  }
  $("emptyResultsMsg").classList.add("hidden");

  const trHead = document.createElement("tr");
  for (const col of cols) {
    const th = document.createElement("th");
    th.textContent = col;
    trHead.appendChild(th);
  }
  thead.appendChild(trHead);

  const totalPages = Math.max(1, Math.ceil(rowsAll.length / state.pageSize));
  if (state.page > totalPages) state.page = totalPages;
  const startIdx = (state.page - 1) * state.pageSize;
  const pageRows = rowsAll.slice(startIdx, startIdx + state.pageSize);

  const addedSet = new Set((diffMeta?.added_rows || []).map((r) => JSON.stringify(r)));

  for (const r of pageRows) {
    const tr = document.createElement("tr");
    if (addedSet.has(JSON.stringify(r))) tr.className = "row-added";
    for (const col of cols) {
      const td = document.createElement("td");
      td.textContent = r[col] === null || r[col] === undefined ? "NULL" : r[col];
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }

  for (const r of diffMeta?.removed_rows || []) {
    const tr = document.createElement("tr");
    tr.className = "row-removed";
    for (const col of cols) {
      const td = document.createElement("td");
      td.textContent = r[col] === null || r[col] === undefined ? "NULL" : r[col];
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }

  $("paginationBar").classList.remove("hidden");
  $("pageInfo").textContent = `Showing ${startIdx + 1}-${Math.min(startIdx + state.pageSize, rowsAll.length)} of ${rowsAll.length} (Page ${state.page} of ${totalPages})`;
  $("btnPrevPage").disabled = state.page <= 1;
  $("btnNextPage").disabled = state.page >= totalPages;
}

/* ---------- Automatic Canvas Chart Engine ---------- */

function setupChartFromInfo(info) {
  if (!info || !info.suitable) {
    $("chartUnsuitableMsg").textContent = info?.reason || "Returned data is not suitable for charting.";
    $("chartUnsuitableMsg").classList.remove("hidden");
    $("chartControls").classList.add("hidden");
    $("chartCanvasWrap").classList.add("hidden");
    return;
  }
  $("chartUnsuitableMsg").classList.add("hidden");
  $("chartControls").classList.remove("hidden");
  $("chartCanvasWrap").classList.remove("hidden");

  const ySel = $("chartYColSelect");
  ySel.innerHTML = "";
  for (const c of info.numeric_cols) {
    const opt = document.createElement("option");
    opt.value = c;
    opt.textContent = c;
    ySel.appendChild(opt);
  }
  ySel.value = info.default_y_col || info.numeric_cols[0];
  $("chartTypeSelect").value = info.recommended || "bar";
  $("chartXLabelInput").value = info.label_col || "";
  $("chartYLabelInput").value = ySel.value;
  $("chartTitleInput").value = `${ySel.value} by ${info.label_col}`;

  if (state.viewMode === "chart") drawChart();
}

function drawChart() {
  const info = state.chartInfo;
  if (!info || !info.suitable) return;
  const canvas = $("chartCanvas");
  const ctx = canvas.getContext("2d");
  const W = canvas.width;
  const H = canvas.height;
  const isDark = document.documentElement.getAttribute("data-theme") === "dark";

  const bg = isDark ? "#161d2b" : "#ffffff";
  const fg = isDark ? "#e5eaf3" : "#111827";
  const muted = isDark ? "#93a1b8" : "#64748b";
  const grid = isDark ? "#273247" : "#e2e8f0";
  const palette = ["#2563eb", "#0d9488", "#d97706", "#7c3aed", "#db2777", "#059669", "#dc2626", "#4f46e5"];

  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, W, H);

  const type = $("chartTypeSelect").value;
  const yCol = $("chartYColSelect").value || info.default_y_col;
  const labelCol = info.label_col;
  const title = $("chartTitleInput").value || `${yCol} by ${labelCol}`;
  const xLabel = $("chartXLabelInput").value || labelCol;
  const yLabel = $("chartYLabelInput").value || yCol;

  const slice = state.lastRows.slice(0, 15);
  const values = slice.map((r) => Number(r[yCol]) || 0);
  const labels = slice.map((r) => String(r[labelCol] ?? ""));

  // Title
  ctx.fillStyle = fg;
  ctx.font = "600 15px -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif";
  ctx.textAlign = "center";
  ctx.fillText(title, W / 2, 26);

  if (type === "pie" || type === "doughnut") {
    const total = values.reduce((a, b) => a + Math.max(0, b), 0) || 1;
    const cx = W * 0.36;
    const cy = H * 0.54;
    const radius = Math.min(W, H) * 0.34;
    let angle = -Math.PI / 2;
    values.forEach((v, idx) => {
      const sliceAng = (Math.max(0, v) / total) * Math.PI * 2;
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.arc(cx, cy, radius, angle, angle + sliceAng);
      ctx.closePath();
      ctx.fillStyle = palette[idx % palette.length];
      ctx.fill();
      angle += sliceAng;
    });
    if (type === "doughnut") {
      ctx.beginPath();
      ctx.arc(cx, cy, radius * 0.54, 0, Math.PI * 2);
      ctx.fillStyle = bg;
      ctx.fill();
    }
    // Legend
    ctx.textAlign = "left";
    ctx.font = "12px sans-serif";
    slice.slice(0, 10).forEach((r, idx) => {
      const ly = 65 + idx * 24;
      ctx.fillStyle = palette[idx % palette.length];
      ctx.fillRect(W * 0.62, ly - 10, 12, 12);
      ctx.fillStyle = fg;
      const pct = ((Math.max(0, values[idx]) / total) * 100).toFixed(1);
      ctx.fillText(`${labels[idx].slice(0, 22)} (${pct}%)`, W * 0.62 + 18, ly);
    });
    return;
  }

  const padL = 74, padR = 28, padT = 48, padB = 64;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const maxVal = Math.max(...values, 1);
  const minVal = Math.min(0, ...values);
  const span = Math.max(1e-6, maxVal - minVal);

  // Grid lines & Y ticks
  ctx.strokeStyle = grid;
  ctx.lineWidth = 1;
  ctx.font = "11px monospace";
  ctx.fillStyle = muted;
  ctx.textAlign = "right";
  for (let i = 0; i <= 4; i++) {
    const y = padT + (plotH * i) / 4;
    const val = maxVal - (span * i) / 4;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(padL + plotW, y);
    ctx.stroke();
    ctx.fillText(val >= 1000 ? `${(val / 1000).toFixed(1)}k` : val.toFixed(1).replace(/\.0$/, ""), padL - 8, y + 4);
  }

  // Axis labels
  ctx.fillStyle = muted;
  ctx.font = "12px sans-serif";
  ctx.textAlign = "center";
  ctx.fillText(xLabel, padL + plotW / 2, H - 10);
  ctx.save();
  ctx.translate(16, padT + plotH / 2);
  ctx.rotate(-Math.PI / 2);
  ctx.fillText(yLabel, 0, 0);
  ctx.restore();

  if (type === "bar") {
    const step = plotW / values.length;
    const barW = Math.min(48, step * 0.64);
    values.forEach((v, i) => {
      const h = ((v - minVal) / span) * plotH;
      const x = padL + i * step + (step - barW) / 2;
      const y = padT + plotH - h;
      ctx.fillStyle = palette[0];
      ctx.fillRect(x, y, barW, h);
      ctx.fillStyle = muted;
      ctx.font = "11px sans-serif";
      ctx.textAlign = "center";
      ctx.fillText(labels[i].slice(0, 11), x + barW / 2, padT + plotH + 16);
    });
  } else if (type === "line" || type === "area") {
    const pts = values.map((v, i) => ({
      x: padL + (values.length === 1 ? plotW / 2 : (plotW * i) / (values.length - 1)),
      y: padT + plotH - ((v - minVal) / span) * plotH,
    }));
    if (type === "area" && pts.length > 1) {
      ctx.beginPath();
      ctx.moveTo(pts[0].x, padT + plotH);
      pts.forEach((p) => ctx.lineTo(p.x, p.y));
      ctx.lineTo(pts[pts.length - 1].x, padT + plotH);
      ctx.closePath();
      ctx.fillStyle = isDark ? "rgba(59, 130, 246, 0.22)" : "rgba(37, 99, 235, 0.16)";
      ctx.fill();
    }
    ctx.beginPath();
    pts.forEach((p, i) => (i === 0 ? ctx.moveTo(p.x, p.y) : ctx.lineTo(p.x, p.y)));
    ctx.strokeStyle = palette[0];
    ctx.lineWidth = 2.4;
    ctx.stroke();
    pts.forEach((p, i) => {
      ctx.beginPath();
      ctx.arc(p.x, p.y, 4, 0, Math.PI * 2);
      ctx.fillStyle = palette[0];
      ctx.fill();
      if (i % Math.ceil(pts.length / 8) === 0) {
        ctx.fillStyle = muted;
        ctx.font = "11px sans-serif";
        ctx.textAlign = "center";
        ctx.fillText(labels[i].slice(0, 11), p.x, padT + plotH + 16);
      }
    });
  } else if (type === "scatter") {
    const xCol = info.numeric_cols.find((c) => c !== yCol) || info.numeric_cols[0];
    const xVals = slice.map((r) => Number(r[xCol]) || 0);
    const maxX = Math.max(...xVals, 1);
    const minX = Math.min(0, ...xVals);
    const spanX = Math.max(1e-6, maxX - minX);
    xVals.forEach((xv, i) => {
      const px = padL + ((xv - minX) / spanX) * plotW;
      const py = padT + plotH - ((values[i] - minVal) / span) * plotH;
      ctx.beginPath();
      ctx.arc(px, py, 5.5, 0, Math.PI * 2);
      ctx.fillStyle = palette[1];
      ctx.fill();
    });
  }
}

/* ---------- Why-Not? & What-If (Preserved) ---------- */

function renderWhyNotCandidates(candidates) {
  const excluded = candidates.excluded || [];
  const nearMisses = candidates.near_misses || [];
  $("tabNearMissCount").textContent = nearMisses.length;

  const sel = $("excludedEntitySelect");
  sel.innerHTML = "";
  if (!excluded.length) {
    sel.innerHTML = `<option value="">No excluded records for this query</option>`;
  } else {
    for (const e of excluded) {
      const opt = document.createElement("option");
      opt.value = e.id;
      opt.textContent = `${e.label} (#${e.id})`;
      sel.appendChild(opt);
    }
  }

  const cards = $("nearMissCards");
  cards.innerHTML = "";
  $("whyNotDiagnosis").classList.add("hidden");
  if (!nearMisses.length) {
    cards.innerHTML = `<div class="muted small">Near-miss discovery activates on entity-table queries.</div>`;
    return;
  }

  for (const nm of nearMisses) {
    const div = document.createElement("div");
    div.className = "near-miss-card";
    div.innerHTML = `
      <div class="nm-top">
        <span>${escapeHtml(nm.label)}</span>
        <span class="nm-score">${Math.round(nm.near_miss_score * 100)}% close</span>
      </div>
      <div class="nm-summary">${escapeHtml(nm.summary)}</div>
    `;
    div.addEventListener("click", () => {
      sel.value = nm.id;
      diagnoseSelectedEntity(nm.id);
    });
    cards.appendChild(div);
  }
}

async function diagnoseSelectedEntity(entityId = null) {
  const targetId = entityId ?? $("excludedEntitySelect").value;
  if (!targetId || !state.lastSpec) return;

  const res = await api("/api/why-not", {
    method: "POST",
    body: JSON.stringify({
      db_id: state.dbId,
      spec: state.lastSpec,
      entity_id: isNaN(Number(targetId)) ? targetId : Number(targetId),
    }),
  });
  const card = $("whyNotDiagnosis");
  card.classList.remove("hidden");
  if (!res.available) {
    card.innerHTML = `<div class="muted">${escapeHtml(res.reason || "Unavailable")}</div>`;
    return;
  }

  const checksHtml = res.checks
    .map(
      (c) => `
      <div class="diag-row">
        <div>
          <span class="badge">${c.stage}</span>
          <strong>${escapeHtml(c.predicate)}</strong>
          <div class="small muted">Actual: ${escapeHtml(String(c.actual_value))}${c.gap_text ? " \u00B7 " + escapeHtml(c.gap_text) : ""}</div>
        </div>
        <span class="${c.passed ? "diag-status-pass" : "diag-status-fail"}">${c.passed ? "PASS" : "FAIL"}</span>
      </div>`
    )
    .join("");

  const relaxHtml = (res.relaxations || [])
    .map((rel, i) => `<button class="btn btn-sm btn-outline relax-apply-btn" data-idx="${i}">Apply: ${escapeHtml(rel.description)}</button>`)
    .join("");

  card.innerHTML = `
    <div class="panel-head" style="margin-bottom:6px">
      <strong>Record Check: ${escapeHtml(res.entity_label)}</strong>
      <span class="badge">${res.passed_count} / ${res.total_checks} passed</span>
    </div>
    <div class="small muted">${escapeHtml(res.headline)}</div>
    <div class="diag-checks">${checksHtml}</div>
    ${relaxHtml ? `<div class="relax-box"><span class="small muted">Quick fix:</span>${relaxHtml}</div>` : ""}
  `;

  card.querySelectorAll(".relax-apply-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const rel = res.relaxations[Number(btn.dataset.idx)];
      state.whatIfOverrides[rel.control_id] = rel.value;
      await applyWhatIf(true);
    });
  });
}

function renderWhatIfControls(controls) {
  $("tabWhatIfCount").textContent = controls.length;
  const wrap = $("whatIfSliders");
  wrap.innerHTML = "";
  $("whatIfDiffBox").classList.add("hidden");
  if (!controls.length) {
    wrap.innerHTML = `<div class="muted small">Run a query with a numeric filter or LIMIT to explore threshold changes here.</div>`;
    return;
  }
  for (const ctrl of controls) {
    const card = document.createElement("div");
    card.className = "slider-card";
    card.innerHTML = `
      <div class="slider-top">
        <span>${escapeHtml(ctrl.label)}</span>
        <span id="val_${ctrl.id}">${ctrl.unit === "$" ? "$" : ""}${ctrl.current_value}${ctrl.unit !== "$" ? ctrl.unit : ""}</span>
      </div>
      <input type="range" id="rng_${ctrl.id}" min="${ctrl.min_value}" max="${ctrl.max_value}" step="${ctrl.step}" value="${ctrl.current_value}" />
    `;
    const input = card.querySelector("input");
    input.addEventListener("input", () => {
      const v = Number(input.value);
      $(`val_${ctrl.id}`).textContent = `${ctrl.unit === "$" ? "$" : ""}${v}${ctrl.unit !== "$" ? ctrl.unit : ""}`;
    });
    input.addEventListener("change", () => {
      state.whatIfOverrides[ctrl.id] = Number(input.value);
      applyWhatIf(false);
    });
    wrap.appendChild(card);
  }
}

async function applyWhatIf(switchToResults = false) {
  if (!state.lastSpec) return;
  const res = await api("/api/what-if", {
    method: "POST",
    body: JSON.stringify({
      db_id: state.dbId,
      spec: state.lastSpec,
      baseline_rows: state.lastRows,
      overrides: state.whatIfOverrides,
    }),
  });
  if (res.error) {
    showError(res.error);
    return;
  }

  for (const [cid, val] of Object.entries(state.whatIfOverrides)) {
    const rng = $(`rng_${cid}`);
    const lbl = $(`val_${cid}`);
    const ctrl = state.whatIfControls.find((c) => c.id === cid);
    if (rng) rng.value = val;
    if (lbl && ctrl) lbl.textContent = `${ctrl.unit === "$" ? "$" : ""}${val}${ctrl.unit !== "$" ? ctrl.unit : ""}`;
  }

  $("sqlEditor").value = res.sql;
  syncEditorHighlight();
  const diffBox = $("whatIfDiffBox");
  diffBox.classList.remove("hidden");
  diffBox.innerHTML = `
    <div class="diff-summary">
      <strong>Row Diff:</strong>
      <span>${res.baseline_count} &rarr; ${res.new_count} rows</span>
      <span class="diff-pill-add">+${res.added_rows.length} added</span>
      <span class="diff-pill-rem">-${res.removed_rows.length} removed</span>
      <button id="btnViewWhatIfTable" class="btn btn-sm btn-default">Show Diff in Results</button>
    </div>
    <pre class="fix-sql-preview">${escapeHtml(res.sql)}</pre>
  `;
  $("btnViewWhatIfTable").addEventListener("click", () => {
    renderTablePage(res.rows, res);
    activateTab("tabResults");
  });
  if (switchToResults) {
    renderTablePage(res.rows, res);
    activateTab("tabResults");
  }
}

function renderPlanTab(joins, planSteps) {
  $("joinPathList").innerHTML = joins.length ? joins.map((j) => `<li>${escapeHtml(j)}</li>`).join("") : `<li class="muted">Single-table query</li>`;
  $("explainPlanList").innerHTML = planSteps.length ? planSteps.map((s) => `<li>${escapeHtml(s)}</li>`).join("") : `<li class="muted">No plan details</li>`;
}

/* ---------- Interactive ER Diagram & Table Explorer ---------- */

function renderErDiagram(schema, searchFilter = "") {
  const nodesLayer = $("erNodesLayer");
  const svg = $("erEdgesSvg");
  nodesLayer.innerHTML = "";
  svg.innerHTML = "";

  const tables = schema.tables || [];
  $("erStats").textContent = `${tables.length} tables \u2022 ${schema.edges.length} relationships`;

  const cols = Math.max(2, Math.ceil(Math.sqrt(tables.length)));
  tables.forEach((tbl, idx) => {
    if (!state.erPositions[tbl.name]) {
      const col = idx % cols;
      const row = Math.floor(idx / cols);
      state.erPositions[tbl.name] = { x: 35 + col * 265, y: 30 + row * 220 };
    }
    const pos = state.erPositions[tbl.name];
    const fkCols = new Set(tbl.foreign_keys.map((f) => f.from_col));
    const match = searchFilter && tbl.name.toLowerCase().includes(searchFilter.toLowerCase());

    const node = document.createElement("div");
    node.className = `er-node${match ? " er-highlight" : ""}`;
    node.style.left = `${pos.x}px`;
    node.style.top = `${pos.y}px`;
    node.dataset.table = tbl.name;

    const colsHtml = tbl.columns
      .map((c) => {
        const keyTag = c.is_pk ? '<span class="er-key-pk">PK</span>' : (fkCols.has(c.name) ? '<span class="er-key-fk">FK</span>' : "");
        return `<div class="er-node-col"><span>${keyTag}${escapeHtml(c.name)}</span><span>${escapeHtml(c.type)}</span></div>`;
      })
      .join("");

    node.innerHTML = `
      <div class="er-node-head">
        <span>${escapeHtml(tbl.name)}</span>
        <span class="badge">${tbl.row_count}</span>
      </div>
      <div class="er-node-cols">${colsHtml}</div>
    `;

    // Drag table node
    let dragging = false, startX = 0, startY = 0, origX = 0, origY = 0, moved = false;
    node.addEventListener("mousedown", (e) => {
      e.stopPropagation();
      dragging = true;
      moved = false;
      startX = e.clientX;
      startY = e.clientY;
      origX = pos.x;
      origY = pos.y;
    });
    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const dx = (e.clientX - startX) / state.erZoom;
      const dy = (e.clientY - startY) / state.erZoom;
      if (Math.abs(dx) > 3 || Math.abs(dy) > 3) moved = true;
      pos.x = Math.max(10, origX + dx);
      pos.y = Math.max(10, origY + dy);
      node.style.left = `${pos.x}px`;
      node.style.top = `${pos.y}px`;
      drawErEdges(schema);
    });
    window.addEventListener("mouseup", () => {
      if (dragging && !moved) previewTable(tbl.name);
      dragging = false;
    });
    nodesLayer.appendChild(node);
  });

  drawErEdges(schema);
  applyErTransform();
}

function drawErEdges(schema) {
  const svg = $("erEdgesSvg");
  let html = "";
  for (const edge of schema.edges) {
    const p1 = state.erPositions[edge.from_table];
    const p2 = state.erPositions[edge.to_table];
    if (!p1 || !p2) continue;
    const x1 = p1.x + 107, y1 = p1.y + 30;
    const x2 = p2.x + 107, y2 = p2.y + 30;
    const mx = (x1 + x2) / 2, my = (y1 + y2) / 2;
    html += `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="#64748b" stroke-width="1.6" stroke-dasharray="${edge.inferred ? "5 3" : "none"}" />`;
    html += `<rect x="${mx - 42}" y="${my - 9}" width="84" height="17" rx="3" fill="#eff6ff" stroke="#cbd5e1" />`;
    html += `<text x="${mx}" y="${my + 3}" text-anchor="middle" fill="#1e40af" font-size="9.5" font-weight="600">${escapeHtml(edge.from_col)}</text>`;
  }
  svg.innerHTML = html;
}

function applyErTransform() {
  $("erStage").style.transform = `translate(${state.erPan.x}px, ${state.erPan.y}px) scale(${state.erZoom})`;
  $("erZoomLabel").textContent = `${Math.round(state.erZoom * 100)}%`;
}

async function previewTable(tableName) {
  const res = await api(`/api/table-preview/${encodeURIComponent(state.dbId)}/${encodeURIComponent(tableName)}?limit=30`);
  $("previewTitle").textContent = `Table: ${res.table}`;
  $("previewMeta").textContent = `Showing ${res.rows.length} of ${res.total_rows} records`;
  const thead = $("previewTable").querySelector("thead");
  const tbody = $("previewTable").querySelector("tbody");
  thead.innerHTML = `<tr>${res.columns.map((c) => `<th>${escapeHtml(c)}</th>`).join("")}</tr>`;
  tbody.innerHTML = res.rows
    .map((r) => `<tr>${res.columns.map((c) => `<td>${escapeHtml(r[c] ?? "NULL")}</td>`).join("")}</tr>`)
    .join("");
}

/* ---------- History & Analytics ---------- */

async function loadHistory() {
  const q = $("historySearchInput").value.trim();
  const data = await api(`/api/history?search=${encodeURIComponent(q)}`);
  const entries = data.entries || [];
  $("historyCountBadge").textContent = entries.length;
  const list = $("historyList");
  if (!entries.length) {
    list.innerHTML = `<div class="empty-state">No query history found yet. Execute a query in the Workspace to record it here.</div>`;
    return;
  }
  list.innerHTML = "";
  for (const e of entries) {
    const item = document.createElement("div");
    item.className = "history-item";
    const stClass = e.status === "success" ? "status-ok" : "status-error";
    item.innerHTML = `
      <div style="flex:1;min-width:220px">
        <div class="title-group">
          <span class="status-pill ${stClass}">${escapeHtml(e.status.toUpperCase())}</span>
          <strong>${escapeHtml(e.question)}</strong>
        </div>
        <div class="small muted" style="margin-top:3px">${escapeHtml(e.db_name)} \u2022 ${e.execution_time_ms} ms \u2022 ${e.row_count} rows \u2022 ${escapeHtml(e.created_at)}</div>
        <div class="history-sql">${escapeHtml(e.sql_query)}</div>
      </div>
      <div class="action-group">
        <button class="btn btn-sm btn-default hist-open">Open</button>
        <button class="btn btn-sm btn-primary hist-rerun">Re-run</button>
        <button class="btn btn-sm btn-default hist-del">Delete</button>
      </div>
    `;
    item.querySelector(".hist-open").addEventListener("click", async () => {
      if (e.db_id !== state.dbId) {
        state.dbId = e.db_id;
        $("dbSelect").value = e.db_id;
        await loadSchema(e.db_id);
      }
      $("nlInput").value = e.question.startsWith("(") ? "" : e.question;
      syncPromptClearBtn();
      $("sqlEditor").value = e.sql_query;
      syncEditorHighlight();
      switchView("viewWorkspace");
    });
    item.querySelector(".hist-rerun").addEventListener("click", async () => {
      if (e.db_id !== state.dbId) {
        state.dbId = e.db_id;
        $("dbSelect").value = e.db_id;
        await loadSchema(e.db_id);
      }
      $("sqlEditor").value = e.sql_query;
      syncEditorHighlight();
      switchView("viewWorkspace");
      await runCustomSql();
    });
    item.querySelector(".hist-del").addEventListener("click", async () => {
      await api(`/api/history/${e.id}`, { method: "DELETE" });
      loadHistory();
    });
    list.appendChild(item);
  }
}

async function loadAnalytics() {
  const data = await api(`/api/analytics?db_id=${encodeURIComponent(state.dbId)}`);
  $("kpiTotal").textContent = data.total_queries;
  $("kpiSuccess").textContent = data.successful_queries;
  $("kpiRate").textContent = `${data.success_rate_pct}% success rate`;
  $("kpiFailed").textContent = data.failed_queries;
  $("kpiAvgMs").textContent = `${data.avg_execution_time_ms} ms`;

  const db = data.database;
  $("analyticsDbCard").innerHTML = db
    ? `
      <div><strong>Name:</strong> ${escapeHtml(db.name)}</div>
      <div><strong>Engine:</strong> ${escapeHtml(db.db_type.toUpperCase())}</div>
      <div><strong>Tables:</strong> ${db.table_count}</div>
      <div><strong>Foreign-Key Links:</strong> ${db.relationship_count}</div>
      <div><strong>Total Records:</strong> ${db.total_rows.toLocaleString()}</div>
    `
    : `<div class="muted">No database selected.</div>`;

  const rec = data.recent_queries || [];
  $("analyticsRecentList").innerHTML = rec.length
    ? rec
        .map(
          (r) => `
          <div class="recent-row">
            <span><strong>${escapeHtml(r.question.slice(0, 60))}</strong> <span class="muted small">(${escapeHtml(r.db_name)})</span></span>
            <span class="title-group">
              <span class="status-pill ${r.status === "success" ? "status-ok" : "status-error"}">${r.status.toUpperCase()}</span>
              <span class="small muted">${r.execution_time_ms} ms</span>
            </span>
          </div>`
        )
        .join("")
    : `<div class="empty-state">No queries executed yet.</div>`;
}

/* ---------- Navigation & Events ---------- */

function switchView(viewId) {
  document.querySelectorAll(".view-pane").forEach((v) => v.classList.toggle("active", v.id === viewId));
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === viewId));
  $("sidebar").classList.remove("open");
  $("sidebarBackdrop").classList.add("hidden");
  if (viewId === "viewHistory") {
    loadHistory();
    loadBookmarks();
  }
  if (viewId === "viewAnalytics") loadAnalytics();
}

function activateTab(tabId) {
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabId));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === tabId));
}

function downloadBlob(filename, blob) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  URL.revokeObjectURL(a.href);
}

function syncPromptClearBtn() {
  const hasText = $("nlInput").value.length > 0;
  $("btnClearPrompt").classList.toggle("hidden", !hasText);
}

function bindEvents() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });
  $("btnOpenSidebar").addEventListener("click", () => {
    $("sidebar").classList.add("open");
    $("sidebarBackdrop").classList.remove("hidden");
  });
  $("btnCloseSidebar").addEventListener("click", () => {
    $("sidebar").classList.remove("open");
    $("sidebarBackdrop").classList.add("hidden");
  });
  $("sidebarBackdrop").addEventListener("click", () => {
    $("sidebar").classList.remove("open");
    $("sidebarBackdrop").classList.add("hidden");
  });

  $("btnThemeToggle").addEventListener("click", () => {
    const curr = document.documentElement.getAttribute("data-theme") || "light";
    applyTheme(curr === "dark" ? "light" : "dark");
  });

  $("dbSelect").addEventListener("change", (e) => {
    state.dbId = e.target.value;
    loadSchema(state.dbId);
  });

  $("btnAsk").addEventListener("click", runNLQuery);
  $("nlInput").addEventListener("input", syncPromptClearBtn);
  $("nlInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") runNLQuery();
  });
  $("btnClearPrompt").addEventListener("click", () => {
    $("nlInput").value = "";
    syncPromptClearBtn();
    $("clarificationBox").classList.add("hidden");
    $("nlInput").focus();
  });
  $("btnVoiceInput").addEventListener("click", toggleVoiceInput);
  $("btnBookmarkSql").addEventListener("click", () => {
    $("bookmarkTitle").value = state.lastPrompt ? state.lastPrompt.slice(0, 60) : "";
    $("bookmarkTag").value = "";
    $("bookmarkStatus").textContent = "";
    $("bookmarkModal").classList.remove("hidden");
  });
  $("btnSaveBookmark").addEventListener("click", saveBookmark);
  $("bookmarkSearchInput").addEventListener("input", loadBookmarks);
  $("btnConnectDbModal").addEventListener("click", openConnectDbModal);
  $("extDbType").addEventListener("change", (e) => {
    $("extDbPort").value = e.target.value === "mysql" ? 3306 : 5432;
    $("extDbDatabase").placeholder = e.target.value === "mysql" ? "mydb" : "postgres";
  });
  $("btnTestExtDb").addEventListener("click", testExternalDb);

  // SQL Editor sync + auto-indent + scroll sync
  $("sqlEditor").addEventListener("input", syncEditorHighlight);
  $("sqlEditor").addEventListener("scroll", () => {
    $("sqlHighlight").scrollTop = $("sqlEditor").scrollTop;
    $("sqlHighlight").scrollLeft = $("sqlEditor").scrollLeft;
    $("sqlGutter").scrollTop = $("sqlEditor").scrollTop;
  });
  $("sqlEditor").addEventListener("keydown", (e) => {
    if (e.key === "Tab") {
      e.preventDefault();
      const s = $("sqlEditor").selectionStart;
      const val = $("sqlEditor").value;
      $("sqlEditor").value = val.slice(0, s) + "    " + val.slice($("sqlEditor").selectionEnd);
      $("sqlEditor").selectionStart = $("sqlEditor").selectionEnd = s + 4;
      syncEditorHighlight();
    } else if (e.key === "Enter") {
      const pos = $("sqlEditor").selectionStart;
      const line = $("sqlEditor").value.slice(0, pos).split("\n").pop() || "";
      const indent = line.match(/^\s*/)[0];
      if (indent) {
        e.preventDefault();
        const val = $("sqlEditor").value;
        $("sqlEditor").value = val.slice(0, pos) + "\n" + indent + val.slice($("sqlEditor").selectionEnd);
        $("sqlEditor").selectionStart = $("sqlEditor").selectionEnd = pos + 1 + indent.length;
        syncEditorHighlight();
      }
    }
  });

  $("btnFormatSql").addEventListener("click", () => {
    $("sqlEditor").value = formatSqlText($("sqlEditor").value);
    syncEditorHighlight();
  });
  $("btnClearSql").addEventListener("click", () => {
    $("sqlEditor").value = "";
    syncEditorHighlight();
    hideError();
    $("explainBox").classList.add("hidden");
  });
  $("btnCopySql").addEventListener("click", () => {
    navigator.clipboard.writeText($("sqlEditor").value);
    $("btnCopySql").textContent = "Copied";
    setTimeout(() => ($("btnCopySql").textContent = "Copy"), 1100);
  });
  $("btnExportSql").addEventListener("click", () => {
    downloadBlob("query.sql", new Blob([$("sqlEditor").value], { type: "text/sql" }));
  });
  $("btnRunCustomSql").addEventListener("click", runCustomSql);
  $("btnExplainSql").addEventListener("click", explainCurrentSql);
  $("btnCloseExplain").addEventListener("click", () => $("explainBox").classList.add("hidden"));
  $("btnAutoFixSql").addEventListener("click", autoFixSql);

  // Result table/chart switch & exports
  $("btnViewTable").addEventListener("click", () => {
    state.viewMode = "table";
    $("btnViewTable").classList.add("active-switch");
    $("btnViewChart").classList.remove("active-switch");
    $("tableViewPane").classList.remove("hidden");
    $("chartViewPane").classList.add("hidden");
    activateTab("tabResults");
  });
  $("btnViewChart").addEventListener("click", () => {
    state.viewMode = "chart";
    $("btnViewChart").classList.add("active-switch");
    $("btnViewTable").classList.remove("active-switch");
    $("tableViewPane").classList.add("hidden");
    $("chartViewPane").classList.remove("hidden");
    activateTab("tabResults");
    drawChart();
  });

  ["chartTypeSelect", "chartYColSelect", "chartTitleInput", "chartXLabelInput", "chartYLabelInput"].forEach((id) => {
    $(id).addEventListener("input", drawChart);
    $(id).addEventListener("change", drawChart);
  });
  $("btnExportChartPng").addEventListener("click", () => {
    const url = $("chartCanvas").toDataURL("image/png");
    const a = document.createElement("a");
    a.href = url;
    a.download = "query_chart.png";
    a.click();
  });

  $("pageSizeSelect").addEventListener("change", (e) => {
    state.pageSize = Number(e.target.value);
    state.page = 1;
    renderTablePage();
  });
  $("btnPrevPage").addEventListener("click", () => {
    if (state.page > 1) {
      state.page -= 1;
      renderTablePage();
    }
  });
  $("btnNextPage").addEventListener("click", () => {
    state.page += 1;
    renderTablePage();
  });

  $("btnCopyResults").addEventListener("click", () => {
    if (!state.lastRows.length) return;
    const tsv = [state.lastColumns.join("\t"), ...state.lastRows.map((r) => state.lastColumns.map((c) => r[c] ?? "").join("\t"))].join("\n");
    navigator.clipboard.writeText(tsv);
    $("btnCopyResults").textContent = "Copied";
    setTimeout(() => ($("btnCopyResults").textContent = "Copy Results"), 1100);
  });

  $("btnExportCsv").addEventListener("click", async () => {
    if (!state.lastRows.length) return;
    const res = await fetch("/api/export/csv", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ columns: state.lastColumns, rows: state.lastRows, filename: "query_results" }),
    });
    downloadBlob("query_results.csv", await res.blob());
  });

  $("btnExportXlsx").addEventListener("click", async () => {
    if (!state.lastRows.length) return;
    const res = await fetch("/api/export/xlsx", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ columns: state.lastColumns, rows: state.lastRows, filename: "query_results" }),
    });
    downloadBlob("query_results.xlsx", await res.blob());
  });

  $("btnExportJson").addEventListener("click", () => {
    downloadBlob("query_results.json", new Blob([JSON.stringify(state.lastRows, null, 2)], { type: "application/json" }));
  });

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => activateTab(btn.dataset.tab));
  });

  $("btnDiagnoseEntity").addEventListener("click", () => diagnoseSelectedEntity());
  $("btnResetWhatIf").addEventListener("click", () => {
    state.whatIfOverrides = {};
    renderWhatIfControls(state.whatIfControls);
    renderTablePage();
    $("sqlEditor").value = state.lastSql;
    syncEditorHighlight();
  });

  // ER Diagram controls (zoom, search, pan)
  $("btnErZoomIn").addEventListener("click", () => {
    state.erZoom = Math.min(1.6, +(state.erZoom + 0.15).toFixed(2));
    applyErTransform();
  });
  $("btnErZoomOut").addEventListener("click", () => {
    state.erZoom = Math.max(0.55, +(state.erZoom - 0.15).toFixed(2));
    applyErTransform();
  });
  $("btnErReset").addEventListener("click", () => {
    state.erZoom = 1.0;
    state.erPan = { x: 0, y: 0 };
    state.erPositions = {};
    if (state.schema) renderErDiagram(state.schema, $("erSearchInput").value.trim());
  });
  $("erSearchInput").addEventListener("input", (e) => {
    if (state.schema) renderErDiagram(state.schema, e.target.value.trim());
  });

  let panning = false, panStartX = 0, panStartY = 0, origPanX = 0, origPanY = 0;
  $("erViewport").addEventListener("mousedown", (e) => {
    if (e.target.closest(".er-node")) return;
    panning = true;
    panStartX = e.clientX;
    panStartY = e.clientY;
    origPanX = state.erPan.x;
    origPanY = state.erPan.y;
  });
  window.addEventListener("mousemove", (e) => {
    if (!panning) return;
    state.erPan.x = origPanX + (e.clientX - panStartX);
    state.erPan.y = origPanY + (e.clientY - panStartY);
    applyErTransform();
  });
  window.addEventListener("mouseup", () => (panning = false));

  // History controls
  $("historySearchInput").addEventListener("input", loadHistory);
  $("btnClearHistory").addEventListener("click", async () => {
    await api("/api/history", { method: "DELETE" });
    loadHistory();
  });

  // Modals
  $("btnUploadModal").addEventListener("click", () => $("uploadModal").classList.remove("hidden"));
  $("btnSettingsModal").addEventListener("click", () => $("settingsModal").classList.remove("hidden"));
  document.querySelectorAll("[data-close]").forEach((el) => {
    el.addEventListener("click", () => $(el.dataset.close).classList.add("hidden"));
  });

  $("btnSaveLlm").addEventListener("click", () => {
    const key = $("llmApiKey").value.trim();
    if (key) {
      state.llmConfig = {
        endpoint: $("llmEndpoint").value.trim(),
        model: $("llmModel").value.trim(),
        api_key: key,
      };
      $("modeIndicatorDot").className = "dot-llm";
      $("modeIndicatorText").textContent = `LLM (${state.llmConfig.model})`;
    } else {
      state.llmConfig = null;
      $("modeIndicatorDot").className = "dot-local";
      $("modeIndicatorText").textContent = "Local Parser";
    }
    $("settingsModal").classList.add("hidden");
  });

  $("btnClearLlm").addEventListener("click", () => {
    $("llmApiKey").value = "";
    state.llmConfig = null;
    $("modeIndicatorDot").className = "dot-local";
    $("modeIndicatorText").textContent = "Local Parser";
    $("settingsModal").classList.add("hidden");
  });

  $("btnDoUpload").addEventListener("click", handleUpload);
}

async function handleUpload() {
  const name = $("uploadDatasetName").value.trim() || "Custom Dataset";
  const files = $("uploadFileInput").files;
  if (!files.length) {
    $("uploadStatus").textContent = "Select at least one .csv or .db file.";
    return;
  }
  $("uploadStatus").textContent = "Uploading and indexing schema...";
  const encoded = [];
  for (const f of files) {
    const dataUrl = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(f);
    });
    encoded.push({ filename: f.name, content_base64: String(dataUrl).split(",")[1] || "" });
  }
  try {
    const res = await api("/api/upload", {
      method: "POST",
      body: JSON.stringify({ dataset_name: name, files: encoded }),
    });
    $("uploadModal").classList.add("hidden");
    $("uploadStatus").textContent = "";
    await loadDatabases(res.db_id);
  } catch (err) {
    $("uploadStatus").textContent = `Upload failed: ${err.message}`;
  }
}

function renderClarification(clarification) {
  const box = $("clarificationBox");
  if (!clarification || !clarification.options?.length) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = `
    <div><strong>Clarify:</strong> ${escapeHtml(clarification.question)}</div>
    <div class="clarification-options"></div>
  `;
  const wrap = box.querySelector(".clarification-options");
  for (const opt of clarification.options) {
    const btn = document.createElement("button");
    btn.className = "chip";
    btn.textContent = opt;
    btn.addEventListener("click", () => {
      $("nlInput").value = opt;
      syncPromptClearBtn();
      box.classList.add("hidden");
      runNLQuery();
    });
    wrap.appendChild(btn);
  }
}

let activeRecognition = null;
function toggleVoiceInput() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const btn = $("btnVoiceInput");
  if (!SR) {
    showError("Voice input isn't supported in this browser. Try Chrome or Edge.");
    return;
  }
  if (activeRecognition) {
    activeRecognition.stop();
    activeRecognition = null;
    btn.classList.remove("voice-active");
    return;
  }
  const rec = new SR();
  rec.lang = "en-US";
  rec.interimResults = false;
  rec.maxAlternatives = 1;
  activeRecognition = rec;
  btn.classList.add("voice-active");
  rec.onresult = (event) => {
    const text = event.results?.[0]?.[0]?.transcript || "";
    if (text) {
      $("nlInput").value = text;
      syncPromptClearBtn();
    }
  };
  rec.onerror = () => {
    btn.classList.remove("voice-active");
    activeRecognition = null;
  };
  rec.onend = () => {
    btn.classList.remove("voice-active");
    activeRecognition = null;
  };
  rec.start();
}

async function saveBookmark() {
  const title = $("bookmarkTitle").value.trim();
  const tag = $("bookmarkTag").value.trim();
  const sql = $("sqlEditor").value.trim();
  if (!title || !sql) {
    $("bookmarkStatus").textContent = "Enter a title and ensure SQL is not empty.";
    return;
  }
  try {
    await api("/api/bookmarks", {
      method: "POST",
      body: JSON.stringify({
        title,
        tag,
        sql_query: sql,
        db_id: state.dbId,
        question: state.lastPrompt || "",
      }),
    });
    $("bookmarkModal").classList.add("hidden");
    loadBookmarks();
  } catch (err) {
    $("bookmarkStatus").textContent = `Could not save: ${err.message}`;
  }
}

async function loadBookmarks() {
  const q = $("bookmarkSearchInput").value.trim();
  const data = await api(`/api/bookmarks?search=${encodeURIComponent(q)}`);
  const items = data.bookmarks || [];
  $("bookmarksCountBadge").textContent = items.length;
  const list = $("bookmarksList");
  if (!items.length) {
    list.innerHTML = `<div class="empty-state">No saved queries yet. Click <strong>Save Query</strong> in the SQL Editor to bookmark one.</div>`;
    return;
  }
  list.innerHTML = "";
  for (const bm of items) {
    const div = document.createElement("div");
    div.className = "history-item";
    div.innerHTML = `
      <div style="flex:1;min-width:220px">
        <div class="title-group">
          <strong>${escapeHtml(bm.title)}</strong>
          ${bm.tag ? `<span class="badge">${escapeHtml(bm.tag)}</span>` : ""}
        </div>
        <div class="small muted">${escapeHtml(bm.db_name)} \u2022 ${escapeHtml(bm.created_at)}</div>
        <div class="history-sql">${escapeHtml(bm.sql_query)}</div>
      </div>
      <div class="action-group">
        <button class="btn btn-sm btn-default bm-open">Open</button>
        <button class="btn btn-sm btn-primary bm-run">Run</button>
        <button class="btn btn-sm btn-default bm-del">Delete</button>
      </div>
    `;
    div.querySelector(".bm-open").addEventListener("click", async () => {
      if (bm.db_id !== state.dbId) {
        state.dbId = bm.db_id;
        $("dbSelect").value = bm.db_id;
        await loadSchema(bm.db_id);
      }
      $("nlInput").value = bm.question || "";
      syncPromptClearBtn();
      $("sqlEditor").value = bm.sql_query;
      syncEditorHighlight();
      switchView("viewWorkspace");
    });
    div.querySelector(".bm-run").addEventListener("click", async () => {
      if (bm.db_id !== state.dbId) {
        state.dbId = bm.db_id;
        $("dbSelect").value = bm.db_id;
        await loadSchema(bm.db_id);
      }
      $("sqlEditor").value = bm.sql_query;
      syncEditorHighlight();
      switchView("viewWorkspace");
      await runCustomSql();
    });
    div.querySelector(".bm-del").addEventListener("click", async () => {
      await api(`/api/bookmarks/${bm.id}`, { method: "DELETE" });
      loadBookmarks();
    });
    list.appendChild(div);
  }
}

async function openConnectDbModal() {
  $("connectDbStatus").textContent = "";
  $("connectDbModal").classList.remove("hidden");
  try {
    const drivers = await api("/api/drivers");
    $("driverStatusBox").innerHTML = `Drivers: SQLite <strong>OK</strong> &bull; PostgreSQL <strong>${drivers.postgresql ? "OK" : "pip install psycopg[binary]"}</strong> &bull; MySQL <strong>${drivers.mysql ? "OK" : "pip install pymysql"}</strong>`;
  } catch {
    $("driverStatusBox").textContent = "";
  }
}

async function testExternalDb() {
  $("connectDbStatus").textContent = "Testing connection...";
  try {
    const res = await api("/api/connect-db", {
      method: "POST",
      body: JSON.stringify({
        db_type: $("extDbType").value,
        name: $("extDbName").value.trim() || "External DB",
        host: $("extDbHost").value.trim(),
        port: Number($("extDbPort").value) || 5432,
        database: $("extDbDatabase").value.trim(),
        user: $("extDbUser").value.trim(),
        password: $("extDbPassword").value,
      }),
    });
    $("connectDbStatus").textContent = `Connected! Found ${res.tables.length} table(s): ${res.tables.slice(0, 6).join(", ")}`;
  } catch (err) {
    $("connectDbStatus").textContent = err.message;
  }
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

init();
