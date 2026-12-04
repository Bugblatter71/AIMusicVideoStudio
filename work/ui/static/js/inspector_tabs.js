// Scene Inspector 4-Tab Controller (Render Settings | Prompt | Chunks | Takes)
(function () {
  "use strict";

  const VALID_TABS = ["render", "prompt", "chunks", "takes", "critique"];
  const STORAGE_KEY = "mvg_inspector_subtab_v1";
  let _activeTab = "render";
  let _initialized = false;
  let _trayObserver = null;

  function _readSavedTab() {
    try {
      const saved = typeof localStorage !== "undefined" ? localStorage.getItem(STORAGE_KEY) : null;
      return VALID_TABS.includes(saved) ? saved : "render";
    } catch (_) {
      return "render";
    }
  }

  function _getCurrentScene() {
    const idx = window.state?.selectedSceneIdx;
    return (idx !== null && idx !== undefined) ? (window.state?.projectData?.scenes?.[idx] || null) : null;
  }

  function _setBadge(id, text, toneClass) {
    const el = document.getElementById(id);
    if (!el) return;
    el.className = "insp-tab-badge";
    if (!text) {
      el.textContent = "";
      return;
    }
    el.textContent = text;
    el.classList.add("visible");
    if (toneClass) el.classList.add(toneClass);
  }

  function syncTakesEmptyStateUI() {
    const tray = document.getElementById("sceneTakesTray");
    const empty = document.getElementById("takesEmptyStateCard");
    if (!tray || !empty) return;
    const trayVisible = tray.style.display !== "none";
    empty.style.display = trayVisible ? "none" : "block";
  }

  function _autoSizeChunkPromptTextareas() {
    window.autoSizeChunkPromptTextareas?.();
  }

  function setInspectorSubtab(tabId, { persist = true } = {}) {
    const next = VALID_TABS.includes(tabId) ? tabId : "render";
    _activeTab = next;

    document.querySelectorAll("#inspectorTabsBar .insp-tab-btn[data-insp-tab]").forEach((btn) => {
      const on = btn.dataset.inspTab === next;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });

    document.querySelectorAll("#inspectorForm > .insp-tab-panel[data-insp-panel]").forEach((panel) => {
      const on = panel.dataset.inspPanel === next;
      panel.classList.toggle("active", on);
      panel.setAttribute("aria-hidden", on ? "false" : "true");
    });

    if (persist) {
      try {
        if (typeof localStorage !== "undefined") localStorage.setItem(STORAGE_KEY, next);
      } catch (_) {}
    }

    const sc = _getCurrentScene();
    if (next === "prompt") {
      window.resizeAllPromptTextareas?.();
      if (typeof requestAnimationFrame === "function") {
        requestAnimationFrame(() => window.resizeAllPromptTextareas?.());
      }
    } else if (next === "chunks") {
      window.setSeamlessChainCollapsed?.(false);
      if (sc) window.renderSeamlessChainPanel?.(sc, { forceFetch: true });
      _autoSizeChunkPromptTextareas();
      if (typeof requestAnimationFrame === "function") requestAnimationFrame(_autoSizeChunkPromptTextareas);
    } else if (next === "takes") {
      syncTakesEmptyStateUI();
      if (typeof requestAnimationFrame === "function") {
        requestAnimationFrame(() => window.syncVideoRoiOverlays?.(sc));
      }
    } else if (next === "critique") {
      if (sc) window.refreshCritiquePanel?.(sc, { fetchIfMissing: true });
    }
    if (sc) refreshInspectorTabBadges(sc);
  }

  function _countRenderOverrides(sc) {
    if (!sc) return 0;
    let n = 0;
    if (sc.renderer !== undefined && sc.renderer !== null && sc.renderer !== "") n++;
    if (sc.resolution !== undefined && sc.resolution !== null && sc.resolution !== "") n++;
    if (sc.spatial_upsampling !== undefined && sc.spatial_upsampling !== null && sc.spatial_upsampling !== "") n++;
    if (sc.backend) n++;
    if (sc.renderer_m || sc.renderer_f || sc.backend_m || sc.backend_f || sc.pass2_roi_mode) n++;
    if (sc.render_pad_start !== undefined || sc.render_pad_end !== undefined) n++;
    const f = sc.filters || {};
    const ff = f.ffmpeg || f.ffmpeg_filters || {};
    const eq = ff.eq || {};
    if (f.ai_refiners !== undefined || f.film_grain_intensity !== undefined) n++;
    if (ff.deband !== undefined || ff.cas !== undefined || ff.denoise !== undefined) n++;
    if (eq.brightness !== undefined || eq.contrast !== undefined || eq.saturation !== undefined) n++;
    return n;
  }

  function _refreshRenderHintAndBadges(sc) {
    const fBadges = document.getElementById("inspFiltersSummaryBadges");
    if (fBadges && typeof window.buildAdvSummaryBadgesHtml === "function") {
      fBadges.innerHTML = sc ? window.buildAdvSummaryBadgesHtml(sc) : "";
    }

    const hintEl = document.getElementById("inspMsrRenderHint");
    const hintText = document.getElementById("inspMsrRenderHintText");
    if (hintEl && hintText) {
      const refTitle = document.querySelector("#sceneDirectRefsHost .anchor-src-title")?.textContent?.trim() || "";
      if (sc && refTitle) {
        const refCnt = Array.isArray(sc.image_refs) ? sc.image_refs.filter(Boolean).length : 0;
        hintText.textContent = `${refTitle} (${refCnt} direct ref${refCnt === 1 ? "" : "s"}) — manage subjects in Prompt tab.`;
        hintEl.style.display = "flex";
      } else {
        hintEl.style.display = "none";
      }
    }

    const ovr = _countRenderOverrides(sc);
    _setBadge("inspTabBadgeRender", ovr > 0 ? `${ovr} ovr` : "", ovr > 0 ? "is-info" : "");
  }

  function _refreshPromptTabBadge(sc) {
    if (!sc) { _setBadge("inspTabBadgePrompt", ""); return; }
    const isMod = sc.prompt_mode === "components";
    const markers = (window.state?.projectData?.markers || []).filter(
      (m) => Number(m.time) >= Number(sc.start) - 0.05 && Number(m.time) <= Number(sc.end) + 0.05
    );
    const refCnt = Array.isArray(sc.image_refs) ? sc.image_refs.filter(Boolean).length : 0;
    const hasNeg = sc.negative_prompt_mode === "override" || Boolean((sc.negative_prompt || "").trim());
    const bits = [];
    if (isMod) bits.push("Mod");
    if (markers.length) bits.push(`🚩${markers.length}`);
    if (refCnt) bits.push(`📎${refCnt}`);
    if (sc.negative_prompt_mode === "override") bits.push("🚫Ovrd");
    else if (hasNeg) bits.push("🚫");
    const tone = markers.length ? "is-warn" : (isMod || refCnt ? "is-info" : "is-muted");
    _setBadge("inspTabBadgePrompt", bits.join(" · "), tone);
  }

  function _refreshChunksTabBadge(sc) {
    if (!sc) { _setBadge("inspTabBadgeChunks", ""); return; }
    const chunks = Array.isArray(sc.chunks) ? sc.chunks : [];
    const cont = String(sc.continue_from || "").trim();
    if (chunks.length > 0) {
      _setBadge("inspTabBadgeChunks", `${chunks.length}c${cont ? " 🔗" : ""}`, "is-info");
    } else if (cont) {
      _setBadge("inspTabBadgeChunks", `←${cont}`, "is-info");
    } else {
      _setBadge("inspTabBadgeChunks", "");
    }
  }

  function _refreshTakesTabBadge() {
    const tray = document.getElementById("sceneTakesTray");
    const trayOpen = tray && tray.style.display !== "none";
    const countTxt = document.getElementById("takesCountBadge")?.textContent?.trim() || "";
    const statusTxt = document.getElementById("clipStatusBadge")?.textContent?.trim() || "";
    const revertEl = document.getElementById("btnRevertSceneToRendered");
    const hasDrift = Boolean(revertEl && revertEl.style.display !== "none") || statusTxt === "Outdated";
    const match = countTxt.match(/^(\d+)/);
    const takeCount = match ? Number(match[1]) : 0;

    if (trayOpen && takeCount > 0) {
      _setBadge("inspTabBadgeTakes", `${takeCount}${hasDrift ? " ⚠" : " ★"}`, hasDrift ? "is-warn" : "is-purple");
    } else if (statusTxt === "Ready") {
      _setBadge("inspTabBadgeTakes", "Ready", "is-ok");
    } else if (statusTxt === "Outdated") {
      _setBadge("inspTabBadgeTakes", "Outdated", "is-warn");
    } else if (statusTxt === "Rendering") {
      _setBadge("inspTabBadgeTakes", "Live", "is-info");
    } else {
      _setBadge("inspTabBadgeTakes", "0", "is-muted");
    }
  }

  function refreshInspectorTabBadges(scOverride = null) {
    const sc = scOverride || _getCurrentScene();
    _refreshRenderHintAndBadges(sc);
    _refreshPromptTabBadge(sc);
    _refreshChunksTabBadge(sc);
    syncTakesEmptyStateUI();
    _refreshTakesTabBadge();
    window.refreshCritiqueTabBadge?.(sc);
  }

  function initInspectorTabs() {
    if (typeof document === "undefined") return;
    const bar = document.getElementById("inspectorTabsBar");
    if (!bar) return;

    if (bar.dataset.bound !== "1") {
      bar.dataset.bound = "1";
      bar.addEventListener("click", (e) => {
        const btn = e.target?.closest?.(".insp-tab-btn[data-insp-tab]");
        if (!btn) return;
        setInspectorSubtab(btn.dataset.inspTab);
      });
      bar.addEventListener("keydown", (e) => {
        const curBtn = e.target?.closest?.(".insp-tab-btn[data-insp-tab]");
        if (!curBtn) return;
        const idx = VALID_TABS.indexOf(curBtn.dataset.inspTab);
        if (idx < 0) return;
        if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
          e.preventDefault();
          const delta = e.key === "ArrowRight" ? 1 : -1;
          const targetId = VALID_TABS[(idx + delta + VALID_TABS.length) % VALID_TABS.length];
          setInspectorSubtab(targetId);
          bar.querySelector(`.insp-tab-btn[data-insp-tab="${targetId}"]`)?.focus();
        }
      });
      document.getElementById("btnJumpToPromptRefs")?.addEventListener("click", () => {
        setInspectorSubtab("prompt");
        document.getElementById("sceneDirectRefsHost")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      });
    }

    if (!_trayObserver && typeof MutationObserver === "function") {
      _trayObserver = new MutationObserver(() => {
        syncTakesEmptyStateUI();
        _refreshTakesTabBadge();
      });
      const opts = { attributes: true, attributeFilter: ["style"], childList: true, characterData: true, subtree: true };
      ["sceneTakesTray", "takesCountBadge", "clipStatusBadge", "btnRevertSceneToRendered", "sceneDirectRefsHost"].forEach((id) => {
        const node = document.getElementById(id);
        if (node) _trayObserver.observe(node, opts);
      });
    }

    const inspForm = document.getElementById("inspectorForm");
    if (inspForm && inspForm.dataset.tabSyncBound !== "1") {
      inspForm.dataset.tabSyncBound = "1";
      inspForm.addEventListener("change", () => refreshInspectorTabBadges());
    }

    if (!_initialized) {
      _initialized = true;
      setInspectorSubtab(_readSavedTab(), { persist: false });
    } else {
      refreshInspectorTabBadges();
    }
  }

  window.setInspectorSubtab = setInspectorSubtab;
  window.getActiveInspectorSubtab = () => _activeTab;
  window.refreshInspectorTabBadges = refreshInspectorTabBadges;
  window.syncTakesEmptyStateUI = syncTakesEmptyStateUI;
  window.initInspectorTabs = initInspectorTabs;

  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initInspectorTabs);
    else initInspectorTabs();
  }
})();
