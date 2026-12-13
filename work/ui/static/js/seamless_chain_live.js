/**
 * Seamless Clip Chaining — Live Queue Status, Active Lanes, ETA & SSE Sync
 */
(function () {
  "use strict";

  let _lastLiveChunkKey = "";

  function _escape(s) {
    if (typeof window.escapeHtml === "function") return window.escapeHtml(s);
    return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function _extractChunkTagFromReason(reason) {
    const m = String(reason || "").match(/\((c\d{2,})(?:\s+(\d+)\/(\d+))?\)/i);
    if (!m) return null;
    return { chunk_id: m[1].toLowerCase(), chunk_index: m[2] ? Number(m[2]) : null, chunk_total: m[3] ? Number(m[3]) : null };
  }

  function _promoteChunksProgress(qItm, cidL, stateName, pctVal) {
    if (!qItm || !Array.isArray(qItm.chunks_progress)) return;
    const hitIdx = qItm.chunks_progress.findIndex((p) => String(p.id || "").toLowerCase() === cidL);
    qItm.chunks_progress.forEach((p, idx) => {
      const pId = String(p.id || "").toLowerCase();
      if (pId === cidL) {
        p.status = stateName;
        if (pctVal !== undefined) p.pct = pctVal;
      } else if (stateName === "rendering" && hitIdx >= 0 && p.status === "rendering") {
        p.status = idx < hitIdx ? "rendered" : "pending";
      }
    });
  }

  window.renderQueueChainBadge = function (t) {
    if (!t || t.stage === "anchor") return "";
    const parts = [];
    if (t.continue_from) parts.push(`🔗←${_escape(t.continue_from)}`);
    if (Number(t.chunk_count) > 1) parts.push(`🧩${Number(t.chunk_count)}c`);
    if (!parts.length) return "";
    return ` <span style="font-size:9px;padding:1px 5px;border-radius:3px;background:rgba(14,165,233,0.16);color:#7dd3fc;border:1px solid rgba(56,189,248,0.3);vertical-align:middle;">${parts.join(" · ")}</span>`;
  };

  window.formatQueueChunkReason = function (reason, t, baseFormatter) {
    const base = typeof baseFormatter === "function" ? baseFormatter(reason) : String(reason || "");
    const tag = t?.active_chunk || _extractChunkTagFromReason(reason);
    if (tag && tag.chunk_id) {
      const frac = tag.chunk_total ? ` ${tag.chunk_index || 1}/${tag.chunk_total}` : "";
      return `${base ? `${base} · ` : ""}${tag.chunk_id.toUpperCase()}${frac}`;
    }
    if (Number(t?.chunk_count) > 1 && Number(t?.chunk_done_count) > 0 && t?.status !== "completed") {
      return `${base ? `${base} · ` : ""}${t.chunk_done_count}/${t.chunk_count} chunks`;
    }
    return base;
  };

  window.renderQueueChunkStatusBadge = function (t, defaultBadge) {
    if (!t || t.status !== "rendering") return defaultBadge;
    const tag = t.active_chunk || _extractChunkTagFromReason(t.reason);
    if (!tag || !tag.chunk_id) return defaultBadge;
    const pctNum = (tag.pct ?? t.pct);
    const pctTxt = (pctNum != null && !Number.isNaN(Number(pctNum))) ? ` ${Number(pctNum).toFixed(0)}%` : "";
    const lbl = tag.chunk_total ? `Chunk ${tag.chunk_index || 1}/${tag.chunk_total}` : tag.chunk_id.toUpperCase();
    return `<span class="active-row-progress-badge" data-chunk-badge="1" style="background: rgba(56, 189, 248, 0.22); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.45); padding: 2px 8px; border-radius: 4px; font-weight: 600; white-space: nowrap;" title="${_escape(tag.raw_phase || t.raw_phase || "Rendering chunk")}">⚡ ${_escape(lbl)}${pctTxt}</span>`;
  };

  window.renderQueueRowSubline = function (t) {
    if (!t || t.stage === "anchor") return "";
    let prog = Array.isArray(t.chunks_progress) ? t.chunks_progress : [];
    const sidU = _escape(String(t.scene_id || "").toUpperCase());
    if (prog.length < 2) {
      if (t.status === "completed" || t.history_id) return "";
      const scMatch = (window.state?.projectData?.scenes || []).find((s) => String(s.id || "").toUpperCase() === sidU);
      const rawCh = Array.isArray(scMatch?.chunks) ? scMatch.chunks : [];
      if (rawCh.length < 2) return "";
      const activeTag = t.status === "rendering" ? (t.active_chunk || _extractChunkTagFromReason(t.reason)) : null;
      prog = rawCh.map((ch, i) => {
        const cid = String(ch.id || `c${String(i + 1).padStart(2, "0")}`);
        if (activeTag && cid.toLowerCase() === String(activeTag.chunk_id || "").toLowerCase()) {
          return { id: cid, status: "rendering", pct: activeTag.pct ?? t.pct };
        }
        return { id: cid, status: "pending" };
      });
    }
    const pills = prog.map((c) => {
      const cid = _escape(String(c.id || "").toUpperCase());
      if (c.status === "rendering") {
        const pTxt = (c.pct != null && !Number.isNaN(Number(c.pct))) ? ` ${Number(c.pct).toFixed(0)}%` : "";
        return `<span class="queue-chunk-pill active" data-q-chunk="${sidU}:${_escape(c.id)}">${cid} ⚡${pTxt}</span>`;
      }
      if (c.status === "rendered") {
        return `<span class="queue-chunk-pill done" data-q-chunk="${sidU}:${_escape(c.id)}">${cid} ✓</span>`;
      }
      return `<span class="queue-chunk-pill" data-q-chunk="${sidU}:${_escape(c.id)}">${cid} ●</span>`;
    }).join("");
    return `<div class="queue-chunk-subline" data-queue-chunks-sid="${sidU}">${pills}</div>`;
  };

  function _findLiveQueueMatch(fn, stem) {
    const q = window.state?.renderQueue || [];
    if (fn || stem) {
      return q.find((t) => (fn && (t.filename === fn || t.output_filename === fn || t.output_filename === stem)) || (stem && t.output_filename === stem)) || null;
    }
    return q.find((t) => t.status === "rendering" && Number(t.chunk_count) > 1) || null;
  }

  function _resolveLiveChunkTag(task) {
    const fn = task?.filename || "", stem = task?.output_filename || fn.replace(/\.(mp4|jpg|png|webp)$/i, "");
    const qMatch = _findLiveQueueMatch(fn, stem);
    if (qMatch && Number(qMatch.chunk_count || 0) < 2) {
      const scMatch = (window.state?.projectData?.scenes || []).find((s) => String(s.id || "").toUpperCase() === String(qMatch.scene_id || "").toUpperCase());
      if (scMatch && (!Array.isArray(scMatch.chunks) || scMatch.chunks.length < 2)) return null;
    }
    const direct = task?.active_chunk?.chunk_id ? task.active_chunk : (task?.chunk_id ? { chunk_id: task.chunk_id, chunk_index: task.chunk_index, chunk_total: task.chunk_total } : null);
    const tag = direct || _extractChunkTagFromReason(task?.reason) || qMatch?.active_chunk || _extractChunkTagFromReason(qMatch?.reason);
    if (!tag?.chunk_id) return null;
    return {
      chunk_id: String(tag.chunk_id).toLowerCase(),
      chunk_index: tag.chunk_index ? Number(tag.chunk_index) : null,
      chunk_total: tag.chunk_total ? Number(tag.chunk_total) : (Number(qMatch?.chunk_count) > 1 ? Number(qMatch.chunk_count) : null),
    };
  }

  window.formatChunkPhasePrefix = function (task) {
    const tag = _resolveLiveChunkTag(task);
    if (!tag) return "";
    const cidU = tag.chunk_id.toUpperCase();
    return tag.chunk_total ? `Chunk ${tag.chunk_index || 1}/${tag.chunk_total} (${cidU}) • ` : `${cidU} • `;
  };

  window.renderLaneChunkBadge = function (slot) {
    const tag = _resolveLiveChunkTag(slot);
    if (!tag) return "";
    const frac = tag.chunk_total ? ` ${tag.chunk_index || 1}/${tag.chunk_total}` : "";
    const title = tag.chunk_total ? `Rendering chunk ${tag.chunk_id} (${tag.chunk_index || 1} of ${tag.chunk_total})` : `Rendering chunk ${tag.chunk_id}`;
    return `<span class="lane-chunk-badge" style="background:rgba(14,165,233,0.18);color:#7dd3fc;border:1px solid rgba(56,189,248,0.4);padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;white-space:nowrap;" title="${_escape(title)}">🧩 ${_escape(tag.chunk_id)}${frac}</span>`;
  };

  window.estimateChunkedSceneRenderInfo = function (sc, evalSubFn) {
    const chunks = Array.isArray(sc?.chunks) ? sc.chunks.filter((c) => c && typeof c === "object") : [];
    if (chunks.length < 2 || typeof evalSubFn !== "function") return null;
    const projModels = window.state?.projectData?.models || {};
    const defRid = String(projModels.default_video_renderer || 1);
    const rId = String(sc.renderer || defRid);
    const vr = window.state?.models?.video_renderers?.[rId] || projModels.video_renderers?.[rId] || {};
    const cleanBk = (b) => (b && !["auto", "default", "null", "none"].includes(String(b).toLowerCase()) ? String(b).toLowerCase() : "");
    const defBk = String(window.state?.falStatus?.default_execution_backend || projModels.default_backend || "local").toLowerCase();
    if ((cleanBk(sc.backend) || cleanBk(vr.backend) || defBk) !== "local") return null;

    const isLtx2 = ["14", "15", "16", "17", "18", "19", "20", "21"].includes(rId) || String(vr.model_type || sc.model_type || "").toLowerCase().includes("ltx");
    const fps = Number(vr.force_fps) || Number(window.state?.projectData?.project?.fps) || 24.0;
    const custOv = Number(sc.seam_settings?.overlap_frames || 0);
    const ovSec = (custOv > 0 ? Math.max(9, custOv) : (isLtx2 ? 9 : 18)) / Math.max(1, fps);
    const scStart = Number(sc.start) || 0, hasUp = Boolean(String(sc.continue_from || "").trim());
    const cEsts = chunks.map((ch, i) => {
      const sub = { ...sc, _skipChunks: true };
      delete sub.chunks;
      sub.start = Number(Math.max(0, scStart + Number(ch.start_offset || 0) - (i > 0 || hasUp ? ovSec : 0)).toFixed(3));
      sub.end = Number((scStart + Number(ch.end_offset || 5)).toFixed(3));
      if (i > 0) { sub.render_pad_start = 0; delete sub.pad_start; delete sub.head_overlap; }
      if (i < chunks.length - 1) { sub.render_pad_end = 0; delete sub.anchor_end; delete sub.pad_end; delete sub.tail_overlap; }
      return evalSubFn(sub);
    }).filter(Boolean);
    if (!cEsts.length) return null;

    const fmt = typeof window.formatDurationEstimate === "function" ? window.formatDurationEstimate : (s) => `${Math.round(s)}s`;
    const totSec = Number(cEsts.reduce((acc, e) => acc + Number(e.total_estimated_seconds || 0), 0).toFixed(1));
    const chSecs = cEsts.map((e) => Number(Number(e.total_estimated_seconds || 0).toFixed(1)));
    const anySplit = cEsts.some((e) => Boolean(e.is_split_window));
    const regime = anySplit ? "split_window" : "chunked";
    const e0 = cEsts[0], p0 = e0.passes?.[0] || {};
    const sumWins = cEsts.reduce((acc, e) => acc + Number(e.window_count || 1), 0);
    return {
      ...e0,
      edit_duration: Number(Math.max(0.1, (Number(sc.end) || 0) - scStart).toFixed(2)),
      head_pad: e0.head_pad || 0, tail_pad: cEsts[cEsts.length - 1]?.tail_pad || 0,
      effective_seconds: Number(Math.max(0.1, (Number(sc.end) || 0) - scStart).toFixed(2)),
      window_count: anySplit ? sumWins : 1, chunk_count: chunks.length, chunk_estimates: chSecs,
      total_chunk_frames: cEsts.reduce((acc, e) => acc + Number(e.quantized_frames || 0), 0),
      is_split_window: anySplit, regime, split_savings_seconds: 0, split_savings_formatted: "",
      passes: [{ ...p0, frames: e0.quantized_frames, estimated_seconds: totSec, estimated_formatted: fmt(totSec), is_split_window: anySplit, regime, chunk_count: chunks.length }],
      total_estimated_seconds: totSec, total_estimated_minutes: Number((totSec / 60.0).toFixed(1)),
      total_estimated_formatted: fmt(totSec),
    };
  };

  window.computeChunkedRemainingSec = function (item, task, elapsedSec, qEstOverride = null) {
    const tag = _resolveLiveChunkTag(task || item);
    const cTot = Number(tag?.chunk_total || qEstOverride?.chunkCount || item?.chunk_count || 0);
    const cIdx = Number(tag?.chunk_index || 0);
    if (cIdx < 1 || cTot < 2) return null;
    const baseTot = Number(qEstOverride?.seconds || item?.estimated_seconds || 0);
    if (baseTot <= 0) return null;
    const rawEsts = qEstOverride?.chunkEstimates || item?.chunk_estimates;
    const cEsts = (Array.isArray(rawEsts) && rawEsts.length === cTot) ? rawEsts.map((v) => Number(v) || 0) : Array(cTot).fill(baseTot / cTot);
    const idx0 = Math.max(0, Math.min(cTot - 1, cIdx - 1));
    const curBase = Math.max(10, cEsts[idx0]);
    const src = task || item || {}, pct = Number(src.pct || 0), step = Number(src.step || 0);
    let curRem = Math.max(5, curBase - Math.max(0, elapsedSec)), futureScale = 1.0;
    if (src.phase === "completed" || pct >= 99.5) { curRem = 0; }
    else if (step >= 1 && pct >= 5 && pct < 99.5 && elapsedSec > 0) {
      const pFrac = Math.max(0.05, Math.min(0.99, pct / 100.0)), w = Math.pow(pFrac, 1.2), obsTot = elapsedSec / pFrac;
      curRem = Math.max(5, (1.0 - w) * curBase + w * obsTot - elapsedSec);
      futureScale = (1.0 - w) + w * Math.max(0.5, Math.min(2.5, obsTot / curBase));
    }
    const futureRem = cEsts.slice(idx0 + 1).reduce((a, b) => a + b, 0) * futureScale;
    return Math.round(Math.max(idx0 < cTot - 1 ? 5 : 0, curRem + futureRem));
  };

  window.resolveQueueItemEstimate = function (t, scMatch, isRendering = false) {
    if (!t) return null;
    const bk = String(t.backend || "local").toLowerCase();
    const isChunkedScene = bk === "local" && Array.isArray(scMatch?.chunks) && scMatch.chunks.length >= 2;
    let scEst = null;
    if (isChunkedScene && (t.regime !== "chunked" || !Array.isArray(t.chunk_estimates)) && typeof window.estimateSceneRenderInfo === "function") {
      scEst = window.estimateSceneRenderInfo(scMatch);
    }
    const fmt = typeof window.formatDurationEstimate === "function" ? window.formatDurationEstimate : (s) => `${Math.round(s)}s`;
    const baseSec = scEst ? scEst.total_estimated_seconds : Number(t.estimated_seconds || 0);
    const baseStr = scEst ? scEst.total_estimated_formatted : (t.estimated_str || (baseSec > 0 ? fmt(baseSec) : ""));
    const chunkCount = scEst?.chunk_count || t.chunk_count || (isChunkedScene ? scMatch.chunks.length : 0);
    const chunkEstimates = scEst?.chunk_estimates || t.chunk_estimates || null;
    let outStr = baseStr;
    if (isRendering) {
      let liveSlot = null;
      if (window.state?._activeEngineJobs instanceof Map) {
        for (const j of window.state._activeEngineJobs.values()) {
          if (j?.running && t.filename && (j.filename === t.filename || j.stem === t.output_filename)) { liveSlot = j; break; }
        }
      }
      const taskSrc = liveSlot || (window.state?.activeRenderTask?.filename === t.filename ? window.state.activeRenderTask : t);
      const started = Number(liveSlot?.started_at || t.started_at || 0);
      const elapsedSec = started > 0 ? Math.max(0, (Date.now() / 1000) - started) : (window.state?.renderStartTime ? Math.max(0, (Date.now() - window.state.renderStartTime) / 1000) : 0);
      const chRem = chunkCount >= 2 ? window.computeChunkedRemainingSec(t, taskSrc, elapsedSec, { seconds: baseSec, chunkCount, chunkEstimates }) : null;
      if (chRem != null) outStr = fmt(chRem);
      else if (t.estimated_remaining_str && !scEst) outStr = t.estimated_remaining_str;
    }
    return {
      seconds: baseSec, str: outStr, isSplit: scEst ? scEst.is_split_window : Boolean(t.is_split_window),
      frames: scEst?.quantized_frames || t.frames || t.quantized_frames || "",
      regime: scEst?.regime || t.regime || "fast_vram", chunkCount, chunkEstimates,
    };
  };

  window.syncSeamlessChainLive = function (payload, kind) {
    if (!payload) return;
    const bridge = window._seamlessChainBridge;
    const fn = payload.filename || "";
    const stem = payload.output_filename || fn.replace(/\.(mp4|jpg|png|webp)$/i, "");
    const qMatch = _findLiveQueueMatch(fn, stem);
    if (qMatch && Number(qMatch.chunk_count) > 1) {
      const tag = _extractChunkTagFromReason(payload.reason || qMatch.reason) || qMatch.active_chunk;
      if (tag && tag.chunk_id) {
        qMatch.active_chunk = {
          ...(qMatch.active_chunk || {}),
          ...tag,
          pct: payload.pct !== undefined ? payload.pct : (qMatch.pct ?? qMatch.active_chunk?.pct),
          step: payload.step !== undefined ? payload.step : (qMatch.step ?? qMatch.active_chunk?.step),
          total_steps: payload.total_steps || qMatch.total_steps || qMatch.active_chunk?.total_steps,
          raw_phase: payload.raw_phase || payload.phase || qMatch.raw_phase || qMatch.active_chunk?.raw_phase,
        };
        if (window.state?._activeEngineJobs instanceof Map) {
          for (const j of window.state._activeEngineJobs.values()) {
            if (j && (j.filename === qMatch.filename || j.stem === qMatch.output_filename)) {
              j.active_chunk = qMatch.active_chunk;
              if (payload.reason && !j.reason) j.reason = payload.reason;
            }
          }
        }
        _promoteChunksProgress(qMatch, tag.chunk_id, kind === "[QUEUE_DONE]" ? "rendered" : "rendering", qMatch.active_chunk.pct);
        if (kind === "[QUEUE_DONE]") qMatch.active_chunk = null;
        const qRowPill = document.querySelector(`[data-q-chunk="${String(qMatch.scene_id || "").toUpperCase()}:${tag.chunk_id}"]`);
        if (qRowPill) {
          const pTxt = (qMatch.active_chunk?.pct != null && !Number.isNaN(Number(qMatch.active_chunk.pct))) ? ` ${Number(qMatch.active_chunk.pct).toFixed(0)}%` : "";
          qRowPill.className = `queue-chunk-pill ${kind === "[QUEUE_DONE]" ? "done" : "active"}`;
          qRowPill.textContent = kind === "[QUEUE_DONE]" ? `${tag.chunk_id.toUpperCase()} ✓` : `${tag.chunk_id.toUpperCase()} ⚡${pTxt}`;
        }
        const activeBadgeEl = document.querySelector(`tr[data-unit-sid="${String(qMatch.scene_id || "").toUpperCase()}"] .active-row-progress-badge`);
        if (activeBadgeEl && kind !== "[QUEUE_DONE]") {
          const pTxt = (qMatch.active_chunk?.pct != null && !Number.isNaN(Number(qMatch.active_chunk.pct))) ? ` ${Number(qMatch.active_chunk.pct).toFixed(0)}%` : "";
          const lbl = tag.chunk_total ? `Chunk ${tag.chunk_index || 1}/${tag.chunk_total}` : tag.chunk_id.toUpperCase();
          activeBadgeEl.textContent = `⚡ ${lbl}${pTxt}`;
        }
      }
    }

    const selIdx = window.state?.selectedSceneIdx;
    const curSc = (selIdx !== null && selIdx !== undefined) ? window.state?.projectData?.scenes?.[selIdx] : null;
    if (!curSc || !Array.isArray(curSc.chunks) || !curSc.chunks.length) return;
    const sidU = String(curSc.id || "").toUpperCase();
    const curQ = (qMatch && String(qMatch.scene_id || "").toUpperCase() === sidU) ? qMatch : bridge?.findQueueItem?.(curSc.id);
    if (qMatch && String(qMatch.scene_id || "").toUpperCase() !== sidU && kind !== "load") return;
    const sameScenePayload = !qMatch || String(qMatch.scene_id || "").toUpperCase() === sidU;
    const liveTag = (kind !== "[QUEUE_DONE]" && curQ)
      ? (curQ.active_chunk || (sameScenePayload ? _extractChunkTagFromReason(payload.reason) : null) || _extractChunkTagFromReason(curQ.reason))
      : null;
    const activeCid = liveTag?.chunk_id ? String(liveTag.chunk_id).toLowerCase() : "";
    const nextKey = activeCid ? `${curSc.id}:${activeCid}` : "";
    const cidChanged = Boolean(nextKey && nextKey !== _lastLiveChunkKey);
    if (nextKey) _lastLiveChunkKey = nextKey;
    else if (kind === "[QUEUE_DONE]" || (curQ && curQ.status !== "rendering")) _lastLiveChunkKey = "";

    const host = document.getElementById("seamlessChainHost");
    const hasCards = Boolean(host && host.querySelector("[data-chunk-card]"));
    const needQueueSyncFetch = kind === "load" && hasCards && (curQ?.chunks_progress || []).some((cp) => {
      const card = host.querySelector(`[data-chunk-card="${cp.id}"]`);
      return card && ((cp.status === "rendered" && !card.classList.contains("rendered")) || (cp.status !== "rendered" && card.classList.contains("rendered")) || (cp.status !== "rendering" && card.classList.contains("rendering")));
    });
    if (hasCards) bridge?.applyStatusesToDom?.(host, curSc, curQ);
    if (cidChanged || kind === "[QUEUE_DONE]" || needQueueSyncFetch || (!hasCards && (kind === "[QUEUE_ACTIVE]" || kind === "load") && activeCid)) {
      bridge?.fetchChunkStatus?.(curSc);
    }
  };

  window.handleChunksUpdatedSSE = function (line) {
    try {
      const bridge = window._seamlessChainBridge;
      const idx = line.indexOf("[CHUNKS_UPDATED]");
      const payload = idx >= 0 ? JSON.parse(line.slice(idx + 16).trim() || "{}") : {};
      if (payload.scene_id && payload.chunk_id && payload.state) {
        const sidU = String(payload.scene_id).toUpperCase();
        const cidL = String(payload.chunk_id).toLowerCase();
        const qItm = (window.state?.renderQueue || []).find((t) => String(t.scene_id || "").toUpperCase() === sidU && t.stage !== "anchor" && !t.pass);
        if (payload.state === "rendering") {
          const tag = { chunk_id: cidL, chunk_index: Number(payload.chunk_index || 1), chunk_total: Number(payload.chunk_total || 1) };
          if (qItm) {
            qItm.active_chunk = tag; qItm.pct = 0; qItm.step = 0;
            _promoteChunksProgress(qItm, cidL, "rendering", 0);
          }
          if (window.state?.activeRenderTask && qItm && window.state.activeRenderTask.filename === qItm.filename) {
            Object.assign(window.state.activeRenderTask, { active_chunk: tag, pct: 0, step: 0 });
          }
          if (window.state?._activeEngineJobs instanceof Map && qItm) {
            for (const j of window.state._activeEngineJobs.values()) {
              if (j && (j.filename === qItm.filename || j.stem === qItm.output_filename)) Object.assign(j, { active_chunk: tag, pct: 0, step: 0 });
            }
          }
          window.renderMultiEngineActiveLanes?.();
        } else if (payload.state === "rendered" && qItm) {
          if (String(qItm.active_chunk?.chunk_id || "").toLowerCase() === cidL) qItm.active_chunk = null;
          _promoteChunksProgress(qItm, cidL, "rendered");
        }
        bridge?.patchChunkStatus?.(sidU, cidL, payload.state);
      }
      const selIdx = window.state?.selectedSceneIdx;
      const curSc = (selIdx !== null && selIdx !== undefined) ? window.state?.projectData?.scenes?.[selIdx] : null;
      const isMidChunkRendered = Boolean(
        payload.chunk_id && payload.state === "rendered"
        && Number(payload.chunk_total || 0) > 1
        && Number(payload.chunk_index || 0) > 0
        && Number(payload.chunk_index || 0) < Number(payload.chunk_total || 0)
      );
      if (curSc && (!payload.scene_id || String(curSc.id || "").toUpperCase() === String(payload.scene_id || "").toUpperCase())) {
        const host = document.getElementById("seamlessChainHost");
        if (host && host.querySelector("[data-chunk-card]")) bridge?.applyStatusesToDom?.(host, curSc, bridge?.findQueueItem?.(curSc.id));
        bridge?.fetchChunkStatus?.(curSc);
        if (!payload.chunk_id || (payload.state === "rendered" && !isMidChunkRendered)) {
          window.refreshProjectAssets?.(true);
          if (!payload.chunk_id) bridge?.reloadPreview?.(curSc);
        }
      } else if (!payload.state || (payload.state === "rendered" && !isMidChunkRendered)) {
        window.refreshProjectAssets?.(true);
      }
      if (window.state?.currentSlug) window.loadProjectQueue?.(window.state.currentSlug);
      if (payload.scene_id && !payload.state) window.showToast?.(`🧩 Updated seamless chunks for ${payload.scene_id}.`);
    } catch (_) {}
  };

  let _trackedSeedSid = "";
  let _trackedSeedVal = null;

  function _getActiveScene() {
    const idx = window.state?.selectedSceneIdx;
    return (idx !== null && idx !== undefined) ? (window.state?.projectData?.scenes?.[idx] || null) : null;
  }

  function _syncChunkOverrideHints(sc) {
    if (!sc) return;
    if (_trackedSeedSid !== sc.id) {
      _trackedSeedSid = sc.id;
      _trackedSeedVal = sc.seed !== undefined && sc.seed !== null ? Number(sc.seed) : null;
    }
    const chunks = Array.isArray(sc.chunks) ? sc.chunks : [];
    const customPromptIds = chunks
      .map((c, i) => ((c?.prompt || "").trim() ? String(c.id || `c${i + 1}`).toUpperCase() : ""))
      .filter(Boolean);

    const promptGroup = document.getElementById("singlePromptGroup");
    const scenePromptEl = document.getElementById("scenePrompt");
    if (promptGroup && scenePromptEl) {
      let banner = document.getElementById("scenePromptChunkOverrideBanner");
      if (!banner) {
        banner = document.createElement("div");
        banner.id = "scenePromptChunkOverrideBanner";
        banner.style.cssText = "display:none;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px;margin-top:6px;padding:6px 9px;border-radius:6px;background:rgba(245,158,11,0.12);border:1px solid rgba(245,158,11,0.38);color:#fde68a;font-size:11px;";
        scenePromptEl.insertAdjacentElement("afterend", banner);
      }
      if (customPromptIds.length > 0) {
        banner.style.display = "flex";
        banner.innerHTML = "";
        const txt = document.createElement("span");
        txt.textContent = `🧩 Per-chunk prompt overrides active (${customPromptIds.join(", ")}) — chunks render their own prompts until cleared.`;
        const acts = document.createElement("span");
        acts.style.cssText = "display:inline-flex;gap:6px;flex-wrap:wrap;";
        const btnOpen = document.createElement("button");
        btnOpen.type = "button";
        btnOpen.className = "btn btn-sm";
        btnOpen.style.cssText = "font-size:10px;padding:2px 7px;";
        btnOpen.textContent = "Edit Chunks";
        btnOpen.addEventListener("click", () => {
          window.setInspectorSubtab?.("chunks");
          const tog = document.getElementById("seamlessChainToggle");
          if (tog && tog.textContent.includes("Expand")) tog.click();
          document.getElementById("seamlessChainHost")?.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
        });
        const btnClear = document.createElement("button");
        btnClear.type = "button";
        btnClear.className = "btn btn-sm";
        btnClear.style.cssText = "font-size:10px;padding:2px 7px;background:rgba(245,158,11,0.2);color:#fef3c7;border-color:rgba(245,158,11,0.45);";
        btnClear.textContent = "Use Scene Prompt";
        btnClear.disabled = Boolean(sc.locked);
        btnClear.addEventListener("click", () => {
          const cur = _getActiveScene();
          if (!cur || cur.locked || !Array.isArray(cur.chunks)) return;
          cur.chunks.forEach((c) => { if (c && typeof c === "object") c.prompt = ""; });
          window.markProjectDirty?.(true);
          window.redrawTimeline?.();
          window.recordHistorySnapshot?.(`Inherit scene prompt across ${cur.id} chunks`);
          window.renderSeamlessChainPanel?.(cur);
          window.showToast?.(`Cleared custom chunk prompts for ${cur.id} — chunks now inherit Scene Prompt.`);
        });
        acts.append(btnOpen, btnClear);
        banner.append(txt, acts);
      } else {
        banner.style.display = "none";
      }
    }

    const seedGrp = document.getElementById("singleSeedGroup");
    if (seedGrp) {
      let sHint = document.getElementById("sceneSeedChunkSyncBanner");
      if (!sHint) {
        sHint = document.createElement("div");
        sHint.id = "sceneSeedChunkSyncBanner";
        sHint.style.cssText = "display:none;align-items:center;justify-content:space-between;gap:4px;margin-top:3px;font-size:10px;color:#fcd34d;";
        seedGrp.appendChild(sHint);
      }
      const base = Number(sc.seed ?? 1000) || 1000;
      const diverged = chunks.some((c, i) => c?.seed !== undefined && c?.seed !== null && Number(c.seed) !== (base + i));
      if (chunks.length > 0 && diverged) {
        sHint.style.display = "flex";
        sHint.innerHTML = "";
        const lbl = document.createElement("span");
        lbl.textContent = "🧩 Chunk seeds differ";
        const btnSync = document.createElement("button");
        btnSync.type = "button";
        btnSync.className = "btn btn-sm";
        btnSync.style.cssText = "font-size:9px;padding:1px 5px;";
        btnSync.textContent = "Sync";
        btnSync.disabled = Boolean(sc.locked);
        btnSync.addEventListener("click", () => {
          const cur = _getActiveScene();
          if (!cur || cur.locked || !Array.isArray(cur.chunks)) return;
          const b = Number(cur.seed ?? 1000) || 1000;
          cur.chunks.forEach((c, i) => { if (c && typeof c === "object") c.seed = b + i; });
          window.markProjectDirty?.(true);
          window.recordHistorySnapshot?.(`Sync ${cur.id} chunk seeds to ${b}`);
          window.renderSeamlessChainPanel?.(cur);
          window.showToast?.(`Synced ${cur.chunks.length} chunk seeds on ${cur.id} to ${b}+i.`);
        });
        sHint.append(lbl, btnSync);
      } else {
        sHint.style.display = "none";
      }
    }
  }
  window.syncChunkOverrideHints = _syncChunkOverrideHints;

  document.getElementById("btnRandomSeed")?.addEventListener("click", () => {
    queueMicrotask(() => {
      const sc = _getActiveScene();
      if (!sc || sc.locked || !Array.isArray(sc.chunks) || !sc.chunks.length) return;
      const base = Number(sc.seed ?? 1000) || 1000;
      _trackedSeedSid = sc.id;
      _trackedSeedVal = base;
      sc.chunks.forEach((ch, idx) => {
        if (ch && typeof ch === "object" && ch.seed !== undefined && ch.seed !== null) ch.seed = base + idx;
      });
      window.renderSeamlessChainPanel?.(sc);
      window.showToast?.(`🎲 Rerolled ${sc.id} & ${sc.chunks.length} chunk seeds`);
    });
  });

  document.getElementById("sceneSeed")?.addEventListener("input", () => {
    queueMicrotask(() => {
      const sc = _getActiveScene();
      if (!sc || sc.locked || !Array.isArray(sc.chunks) || !sc.chunks.length) return;
      const prev = _trackedSeedSid === sc.id ? _trackedSeedVal : null;
      const next = Number(sc.seed ?? 1000) || 1000;
      _trackedSeedSid = sc.id;
      _trackedSeedVal = next;
      if (prev !== null && sc.chunks.every((c, i) => c?.seed === undefined || c?.seed === null || Number(c.seed) === prev + i)) {
        sc.chunks.forEach((c, i) => {
          if (c && typeof c === "object" && c.seed !== undefined && c.seed !== null) c.seed = next + i;
        });
      }
      window.renderSeamlessChainPanel?.(sc);
    });
  });

  document.getElementById("seamlessChainHost")?.addEventListener("change", () => {
    const sc = _getActiveScene();
    if (sc) _syncChunkOverrideHints(sc);
  });
})();
