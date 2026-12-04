// ============================================================================
// Auto-Critique Session Wake Toggle & Project Retry Limits Controls
// ============================================================================
(function () {
  const DEFAULT_SCENE_RETRIES = 2;
  const DEFAULT_ANCHOR_RETRIES = 3;
  let _lastWakeStatus = null;

  if (typeof window !== "undefined" && typeof window.fetch === "function" && !window._mvgFetchMtimeWrapped) {
    const _origFetch = window.fetch.bind(window);
    window._mvgFetchMtimeWrapped = true;
    window.fetch = async (input, init) => {
      const res = await _origFetch(input, init);
      try {
        const meth = String(init?.method || (typeof Request !== "undefined" && input instanceof Request ? input.method : "GET")).toUpperCase();
        const mtHdr = res?.headers?.get?.("X-Config-Mtime");
        if (res.ok && mtHdr && (meth === "POST" || meth === "PUT") && window.state) {
          const parsedMt = parseFloat(mtHdr);
          if (Number.isFinite(parsedMt)) window.state.projectConfigMtime = parsedMt;
        }
      } catch (_) {}
      return res;
    };
  }

  function _slug() {
    return window.state?.currentSlug || "";
  }

  function _clampRetries(val, fallback) {
    const n = parseInt(val, 10);
    if (!Number.isFinite(n)) return fallback;
    return Math.max(0, Math.min(20, n));
  }

  function ensureWakeToggleDom() {
    if (document.getElementById("agentWakeToggleWrap")) return;
    const actions = document.querySelector("#tab-console .console-actions");
    const dummyEl = document.getElementById("dummyModeContainer");
    if (!actions) return;

    const wrap = document.createElement("label");
    wrap.id = "agentWakeToggleWrap";
    wrap.style.cssText = "display: inline-flex; align-items: center; gap: 6px; padding: 3px 9px; background: rgba(15,23,42,0.75); border: 1px solid var(--border); border-radius: 6px; font-size: 11px; cursor: pointer; user-select: none;";
    wrap.title = "Wake your linked VS Code session automatically when a local batch + VLM check finishes";
    wrap.innerHTML = `
      <input type="checkbox" id="chkAgentWakeEnabled" style="cursor: pointer; accent-color: #22c55e;">
      <span>🤖 Auto-Critique Wake</span>
      <span id="agentWakeStatusPill" style="padding: 1px 6px; border-radius: 999px; font-size: 10px; font-weight: 700; background: rgba(148,163,184,0.16); color: #94a3b8;">Paused</span>
    `;
    const anchorTarget = dummyEl ? dummyEl.nextSibling : actions.children[2] || null;
    if (anchorTarget) actions.insertBefore(wrap, anchorTarget);
    else actions.appendChild(wrap);

    const chk = document.getElementById("chkAgentWakeEnabled");
    chk?.addEventListener("change", async () => {
      const enabled = Boolean(chk.checked);
      chk.disabled = true;
      try {
        const res = await fetch("/api/agent/wake/toggle", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled, slug: _slug() || null }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data?.error || `HTTP ${res.status}`);
        applyWakeStatus(data);
        const msg = enabled
          ? (data.state === "unlinked" || data.state === "needs_rearm"
            ? "Auto-Critique Wake enabled (say 'arm watch' in VS Code chat to link this session)"
            : "🤖 Auto-Critique Wake enabled")
          : "🤖 Auto-Critique Wake paused";
        window.showToast?.(msg);
      } catch (err) {
        chk.checked = !enabled;
        window.showToast?.(`⚠️ Failed to toggle Auto-Critique Wake: ${err.message || err}`, 4000);
      } finally {
        chk.disabled = false;
      }
    });
  }

  function ensureSettingsRetryDom() {
    if (document.getElementById("autoCritiqueSettingsSection")) return;
    const settingsPane = document.getElementById("tab-settings");
    if (!settingsPane) return;

    const sec = document.createElement("div");
    sec.id = "autoCritiqueSettingsSection";
    sec.style.marginTop = "16px";
    sec.innerHTML = `
      <h3 style="font-size: 13px; margin: 16px 0 6px; color: var(--primary);">Auto-Critique Local Retry Limits</h3>
      <p style="font-size: 11px; color: var(--text-muted); margin-bottom: 8px;">Caps how many autonomous fix + re-render attempts run per local scene or Stage 1 anchor before escalating to manual review (<code>0–20</code>). Cloud tasks are always skipped.</p>
      <div class="form-grid">
        <div class="form-group">
          <label for="cfgMaxSceneRetries">Max Scene Auto-Retries (Local Only)</label>
          <input type="number" id="cfgMaxSceneRetries" min="0" max="20" step="1" value="${DEFAULT_SCENE_RETRIES}">
        </div>
        <div class="form-group">
          <label for="cfgMaxAnchorRetries">Max Anchor Auto-Retries (Local Only)</label>
          <input type="number" id="cfgMaxAnchorRetries" min="0" max="20" step="1" value="${DEFAULT_ANCHOR_RETRIES}">
        </div>
      </div>
    `;
    const negGroup = document.getElementById("cfgNegativePrompt")?.closest(".form-group");
    if (negGroup && negGroup.parentElement === settingsPane) settingsPane.insertBefore(sec, negGroup);
    else settingsPane.appendChild(sec);

    ["cfgMaxSceneRetries", "cfgMaxAnchorRetries"].forEach((id) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.addEventListener("input", () => {
        syncAutoCritiqueSettingsToState();
        window.markProjectDirty?.(true);
      });
      el.addEventListener("change", () => {
        syncAutoCritiqueSettingsToState();
        window.markProjectDirty?.(true);
        window.recordHistorySnapshot?.(`Change ${id === "cfgMaxSceneRetries" ? "Max Scene Retries" : "Max Anchor Retries"}`);
      });
    });
  }

  function populateAutoCritiqueSettings() {
    ensureSettingsRetryDom();
    const ac = window.state?.projectData?.project?.auto_critique || {};
    const scEl = document.getElementById("cfgMaxSceneRetries");
    const ancEl = document.getElementById("cfgMaxAnchorRetries");
    if (scEl) scEl.value = _clampRetries(ac.max_scene_retries, DEFAULT_SCENE_RETRIES);
    if (ancEl) ancEl.value = _clampRetries(ac.max_anchor_retries, DEFAULT_ANCHOR_RETRIES);
  }

  function syncAutoCritiqueSettingsToState() {
    const pd = window.state?.projectData;
    if (!pd) return;
    const scEl = document.getElementById("cfgMaxSceneRetries");
    const ancEl = document.getElementById("cfgMaxAnchorRetries");
    if (!scEl && !ancEl) return;
    pd.project = pd.project || {};
    const cur = pd.project.auto_critique || {};
    pd.project.auto_critique = {
      ...cur,
      max_scene_retries: scEl ? _clampRetries(scEl.value, DEFAULT_SCENE_RETRIES) : _clampRetries(cur.max_scene_retries, DEFAULT_SCENE_RETRIES),
      max_anchor_retries: ancEl ? _clampRetries(ancEl.value, DEFAULT_ANCHOR_RETRIES) : _clampRetries(cur.max_anchor_retries, DEFAULT_ANCHOR_RETRIES),
    };
  }

  function applyWakeStatus(st) {
    if (!st || typeof st !== "object") return;
    _lastWakeStatus = st;
    ensureWakeToggleDom();
    const chk = document.getElementById("chkAgentWakeEnabled");
    const pill = document.getElementById("agentWakeStatusPill");
    const wrap = document.getElementById("agentWakeToggleWrap");
    if (chk) chk.checked = Boolean(st.enabled);
    if (!pill) return;

    const pending = Number(st.pending_count || 0);
    const tail = st.conversation_id_tail ? ` (${st.conversation_id_tail})` : "";
    const styles = {
      armed: { text: pending > 0 ? `Armed · ${pending} new` : "Armed", bg: "rgba(34,197,94,0.18)", fg: "#86efac", tip: `Linked to VS Code${tail}` },
      waking: { text: "Waking...", bg: "rgba(56,189,248,0.20)", fg: "#7dd3fc", tip: `Sending batch QA digest to VS Code${tail}` },
      needs_rearm: { text: "Needs Re-arm", bg: "rgba(245,158,11,0.22)", fg: "#fcd34d", tip: st.error || "VS Code connection expired — say 'arm watch' in chat" },
      unlinked: { text: "Unlinked", bg: "rgba(245,158,11,0.16)", fg: "#fbbf24", tip: "Enabled, waiting for chat link ('arm watch')" },
      disabled: { text: "Paused", bg: "rgba(148,163,184,0.16)", fg: "#94a3b8", tip: "Auto-Critique Wake paused" },
    };
    const cfg = styles[st.state] || styles.disabled;
    pill.textContent = cfg.text;
    pill.style.background = cfg.bg;
    pill.style.color = cfg.fg;
    if (wrap) wrap.title = `${cfg.tip}${pending > 0 ? ` | ${pending} unreviewed local take(s)` : ""}`;
  }

  async function refreshAgentWakeStatus(slug = _slug()) {
    ensureWakeToggleDom();
    try {
      const qs = slug ? `?slug=${encodeURIComponent(slug)}` : "";
      const res = await fetch(`/api/agent/wake${qs}`);
      if (!res.ok) return null;
      const data = await res.json();
      applyWakeStatus(data);
      return data;
    } catch (_) {
      return null;
    }
  }

  function handleAgentWakeSSE(text) {
    const idx = String(text || "").indexOf("[AGENT_WAKE_STATE]");
    if (idx === -1) return false;
    const raw = String(text).slice(idx + "[AGENT_WAKE_STATE]".length).trim();
    try {
      const payload = JSON.parse(raw);
      if (!payload.slug || !_slug() || payload.slug === _slug()) {
        applyWakeStatus(payload);
      }
      return true;
    } catch (_) {
      return false;
    }
  }

  function initAgentWakeUI() {
    ensureWakeToggleDom();
    ensureSettingsRetryDom();
    populateAutoCritiqueSettings();
    refreshAgentWakeStatus(_slug());
    window.addEventListener?.("projectLoaded", (e) => {
      populateAutoCritiqueSettings();
      refreshAgentWakeStatus(e?.detail?.slug || _slug());
    });
  }

  window.handleAgentWakeSSE = handleAgentWakeSSE;
  window.refreshAgentWakeStatus = refreshAgentWakeStatus;
  window.populateAutoCritiqueSettings = populateAutoCritiqueSettings;
  window.syncAutoCritiqueSettingsToState = syncAutoCritiqueSettingsToState;
  window.initAgentWakeUI = initAgentWakeUI;
  window.getLastAgentWakeStatus = () => _lastWakeStatus;

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initAgentWakeUI);
    else initAgentWakeUI();
  }
})();
