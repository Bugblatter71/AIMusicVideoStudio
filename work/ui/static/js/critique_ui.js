// Studio UI Critique Panel, Tab Badge & Done-Queue Status Pills
(function () {
  "use strict";

  const _cache = {}; // { slug: { [sid]: payload } }
  const _inFlight = {};
  const _issues = {}; // { slug: { [sid]: [{sev, code, t0, chunk, msg, p_yes}, ...] } }

  function _slug() {
    return window.state?.currentSlug || window.state?.projectSlug || "";
  }

  function _esc(v) {
    return typeof window.escapeHtml === "function"
      ? window.escapeHtml(String(v ?? ""))
      : String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function _getBucket(slug) {
    if (!slug) return {};
    if (!_cache[slug]) _cache[slug] = {};
    return _cache[slug];
  }

  function _getIssues(slug) {
    if (!slug) return {};
    if (!_issues[slug]) _issues[slug] = {};
    return _issues[slug];
  }

  function _syncIssuesFromData(slug, sid, data) {
    if (!slug || !sid || !data?.critique) return;
    const brief = [];
    for (const i of data.critique?.tier0?.issues || []) {
      if (i && (i.sev === "high" || i.sev === "med")) brief.push({ sev: i.sev, code: i.code, t0: i.t0, chunk: i.chunk, msg: i.msg });
    }
    for (const c of data.critique?.tier1?.checks || []) {
      if (c && c.passed === false) brief.push({ sev: (c.confidence ?? 1) >= 0.7 ? "high" : "med", code: "vlm", msg: c.q, p_yes: c.p_yes });
    }
    const b = _getIssues(slug);
    if (brief.length) b[sid] = brief.slice(0, 4);
    else delete b[sid];
  }

  function _ensureCritiqueTabDom() {
    const bar = document.getElementById("inspectorTabsBar");
    const form = document.getElementById("inspectorForm");
    if (!bar || !form) return false;
    if (!bar.querySelector('.insp-tab-btn[data-insp-tab="critique"]')) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "insp-tab-btn";
      btn.dataset.inspTab = "critique";
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", "false");
      btn.setAttribute("aria-controls", "inspTabCritique");
      btn.innerHTML = '<span class="insp-tab-label">🔍 Critique</span><span id="inspTabBadgeCritique" class="insp-tab-badge"></span>';
      bar.appendChild(btn);
    }
    if (!document.getElementById("inspTabCritique")) {
      const panel = document.createElement("div");
      panel.className = "insp-tab-panel";
      panel.id = "inspTabCritique";
      panel.dataset.inspPanel = "critique";
      panel.setAttribute("role", "tabpanel");
      panel.innerHTML = '<div id="critiquePanelHost"></div>';
      form.appendChild(panel);
    }
    return true;
  }

  function _badgeTextAndTone(summary) {
    if (!summary || !summary.state || summary.state === "none") return ["", ""];
    if (summary.state === "bad") return [`🚩${summary.high || 1}`, "is-warn"];
    if (summary.state === "warn") return [`⚠${summary.med || 1}`, "is-warn"];
    return [summary.vlm ? "OK·VLM" : "OK", "is-ok"];
  }

  function refreshCritiqueTabBadge(sc) {
    _ensureCritiqueTabDom();
    const el = document.getElementById("inspTabBadgeCritique");
    if (!el) return;
    el.className = "insp-tab-badge";
    const slug = _slug();
    const sid = String(sc?.id || "").toUpperCase();
    const entry = sid ? _getBucket(slug)[sid] : null;
    const [txt, tone] = _badgeTextAndTone(entry?.summary);
    if (!txt) { el.textContent = ""; return; }
    el.textContent = txt;
    el.classList.add("visible");
    if (tone) el.classList.add(tone);
  }

  function renderCritiqueBadge(item) {
    if (!item || item.status !== "completed") return "";
    const slug = _slug();
    const sid = String(item.scene_id || "").toUpperCase();
    const bucketSumm = (item.stage !== "anchor" && sid) ? _getBucket(slug)[sid]?.summary : null;
    const itemTid = String(item.take_id || "");
    const cacheTid = String(bucketSumm?.take_key || "").split(":")[0];
    const cacheOk = bucketSumm && (!itemTid || !cacheTid.startsWith("take_") || itemTid === cacheTid);
    const s = item.critique || (cacheOk ? bucketSumm : null);
    if (!s || !s.state || s.state === "none") return "";
    if (s.state === "bad") return `<span class="critique-q-pill is-bad" title="${_esc(`${s.high || 0} high, ${s.med || 0} med issue(s)`)}" >🚩 ${s.high || 1}</span>`;
    if (s.state === "warn") return `<span class="critique-q-pill is-warn" title="${_esc(`${s.med || 0} warning(s)`)}" >⚠ ${s.med || 1}</span>`;
    return `<span class="critique-q-pill is-ok" title="${s.vlm ? "Tier 0 CPU + Tier 1 VLM passed" : "Tier 0 CPU checks passed"}">🔍 OK${s.vlm ? "·VLM" : ""}</span>`;
  }

  function _seekClipTo(sec) {
    const vid = document.getElementById("clipVideoPlayer");
    if (!vid) return;
    try {
      window.setInspectorSubtab?.("takes");
      vid.currentTime = Math.max(0, Number(sec) || 0);
      vid.pause?.();
    } catch (_) {}
  }

  async function fetchSceneCritique(slug, sid, opts = {}) {
    const key = `${slug}:${sid}:${opts.compute === false ? "0" : "1"}`;
    if (_inFlight[key] && !opts.force) return _inFlight[key];
    const qs = [];
    if (opts.force) qs.push("force=1");
    if (opts.compute === false) qs.push("compute=0");
    const url = `/api/project/${encodeURIComponent(slug)}/critique/${encodeURIComponent(sid)}${qs.length ? "?" + qs.join("&") : ""}`;
    const p = fetch(url)
      .then((r) => r.json())
      .then((data) => {
        if (data?.success) {
          _getBucket(slug)[sid] = data;
          _syncIssuesFromData(slug, sid, data);
        }
        return data;
      })
      .finally(() => { delete _inFlight[key]; });
    _inFlight[key] = p;
    return p;
  }

  async function runCritiqueAction(sid, { force = true, runVlm = false } = {}) {
    const slug = _slug();
    if (!slug || !sid) return;
    const host = document.getElementById("critiquePanelHost");
    const vlmBtn = document.getElementById("btnCritiqueRunVlm");
    const cpuBtn = document.getElementById("btnCritiqueRunCpu");
    if (cpuBtn) cpuBtn.disabled = true;
    if (vlmBtn) vlmBtn.disabled = true;
    try {
      const res = await fetch(`/api/project/${encodeURIComponent(slug)}/critique/run`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scene_id: sid, force, run_vlm: runVlm }),
      });
      const data = await res.json();
      if (!res.ok) {
        window.showToast?.(`⚠️ ${data?.error || "Critique request failed"}`, 5000);
        return;
      }
      if (data?.critique || data?.summary) {
        _getBucket(slug)[sid] = { ...(_getBucket(slug)[sid] || {}), ...data };
        _syncIssuesFromData(slug, sid, _getBucket(slug)[sid]);
      }
      if (runVlm && data?.vlm_started) {
        const curB = _getBucket(slug)[sid] || (_getBucket(slug)[sid] = {});
        curB.vlm_status = "running";
        curB.vlm_running = true;
        if (window.state && Array.isArray(window.state.vlmQueue)) {
          window.state.vlmQueue = window.state.vlmQueue.map((x) => String(x.scene_id || "").toUpperCase() === sid ? { ...x, status: "rendering", reason: "RUNNING LOCAL VLM CHECKLIST (GPU IDLE)" } : x);
        }
        window.showToast?.(`🤖 Running local Qwen3-VL check on ${sid} (GPU idle)...`, 4000);
      } else {
        window.showToast?.(`🔍 Critique updated for ${sid}`);
      }
      const cur = window.state?.projectData?.scenes?.[window.state?.selectedSceneIdx];
      if (cur && String(cur.id).toUpperCase() === sid) {
        renderCritiquePanel(cur);
        refreshCritiqueTabBadge(cur);
      }
      if (host || runVlm) window.renderQueueUI?.();
      window.renderSceneList?.();
    } catch (e) {
      window.showToast?.(`❌ Critique error: ${e.message || e}`, 5000);
    } finally {
      if (cpuBtn) cpuBtn.disabled = false;
      if (vlmBtn) vlmBtn.disabled = false;
    }
  }

  async function queueCritiqueAction(sid) {
    const slug = _slug();
    if (!slug || !sid) return;
    const vlmBtn = document.getElementById("btnCritiqueRunVlm");
    if (vlmBtn) vlmBtn.disabled = true;
    try {
      const res = await fetch(`/api/project/${encodeURIComponent(slug)}/critique/queue`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scene_id: sid }),
      });
      const data = await res.json();
      if (!res.ok) {
        window.showToast?.(`⚠️ ${data?.error || "Failed to queue visual check"}`, 5000);
        return;
      }
      if (data?.critique || data?.summary) {
        _getBucket(slug)[sid] = { ...(_getBucket(slug)[sid] || {}), ...data };
        _syncIssuesFromData(slug, sid, _getBucket(slug)[sid]);
      }
      if (window.state && Array.isArray(data?.vlm_queue)) window.state.vlmQueue = data.vlm_queue;
      window.showToast?.(data?.vlm_status === "no_checks" ? `🤖 No VLM checks needed for ${sid}` : `🕒 Queued visual check for ${sid}`);
      const cur = window.state?.projectData?.scenes?.[window.state?.selectedSceneIdx];
      if (cur && String(cur.id).toUpperCase() === sid) {
        renderCritiquePanel(cur);
        refreshCritiqueTabBadge(cur);
      }
      window.renderQueueUI?.();
      window.renderSceneList?.();
    } catch (e) {
      window.showToast?.(`❌ Queue critique error: ${e.message || e}`, 5000);
    } finally {
      const cur = window.state?.projectData?.scenes?.[window.state?.selectedSceneIdx];
      if (cur && String(cur.id).toUpperCase() === sid) renderCritiquePanel(cur);
      else if (vlmBtn) vlmBtn.disabled = false;
    }
  }

  function renderCritiquePanel(sc) {
    _ensureCritiqueTabDom();
    const host = document.getElementById("critiquePanelHost");
    if (!host) return;
    if (!sc) { host.innerHTML = ""; return; }
    const slug = _slug();
    const sid = String(sc.id || "").toUpperCase();
    const data = _getBucket(slug)[sid];
    if (!data) {
      host.innerHTML = `<div class="critique-card"><div class="critique-hdr"><strong>🔍 Render Critique — ${_esc(sid)}</strong><button type="button" class="btn btn-sm" id="btnCritiqueRunCpu">🔍 Analyze Clip</button></div><div style="font-size:12px;color:#94a3b8;">Click <strong>Analyze Clip</strong> (or open this tab after rendering) to inspect timing, hard cuts, motion freezes, lip-sync, and visual continuity without spending chat tokens.</div></div>`;
      document.getElementById("btnCritiqueRunCpu")?.addEventListener("click", () => runCritiqueAction(sid, { force: true }));
      return;
    }

    const s = data.summary || { state: "none" };
    const cr = data.critique;
    const t0 = cr?.tier0 || {};
    const m = t0.metrics || {};
    const issues = t0.issues || [];
    const t1Checks = cr?.tier1?.checks || [];
    const gpuBusy = Boolean(data.gpu_busy || window.state?.isEngineRunning);
    const vlmAvail = data.vlm_available !== false;
    const tonePill = s.state === "bad" ? `<span class="critique-q-pill is-bad">🚩 ${s.high || 1} HIGH</span>`
      : s.state === "warn" ? `<span class="critique-q-pill is-warn">⚠ ${s.med || 1} WARN</span>`
      : s.state === "ok" ? `<span class="critique-q-pill is-ok">✅ CLEAN</span>`
      : `<span class="critique-q-pill">No Clip</span>`;

    const chips = [];
    if (m.frames !== undefined) chips.push(`${m.frames}f${m.expected_frames ? ` / ${m.expected_frames}f exp` : ""}`);
    if (m.lipsync_r !== undefined) chips.push(`lip r=${m.lipsync_r} (${m.lipsync_lag_ms >= 0 ? "+" : ""}${m.lipsync_lag_ms}ms)`);
    if (m.chroma_max !== undefined) chips.push(`chroma=${m.chroma_max}`);
    if (m.grain !== undefined) chips.push(`grain=${m.grain}`);
    if (cr?.tier1?.model) chips.push(`VLM=${cr.tier1.model}`);

    const issueHtml = issues.length ? issues.map((i, idx) => {
      const tsBtn = i.t0 !== undefined ? `<button type="button" class="critique-ts-btn" data-seek="${Number(i.t0)}">@${Number(i.t0).toFixed(2)}s</button>` : "";
      return `<div class="critique-issue sev-${_esc(i.sev)}"><strong>${_esc(i.sev.toUpperCase())}: ${_esc(i.code)}</strong>${tsBtn}${i.chunk ? ` <code>${_esc(i.chunk)}</code>` : ""} — ${_esc(i.msg)}${i.hint ? `<div style="margin-top:3px;color:#cbd5e1;">💡 ${_esc(i.hint)}</div>` : ""}</div>`;
    }).join("") : (cr ? '<div style="font-size:12px;color:#6ee7b7;">✅ Tier 0 CPU checks found no frame drift, hard cuts, freezes, or look discipline errors.</div>' : "");

    const vlmHtml = t1Checks.length ? `<div style="display:flex;flex-direction:column;gap:5px;">
      <div style="font-size:11px;font-weight:700;color:#c4b5fd;text-transform:uppercase;">🤖 Local VLM Visual Checklist (${_esc(cr?.tier1?.model || "Qwen3-VL")})</div>
      ${t1Checks.map((c) => `<div class="critique-issue ${c.passed ? "sev-low" : "sev-high"}">${c.passed ? "✅ PASS" : "❌ FAIL"} — ${_esc(c.q)} <span style="color:#94a3b8;font-family:monospace;">(got ${_esc(c.answer)}, p_yes=${_esc(c.p_yes)}, expect ${_esc(c.expect)})</span></div>`).join("")}
    </div>` : "";

    const sheetHtml = data.sheet_url ? `<div class="critique-sheet-wrap"><div style="font-size:11px;color:#94a3b8;margin-bottom:4px;">Flagged Timestamp Frames (click image to open full size)</div><img src="${_esc(data.sheet_url)}" alt="Flagged frames sheet" id="critiqueFlagSheetImg"></div>` : "";
    const vs = data.vlm_status || (cr?.tier1 ? "done" : (s.vlm_pending ? "queued" : "none"));
    const vlmQueuedOrRunning = vs === "queued" || vs === "running";
    const vlmDisabled = !cr || !vlmAvail || vlmQueuedOrRunning;
    const vlmBtnText = vs === "running" ? "⏳ VLM Running..." : (vs === "queued" ? "🕒 VLM Queued" : "🤖 Queue Visual Check");
    const vlmTitle = !vlmAvail ? "Wan2GP venv / Qwen3-VL checkpoints not found"
      : (vs === "running" ? "Local VLM check is currently running"
      : (vs === "queued" ? "Already queued in VLM Queue (runs when GPU is idle, or click ▶ Run in Queue)"
      : "Queue local Qwen3-VL visual check (runs when GPU is idle, or via ▶ Run in Queue)"));

    const fmtTime = (ts) => (ts ? new Date(Number(ts) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "");
    const checkedClip = data.checked_clip || cr?.clip || "";
    const activeClip = data.active_clip || "";
    const hasDetail = Object.prototype.hasOwnProperty.call(data, "critique");
    let provHtml = "";
    if (hasDetail && cr) {
      const cpuPill = data.is_current
        ? `<span class="critique-prov-ok">✅ CPU verified on latest render</span> <code>${_esc(checkedClip)}</code>${data.checked_at ? ` · ${fmtTime(data.checked_at)}` : ""}`
        : `<span class="critique-prov-stale">⚠️ Stale CPU check</span> (checked <code>${_esc(checkedClip || "older take")}</code>, active render is <code>${_esc(activeClip || "updated")}</code>)`;
      const vlmPill = vs === "running" ? `<span class="critique-prov-run">⏳ VLM running on idle GPU...</span>`
        : vs === "done" ? `<span class="critique-prov-ok">🤖 VLM: Checked (${_esc(data.vlm_model || cr.tier1?.model || "Qwen3-VL")}${data.vlm_checked_at || cr.tier1?.checked_at ? ` · ${fmtTime(data.vlm_checked_at || cr.tier1?.checked_at)}` : ""})</span>`
        : vs === "queued" ? `<span class="critique-prov-wait">⏳ VLM queued (auto-runs when GPU is idle)</span>`
        : vs === "no_checks" ? `<span class="critique-prov-muted">🤖 VLM: no prompt checks</span>`
        : vs === "stale" ? `<span class="critique-prov-stale">⚠️ VLM stale</span>`
        : `<span class="critique-prov-muted">🤖 VLM unavailable</span>`;
      provHtml = `<div class="critique-prov" id="critiqueProvenanceBar">${cpuPill} <span style="opacity:.4">|</span> ${vlmPill}</div>`;
    }

    const rawHtml = data.report ? `<pre class="critique-raw" id="critiqueReportPre">${_esc(data.report)}</pre>` : (!hasDetail ? `<div style="font-size:12px;color:#94a3b8;">⏳ Loading critique details...</div>` : "");
    host.innerHTML = `<div class="critique-card">
      <div class="critique-hdr">
        <div style="display:flex;align-items:center;gap:8px;"><strong>🔍 Critique — ${_esc(sid)}</strong>${tonePill}</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button type="button" class="btn" id="btnCritiqueRunCpu" style="padding:3px 9px;font-size:11px;">🔄 Re-run CPU</button>
          <button type="button" class="btn" id="btnCritiqueRunVlm" style="padding:3px 9px;font-size:11px;" ${vlmDisabled ? "disabled" : ""} title="${_esc(vlmTitle)}">${vlmBtnText}</button>
          <button type="button" class="btn" id="btnCritiqueCopyReport" style="padding:3px 9px;font-size:11px;">📋 Copy Report</button>
        </div>
      </div>
      ${provHtml}
      ${chips.length ? `<div class="critique-metrics">${chips.map((c) => `<span class="critique-chip">${_esc(c)}</span>`).join("")}</div>` : ""}
      ${issueHtml}
      ${vlmHtml}
      ${sheetHtml}
      ${rawHtml}
    </div>`;

    document.getElementById("btnCritiqueRunCpu")?.addEventListener("click", () => runCritiqueAction(sid, { force: true }));
    document.getElementById("btnCritiqueRunVlm")?.addEventListener("click", () => queueCritiqueAction(sid));
    document.getElementById("btnCritiqueCopyReport")?.addEventListener("click", () => {
      navigator.clipboard?.writeText(data.report || "");
      window.showToast?.("📋 Compact critique report copied");
    });
    document.getElementById("critiqueFlagSheetImg")?.addEventListener("click", () => { if (data.sheet_url) window.open(data.sheet_url, "_blank"); });
    host.querySelectorAll(".critique-ts-btn[data-seek]").forEach((b) => {
      b.addEventListener("click", () => _seekClipTo(b.dataset.seek));
    });
  }

  async function refreshCritiquePanel(sc, { fetchIfMissing = false, force = false } = {}) {
    if (!sc) return;
    const slug = _slug();
    const sid = String(sc.id || "").toUpperCase();
    if (!slug || !sid) return;
    const existing = _getBucket(slug)[sid];
    const hasLoaded = Boolean(existing && Object.prototype.hasOwnProperty.call(existing, "critique"));
    const needsCompute = !hasLoaded || (!existing.critique && Boolean(existing.active_clip)) || (existing.critique && !existing.is_current);
    const tabActive = window.getActiveInspectorSubtab?.() === "critique";
    if (force || (needsCompute && (fetchIfMissing || tabActive))) {
      await fetchSceneCritique(slug, sid, { force, compute: true });
    } else if (!hasLoaded) {
      fetchSceneCritique(slug, sid, { compute: false }).then(() => {
        refreshCritiqueTabBadge(sc);
        if (window.getActiveInspectorSubtab?.() === "critique") renderCritiquePanel(sc);
      });
    }
    refreshCritiqueTabBadge(sc);
    if (tabActive || _getBucket(slug)[sid]) {
      renderCritiquePanel(sc);
    }
  }

  function _jumpToSceneCritique(idx, seekSec = null) {
    const scenes = window.state?.projectData?.scenes || [];
    const sc = scenes[idx];
    if (!sc) return;
    if (window.state && !window.state.scenesTabSplitMode) {
      window.state.scenesTabSplitMode = true;
      document.getElementById("appMain")?.classList.remove("layout-scenes-wide");
      const splitBtn = Array.from(document.querySelectorAll("#tab-scenes button")).find((b) => /Split w\/ Inspector|Full Width/.test(b.textContent || ""));
      if (splitBtn) splitBtn.textContent = "⤢ Full Width";
    }
    if (window.focusSceneInTimeline) window.focusSceneInTimeline(idx);
    else window.selectScene?.(idx);
    document.querySelectorAll("#tab-scenes .scene-card").forEach((c) => {
      c.classList.toggle("is-selected", parseInt(c.dataset.sceneIdx, 10) === idx);
    });
    window.setInspectorSubtab?.("critique");
    refreshCritiquePanel(sc, { fetchIfMissing: true });
    if (seekSec != null && !Number.isNaN(Number(seekSec))) {
      const vid = document.getElementById("clipVideoPlayer");
      try { if (vid) { vid.currentTime = Math.max(0, Number(seekSec)); vid.pause?.(); } } catch (_) {}
    }
  }

  function _classifySceneCritique(sc) {
    const sid = String(sc?.id || "").toUpperCase();
    const s = sid ? _getBucket(_slug())[sid]?.summary : null;
    if (!s || !s.state || s.state === "none") return { kind: "none", summary: null };
    if (s.state === "bad" || s.state === "warn" || s.stale) return { kind: "attention", summary: s };
    return { kind: "ok", summary: s };
  }

  function renderSceneTabCritiquePill(sc, idx, qMeta) {
    const { summary: s } = _classifySceneCritique(sc);
    if (!s) {
      if (!qMeta?.clipKey) return "";
      return `<button type="button" class="scene-badge-pill critique-st-pill is-none" data-critique-jump="${idx}" title="No critique cached yet — click to inspect or run check">🔍 Unchecked</button>`;
    }
    let cls = "is-ok", txt = "✅ CPU OK";
    if (s.state === "bad") { cls = "is-bad"; txt = `🚩 ${s.high || 1} High${s.med ? ` · ${s.med} Warn` : ""}${s.stale ? " · Stale" : ""}`; }
    else if (s.state === "warn") { cls = "is-warn"; txt = `⚠ ${s.med || 1} Warn${s.stale ? " · Stale" : ""}`; }
    else if (s.stale) { cls = "is-stale"; txt = "⏳ Stale Check"; }
    else if (s.vlm) { cls = "is-ok"; txt = "✅ OK · VLM"; }
    else if (s.vlm_pending) { cls = "is-pending"; txt = "✅ CPU OK · 🤖 VLM Queued"; }
    const tip = `${s.clip || sc.id || ""}${s.vlm_model ? ` · ${s.vlm_model}` : ""} — Click to open Critique tab`;
    return `<button type="button" class="scene-badge-pill critique-st-pill ${cls}" data-critique-jump="${idx}" title="${_esc(tip)}">${_esc(txt)}</button>`;
  }

  function appendSceneTabCritiqueInfo(cardEl, sc, idx) {
    if (!cardEl || !sc) return;
    const slug = _slug();
    const sid = String(sc.id || "").toUpperCase();
    const issues = _getIssues(slug)[sid];
    const summary = _getBucket(slug)[sid]?.summary;
    const titleRow = cardEl.querySelector(".scene-card-title-row");
    if (titleRow && ((issues && issues.length) || summary?.stale)) {
      const strip = document.createElement("div");
      strip.className = `critique-scene-issues ${summary?.state === "bad" ? "is-bad" : (summary?.stale && !(issues && issues.length) ? "is-stale" : "is-warn")}`;
      const chips = (issues || []).slice(0, 3).map((it) => {
        const icon = it.sev === "high" ? "🚩" : "⚠";
        const tag = it.code === "vlm" ? "VLM" : String(it.code || "issue");
        const ts = it.t0 != null ? ` @${Number(it.t0).toFixed(1)}s` : "";
        const msg = String(it.msg || "").slice(0, 78);
        return `<span class="critique-issue-chip ${it.sev === "high" ? "is-high" : "is-med"}" title="${_esc(it.msg || tag)}">${icon} ${_esc(tag)}${_esc(ts)}${msg ? `: ${_esc(msg)}` : ""}</span>`;
      }).join("");
      const staleNote = summary?.stale ? `<span class="critique-issue-chip is-med">⏳ Active clip changed since last critique</span>` : "";
      strip.innerHTML = `<div class="critique-issue-chips">${chips}${staleNote}</div><button type="button" class="critique-jump-btn" data-critique-jump="${idx}">🔍 Inspect Critique</button>`;
      titleRow.insertAdjacentElement("afterend", strip);
    }
    cardEl.querySelectorAll("[data-critique-jump]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        _jumpToSceneCritique(idx);
      });
    });
  }

  function appendSceneTabCritiqueFilters(groupEl, scenes, activeFilter, setFilterFn, elFn) {
    if (!groupEl || typeof elFn !== "function") return;
    let attn = 0, clean = 0;
    (scenes || []).forEach((sc) => {
      const k = _classifySceneCritique(sc).kind;
      if (k === "attention") attn++;
      else if (k === "ok") clean++;
    });
    [["critique_attention", `🚩 Needs Attention (${attn})`], ["critique_ok", `✅ Checked (${clean})`]].forEach(([k, lbl]) => {
      groupEl.appendChild(elFn("button", {
        type: "button",
        className: `scenes-filter-pill${activeFilter === k ? " active" : ""}`,
        dataset: { filterKey: k },
        textContent: lbl,
        onclick: () => setFilterFn(k),
      }));
    });
  }

  function filterSceneTabByCritique(sc, filterKey) {
    if (filterKey === "critique_attention") return _classifySceneCritique(sc).kind === "attention";
    if (filterKey === "critique_ok") return _classifySceneCritique(sc).kind === "ok";
    return true;
  }

  function getCritiqueQueueCounts() {
    const items = Array.isArray(window.state?.vlmQueue) ? window.state.vlmQueue : [];
    const rendering = items.filter((t) => t.status === "rendering").length;
    return { rendering, pending: items.length - rendering, total: items.length };
  }

  function mergeCritiqueRowsForDisplay(filteredDiffRows, filter) {
    const vlmItems = Array.isArray(window.state?.vlmQueue) ? window.state.vlmQueue : [];
    if (!vlmItems.length || (filter !== "queued" && filter !== "all")) return filteredDiffRows;
    const vlmRun = vlmItems.filter((x) => x.status === "rendering");
    const vlmWait = vlmItems.filter((x) => x.status !== "rendering");
    const ren = [], mid = [], tail = [];
    (filteredDiffRows || []).forEach((r) => {
      if (r.status === "rendering") ren.push(r);
      else if (r.status === "queued" || r.status === "failed") mid.push(r);
      else tail.push(r);
    });
    return ren.concat(vlmRun, mid, vlmWait, tail);
  }

  function renderCritiqueEngineCell(t) {
    const gpuBusy = (window.state?.renderQueue || []).some((x) => x.status === "rendering" && x.backend !== "fal" && x.backend !== "minimax");
    const note = t?.status === "rendering" ? "VLM Running" : (gpuBusy ? "After GPU Idle" : "VLM · Idle GPU");
    return `<td style="padding: 6px 8px; width: 118px; white-space: nowrap;"><span style="color:#a78bfa;font-size:10px;background:rgba(168,85,247,0.14);border:1px solid rgba(168,85,247,0.32);padding:2px 6px;border-radius:4px;" title="Local Tier 1 VLM QA runs only when GPU is idle (never delays diffusion)">🤖 ${note}</span></td>`;
  }

  function renderCritiqueQueueActions(t) {
    if (t?.status === "rendering") return `<span style="color:#38bdf8;font-size:10px;font-weight:600;">⏳ Running</span>`;
    const sid = _esc(t?.scene_id || "");
    return `<div style="display:flex;justify-content:center;align-items:center;gap:4px;">` +
      `<button type="button" class="btn-vlm-run" data-sid="${sid}" title="Run local Qwen3-VL check now (if GPU idle)" style="padding:2px 6px;font-size:10px;cursor:pointer;background:rgba(139,92,246,0.18);border:1px solid rgba(139,92,246,0.45);border-radius:3px;color:#ddd6fe;">▶ Run</button>` +
      `<button type="button" class="btn-vlm-skip" data-sid="${sid}" title="Dismiss pending VLM check from queue" style="padding:2px 6px;font-size:10px;cursor:pointer;background:rgba(255,255,255,0.06);border:1px solid var(--border);border-radius:3px;color:var(--text-muted);">✕</button></div>`;
  }

  function handleCritiqueSSE(text) {
    const slug = _slug();
    if (text.includes("[CRITIQUE_VLM_START]")) {
      const i0 = text.indexOf("{");
      if (i0 !== -1) {
        try {
          const msg = JSON.parse(text.slice(i0));
          const b = _getBucket(msg.slug || slug);
          const sids = (msg.scene_ids || []).map((s) => String(s).toUpperCase());
          sids.forEach((s) => { if (b[s]) b[s].vlm_status = "running"; });
          if (window.state && Array.isArray(window.state.vlmQueue)) {
            window.state.vlmQueue = window.state.vlmQueue.map((x) => sids.includes(String(x.scene_id || "").toUpperCase())
              ? { ...x, status: "rendering", reason: "RUNNING LOCAL VLM CHECKLIST (GPU IDLE)" } : x);
          }
          const cur = window.state?.projectData?.scenes?.[window.state?.selectedSceneIdx];
          if (cur && sids.includes(String(cur.id).toUpperCase())) renderCritiquePanel(cur);
          window.renderQueueUI?.();
          window.renderSceneList?.();
        } catch (_) {}
      }
      window.showToast?.("🤖 Running local VLM visual checklist (GPU idle)...");
      return true;
    }
    if (!text.includes("[CRITIQUE_UPDATED]")) return false;
    const idx = text.indexOf("{");
    if (idx !== -1) {
      try {
        const msg = JSON.parse(text.slice(idx));
        const mSlug = msg.slug || slug;
        if (msg.kind === "scene" && msg.scene_id && mSlug) {
          const sid = String(msg.scene_id).toUpperCase();
          if (window.state && Array.isArray(window.state.vlmQueue) && !msg.summary?.vlm_pending) {
            window.state.vlmQueue = window.state.vlmQueue.filter((x) => String(x.scene_id || "").toUpperCase() !== sid);
          }
          fetchSceneCritique(mSlug, sid, { compute: false }).then(() => {
            const cur = window.state?.projectData?.scenes?.[window.state?.selectedSceneIdx];
            if (cur && String(cur.id).toUpperCase() === sid) {
              refreshCritiqueTabBadge(cur);
              renderCritiquePanel(cur);
            }
            window.renderQueueUI?.();
            window.renderSceneList?.();
          });
          if (msg.summary?.state === "bad") window.showToast?.(`🚩 Critique flagged ${sid} (${msg.summary.high} high issue)`, 5000);
        } else if (msg.kind === "anchor" && mSlug) {
          loadProjectCritiqueSummary(mSlug);
        }
      } catch (_) {}
    }
    return true;
  }

  async function loadProjectCritiqueSummary(slug) {
    if (!slug) return;
    try {
      const r = await fetch(`/api/project/${encodeURIComponent(slug)}/critique`);
      const d = await r.json();
      if (!d?.success) return;
      const bucket = _getBucket(slug);
      Object.entries(d.scenes || {}).forEach(([sid, summ]) => {
        bucket[sid] = { ...(bucket[sid] || {}), success: true, slug, scene_id: sid, summary: summ, gpu_busy: d.gpu_busy, vlm_available: d.vlm_available };
      });
      _issues[slug] = d.issues || {};
      if (window.state && Array.isArray(d.vlm_queue)) window.state.vlmQueue = d.vlm_queue;
      const cur = window.state?.projectData?.scenes?.[window.state?.selectedSceneIdx];
      if (cur) {
        refreshCritiqueTabBadge(cur);
        if (window.getActiveInspectorSubtab?.() === "critique") refreshCritiquePanel(cur, { fetchIfMissing: true });
      }
      window.renderQueueUI?.();
      window.renderSceneList?.();
    } catch (_) {}
  }

  function _bindQueueVlmActions() {
    const tbody = document.getElementById("queueTableBody");
    if (!tbody || tbody.dataset.vlmCritiqueBound) return;
    tbody.dataset.vlmCritiqueBound = "1";
    tbody.addEventListener("click", async (e) => {
      const runBtn = e.target.closest?.(".btn-vlm-run");
      const skipBtn = e.target.closest?.(".btn-vlm-skip");
      if (!runBtn && !skipBtn) return;
      const slug = _slug();
      const sid = (runBtn || skipBtn)?.dataset?.sid;
      if (!slug || !sid) return;
      if (runBtn) {
        runBtn.disabled = true;
        try { await runCritiqueAction(sid, { force: true, runVlm: true }); }
        finally { if (runBtn.isConnected) runBtn.disabled = false; }
        return;
      }
      skipBtn.disabled = true;
      try {
        const res = await fetch(`/api/project/${encodeURIComponent(slug)}/critique/dismiss`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ scene_id: sid }),
        });
        const data = await res.json();
        if (res.ok && window.state) {
          if (Array.isArray(data.vlm_queue)) window.state.vlmQueue = data.vlm_queue;
          const b = _getBucket(slug)[sid];
          if (b?.summary) b.summary.vlm_pending = false;
          window.showToast?.(`Dismissed pending VLM check for ${sid}`);
          window.renderQueueUI?.();
          window.renderSceneList?.();
        }
      } catch (err) {
        window.showToast?.(`⚠️ Failed to dismiss VLM check: ${err.message || err}`, 4000);
        skipBtn.disabled = false;
      }
    });
  }

  function initCritiqueUI() {
    _ensureCritiqueTabDom();
    _bindQueueVlmActions();
    if (typeof window.selectScene === "function" && !window.selectScene.__critiqueWrapped) {
      const orig = window.selectScene;
      const wrapped = function (idx) {
        const r = orig.apply(this, arguments);
        const sc = window.state?.projectData?.scenes?.[window.state?.selectedSceneIdx ?? idx];
        if (sc) refreshCritiquePanel(sc, { fetchIfMissing: false });
        return r;
      };
      wrapped.__critiqueWrapped = true;
      window.selectScene = wrapped;
    }
    window.addEventListener?.("projectLoaded", (e) => {
      const s = e?.detail?.slug || _slug();
      if (s) loadProjectCritiqueSummary(s);
    });
    if (_slug()) loadProjectCritiqueSummary(_slug());
    window.initInspectorTabs?.();
  }

  window.renderCritiqueBadge = renderCritiqueBadge;
  window.refreshCritiqueTabBadge = refreshCritiqueTabBadge;
  window.refreshCritiquePanel = refreshCritiquePanel;
  window.handleCritiqueSSE = handleCritiqueSSE;
  window.initCritiqueUI = initCritiqueUI;
  window.getCritiqueQueueCounts = getCritiqueQueueCounts;
  window.mergeCritiqueRowsForDisplay = mergeCritiqueRowsForDisplay;
  window.renderCritiqueEngineCell = renderCritiqueEngineCell;
  window.renderCritiqueQueueActions = renderCritiqueQueueActions;
  window.appendSceneTabCritiqueFilters = appendSceneTabCritiqueFilters;
  window.filterSceneTabByCritique = filterSceneTabByCritique;
  window.renderSceneTabCritiquePill = renderSceneTabCritiquePill;
  window.appendSceneTabCritiqueInfo = appendSceneTabCritiqueInfo;

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initCritiqueUI);
    else initCritiqueUI();
  }
})();
