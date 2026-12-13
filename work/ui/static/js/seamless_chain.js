/**
 * Seamless Clip Chaining & Intra-Scene Sub-Chunks UI (H3 + LTX-2 + Wan 2.2)
 */
(function () {
  "use strict";

  let _collapsed = true;
  let _lastSid = "";
  let _chunkStatus = null;
  let _fetchSeq = 0;

  function _cleanChunkPhase(raw) {
    const s = String(raw || "").replace(/\s*\(\d+s\)\s*$/, "").trim();
    if (/^Saving File\b/i.test(s)) return "Saving File";
    return s.replace(/[A-Za-z]:\\[^\s]+/g, "").replace(/\/[^\s]+\/[^\s]+/g, "").trim() || "Rendering";
  }

  function _autoSizeChunkPromptTextareas(rootEl) {
    const scope = rootEl || document.getElementById("seamlessChainHost") || document;
    scope.querySelectorAll(".seamless-chunk-prompt").forEach((ta) => {
      ta.style.height = "auto";
      if (ta.scrollHeight > 0) ta.style.height = `${Math.max(52, ta.scrollHeight + 4)}px`;
    });
  }
  window.autoSizeChunkPromptTextareas = _autoSizeChunkPromptTextareas;
  window.addEventListener("resize", () => _autoSizeChunkPromptTextareas());

  function _findSceneQueueItem(sid) {
    const sidU = String(sid || "").toUpperCase();
    const list = (window.state?.renderQueue || []).filter((t) => String(t.scene_id || "").toUpperCase() === sidU && t.stage !== "anchor" && !t.pass);
    return list.find((t) => t.status === "rendering") || list[0] || null;
  }

  function _escape(s) {
    if (typeof window.escapeHtml === "function") return window.escapeHtml(s);
    return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function _defaultSeam() {
    return {
      overlap_frames: 0,
      color_match: true,
      color_match_strength: 1.0,
      color_match_decay: 0.0,
      texture_clamp: true,
      texture_clamp_strength: 0.85,
      micro_blend_frames: 0,
    };
  }

  function _ensureSeam(sc) {
    if (!sc.seam_settings || typeof sc.seam_settings !== "object") sc.seam_settings = _defaultSeam();
    else sc.seam_settings = Object.assign(_defaultSeam(), sc.seam_settings);
    return sc.seam_settings;
  }

  function _clientCompatCheck(sc) {
    const mode = String(sc?.mode || "solo").toLowerCase();
    if (["duet", "duet_method_b", "two_pass_gva", "gva_male_left_silent_right"].includes(mode)) {
      return { ok: false, reason: "Two-Pass Duet scenes cannot use video_source chaining (switch to Solo or Stereo Duet)." };
    }
    const vrId = String(sc?.renderer || window.state?.projectData?.models?.default_video_renderer || "1");
    const vr = window.state?.modelsCatalog?.video_renderers?.[vrId] || {};
    const mtype = String(vr.model_type || "").toLowerCase();
    const rmode = String(vr.ref_mode || "").toLowerCase();
    if (rmode === "ltx2_msr" || mtype.includes("msr")) {
      return { ok: false, reason: "LTX-2.5 MSR (#19) is single-window only and cannot continue from video_source tails." };
    }
    const bk = String(sc?.backend || window.state?.projectData?.models?.default_backend || "local").toLowerCase();
    if (bk === "fal" || bk === "minimax") {
      return { ok: false, reason: "Cloud backends do not support lossless video_source tail continuation; switch scene to Local GPU." };
    }
    return { ok: true, reason: "" };
  }

  async function _fetchChunkStatus(sc) {
    const slug = window.state?.currentSlug;
    if (!slug || !sc?.id) return;
    const reqSeq = ++_fetchSeq;
    const reqSid = sc.id;
    try {
      const resp = await fetch(`/api/project/${encodeURIComponent(slug)}/scene/${encodeURIComponent(reqSid)}/chunks`);
      if (!resp.ok || reqSeq !== _fetchSeq) return;
      const data = await resp.json();
      const curIdx = window.state?.selectedSceneIdx;
      const curSc = (curIdx !== null && curIdx !== undefined) ? window.state?.projectData?.scenes?.[curIdx] : sc;
      if (!curSc || curSc.id !== reqSid) return;
      _chunkStatus = data;
      const qMatch = _findSceneQueueItem(reqSid);
      if (qMatch && Array.isArray(data?.chunks) && Array.isArray(qMatch.chunks_progress)) {
        const byId = Object.fromEntries(data.chunks.map((c) => [String(c.id || "").toLowerCase(), c]));
        qMatch.chunks_progress.forEach((cp) => {
          const c = byId[String(cp.id || "").toLowerCase()];
          if (!c) return;
          if (c.rendered && !c.rendering) {
            cp.status = "rendered";
            if (c.frames) cp.frames = c.frames;
          } else if (c.rendering && cp.status !== "rendered") {
            cp.status = "rendering";
          } else if (qMatch.status !== "rendering" && !qMatch.active_chunk) {
            cp.status = "pending";
          }
        });
      }
      const host = document.getElementById("seamlessChainHost");
      if (host && document.activeElement?.matches?.(".seamless-chunk-prompt") && host.contains(document.activeElement)) {
        _applyChunkStatusesToDom(host, curSc, qMatch);
      } else {
        _renderIntoHost(curSc);
      }
    } catch (_) {}
  }

  function _dirty() {
    window.markProjectDirty?.(true);
    window.redrawTimeline?.();
  }

  async function _postAction(sc, action, bodyObj) {
    const slug = window.state?.currentSlug;
    if (!slug || !sc?.id) return null;
    if (window.state?.isDirty && typeof window.saveProjectData === "function") {
      const saved = await window.saveProjectData(false);
      if (!saved) return null;
    }
    const resp = await fetch(`/api/project/${encodeURIComponent(slug)}/scene/${encodeURIComponent(sc.id)}/chunks/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(bodyObj || {}),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.success) {
      window.showToast?.(`❌ ${data.error || "Action failed"}`);
      return null;
    }
    return data;
  }

  function _applyChunkTimingEdit(sc, idx, kind, rawVal) {
    const chunks = Array.isArray(sc?.chunks) ? sc.chunks : [];
    const ch = chunks[idx];
    if (!ch || chunks.length < 2) return false;
    const val = Number(rawVal);
    if (!Number.isFinite(val)) return false;
    const r2 = (x) => Number(Number(x).toFixed(2));
    const sceneDur = Math.max(0.2, r2((parseFloat(sc.end) || 0) - (parseFloat(sc.start) || 0)));
    const minD = Math.min(0.5, Math.max(0.1, r2(sceneDur / (chunks.length * 2))));
    chunks[0].start_offset = 0;
    chunks[chunks.length - 1].end_offset = sceneDur;

    if (kind === "start") {
      if (idx <= 0) return false;
      const prev = chunks[idx - 1];
      const minS = r2((Number(prev.start_offset) || 0) + minD);
      const maxS = r2((Number(ch.end_offset) || sceneDur) - minD);
      if (maxS < minS) return false;
      const clamped = r2(Math.max(minS, Math.min(maxS, val)));
      ch.start_offset = clamped;
      prev.end_offset = clamped;
    } else if (kind === "end") {
      if (idx >= chunks.length - 1) return false;
      const next = chunks[idx + 1];
      const minE = r2((Number(ch.start_offset) || 0) + minD);
      const maxE = r2((Number(next.end_offset) || sceneDur) - minD);
      if (maxE < minE) return false;
      const clamped = r2(Math.max(minE, Math.min(maxE, val)));
      ch.end_offset = clamped;
      next.start_offset = clamped;
    } else if (kind === "dur") {
      if (idx < chunks.length - 1) return _applyChunkTimingEdit(sc, idx, "end", (Number(ch.start_offset) || 0) + val);
      return _applyChunkTimingEdit(sc, idx, "start", (Number(ch.end_offset) || sceneDur) - val);
    } else {
      return false;
    }
    return true;
  }
  window._applyChunkTimingEdit = _applyChunkTimingEdit;

  function _effectiveChunkStMap(sc, stByIdLower) {
    const out = {};
    const chunks = Array.isArray(sc?.chunks) ? sc.chunks : [];
    let staleChain = false;
    chunks.forEach((ch, i) => {
      const cid = String(ch?.id || `c${String(i + 1).padStart(2, "0")}`).toLowerCase();
      const raw = stByIdLower[cid];
      if (!raw) { staleChain = true; return; }
      const sOff = Number(ch.start_offset || 0), eOff = Number(ch.end_offset || 0);
      const timMatch = raw.start_offset === undefined || (Math.abs(Number(raw.start_offset) - sOff) <= 0.02 && Math.abs(Number(raw.end_offset) - eOff) <= 0.02);
      const prMatch = raw.prompt === undefined || String(raw.prompt || "").trim() === String(ch.prompt || "").trim();
      const sdMatch = raw.seed === undefined || (raw.seed ?? null) === (ch.seed ?? null);
      if (!timMatch || !prMatch || !sdMatch) staleChain = true;
      out[cid] = staleChain ? { ...raw, rendered: false, dirty: true } : raw;
    });
    return out;
  }

  function _renderIntoHost(sc) {
    const host = document.getElementById("seamlessChainHost");
    if (!host || !sc) return;
    const seam = _ensureSeam(sc);
    const compat = (_chunkStatus && _chunkStatus.scene_id === sc.id)
      ? { ok: _chunkStatus.supported, reason: _chunkStatus.compat_reason || "" }
      : _clientCompatCheck(sc);
    const chunks = Array.isArray(sc.chunks) ? sc.chunks : [];
    const stChunks = (_chunkStatus && _chunkStatus.scene_id === sc.id && Array.isArray(_chunkStatus.chunks)) ? _chunkStatus.chunks : [];
    const stById = Object.fromEntries(stChunks.map((c) => [c.id, c]));

    const hasChain = Boolean(sc.continue_from) || chunks.length > 0;
    if (!compat.ok && hasChain) {
      // keep visible warning if already configured
    }
    let badgeTxt = "Off";
    let badgeCls = "";
    if (!compat.ok) {
      badgeTxt = "⚠️ Single-Pass Local Only";
      badgeCls = "warn";
    } else if (sc.continue_from && chunks.length) {
      badgeTxt = `🔗 ← ${sc.continue_from === "prev" ? "Prev" : sc.continue_from} · ${chunks.length} Chunks`;
      badgeCls = "active";
    } else if (sc.continue_from) {
      badgeTxt = `🔗 ← ${sc.continue_from === "prev" ? "Prev Scene" : sc.continue_from}`;
      badgeCls = "active";
    } else if (chunks.length) {
      badgeTxt = `🧩 ${chunks.length} Chunks`;
      badgeCls = "active";
    }

    const scenes = window.state?.projectData?.scenes || [];
    const curIdx = scenes.findIndex((s) => s.id === sc.id);
    const prevOpts = [`<option value="">(Off — Use Start Anchor)</option>`, `<option value="prev"${sc.continue_from === "prev" ? " selected" : ""}>Previous Scene (Auto)</option>`];
    scenes.slice(0, Math.max(0, curIdx)).forEach((p) => {
      prevOpts.push(`<option value="${_escape(p.id)}"${sc.continue_from === p.id ? " selected" : ""}>Scene ${_escape(p.id)}</option>`);
    });

    const dur = Math.max(1, (parseFloat(sc.end) || 0) - (parseFloat(sc.start) || 0));
    const defParts = Math.max(2, Math.min(8, Math.round(dur / 5.0)));
    const disabledAttr = sc.locked ? " disabled" : "";

    const qMatch = _findSceneQueueItem(sc.id);
    const qpById = Object.fromEntries((qMatch?.chunks_progress || []).map((p) => [String(p.id || "").toLowerCase(), p]));
    const stByIdLower = _effectiveChunkStMap(sc, Object.fromEntries(Object.entries(stById).map(([k, v]) => [String(k).toLowerCase(), v])));
    const allRendered = chunks.length > 0 && chunks.every((c, i) => Boolean(stByIdLower[String(c.id || `c${String(i + 1).padStart(2, "0")}`).toLowerCase()]?.rendered));
    const liveSceneChunk = _resolveSceneLiveChunk(sc, qMatch, qpById, stByIdLower);

    const projAnchors = (window.state?.projectData?.anchors || []).map((a) => String(a?.filename || "").trim()).filter(Boolean);
    const _anchorOptsHtml = (curVal, defLabel, extraOpts = "") => {
      const seen = new Set();
      let h = `<option value="">${_escape(defLabel)}</option>${extraOpts}`;
      projAnchors.forEach((fn) => {
        seen.add(fn);
        h += `<option value="${_escape(fn)}"${curVal === fn ? " selected" : ""}>${_escape(fn)}</option>`;
      });
      if (curVal && !seen.has(curVal)) h += `<option value="${_escape(curVal)}" selected>${_escape(curVal)}</option>`;
      return h;
    };

    let chunksHtml = "";
    chunks.forEach((ch, idx) => {
      const cid = ch.id || `c${String(idx + 1).padStart(2, "0")}`;
      const cst = _computeChunkDisplayState(cid, stByIdLower[cid.toLowerCase()] || {}, qpById[cid.toLowerCase()] || null, liveSceneChunk, qMatch);
      const sOff = Number(ch.start_offset || 0), eOff = Number(ch.end_offset || 0);
      const cdurNum = Math.max(0.1, Number((eOff - sOff).toFixed(2)));
      const cdur = cdurNum.toFixed(1);
      const scStart = Number(sc.start || 0);
      const stripHtml = cst.stripUrl ? `<img src="${_escape(cst.stripUrl)}" class="seamless-chunk-strip" alt="${_escape(cid)}">` : "";
      const pill = `<span data-chunk-pill="${_escape(cid)}" style="color:${cst.pillColor};font-size:10px;${cst.pillWeight ? `font-weight:${cst.pillWeight};` : ""}">${cst.pillText}</span>`;
      const barHtml = `<div class="seamless-chunk-mini-bar" data-chunk-bar-wrap="${_escape(cid)}"${cst.isRendering ? "" : ' style="display:none;"'}><div data-chunk-bar="${_escape(cid)}" style="width:${cst.barWidth}%;"></div></div>`;
      const startDef = idx === 0 ? (sc.continue_from ? "Upstream Tail" : "Scene Start") : `${chunks[idx - 1].id || "Prev"} Tail`;
      const endDef = idx === chunks.length - 1 && sc.anchor_end ? "Scene End" : "None";
      let c01StartExtra = "";
      if (idx === 0 && curIdx > 0) {
        if (!sc.continue_from && compat.ok) c01StartExtra = `<option value="__UPSTREAM_TAIL__">🔗 Upstream Tail (Previous Scene)</option>`;
        else if (sc.continue_from) c01StartExtra = `<option value="__SCENE_START__">✂ Scene Start Anchor (Disable Upstream)</option>`;
      }
      const srcTag = ch.anchor ? `✂ Cut: ${ch.anchor}` : (idx === 0 ? (sc.continue_from ? "← Upstream Tail" : "← Start Anchor") : `← ${chunks[idx - 1].id || "Prev"} Tail`);
      chunksHtml += `
        <div class="seamless-chunk-item${cst.isRendering ? " rendering" : (cst.isRendered ? " rendered" : "")}" data-chunk-idx="${idx}" data-chunk-card="${_escape(cid)}">
          <div>
            <div class="seamless-chunk-meta">${_escape(cid.toUpperCase())} · ${Number(ch.start_offset).toFixed(1)}–${Number(ch.end_offset).toFixed(1)}s (${cdur}s)</div>
            ${pill}
            ${barHtml}
            ${stripHtml}
          </div>
          <div class="seamless-chunk-controls">
            <div class="seamless-chunk-timing-row" style="display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center;font-size:10px;color:#94a3b8;">
              <label title="${idx === 0 ? "First chunk always starts at 0.0s" : "Adjusts split boundary with previous chunk"}">Start (s): <input type="number" step="0.1" min="0" data-chunk-timing="start" data-chunk-idx="${idx}" value="${Number(sOff.toFixed(2))}" style="width:60px;font-size:10px;padding:2px 4px;background:#020617;color:#e2e8f0;border:1px solid #334155;border-radius:3px;"${(idx === 0 || sc.locked) ? " disabled" : ""}></label>
              <label title="${idx === chunks.length - 1 ? "Last chunk always ends at scene end" : "Adjusts split boundary with next chunk"}">End (s): <input type="number" step="0.1" min="0.1" data-chunk-timing="end" data-chunk-idx="${idx}" value="${Number(eOff.toFixed(2))}" style="width:60px;font-size:10px;padding:2px 4px;background:#020617;color:#e2e8f0;border:1px solid #334155;border-radius:3px;"${(idx === chunks.length - 1 || sc.locked) ? " disabled" : ""}></label>
              <label title="${idx === chunks.length - 1 ? "Adjusts duration by moving start boundary" : "Adjusts duration by moving end boundary"}">Dur (s): <input type="number" step="0.1" min="0.1" data-chunk-timing="dur" data-chunk-idx="${idx}" value="${cdurNum}" style="width:58px;font-size:10px;padding:2px 4px;background:#020617;color:#e2e8f0;border:1px solid #334155;border-radius:3px;"${(chunks.length < 2 || sc.locked) ? " disabled" : ""}></label>
              <span style="color:#64748b;" title="Song timeline range for this chunk">@ ${(scStart + sOff).toFixed(1)}–${(scStart + eOff).toFixed(1)}s</span>
            </div>
            <textarea class="seamless-chunk-prompt" rows="2" data-chunk-field="prompt" data-chunk-idx="${idx}" placeholder="Inherit scene prompt (optional beat override)..."${disabledAttr}>${_escape(ch.prompt || "")}</textarea>
            <div style="display:flex;flex-wrap:wrap;gap:6px 8px;align-items:center;font-size:10px;color:#94a3b8;">
              <label>Seed: <input type="number" data-chunk-field="seed" data-chunk-idx="${idx}" value="${ch.seed ?? ""}" placeholder="${(Number(sc.seed ?? 1000) || 1000) + idx}" style="width:68px;font-size:10px;padding:2px 4px;background:#020617;color:#e2e8f0;border:1px solid #334155;border-radius:3px;"${disabledAttr}></label>
              <label title="Optional start anchor image (starts a fresh cut on this chunk instead of continuing previous tail)">Start Img: <select data-chunk-field="anchor" data-chunk-idx="${idx}" style="max-width:155px;font-size:10px;padding:2px 4px;background:#020617;color:#e2e8f0;border:1px solid #334155;border-radius:3px;"${disabledAttr}>${_anchorOptsHtml(ch.anchor || "", `Auto (${startDef})`, c01StartExtra)}</select></label>
              <label title="Optional target end anchor image to land on by the end of this chunk">End Img: <select data-chunk-field="anchor_end" data-chunk-idx="${idx}" style="max-width:155px;font-size:10px;padding:2px 4px;background:#020617;color:#e2e8f0;border:1px solid #334155;border-radius:3px;"${disabledAttr}>${_anchorOptsHtml(ch.anchor_end || "", endDef)}</select></label>
              <span style="color:${ch.anchor ? "#fcd34d" : "#94a3b8"};">${_escape(srcTag)}${ch.anchor_end ? ` → ${_escape(ch.anchor_end)}` : ""}</span>
            </div>
          </div>
          <div class="seamless-chunk-actions">
            <button type="button" class="btn btn-sm btn-render-from-chunk" data-chunk-id="${_escape(cid)}" style="font-size:10px;padding:3px 8px;background:rgba(14,165,233,0.16);color:#7dd3fc;border:1px solid rgba(56,189,248,0.45);"${compat.ok && !sc.locked ? "" : " disabled"}>▶ Render from ${_escape(cid.toUpperCase())}</button>
            <button type="button" class="btn btn-sm btn-remove-chunk" data-chunk-id="${_escape(cid)}" data-chunk-idx="${idx}" style="font-size:10px;padding:3px 8px;color:#fca5a5;border:1px solid rgba(239,68,68,0.4);background:rgba(239,68,68,0.1);" title="Remove ${_escape(cid.toUpperCase())} (merges time span into adjacent chunk; reverts to single clip if &lt; 2 remain)"${disabledAttr}>✕ Remove</button>
          </div>
        </div>`;
    });

    host.innerHTML = `
      <div class="seamless-chain-card">
        <div class="seamless-chain-header" id="seamlessChainToggle">
          <div class="seamless-chain-title-row">
            <span class="seamless-chain-title">🔗 Seamless Continuity &amp; Sub-Chunks</span>
            <span class="seamless-chain-badge ${badgeCls}">${_escape(badgeTxt)}</span>
          </div>
          <div style="display:flex;align-items:center;gap:8px;">
            <button type="button" class="help-btn-icon" id="btnHelpSeamlessChain" data-help-trigger="sub-seamless-chain" title="How seamless clip chaining &amp; 4x5s sub-chunks work">?</button>
            <span style="font-size:11px;color:#94a3b8;">${_collapsed ? "▸ Expand" : "▾ Collapse"}</span>
          </div>
        </div>
        ${_collapsed ? "" : `
        <div class="seamless-chain-body">
          ${!compat.ok ? `<div class="seamless-chain-warn-box">⚠️ ${_escape(compat.reason)}</div>` : ""}
          <div class="seamless-chain-row">
            <div class="form-group" style="flex:1;min-width:190px;">
              <label for="chainContinueFrom" style="font-size:10px;">Continue From Upstream Clip</label>
              <select id="chainContinueFrom" style="font-size:11px;padding:4px 6px;"${disabledAttr}>${prevOpts.join("")}</select>
            </div>
            <div class="form-group" style="min-width:155px;">
              <label for="chainOverlapFrames" style="font-size:10px;">Motion Tail Overlap</label>
              <select id="chainOverlapFrames" style="font-size:11px;padding:4px 6px;"${disabledAttr}>
                <option value="0"${Number(seam.overlap_frames) === 0 ? " selected" : ""}>Auto (${_chunkStatus?.default_overlap || "18f H3 / 9f LTX-2"})</option>
                <option value="18"${Number(seam.overlap_frames) === 18 ? " selected" : ""}>18f (~0.75s · H3)</option>
                <option value="35"${Number(seam.overlap_frames) === 35 ? " selected" : ""}>35f (~1.46s · H3)</option>
                <option value="9"${Number(seam.overlap_frames) === 9 ? " selected" : ""}>9f (~0.38s · LTX-2)</option>
                <option value="17"${Number(seam.overlap_frames) === 17 ? " selected" : ""}>17f (~0.71s · LTX-2)</option>
                <option value="1"${Number(seam.overlap_frames) === 1 ? " selected" : ""}>1f (Wan 2.2 I2V/TI2V)</option>
              </select>
            </div>
            <div class="form-group" style="width:92px;">
              <label for="chainMicroBlend" style="font-size:10px;">Micro-Blend (f)</label>
              <input type="number" id="chainMicroBlend" min="0" max="6" step="1" value="${seam.micro_blend_frames}" style="font-size:11px;padding:4px 6px;"${disabledAttr}>
            </div>
          </div>
          <div class="seamless-chain-row">
            <label style="display:flex;align-items:center;gap:5px;font-size:11px;color:#cbd5e1;cursor:pointer;">
              <input type="checkbox" id="chainColorMatch"${seam.color_match ? " checked" : ""}${disabledAttr}> Color Match (<code>target_frame</code>)
            </label>
            <div class="form-group" style="width:74px;">
              <label for="chainColorStrength" style="font-size:10px;">Strength</label>
              <input type="number" id="chainColorStrength" min="0" max="1" step="0.05" value="${seam.color_match_strength}" style="font-size:10px;padding:3px 5px;"${disabledAttr}>
            </div>
            <div class="form-group" style="width:74px;" title="0 = hold color lock across clip; >0 eases off into new scene lighting">
              <label for="chainColorDecay" style="font-size:10px;">Decay</label>
              <input type="number" id="chainColorDecay" min="0" max="1" step="0.1" value="${seam.color_match_decay}" style="font-size:10px;padding:3px 5px;"${disabledAttr}>
            </div>
            <label style="display:flex;align-items:center;gap:5px;font-size:11px;color:#cbd5e1;cursor:pointer;margin-left:6px;">
              <input type="checkbox" id="chainTextureClamp"${seam.texture_clamp ? " checked" : ""}${disabledAttr}> Texture Clamp (<code>H3ChainNormalize</code>)
            </label>
            <div class="form-group" style="width:74px;">
              <label for="chainTextureStrength" style="font-size:10px;">Clamp Str</label>
              <input type="number" id="chainTextureStrength" min="0" max="1" step="0.05" value="${seam.texture_clamp_strength}" style="font-size:10px;padding:3px 5px;"${disabledAttr}>
            </div>
          </div>
          <div class="seamless-chunks-bar">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span style="font-size:11px;font-weight:600;color:#cbd5e1;">Intra-Scene Chunks:</span>
              <input type="number" id="chainSubdivideCount" min="2" max="16" value="${chunks.length || defParts}" style="width:52px;font-size:11px;padding:3px 5px;background:#020617;color:#e2e8f0;border:1px solid #334155;border-radius:4px;"${disabledAttr}>
              <button type="button" class="btn btn-sm" id="btnSubdivideChunks" style="font-size:11px;padding:3px 9px;background:rgba(14,165,233,0.18);color:#7dd3fc;border:1px solid rgba(56,189,248,0.45);"${compat.ok && !sc.locked ? "" : " disabled"}>✂ Subdivide into Chunks</button>
              ${chunks.length ? `<button type="button" class="btn btn-sm" id="btnClearChunks" style="font-size:11px;padding:3px 8px;color:#fca5a5;border-color:rgba(239,68,68,0.4);"${disabledAttr}>✕ Clear</button>` : ""}
            </div>
            ${chunks.length ? `<button type="button" class="btn btn-sm" id="btnRestitchChunks" style="font-size:11px;padding:3px 9px;background:rgba(16,185,129,0.16);color:#6ee7b7;border:1px solid rgba(16,185,129,0.45);"${allRendered && !sc.locked ? "" : " disabled"} title="Apply color/texture normalization changes immediately without re-running GPU">✨ Re-Stitch Chunks Now</button>` : ""}
          </div>
          ${chunks.length ? `<div class="seamless-chunks-list">${chunksHtml}</div>` : `<div style="font-size:11px;color:#94a3b8;">Tip: Click <b>✂ Subdivide into Chunks</b> to split a long scene (e.g. 20s → 4 × 5s) with incremental per-chunk re-rolling while keeping one clean Timeline entry.</div>`}
        </div>`}
      </div>`;

    document.getElementById("btnHelpSeamlessChain")?.addEventListener("click", (e) => {
      e.stopPropagation();
      window.openHelpTopic?.("sub-seamless-chain");
    });

    document.getElementById("seamlessChainToggle")?.addEventListener("click", (e) => {
      if (e.target?.closest?.("#btnHelpSeamlessChain")) return;
      _collapsed = !_collapsed;
      _renderIntoHost(sc);
    });

    window.syncChunkOverrideHints?.(sc);
    if (_collapsed) return;

    document.getElementById("chainContinueFrom")?.addEventListener("change", (e) => {
      const val = e.target.value;
      if (val) sc.continue_from = val;
      else delete sc.continue_from;
      _dirty();
      _renderIntoHost(sc);
    });
    document.getElementById("chainOverlapFrames")?.addEventListener("change", (e) => {
      _ensureSeam(sc).overlap_frames = Number(e.target.value) || 0;
      _dirty();
    });
    document.getElementById("chainMicroBlend")?.addEventListener("change", (e) => {
      _ensureSeam(sc).micro_blend_frames = Math.max(0, Math.min(6, Number(e.target.value) || 0));
      _dirty();
    });
    document.getElementById("chainColorMatch")?.addEventListener("change", (e) => {
      _ensureSeam(sc).color_match = Boolean(e.target.checked);
      _dirty();
    });
    document.getElementById("chainColorStrength")?.addEventListener("change", (e) => {
      _ensureSeam(sc).color_match_strength = Math.max(0, Math.min(1, Number(e.target.value) || 0));
      _dirty();
    });
    document.getElementById("chainColorDecay")?.addEventListener("change", (e) => {
      _ensureSeam(sc).color_match_decay = Math.max(0, Math.min(1, Number(e.target.value) || 0));
      _dirty();
    });
    document.getElementById("chainTextureClamp")?.addEventListener("change", (e) => {
      _ensureSeam(sc).texture_clamp = Boolean(e.target.checked);
      _dirty();
    });
    document.getElementById("chainTextureStrength")?.addEventListener("change", (e) => {
      _ensureSeam(sc).texture_clamp_strength = Math.max(0, Math.min(1, Number(e.target.value) || 0));
      _dirty();
    });

    host.querySelectorAll("[data-chunk-timing]").forEach((el) => {
      el.addEventListener("change", () => {
        const ci = Number(el.dataset.chunkIdx);
        const kind = el.dataset.chunkTiming;
        if (!_applyChunkTimingEdit(sc, ci, kind, el.value)) {
          _renderIntoHost(sc);
          return;
        }
        _dirty();
        window.updateInspectorSceneHeader?.(sc);
        window.recordHistorySnapshot?.(`Adjust ${String(sc.chunks?.[ci]?.id || `c${ci + 1}`).toUpperCase()} timing on ${sc.id}`);
        _renderIntoHost(sc);
      });
    });

    host.querySelectorAll("[data-chunk-field]").forEach((el) => {
      if (el.dataset.chunkField === "prompt") {
        el.addEventListener("input", () => {
          const ci = Number(el.dataset.chunkIdx);
          if (sc.chunks?.[ci]) { sc.chunks[ci].prompt = el.value; _dirty(); _applyChunkStatusesToDom(host, sc, _findSceneQueueItem(sc.id)); }
          el.style.height = "auto";
          if (el.scrollHeight > 0) el.style.height = `${Math.max(52, el.scrollHeight + 4)}px`;
        });
      }
      el.addEventListener("change", () => {
        const ci = Number(el.dataset.chunkIdx);
        const fld = el.dataset.chunkField;
        if (!sc.chunks?.[ci]) return;
        if (fld === "seed") sc.chunks[ci][fld] = el.value === "" ? undefined : Number(el.value);
        else if (fld === "anchor" || fld === "anchor_end") {
          if (ci === 0 && fld === "anchor" && el.value === "__UPSTREAM_TAIL__") {
            sc.continue_from = "prev";
            delete sc.chunks[0].anchor;
          } else if (ci === 0 && fld === "anchor" && el.value === "__SCENE_START__") {
            delete sc.continue_from;
            delete sc.chunks[0].anchor;
          } else if (el.value) {
            sc.chunks[ci][fld] = el.value;
          } else {
            delete sc.chunks[ci][fld];
          }
          _dirty();
          _renderIntoHost(sc);
          return;
        } else sc.chunks[ci][fld] = el.value;
        _dirty();
        _applyChunkStatusesToDom(host, sc, _findSceneQueueItem(sc.id));
      });
    });

    _bindActionButtons(host, sc);
    _autoSizeChunkPromptTextareas(host);
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(() => _autoSizeChunkPromptTextareas(host));
  }

  function _resolveSceneLiveChunk(sc, qMatch, qpById, stByIdLower) {
    if (qMatch && qMatch.status !== "rendering") return null;
    const act = window.state?.activeRenderTask;
    const eng = window.state?.engineLive?.local;
    const cands = [qMatch?.active_chunk, (_chunkStatus?.scene_id === sc.id ? _chunkStatus.active_chunk : null)];
    for (const s of cands) {
      if (s?.chunk_id) {
        const cidL = String(s.chunk_id).toLowerCase();
        if (qpById[cidL]?.status !== "rendered" && !(stByIdLower[cidL]?.rendered && !stByIdLower[cidL]?.rendering)) return s;
      }
    }
    const rText = String(qMatch?.reason || "") + " " + String(act?.filename === qMatch?.filename ? (act?.reason || "") : "");
    const m = rText.match(/\((c\d{2,})(?:\s+(\d+)\/(\d+))?\)/i);
    if (m) {
      const cidL = m[1].toLowerCase();
      if (qpById[cidL]?.status === "rendered") return null;
      const liveObj = (act && act.filename === qMatch?.filename) ? act : (eng && eng.filename === qMatch?.filename ? eng : qMatch);
      return {
        chunk_id: cidL,
        chunk_index: m[2] ? Number(m[2]) : null,
        chunk_total: m[3] ? Number(m[3]) : null,
        pct: liveObj?.pct ?? qMatch?.pct,
        step: liveObj?.step ?? qMatch?.step,
        total_steps: liveObj?.total_steps ?? qMatch?.total_steps,
        raw_phase: liveObj?.raw_phase || liveObj?.phase || qMatch?.raw_phase || "Rendering",
      };
    }
    return null;
  }

  function _computeChunkDisplayState(cid, st, qp, liveSceneChunk, qMatch) {
    const cidL = String(cid || "").toLowerCase();
    const isLive = Boolean(liveSceneChunk && String(liveSceneChunk.chunk_id || "").toLowerCase() === cidL)
      || Boolean(!liveSceneChunk && st?.rendering && qMatch?.status !== "completed" && qp?.status !== "rendered");
    const liveCh = isLive ? (liveSceneChunk || st) : null;
    const isRendered = Boolean(!isLive && !st?.dirty && (qp ? (qp.status === "rendered" && st?.rendered !== false) : st?.rendered));
    const frames = st?.frames || qp?.frames || 0;
    if (isLive) {
      const pctNum = (liveCh?.pct != null && !Number.isNaN(Number(liveCh.pct))) ? Number(liveCh.pct) : null;
      const stepTxt = liveCh?.total_steps ? ` · Step ${liveCh.step ?? 0}/${liveCh.total_steps}` : "";
      const phTxt = _cleanChunkPhase(liveCh?.raw_phase || liveCh?.phase || "Denoising");
      const pctTxt = pctNum != null ? ` (${pctNum.toFixed(0)}%)` : "";
      return {
        isRendering: true, isRendered: false, stripUrl: st?.strip_url || "",
        pillColor: "#38bdf8", pillWeight: "600",
        pillText: `⚡ Rendering${pctTxt} · ${phTxt}${stepTxt}`,
        barWidth: pctNum != null ? Math.max(2, Math.min(100, pctNum)) : 8,
      };
    }
    if (isRendered) {
      return {
        isRendering: false, isRendered: true, stripUrl: st?.strip_url || "",
        pillColor: "#6ee7b7", pillWeight: "",
        pillText: `✓ Rendered${frames ? ` (${frames}f)` : ""}`, barWidth: 0,
      };
    }
    return {
      isRendering: false, isRendered: false, stripUrl: st?.strip_url || "",
      pillColor: "#fbbf24", pillWeight: "",
      pillText: "● Pending", barWidth: 0,
    };
  }

  function _applyChunkStatusesToDom(host, sc, qMatch) {
    if (!host || !sc) return;
    const stChunks = (_chunkStatus && _chunkStatus.scene_id === sc.id && Array.isArray(_chunkStatus.chunks)) ? _chunkStatus.chunks : [];
    const stByIdLower = _effectiveChunkStMap(sc, Object.fromEntries(stChunks.map((c) => [String(c.id || "").toLowerCase(), c])));
    const qpById = Object.fromEntries((qMatch?.chunks_progress || []).map((p) => [String(p.id || "").toLowerCase(), p]));
    const liveSceneChunk = _resolveSceneLiveChunk(sc, qMatch, qpById, stByIdLower);
    host.querySelectorAll("[data-chunk-card]").forEach((cardEl) => {
      const cid = cardEl.dataset.chunkCard || "";
      const cst = _computeChunkDisplayState(cid, stByIdLower[cid.toLowerCase()] || {}, qpById[cid.toLowerCase()] || null, liveSceneChunk, qMatch);
      cardEl.classList.toggle("rendering", cst.isRendering);
      cardEl.classList.toggle("rendered", cst.isRendered);
      const pillEl = cardEl.querySelector(`[data-chunk-pill="${cid}"]`);
      if (pillEl) {
        pillEl.style.color = cst.pillColor;
        pillEl.style.fontWeight = cst.pillWeight;
        pillEl.textContent = cst.pillText;
      }
      const barWrap = cardEl.querySelector(`[data-chunk-bar-wrap="${cid}"]`);
      const barEl = cardEl.querySelector(`[data-chunk-bar="${cid}"]`);
      if (barWrap && barEl) {
        barWrap.style.display = cst.isRendering ? "block" : "none";
        if (cst.isRendering) barEl.style.width = `${cst.barWidth}%`;
      }
      const metaCol = cardEl.firstElementChild;
      if (metaCol && cst.stripUrl) {
        let img = metaCol.querySelector(".seamless-chunk-strip");
        if (!img) {
          img = document.createElement("img");
          img.className = "seamless-chunk-strip";
          img.alt = cid;
          metaCol.appendChild(img);
        }
        if (img.getAttribute("src") !== cst.stripUrl) img.src = cst.stripUrl;
      }
    });
  }

  function _applyProjectScenesUpdate(sc, res, label, toastMsg) {
    if (!res?.project?.scenes) return;
    window.state.projectData.scenes = res.project.scenes;
    window.patchSavedScenesArrayBaseline?.((arr) => arr.splice(0, arr.length, ...JSON.parse(JSON.stringify(res.project.scenes))));
    _chunkStatus = res;
    window.recordHistorySnapshot?.(label);
    const idx = window.state.projectData.scenes.findIndex((s) => s.id === sc.id);
    window.selectScene?.(idx >= 0 ? idx : window.state.selectedSceneIdx);
    window.loadProjectQueue?.(window.state.currentSlug);
    window.showToast?.(toastMsg);
  }

  function _forceReloadSceneVideoPreview(sc) {
    const vid = document.getElementById("clipVideoPlayer");
    if (vid && sc?.id) {
      const baseSrc = (vid.getAttribute("data-loaded-src") || vid.getAttribute("src") || "").split("?")[0];
      if (baseSrc) {
        const fresh = `${baseSrc}?t=${Date.now()}`;
        vid.setAttribute("data-loaded-src", fresh);
        vid.src = fresh;
      }
    }
    window.refreshProjectAssets?.(true);
    window.updateSceneClipPreview?.(sc);
  }

  function _bindActionButtons(host, sc) {
    document.getElementById("btnSubdivideChunks")?.addEventListener("click", async () => {
      const n = Math.max(2, Math.min(16, Number(document.getElementById("chainSubdivideCount")?.value) || 4));
      const res = await _postAction(sc, "subdivide", { count: n });
      _applyProjectScenesUpdate(sc, res, `Subdivide ${sc.id} into ${n} chunks`, `✂ Subdivided ${sc.id} into ${n} seamless chunks.`);
    });

    document.getElementById("btnClearChunks")?.addEventListener("click", async () => {
      const res = await _postAction(sc, "clear", {});
      _applyProjectScenesUpdate(sc, res, `Clear sub-chunks on ${sc.id}`, `Cleared sub-chunks on ${sc.id}.`);
    });

    document.getElementById("btnRestitchChunks")?.addEventListener("click", async () => {
      const res = await _postAction(sc, "restitch", {});
      if (res?.success) {
        _forceReloadSceneVideoPreview(sc);
        _fetchChunkStatus(sc);
        window.loadProjectQueue?.(window.state.currentSlug);
        window.showToast?.(`✨ Re-stitched ${sc.id} cleanly without re-running GPU.`);
      }
    });

    host.querySelectorAll(".btn-render-from-chunk").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const cid = btn.dataset.chunkId || "";
        const res = await _postAction(sc, "render", { from_chunk_id: cid });
        if (res?.success) {
          window.showToast?.(`▶ Rendering ${sc.id} starting from ${cid.toUpperCase()}...`);
          _fetchChunkStatus(sc);
          window.loadProjectQueue?.(window.state.currentSlug);
        }
      });
    });

    host.querySelectorAll(".btn-remove-chunk").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const cid = btn.dataset.chunkId || "";
        const cidx = Number(btn.dataset.chunkIdx);
        const res = await _postAction(sc, "remove", { chunk_id: cid, chunk_index: cidx });
        if (!res) return;
        const rem = Array.isArray(res.chunks) ? res.chunks.length : 0;
        const msg = rem >= 2
          ? `Removed ${cid.toUpperCase()} (${rem} chunks remain on ${sc.id}).`
          : `Removed ${cid.toUpperCase()} and reverted ${sc.id} to single-clip rendering.`;
        _applyProjectScenesUpdate(sc, res, `Remove ${cid.toUpperCase()} on ${sc.id}`, msg);
      });
    });
  }

  document.addEventListener?.("change", (e) => {
    const id = e?.target?.id;
    if (!["sceneMode", "sceneVideoRenderer", "sceneBackend"].includes(id)) return;
    const idx = window.state?.selectedSceneIdx;
    const curSc = (idx !== null && idx !== undefined) ? window.state?.projectData?.scenes?.[idx] : null;
    if (curSc) _renderIntoHost(curSc);
  });

  function _patchChunkStatus(sidU, cidL, stateName) {
    if (!_chunkStatus || String(_chunkStatus.scene_id || "").toUpperCase() !== sidU || !Array.isArray(_chunkStatus.chunks)) return;
    const cs = _chunkStatus.chunks.find((c) => String(c.id || "").toLowerCase() === cidL);
    if (cs) { cs.rendering = stateName === "rendering"; cs.rendered = stateName === "rendered"; }
    if (stateName === "rendered" && String(_chunkStatus.active_chunk?.chunk_id || "").toLowerCase() === cidL) _chunkStatus.active_chunk = null;
  }

  window._seamlessChainBridge = {
    findQueueItem: _findSceneQueueItem,
    applyStatusesToDom: _applyChunkStatusesToDom,
    fetchChunkStatus: _fetchChunkStatus,
    reloadPreview: _forceReloadSceneVideoPreview,
    patchChunkStatus: _patchChunkStatus,
  };

  window.setSeamlessChainCollapsed = function (collapsed) {
    _collapsed = Boolean(collapsed);
  };

  window.renderSeamlessChainPanel = function (sc, opts) {
    if (!sc) return;
    const needFetch = _lastSid !== sc.id || Boolean(opts && opts.forceFetch);
    if (_lastSid !== sc.id) {
      _lastSid = sc.id;
      _collapsed = document.getElementById("inspTabChunks")
        ? false
        : !(Boolean(sc.continue_from) || (Array.isArray(sc.chunks) && sc.chunks.length > 0));
      _chunkStatus = null;
    }
    _renderIntoHost(sc);
    if (needFetch) _fetchChunkStatus(sc);
    window.refreshInspectorTabBadges?.(sc);
  };

  function _resolveTimelineAnchorInfo(rawRef, diskAnchors, extractAidFn, slug) {
    const raw = String(rawRef || "").trim();
    if (!raw) return null;
    const baseRaw = raw.split(/[\\/]/).pop() || raw;
    const aid = extractAidFn ? extractAidFn(baseRaw) : "";
    let diskInfo = diskAnchors?.[raw] || diskAnchors?.[baseRaw] || (aid ? diskAnchors?.[aid] : null);
    if (!diskInfo && aid && diskAnchors) {
      const matchedKey = Object.keys(diskAnchors).find(
        (k) => (extractAidFn?.(k) === aid) || k.startsWith(`${aid} `) || k.startsWith(`${aid}_`) || k.startsWith(`${aid}-`)
      );
      if (matchedKey) diskInfo = diskAnchors[matchedKey];
    }
    if (!diskInfo) return null;
    const fname = diskInfo.filename || baseRaw;
    const mtime = diskInfo.mtime || "";
    return {
      key: fname,
      url: `/media/${slug}/anchor/${encodeURIComponent(fname)}${mtime ? `?t=${mtime}` : ""}`,
    };
  }

  function resolveSceneTimelineAnchorSpans(sc, diskAnchors, extractAidFn, slug) {
    const sceneAnchorRaw = String(sc?.anchor || "").trim();
    const chunks = Array.isArray(sc?.chunks) ? sc.chunks.filter((c) => c && typeof c === "object") : [];
    const resolveInfo = (raw) => _resolveTimelineAnchorInfo(raw, diskAnchors, extractAidFn, slug);
    if (!chunks.length) {
      return [{ startFrac: 0, endFrac: 1, resolved: resolveInfo(sceneAnchorRaw), isCut: false }];
    }
    const sceneDur = Math.max(0.001, (parseFloat(sc.end) || 0) - (parseFloat(sc.start) || 0));
    let curRaw = sceneAnchorRaw;
    let cursorFrac = 0;
    const rawSpans = [];
    for (let idx = 0; idx < chunks.length; idx++) {
      const ch = chunks[idx];
      const rawA = String(ch.anchor || "").trim();
      if (idx === 0) curRaw = rawA || sceneAnchorRaw;
      else if (rawA) curRaw = rawA;
      const isLast = idx === chunks.length - 1;
      const endOff = parseFloat(ch.end_offset) || 0;
      const endFrac = isLast ? 1 : Math.max(cursorFrac, Math.min(1, endOff / sceneDur));
      if (endFrac <= cursorFrac + 0.0001) continue;
      rawSpans.push({
        startFrac: cursorFrac,
        endFrac,
        resolved: resolveInfo(curRaw),
        isCut: idx > 0 && Boolean(rawA),
      });
      cursorFrac = endFrac;
    }
    if (cursorFrac < 0.9999) {
      if (rawSpans.length) rawSpans[rawSpans.length - 1].endFrac = 1;
      else rawSpans.push({ startFrac: 0, endFrac: 1, resolved: resolveInfo(sceneAnchorRaw), isCut: false });
    }
    const merged = [];
    rawSpans.forEach((sp) => {
      const prev = merged[merged.length - 1];
      const curKey = sp.resolved?.key || "";
      const prevKey = prev?.resolved?.key || "";
      if (prev && prevKey === curKey) {
        prev.endFrac = sp.endFrac;
      } else {
        merged.push({ ...sp });
      }
    });
    return merged.length ? merged : [{ startFrac: 0, endFrac: 1, resolved: resolveInfo(sceneAnchorRaw), isCut: false }];
  }

  window.resolveSceneTimelineAnchorSpans = resolveSceneTimelineAnchorSpans;

  window.drawScenePlaceholderStrip = function (
    ctx, sc, sx, sw, thumbTop, trackHeight, diskAnchors, getCanvasImage, extractAidFn, slug
  ) {
    if (!ctx || !sc || !getCanvasImage || sw <= 0 || trackHeight <= 0) return false;
    const spans = resolveSceneTimelineAnchorSpans(sc, diskAnchors, extractAidFn, slug);
    const loaded = spans.map((sp) => ({
      sp,
      img: sp.resolved ? getCanvasImage(sp.resolved.url) : null,
    }));
    loaded.forEach(({ sp, img }, spIdx) => {
      const spanX = sx + sw * sp.startFrac;
      const spanW = sx + sw * sp.endFrac - spanX;
      if (spanW <= 0.5) return;
      if (img && !img.failed && img.complete && img.naturalWidth > 0) {
        ctx.save();
        ctx.beginPath();
        ctx.rect(spanX, thumbTop, spanW, trackHeight);
        ctx.clip();
        const imgAspect = img.naturalHeight > 0 ? img.naturalWidth / img.naturalHeight : 16 / 9;
        const thumbW = Math.max(20, trackHeight * imgAspect);
        if (spanW < thumbW) {
          ctx.drawImage(img, spanX + (spanW - thumbW) / 2, thumbTop, thumbW, trackHeight);
        } else {
          const numThumbs = Math.ceil(spanW / thumbW);
          for (let i = 0; i < numThumbs; i++) {
            const curX = spanX + i * thumbW;
            ctx.drawImage(img, curX, thumbTop, thumbW, trackHeight);
            if (i > 0) {
              ctx.strokeStyle = "rgba(0, 0, 0, 0.45)";
              ctx.lineWidth = 1;
              ctx.beginPath();
              ctx.moveTo(curX, thumbTop);
              ctx.lineTo(curX, thumbTop + trackHeight);
              ctx.stroke();
            }
          }
        }
        ctx.restore();
      }
      if (spIdx > 0 && spans.length > 1) {
        ctx.save();
        ctx.strokeStyle = "rgba(252, 211, 77, 0.75)";
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.moveTo(spanX, thumbTop);
        ctx.lineTo(spanX, thumbTop + trackHeight);
        ctx.stroke();
        ctx.restore();
      }
    });
    return true;
  };

  window.drawSceneChunkTicks = function (ctx, sc, sx, sw, trackTop, blockHeight) {
    if (!ctx || !sc || !Array.isArray(sc.chunks) || sc.chunks.length < 2 || sw < 32) return;
    const dur = Math.max(0.1, (parseFloat(sc.end) || 0) - (parseFloat(sc.start) || 0));
    ctx.save();
    ctx.strokeStyle = "rgba(125, 211, 252, 0.55)";
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 3]);
    sc.chunks.forEach((ch, i) => {
      if (i === 0) return;
      const frac = Math.max(0.02, Math.min(0.98, (parseFloat(ch.start_offset) || 0) / dur));
      const tx = sx + sw * frac;
      ctx.beginPath();
      ctx.moveTo(tx, trackTop + 18);
      ctx.lineTo(tx, trackTop + blockHeight - 2);
      ctx.stroke();
    });
    ctx.restore();
  };
})();
