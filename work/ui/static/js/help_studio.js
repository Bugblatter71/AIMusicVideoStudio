/**
 * Music Video Generation Studio — Onboarding Welcome Modal, Help Center & Contextual Triggers
 */
(function () {
  "use strict";

  const WELCOME_DONT_ASK_KEY = "mvg_welcome_dont_ask_v1";
  const GROUP_ORDER = ["Getting Started", "Workspace Tabs", "Sub-Windows & Tools"];

  let _activeTopicId = "getting-started";
  let _searchQuery = "";
  let _lastFocusedEl = null;
  let _welcomeShownThisLoad = false;
  let _shouldPulseHelpBtn = false;
  let _rafScheduled = false;
  let _observerReady = false;
  const _observedNodes = new WeakSet();

  const _esc = (s) =>
    window.escapeHtml
      ? window.escapeHtml(s)
      : String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const _fmtEscapedCode = (s) =>
    _esc(s).replace(/`([^`]+)`/g, "<code>$1</code>");

  const _fmtRichHtml = (s) =>
    String(s ?? "").replace(/`([^`]+)`/g, (_, inner) => `<code>${inner.replace(/<(?!\/?(?:b|i|code|strong|em|br)\b)/gi, "&lt;")}</code>`);

  function getWelcomeDontAsk() {
    try {
      return typeof localStorage !== "undefined" && localStorage.getItem(WELCOME_DONT_ASK_KEY) === "1";
    } catch (_) {
      return false;
    }
  }

  function setWelcomeDontAsk(flag) {
    try {
      if (typeof localStorage === "undefined") return;
      if (flag) localStorage.setItem(WELCOME_DONT_ASK_KEY, "1");
      else localStorage.removeItem(WELCOME_DONT_ASK_KEY);
    } catch (_) {}
  }

  function _getTopicsMap() {
    return (typeof window !== "undefined" && window.MVG_HELP_TOPICS) || {};
  }

  function _mountTargetParentForOverlay() {
    const fs = typeof document !== "undefined" ? document.fullscreenElement : null;
    return fs || (typeof document !== "undefined" ? document.body : null);
  }

  function _syncFullscreenHost(el) {
    const targetParent = _mountTargetParentForOverlay();
    if (el && targetParent && el.parentElement !== targetParent) {
      targetParent.appendChild(el);
    }
  }

  function _isVisible(el) {
    if (!el || !el.style) return false;
    if (el.style.display === "none" || el.style.display === "") return false;
    return true;
  }

  function resolveContextHelpTopic() {
    const modalTopics = [
      ["anchorTakeLightboxModal", "sub-take-lightbox"],
      ["charMaskModalOverlay", "sub-char-mask"],
      ["anchorTakesGalleryModal", "sub-anchor-gallery"],
      ["cropClipModalOverlay", "sub-crop-clip"],
      ["comboWarningModal", "sub-model-compat"],
      ["checkpointsModal", "sub-checkpoints"],
      ["markerModal", "sub-marker-modal"],
      ["splitSceneModal", "sub-split-scene"],
    ];
    for (const [id, topic] of modalTopics) {
      if (_isVisible(document.getElementById(id))) return topic;
    }
    const activeTab = document.querySelector?.(".tab-btn.active")?.dataset?.tab;
    if (activeTab && _getTopicsMap()[`tab-${activeTab}`]) return `tab-${activeTab}`;
    return "getting-started";
  }

  function _pulseMainHelpButton() {
    const btn = document.getElementById("btnMainHelp");
    if (!btn) return;
    btn.classList.remove("is-help-pulse");
    void btn.offsetWidth;
    btn.classList.add("is-help-pulse");
    setTimeout(() => btn.classList.remove("is-help-pulse"), 1900);
  }

  function _buildChecklistHtml() {
    const data = window.state?.projectData;
    if (!data) return "";
    const assets = window.state?.assets || {};
    const scenes = Array.isArray(data.scenes) ? data.scenes : [];
    const anchors = Array.isArray(data.anchors) ? data.anchors : [];
    const clips = assets.clips || {};
    const chars = window.state?.charactersData || data.characters || {};
    const hasAudio = Boolean(data.project?.master_audio || (assets.audio_files || []).length);
    const hasChars = Object.keys(chars).length > 0;
    const hasAnchors = anchors.length > 0 || Object.keys(assets.anchors || {}).length > 0;
    const hasClips = Object.keys(clips).length > 0;
    const hasMaster = (assets.master_videos || []).length > 0;

    const checks = [
      { done: Boolean(window.state?.currentSlug), label: "1. Project Loaded", tab: "settings" },
      { done: hasAudio, label: "2. Song Audio Found", tab: "settings" },
      { done: hasChars, label: "3. Characters / Refs (Optional)", tab: "characters" },
      { done: hasAnchors, label: "4. Anchors Prepared", tab: "anchors" },
      { done: scenes.length > 0, label: `5. Scenes Timed (${scenes.length})`, tab: "scenes" },
      { done: hasClips, label: `6. Clips Rendered (${Object.keys(clips).length})`, tab: "console" },
      { done: hasMaster, label: "7. Master Video Ready", tab: "master" },
    ];
    return `
      <div class="help-checklist-box">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
          <strong style="font-size:12.5px;color:#e2e8f0;">Current Project Status: <code>${_esc(data.project?.name || window.state?.currentSlug || "Project")}</code></strong>
          <span style="font-size:11px;color:#94a3b8;">Click any step to jump directly to that view</span>
        </div>
        <div class="help-checklist-grid">
          ${checks
            .map(
              (c) => `
            <div class="help-check-item${c.done ? " is-done" : ""}">
              <span>${c.done ? "✅" : "○"} ${_esc(c.label)}</span>
              <button type="button" class="btn-mini" data-help-jump="${_esc(c.tab)}" style="font-size:10px;padding:1px 6px;">Go</button>
            </div>`
            )
            .join("")}
        </div>
      </div>`;
  }

  function _collectFigureSearchText(fig) {
    if (!fig) return [];
    const leg = Array.isArray(fig.legend) ? fig.legend.flatMap((x) => [x.label, x.desc]) : [];
    return [fig.caption, ...leg];
  }

  function _topicMatchesSearch(topic, q) {
    if (!q) return true;
    const hay = [
      topic.title,
      topic.summary,
      topic.workflowRole,
      topic.callout,
      ..._collectFigureSearchText(topic.figure),
      ..._collectFigureSearchText(topic.secondaryFigure),
      ...(topic.cards || []).flatMap((c) => [c.title, ...(c.bullets || [])]),
      ...(topic.steps || []).flatMap((s) => [s.step, s.title, ...(s.bullets || [])]),
    ]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return hay.includes(q);
  }

  function _ensureZoomOverlayDom() {
    let ov = document.getElementById("helpImgZoomOverlay");
    if (ov) return ov;
    ov = document.createElement("div");
    ov.id = "helpImgZoomOverlay";
    ov.className = "help-img-zoom-overlay";
    ov.setAttribute("role", "dialog");
    ov.setAttribute("aria-modal", "true");
    ov.innerHTML = `
      <img id="helpImgZoomImg" src="" alt="">
      <div class="help-img-zoom-caption">
        <span id="helpImgZoomText"></span>
        <button type="button" class="btn btn-sm" id="btnCloseHelpZoom" style="padding:2px 9px;font-size:11px;">✕ Close (Esc)</button>
      </div>`;
    document.body.appendChild(ov);
    ov.addEventListener("click", (e) => {
      if (e.target === ov || e.target?.id === "btnCloseHelpZoom" || e.target?.id === "helpImgZoomImg") closeHelpImageZoom();
    });
    return ov;
  }

  function openHelpImageZoom(src, caption = "") {
    if (!src) return;
    const ov = _ensureZoomOverlayDom();
    _syncFullscreenHost(ov);
    const im = ov.querySelector("#helpImgZoomImg");
    const cap = ov.querySelector("#helpImgZoomText");
    if (im) { im.src = src; im.alt = caption || "Help Diagram"; }
    if (cap) cap.textContent = caption || "Click image or press Esc to close";
    ov.style.display = "flex";
    ov.querySelector("#btnCloseHelpZoom")?.focus?.();
  }

  function closeHelpImageZoom() {
    const ov = document.getElementById("helpImgZoomOverlay");
    if (!ov || ov.style.display === "none") return;
    ov.style.display = "none";
    if (document.body && ov.parentElement !== document.body) {
      document.body.appendChild(ov);
    }
  }

  function _buildFigureHtml(fig) {
    if (!fig || !fig.src) return "";
    const legHtml = Array.isArray(fig.legend) && fig.legend.length
      ? `<div class="help-legend-grid">${fig.legend
          .map(
            (item) => `
          <div class="help-legend-item">
            <span class="help-legend-num${item.amber ? " is-amber" : ""}">${_esc(item.num)}</span>
            <div><b>${_fmtEscapedCode(item.label)}:</b> ${_fmtEscapedCode(item.desc)}</div>
          </div>`
          )
          .join("")}</div>`
      : "";
    return `
      <div class="help-figure-card">
        <div class="help-figure-bar">
          <span>🖼️ ${_fmtEscapedCode(fig.caption || "Interactive Visual Guide")}</span>
          <button type="button" class="help-figure-zoom-btn" data-help-zoom-src="${_esc(fig.src)}" data-help-zoom-cap="${_esc(fig.caption || "")}">🔍 Enlarge Diagram</button>
        </div>
        <div class="help-figure-img-wrap" data-help-zoom-src="${_esc(fig.src)}" data-help-zoom-cap="${_esc(fig.caption || "")}" title="Click diagram to enlarge">
          <img src="${_esc(fig.src)}" alt="${_esc(fig.caption || "Studio Diagram")}" loading="lazy">
        </div>
        ${legHtml}
      </div>`;
  }

  function _ensureHelpModalDom() {
    let overlay = document.getElementById("helpCenterModal");
    if (overlay) return overlay;
    overlay = document.createElement("div");
    overlay.id = "helpCenterModal";
    overlay.className = "help-center-overlay";
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-modal", "true");
    overlay.setAttribute("aria-labelledby", "helpCenterTitle");
    overlay.innerHTML = `
      <div class="help-center-modal">
        <div class="help-center-header">
          <div style="display:flex;align-items:center;gap:10px;min-width:0;">
            <span style="font-size:18px;">📘</span>
            <h3 id="helpCenterTitle" style="margin:0;font-size:15.5px;font-weight:700;color:#f8fafc;">Music Video Generation Studio — Workflow &amp; Help Guide</h3>
          </div>
          <div style="display:flex;align-items:center;gap:8px;">
            <input type="search" id="helpSearchInput" class="help-center-search" placeholder="Search help topics (e.g. mask, duet, anchor)..." aria-label="Search help topics">
            <button type="button" class="btn btn-sm" id="btnCloseHelpCenter" style="font-size:13px;padding:4px 10px;">✕ Close</button>
          </div>
        </div>
        <div class="help-center-body">
          <nav class="help-sidebar" id="helpSidebarNav" aria-label="Help Topics"></nav>
          <section class="help-content-pane" id="helpContentPane"></section>
        </div>
        <div class="help-center-footer">
          <label style="display:inline-flex;align-items:center;gap:7px;cursor:pointer;color:#cbd5e1;">
            <input type="checkbox" id="chkHelpShowWelcomeOnStart" style="width:14px;height:14px;padding:0;accent-color:#38bdf8;">
            <span>Show welcome guide prompt on app startup</span>
          </label>
          <div style="display:flex;align-items:center;gap:10px;">
            <span>Shortcut: <code>F1</code> opens contextual help</span>
            <button type="button" class="btn btn-sm btn-primary" id="btnDoneHelpCenter" style="padding:4px 12px;font-size:12px;">Got It</button>
          </div>
        </div>
      </div>`;
    document.body.appendChild(overlay);

    overlay.addEventListener("click", (e) => {
      if (e.target === overlay) closeHelpCenter();
    });
    overlay.querySelector("#btnCloseHelpCenter")?.addEventListener("click", closeHelpCenter);
    overlay.querySelector("#btnDoneHelpCenter")?.addEventListener("click", closeHelpCenter);
    const searchInp = overlay.querySelector("#helpSearchInput");
    searchInp?.addEventListener("input", () => {
      _searchQuery = String(searchInp.value || "").trim().toLowerCase();
      _renderHelpCenter();
    });
    const chkStart = overlay.querySelector("#chkHelpShowWelcomeOnStart");
    chkStart?.addEventListener("change", () => {
      setWelcomeDontAsk(!chkStart.checked);
    });
    overlay.addEventListener("click", (e) => {
      const navBtn = e.target?.closest?.("[data-help-topic-id]");
      if (navBtn) {
        _activeTopicId = navBtn.dataset.helpTopicId;
        _renderHelpCenter();
        const pane = document.getElementById("helpContentPane");
        if (pane) pane.scrollTop = 0;
        return;
      }
      const jumpBtn = e.target?.closest?.("[data-help-jump]");
      if (jumpBtn) {
        const tab = jumpBtn.dataset.helpJump;
        closeHelpCenter();
        if (tab && typeof window.switchTab === "function") window.switchTab(tab);
        return;
      }
      const zoomEl = e.target?.closest?.("[data-help-zoom-src]");
      if (zoomEl) {
        openHelpImageZoom(zoomEl.dataset.helpZoomSrc, zoomEl.dataset.helpZoomCap || "");
      }
    });
    return overlay;
  }

  function _renderHelpCenter() {
    const overlay = _ensureHelpModalDom();
    const topics = _getTopicsMap();
    const navEl = overlay.querySelector("#helpSidebarNav");
    const paneEl = overlay.querySelector("#helpContentPane");
    const chkStart = overlay.querySelector("#chkHelpShowWelcomeOnStart");
    if (chkStart) chkStart.checked = !getWelcomeDontAsk();

    const entries = Object.entries(topics);
    const filteredIds = new Set(entries.filter(([, t]) => _topicMatchesSearch(t, _searchQuery)).map(([id]) => id));
    if (!topics[_activeTopicId]) _activeTopicId = entries[0]?.[0] || "getting-started";

    const groups = [];
    GROUP_ORDER.forEach((g) => {
      const items = entries.filter(([id, t]) => t.group === g && filteredIds.has(id));
      if (items.length) groups.push([g, items]);
    });
    entries.forEach(([id, t]) => {
      if (!GROUP_ORDER.includes(t.group) && filteredIds.has(id)) {
        let gEntry = groups.find(([g]) => g === t.group);
        if (!gEntry) {
          gEntry = [t.group || "Other", []];
          groups.push(gEntry);
        }
        gEntry[1].push([id, t]);
      }
    });

    if (navEl) {
      navEl.innerHTML = groups.length
        ? groups
            .map(
              ([grp, items]) => `
          <div>
            <div class="help-group-label">${_esc(grp)}</div>
            ${items
              .map(
                ([id, t]) => `
              <button type="button" class="help-nav-item${id === _activeTopicId ? " active" : ""}" data-help-topic-id="${_esc(id)}">
                <span>${t.icon || "•"}</span>
                <span>${_esc(t.title)}</span>
              </button>`
              )
              .join("")}
          </div>`
            )
            .join("")
        : `<div style="padding:14px;font-size:12px;color:#94a3b8;">No matching help topics found.</div>`;
    }

    const cur = topics[_activeTopicId];
    if (!paneEl || !cur) return;

    const stepsHtml = Array.isArray(cur.steps)
      ? `<div class="help-card-list">${cur.steps
          .map(
            (s) => `
          <div class="help-step-card">
            <div class="help-step-top">
              <div class="help-step-title"><span style="color:#38bdf8;margin-right:6px;">${_esc(s.step)}:</span>${_esc(s.title)}</div>
              ${s.tab ? `<button type="button" class="help-jump-btn" data-help-jump="${_esc(s.tab)}">${_esc(s.jumpLabel || "Open Tab →")}</button>` : ""}
            </div>
            <ul>${(s.bullets || []).map((b) => `<li>${_fmtRichHtml(b)}</li>`).join("")}</ul>
          </div>`
          )
          .join("")}</div>`
      : "";

    const cardsHtml = Array.isArray(cur.cards)
      ? `<div class="help-card-list">${cur.cards
          .map(
            (c) => `
          <div class="help-step-card">
            <div class="help-step-top"><div class="help-step-title">${_esc(c.title)}</div></div>
            <ul>${(c.bullets || []).map((b) => `<li>${_fmtRichHtml(b)}</li>`).join("")}</ul>
          </div>`
          )
          .join("")}</div>`
      : "";

    paneEl.innerHTML = `
      <div class="help-topic-kicker">${_esc(cur.group || "Guide")}</div>
      <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;">
        <h2 class="help-topic-title">${cur.icon || ""} ${_esc(cur.title)}</h2>
        ${cur.jumpTab ? `<button type="button" class="help-jump-btn" data-help-jump="${_esc(cur.jumpTab)}">${_esc(cur.jumpLabel || "Open View →")}</button>` : ""}
      </div>
      <p class="help-topic-summary">${_fmtEscapedCode(cur.summary)}</p>
      ${cur.workflowRole ? `<div class="help-callout">${_fmtRichHtml(cur.workflowRole)}</div>` : ""}
      ${cur.callout ? `<div class="help-callout">${_fmtRichHtml(cur.callout)}</div>` : ""}
      ${cur.showChecklist ? _buildChecklistHtml() : ""}
      ${_buildFigureHtml(cur.figure)}
      ${stepsHtml}
      ${_buildFigureHtml(cur.secondaryFigure)}
      ${cardsHtml}
    `;
  }

  function openHelpTopic(topicId = "getting-started") {
    const topics = _getTopicsMap();
    _activeTopicId = topics[topicId] ? topicId : "getting-started";
    _lastFocusedEl = document.activeElement;
    const overlay = _ensureHelpModalDom();
    _syncFullscreenHost(overlay);
    _renderHelpCenter();
    overlay.style.display = "flex";
    const pane = overlay.querySelector("#helpContentPane");
    if (pane) pane.scrollTop = 0;
    overlay.querySelector("#btnCloseHelpCenter")?.focus?.();
  }

  function closeHelpCenter() {
    const overlay = document.getElementById("helpCenterModal");
    if (!overlay || overlay.style.display === "none") return;
    overlay.style.display = "none";
    if (document.body && overlay.parentElement !== document.body) {
      document.body.appendChild(overlay);
    }
    if (_shouldPulseHelpBtn) {
      _shouldPulseHelpBtn = false;
      _pulseMainHelpButton();
    }
    _lastFocusedEl?.focus?.();
    _lastFocusedEl = null;
  }

  function _ensureWelcomeModalDom() {
    let overlay = document.getElementById("welcomeModal");
    if (overlay) return overlay;
    overlay = document.createElement("div");
    overlay.id = "welcomeModal";
    overlay.className = "help-welcome-overlay";
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-modal", "true");
    overlay.setAttribute("aria-labelledby", "welcomeModalTitle");
    overlay.innerHTML = `
      <div class="help-welcome-card">
        <div class="help-welcome-header">
          <div>
            <span class="help-welcome-badge">First-Run Quick Start</span>
            <h3 id="welcomeModalTitle" style="margin:0;font-size:17px;font-weight:700;color:#f8fafc;">Welcome to Music Video Generation Studio</h3>
          </div>
          <button type="button" class="help-welcome-close" id="btnWelcomeClose" aria-label="Close welcome dialog">&times;</button>
        </div>
        <div class="help-welcome-body">
          <p>Turn your song and character references into timeline-locked AI video scenes, refine takes, and export an audio-synced Master Video.</p>
          <p>Would you like a guided tour of the basics and full workflow to help you get started?</p>
          <div class="help-welcome-pillars">
            <div class="help-welcome-pillar"><strong>❓ Main Help Guide</strong>Step-by-step workflow from New Project to finished MP4 in the top bar.</div>
            <div class="help-welcome-pillar"><strong>ⓘ Contextual ? Buttons</strong>Click <b>?</b> on any tab or pop-up tool window (or press <code>F1</code>) for targeted tips.</div>
          </div>
          <label class="help-welcome-dontask">
            <input type="checkbox" id="chkWelcomeDontAsk">
            <span>Don't ask again</span>
          </label>
        </div>
        <div class="help-welcome-footer">
          <button type="button" class="btn" id="btnWelcomeNo">No, Thanks</button>
          <button type="button" class="btn btn-primary" id="btnWelcomeYes">Yes, Show Me the Guide</button>
        </div>
      </div>`;
    document.body.appendChild(overlay);

    const dismiss = (openGuide) => {
      const dontAsk = Boolean(document.getElementById("chkWelcomeDontAsk")?.checked);
      if (dontAsk) setWelcomeDontAsk(true);
      overlay.style.display = "none";
      if (openGuide) {
        _shouldPulseHelpBtn = true;
        openHelpTopic("getting-started");
      }
    };
    overlay.addEventListener("click", (e) => { if (e.target === overlay) dismiss(false); });
    overlay.querySelector("#btnWelcomeClose")?.addEventListener("click", () => dismiss(false));
    overlay.querySelector("#btnWelcomeNo")?.addEventListener("click", () => dismiss(false));
    overlay.querySelector("#btnWelcomeYes")?.addEventListener("click", () => dismiss(true));
    return overlay;
  }

  function showWelcomePopup(force = false) {
    if (!force && getWelcomeDontAsk()) return false;
    const overlay = _ensureWelcomeModalDom();
    const chk = overlay.querySelector("#chkWelcomeDontAsk");
    if (chk) chk.checked = false;
    overlay.style.display = "flex";
    overlay.querySelector("#btnWelcomeYes")?.focus?.();
    return true;
  }

  function _mkHelpTrigger(topicId, titleText) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "help-btn-icon";
    btn.dataset.helpTrigger = topicId;
    btn.textContent = "?";
    btn.title = titleText || "Open help for this screen (F1)";
    btn.setAttribute("aria-label", titleText || "Help");
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      openHelpTopic(topicId);
    });
    return btn;
  }

  function _appendHelp(parent, topicId, title) {
    if (!parent || parent.querySelector?.(`[data-help-trigger="${topicId}"]`)) return;
    parent.appendChild(_mkHelpTrigger(topicId, title));
  }

  function _mountPairBeforeClose(headerEl, closeBtnId, topicId, title) {
    if (!headerEl || headerEl.querySelector?.(`[data-help-trigger="${topicId}"]`)) return;
    const closeBtn = headerEl.querySelector?.(`#${closeBtnId}`) || document.getElementById(closeBtnId);
    if (!closeBtn || !closeBtn.parentElement) {
      _appendHelp(headerEl, topicId, title);
      return;
    }
    if (closeBtn.parentElement.classList?.contains("help-modal-actions-pair")) {
      closeBtn.parentElement.insertBefore(_mkHelpTrigger(topicId, title), closeBtn);
      return;
    }
    const pair = document.createElement("div");
    pair.className = "help-modal-actions-pair";
    closeBtn.parentElement.insertBefore(pair, closeBtn);
    pair.appendChild(_mkHelpTrigger(topicId, title));
    pair.appendChild(closeBtn);
  }

  function _observeDirectChildren(el) {
    if (!el || typeof MutationObserver === "undefined" || _observedNodes.has(el)) return;
    _observedNodes.add(el);
    new MutationObserver(() => _scheduleMount()).observe(el, { childList: true, subtree: false });
  }

  function mountAllHelpTriggers() {
    _appendHelp(document.querySelector("#timelineTop .transport-bar > div:last-child"), "tab-timeline", "Help: Timeline & Shortcuts");
    _appendHelp(document.querySelector("#sceneInspector > div:first-child"), "sub-inspector", "Help: Scene Inspector");
    _appendHelp(document.querySelector("#tab-scenes .scenes-tab-toolbar .scenes-toolbar-group:last-child"), "tab-scenes", "Help: Scenes Batch Editor");
    _appendHelp(document.querySelector("#tab-characters > div:first-child > div:last-child"), "tab-characters", "Help: Characters & Reference Library");
    _appendHelp(document.querySelector("#tab-anchors > div:first-child > div:last-child"), "tab-anchors", "Help: Stage 1 Scene Anchors");
    _appendHelp(document.querySelector("#tab-console .console-actions"), "tab-console", "Help: Render Queue & Logs");
    _appendHelp(document.querySelector("#tab-master .master-tab-actions"), "tab-master", "Help: Master Video & Stitching");

    const settingsTab = document.getElementById("tab-settings");
    if (settingsTab && !settingsTab.querySelector('[data-help-trigger="tab-settings"]')) {
      const h2 = settingsTab.querySelector("h2");
      if (h2 && !h2.parentElement?.classList?.contains("help-settings-heading-row")) {
        const row = document.createElement("div");
        row.className = "help-settings-heading-row";
        const wrap = document.createElement("div");
        const pDesc = h2.nextElementSibling?.tagName === "P" ? h2.nextElementSibling : null;
        h2.parentElement.insertBefore(row, h2);
        wrap.appendChild(h2);
        if (pDesc) {
          pDesc.style.marginBottom = "0";
          wrap.appendChild(pDesc);
        }
        row.appendChild(wrap);
        row.appendChild(_mkHelpTrigger("tab-settings", "Help: Project & Model Settings"));
      }
    }

    const falHdr = document.querySelector("#falSettingsSection > div:first-child");
    if (falHdr && !falHdr.querySelector('[data-help-trigger="sub-cloud"]')) {
      const right = document.createElement("div");
      right.className = "help-modal-actions-pair";
      const badge = document.getElementById("falKeyStatusBadge");
      if (badge && badge.parentElement === falHdr) {
        falHdr.insertBefore(right, badge);
        right.appendChild(badge);
      } else {
        falHdr.appendChild(right);
      }
      right.appendChild(_mkHelpTrigger("sub-cloud", "Help: Cloud Rendering & Routing"));
    }

    _mountPairBeforeClose(document.querySelector("#checkpointsModal > div > div:first-child"), "btnCloseCheckpointsModal", "sub-checkpoints", "Help: Checkpoints Vault");
    _mountPairBeforeClose(document.querySelector("#markerModal > div > div:first-child"), "btnMarkerModalClose", "sub-marker-modal", "Help: Timeline Marker Editor");
    _mountPairBeforeClose(document.querySelector("#splitSceneModal > div > div:first-child"), "btnSplitModalClose", "sub-split-scene", "Help: Split Scene");
    _mountPairBeforeClose(document.querySelector("#comboWarningModal > div > div:first-child"), "btnComboWarnClose", "sub-model-compat", "Help: Compatibility Warnings");
    _mountPairBeforeClose(document.querySelector("#charMaskModalOverlay .char-mask-header"), "btnCloseCharMaskModal", "sub-char-mask", "Help: Mask & Extraction Studio");
    _mountPairBeforeClose(document.querySelector("#cropClipModalOverlay > div > div:first-child"), "btnCloseCropModal", "sub-crop-clip", "Help: Capture Ref From Clip");
    _mountPairBeforeClose(document.querySelector("#lipSyncRepairBar > div:first-child"), "btnCloseLipSyncRepair", "sub-duet-repair", "Help: Lip-Sync & ROI Repair");

    const galleryOverlay = document.getElementById("anchorTakesGalleryModal");
    if (galleryOverlay) {
      _observeDirectChildren(galleryOverlay);
      _mountPairBeforeClose(galleryOverlay.querySelector(".anchor-gallery-header > div:last-child"), "btnCloseAnchorGallery", "sub-anchor-gallery", "Help: Anchor Takes Gallery");
    }

    const lbOverlay = document.getElementById("anchorTakeLightboxModal");
    if (lbOverlay) {
      _observeDirectChildren(lbOverlay);
      _mountPairBeforeClose(lbOverlay.querySelector(".take-lightbox-topbar > div:last-child"), "btnLightboxClose", "sub-take-lightbox", "Help: Take Lightbox Viewer");
    }

    _appendHelp(document.querySelector("#sceneTakesTray > div:first-child"), "sub-scene-takes", "Help: Scene Takes Vault & Upscale");
    const clipHdr = document.querySelector("#sceneClipPreviewPane > div:first-child");
    if (clipHdr && !clipHdr.querySelector('[data-help-trigger="sub-clip-import"]')) {
      _appendHelp(clipHdr.firstElementChild || clipHdr, "sub-clip-import", "Help: Rendered Clip Preview & Import");
    }

    ["tab-scenes", "tab-settings", "sceneTakesTray"].forEach((id) => _observeDirectChildren(document.getElementById(id)));
  }

  function _scheduleMount() {
    if (_rafScheduled) return;
    _rafScheduled = true;
    const run = () => {
      _rafScheduled = false;
      mountAllHelpTriggers();
    };
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(run);
    else setTimeout(run, 0);
  }

  function _installCaptureKeyHandler() {
    if (window._mvgHelpKeysBound) return;
    window._mvgHelpKeysBound = true;
    window.addEventListener(
      "keydown",
      (e) => {
        const zoomEl = document.getElementById("helpImgZoomOverlay");
        const helpEl = document.getElementById("helpCenterModal");
        const welEl = document.getElementById("welcomeModal");
        const zoomOpen = _isVisible(zoomEl);
        const helpOpen = _isVisible(helpEl);
        const welOpen = _isVisible(welEl);

        if (zoomOpen || helpOpen || welOpen) {
          if (e.key === "Escape") {
            e.preventDefault();
            e.stopImmediatePropagation();
            if (zoomOpen) closeHelpImageZoom();
            else if (helpOpen) closeHelpCenter();
            else document.getElementById("btnWelcomeNo")?.click?.();
            return;
          }
          const inInput = /^(INPUT|TEXTAREA|SELECT)$/i.test(e.target?.tagName || "");
          if (!inInput && ["Space", "KeyM", "KeyS", "Delete", "Backspace"].includes(e.code)) {
            e.stopImmediatePropagation();
          }
          return;
        }
        if (e.key === "F1") {
          e.preventDefault();
          e.stopImmediatePropagation();
          openHelpTopic(resolveContextHelpTopic());
        }
      },
      true
    );
  }

  function _initHelpSystem() {
    document.getElementById("btnMainHelp")?.addEventListener("click", () => openHelpTopic("getting-started"));
    _installCaptureKeyHandler();
    mountAllHelpTriggers();

    if (!_observerReady && typeof MutationObserver !== "undefined" && document.body) {
      _observerReady = true;
      new MutationObserver(() => _scheduleMount()).observe(document.body, { childList: true, subtree: false });
    }
    document.addEventListener?.("fullscreenchange", () => {
      const overlay = document.getElementById("helpCenterModal");
      const zoomOv = document.getElementById("helpImgZoomOverlay");
      if (_isVisible(overlay)) _syncFullscreenHost(overlay);
      if (_isVisible(zoomOv)) _syncFullscreenHost(zoomOv);
    });

    const triggerInitialWelcome = () => {
      _scheduleMount();
      if (_welcomeShownThisLoad) return;
      _welcomeShownThisLoad = true;
      showWelcomePopup(false);
    };
    window.addEventListener?.("projectLoaded", () => _scheduleMount());
    window.addEventListener?.("projectLoaded", triggerInitialWelcome, { once: true });
    setTimeout(() => {
      if (!_welcomeShownThisLoad) triggerInitialWelcome();
    }, 650);
  }

  window.openHelpTopic = openHelpTopic;
  window.closeHelpCenter = closeHelpCenter;
  window.openHelpImageZoom = openHelpImageZoom;
  window.closeHelpImageZoom = closeHelpImageZoom;
  window.showWelcomePopup = showWelcomePopup;
  window.mountAllHelpTriggers = mountAllHelpTriggers;
  window.resolveContextHelpTopic = resolveContextHelpTopic;

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", _initHelpSystem);
  } else {
    _initHelpSystem();
  }
})();
