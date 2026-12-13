// ============================================================================
// Remote GPU (PC 2 Wan2GP Daemon) Queue Toggle & Settings Panel
// ============================================================================
(function () {
  let _lastRemoteCfg = null;
  let _lastRemoteHealth = null;
  let _idleRemoteTimer = null;

  function _injectQueueToggle() {
    const bar = document.getElementById("consoleEngineToggles");
    if (!bar || bar.querySelector('.chk-engine-run[data-engine="remote_wgp"]')) return;
    const localLbl = bar.querySelector('.chk-engine-run[data-engine="local"]')?.closest("label");
    const lbl = document.createElement("label");
    lbl.style.cssText = "display:inline-flex;align-items:center;gap:4px;cursor:pointer;";
    lbl.title = "Enable Remote GPU (PC 2) to assist the Local render queue over LAN";
    lbl.innerHTML = `<input type="checkbox" class="chk-engine-run" data-engine="remote_wgp"> <span>🌐 <span id="lblRemoteWgpToggle">Remote</span> <span id="remoteWgpStatusDot" title="Remote GPU status unknown" style="display:inline-block;width:7px;height:7px;border-radius:50%;background:#64748b;vertical-align:middle;"></span> <span id="engCntRemoteWgp" style="color:var(--text-muted);"></span></span>`;
    if (localLbl && localLbl.parentNode) {
      localLbl.insertAdjacentElement("afterend", lbl);
    } else {
      bar.prepend(lbl);
    }
    const chk = lbl.querySelector(".chk-engine-run");
    if (chk && typeof window.getEnabledEnginesMap === "function") {
      chk.checked = Boolean(window.getEnabledEnginesMap().remote_wgp);
      chk.addEventListener("change", () => {
        const map = window.getEnabledEnginesMap();
        const prev = map.remote_wgp;
        map.remote_wgp = Boolean(chk.checked);
        if (window.state) window.state.enabledEngines = map;
        fetch("/api/render/engines", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ slug: window.state?.currentSlug, enabled_engines: map }),
        })
          .then((r) => r.json().catch(() => null))
          .then((data) => {
            if (data?.success) {
              window.syncMultiEngineStatusUI?.(data);
              if (window.state?.isEngineRunning) {
                window.showToast?.(map.remote_wgp ? "▶ Engaged Remote GPU lane" : "⏸ Pausing Remote GPU after current pass");
              }
            } else {
              map.remote_wgp = prev;
              chk.checked = prev;
              window.showToast?.(`Remote GPU toggle failed: ${data?.error || "error"}`);
            }
          })
          .catch(() => {
            map.remote_wgp = prev;
            chk.checked = prev;
          });
      });
    }
  }

  function _updateStatusIndicators(cfg, health) {
    if (cfg && typeof cfg === "object") _lastRemoteCfg = { ...(_lastRemoteCfg || {}), ...cfg };
    if (health && typeof health === "object" && (health.checked_at || health.online || !_lastRemoteHealth)) _lastRemoteHealth = { ...health };
    const effCfg = cfg || _lastRemoteCfg || {};
    const label = (effCfg.label || "Remote").trim() || "Remote";
    const lblEl = document.getElementById("lblRemoteWgpToggle");
    if (lblEl) lblEl.textContent = label;
    const prevMetaLabel = window.ENGINE_META?.remote_wgp?.label;
    if (window.ENGINE_META?.remote_wgp) {
      window.ENGINE_META.remote_wgp.label = `🌐 ${label}`;
      window.ENGINE_META.remote_wgp.short = label;
      if (prevMetaLabel && prevMetaLabel !== window.ENGINE_META.remote_wgp.label) {
        window.renderMultiEngineActiveLanes?.();
      }
    }
    const dot = document.getElementById("remoteWgpStatusDot");
    const badge = document.getElementById("remoteWgpHealthBadge");
    let color = "#64748b", text = "Not configured";
    if (!effCfg.url) {
      color = "#64748b"; text = "Not configured";
    } else if (health?.online) {
      const aj = health.active_job && typeof health.active_job === "object" ? health.active_job : null;
      const isCancelling = Boolean(health.busy && (aj?.cancelling || aj?.cancel_requested || aj?.phase === "cancelling"));
      color = isCancelling ? "#f59e0b" : (health.busy ? "#38bdf8" : (health.update_available ? "#f59e0b" : "#22c55e"));
      const gpu = health.gpu_name ? `${health.gpu_name}${health.vram_gb ? ` (${health.vram_gb} GB)` : ""}` : (health.hostname || "Online");
      const busyDesc = health.busy ? ` · ${isCancelling ? "Cancelling (draining step)" : "Busy"}: ${aj?.output_filename || aj?.filename || health.active_job_id || "active job"}` : "";
      const upd = health.update_available ? " · Update available" : (health.remote_daemon_sha256 ? " · Up to date" : "");
      text = `Online · ${gpu}${busyDesc}${health.loaded_model ? ` · Warm: ${health.loaded_model}` : ""}${upd}`;
    } else if (health?.checked_at) {
      color = "#ef4444"; text = `Offline${health.error ? ` (${health.error})` : ""}`;
    } else {
      color = "#f59e0b"; text = "Configured (click Test)";
    }
    if (dot) { dot.style.background = color; dot.title = text; }
    if (badge) {
      badge.textContent = text;
      badge.style.borderColor = color;
      badge.style.color = color === "#22c55e" ? "#86efac" : (color === "#38bdf8" ? "#7dd3fc" : (color === "#ef4444" ? "#fca5a5" : "#fde68a"));
    }
    const updBtn = document.getElementById("btnUpdateRemoteWgp");
    if (updBtn) {
      const canUpd = Boolean(health?.online && health?.supports_self_update);
      updBtn.disabled = !canUpd || Boolean(health?.busy);
      updBtn.style.borderColor = health?.update_available ? "#f59e0b" : "";
      updBtn.style.color = health?.update_available ? "#fde68a" : "";
      updBtn.textContent = health?.update_available ? "⬆️ Update Available — Push to PC 2" : "⬆️ Sync Worker Code to PC 2";
    }
    const canBtn = document.getElementById("btnCancelRemoteWgp");
    if (canBtn) {
      const ajC = health?.active_job && typeof health.active_job === "object" ? health.active_job : null;
      const isC = Boolean(health?.busy && (ajC?.cancelling || ajC?.cancel_requested || ajC?.phase === "cancelling"));
      canBtn.disabled = !Boolean(health?.online && health?.busy) || isC;
      canBtn.style.display = health?.busy ? "inline-flex" : "none";
      canBtn.textContent = isC ? "⏳ Cancelling on PC 2..." : "⏹ Stop Remote Job";
    }
  }

  function hasRemoteWgpBusy(statusJson = null) {
    const st = statusJson || window.state?.renderStatus;
    return Boolean(st?.engines?.remote_wgp?.remote_health?.busy || _lastRemoteHealth?.busy);
  }
  window.hasRemoteWgpBusy = hasRemoteWgpBusy;

  function syncRemoteWgpFromStatus(statusJson, jobsMap, seenKeys) {
    const rem = statusJson?.engines?.remote_wgp;
    const rh = rem?.remote_health;
    if (rh && typeof rh === "object") {
      const curUrl = _lastRemoteCfg?.url || (rh.online || rh.checked_at ? "configured" : "");
      _updateStatusIndicators({ url: curUrl, label: _lastRemoteCfg?.label || window.ENGINE_META?.remote_wgp?.short || "Remote" }, rh);
    }
    if (!jobsMap || !rh?.online || !rh?.busy) {
      if (!statusJson?.running && !statusJson?.queue_worker_active && !rh?.busy && !window.state?.isEngineRunning && !window.state?.renderStartTime && window.state?.renderTimerInterval) {
        clearInterval(window.state.renderTimerInterval);
        window.state.renderTimerInterval = null;
      }
      return;
    }
    const aj = (rh.active_job && typeof rh.active_job === "object") ? rh.active_job : {};
    const isCancelling = Boolean(aj.cancelling || aj.cancel_requested || aj.phase === "cancelling");
    const attachedRemote = Array.from(jobsMap.values()).find((j) => j && j.backend === "remote_wgp" && !j.external_remote && (!seenKeys || seenKeys.has(j.key)));
    if (attachedRemote) {
      const ajStem = String(aj.output_filename || aj.filename || "").replace(/\.(mp4|jpg|png|webp)$/i, "");
      if (isCancelling) {
        Object.assign(attachedRemote, { cancelling: true, draining: true, phase: "cancelling", raw_phase: aj.raw_phase || "Cancelling on GPU (draining step)..." });
      } else if ((!attachedRemote.pct && aj.pct != null) || (ajStem && ajStem === attachedRemote.stem && (attachedRemote.phase === "starting" || (aj.step != null && attachedRemote.step == null)))) {
        Object.assign(attachedRemote, {
          phase: aj.phase || attachedRemote.phase,
          raw_phase: aj.raw_phase || attachedRemote.raw_phase,
          pct: aj.pct ?? attachedRemote.pct,
          window_pct: aj.pct ?? attachedRemote.window_pct,
          step: aj.step ?? attachedRemote.step,
          total_steps: aj.total_steps ?? attachedRemote.total_steps,
        });
      }
      return;
    }
    const fn = String(aj.filename || aj.output_filename || rh.active_job_id || "Remote PC active job");
    const jk = `remote_wgp:ext:${aj.job_id || rh.active_job_id || fn}`;
    if (seenKeys) seenKeys.add(jk);
    const cur = jobsMap.get(jk) || {};
    const entry = {
      ...cur,
      key: jk,
      backend: "remote_wgp",
      stem: fn.replace(/\.(mp4|jpg|png|webp)$/i, ""),
      running: true,
      external_remote: true,
      cancelling: isCancelling,
      remote_job_id: aj.job_id || rh.active_job_id || "",
      draining: isCancelling,
      filename: fn,
      started_at: aj.started_at || cur.started_at || (Date.now() / 1000),
      phase: isCancelling ? "cancelling" : (aj.phase || "inference"),
      raw_phase: aj.raw_phase || (isCancelling ? "Cancelling on GPU (draining step)..." : (aj.model_type ? `PC 2 running ${aj.model_type} (unattached)` : "PC 2 running active job")),
      pct: aj.pct !== undefined ? aj.pct : (cur.pct ?? null),
      window_pct: aj.pct !== undefined ? aj.pct : (cur.window_pct ?? null),
      step: aj.step !== undefined ? aj.step : (cur.step ?? null),
      total_steps: aj.total_steps ?? cur.total_steps ?? null,
      window_index: aj.window_index ?? cur.window_index ?? null,
      window_count: aj.window_count ?? cur.window_count ?? null,
      reason: isCancelling ? "PC 2 Cancelling (draining step)" : (aj.model_type ? `PC 2 Busy (${aj.model_type})` : "PC 2 Busy"),
    };
    jobsMap.set(jk, entry);
    if (window.state?.engineLive) window.state.engineLive.remote_wgp = entry;
  }
  window.syncRemoteWgpFromStatus = syncRemoteWgpFromStatus;

  async function _cancelRemoteJob() {
    const url = (document.getElementById("rwgpUrl")?.value || "").trim();
    const token = (document.getElementById("rwgpToken")?.value || "").trim();
    try {
      const res = await fetch("/api/remote_wgp/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, token }),
      });
      const data = await res.json().catch(() => null);
      window.showToast?.(data?.success ? "⏹ Cancelled active Remote GPU job" : `Remote cancel: ${data?.error || "no active job"}`);
      const stRes = await fetch("/api/render/status").catch(() => null);
      const stJson = stRes ? await stRes.json().catch(() => null) : null;
      if (stJson) window.syncMultiEngineStatusUI?.(stJson);
    } catch (e) {
      window.showToast?.(`❌ Cancel Remote job failed: ${e}`);
    }
  }

  function _injectSettingsCard() {
    const tab = document.getElementById("tab-settings");
    if (!tab || document.getElementById("remoteWgpSettingsCard")) return;
    const card = document.createElement("div");
    card.id = "remoteWgpSettingsCard";
    card.style.cssText = "margin-top:20px;padding:14px 16px;background:rgba(15,23,42,0.72);border:1px solid rgba(34,197,94,0.35);border-radius:8px;";
    card.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:10px;">
        <div>
          <h3 style="font-size:14px;margin:0;color:#86efac;">🌐 Remote GPU Worker (PC 2 — Shared Local Queue)</h3>
          <p style="font-size:11px;color:var(--text-muted);margin:3px 0 0;">Connect a second PC running <code>scripts/start_remote_wgp_daemon.bat</code> so both GPUs render from the same queue over LAN HTTP.</p>
        </div>
        <span id="remoteWgpHealthBadge" style="font-size:11px;padding:3px 9px;border-radius:999px;border:1px solid #64748b;background:rgba(15,23,42,0.9);color:#cbd5e1;">Checking...</span>
      </div>
      <div class="form-grid">
        <div class="form-group"><label for="rwgpLabel">Display Name</label><input type="text" id="rwgpLabel" placeholder="RTX 3070"></div>
        <div class="form-group"><label for="rwgpUrl">PC 2 Daemon URL</label><input type="text" id="rwgpUrl" placeholder="http://192.168.1.52:7865"></div>
        <div class="form-group"><label for="rwgpToken">Shared Auth Token <span id="rwgpTokenHint" style="color:var(--text-muted);font-weight:normal;"></span></label><input type="password" id="rwgpToken" placeholder="Leave blank to keep existing" autocomplete="new-password"></div>
        <div class="form-group"><label for="rwgpTimeout">Job Timeout (seconds)</label><input type="number" id="rwgpTimeout" min="60" step="60" value="7200"></div>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:14px;margin-top:10px;font-size:12px;">
        <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;"><input type="checkbox" id="rwgpAssistLocal" checked> Assist Local Queue automatically</label>
        <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;"><input type="checkbox" id="rwgpPreferAnchors" checked> Prefer Stage 1 Anchors first</label>
        <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;"><input type="checkbox" id="rwgpPreferShortest" checked> Prefer shortest clips first (avoid stragglers)</label>
        <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;"><input type="checkbox" id="rwgpFallbackOom" checked> Auto-fallback to Local GPU on OOM / Offline</label>
      </div>
      <details style="margin-top:10px;font-size:11px;color:var(--text-muted);">
        <summary style="cursor:pointer;color:#cbd5e1;font-weight:600;">Optional Limits (blank = unlimited; Wan2GP RAM offload handles all models)</summary>
        <div class="form-grid" style="margin-top:8px;">
          <div class="form-group"><label for="rwgpMaxWidth">Max Width (px)</label><input type="number" id="rwgpMaxWidth" min="0" step="16" placeholder="Unlimited"></div>
          <div class="form-group"><label for="rwgpMaxHeight">Max Height (px)</label><input type="number" id="rwgpMaxHeight" min="0" step="16" placeholder="Unlimited"></div>
          <div class="form-group"><label for="rwgpMaxFrames">Max Frames</label><input type="number" id="rwgpMaxFrames" min="0" step="1" placeholder="Unlimited"></div>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:14px;margin-top:8px;font-size:12px;color:var(--text-main);">
          <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;"><input type="checkbox" id="rwgpAllowUpsample" checked> Allow AI Spatial Upsampling</label>
          <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;"><input type="checkbox" id="rwgpAllowChainedRefiners" checked> Allow Chained AI Refiners</label>
          <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;"><input type="checkbox" id="rwgpAllowP2" checked> Allow Two-Pass Duet Pass 2</label>
          <button type="button" class="btn" id="btnPresetRemote3070" style="font-size:11px;padding:3px 9px;" title="Fill conservative 8 GB VRAM caps (720p, <=180 frames, skip AI upsampling/refiners)">⚡ RTX 3070 (8 GB) Safe Preset</button>
        </div>
      </details>
      <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:12px;">
        <button type="button" class="btn btn-primary" id="btnSaveRemoteWgp">💾 Save Remote GPU</button>
        <button type="button" class="btn" id="btnTestRemoteWgp">🔌 Test Connection</button>
        <button type="button" class="btn" id="btnExportRemoteWgpFolder" title="Write unpacked PC 2 worker folder to Downloads (avoids browser AV zip warnings)">📁 Export PC 2 Folder</button>
        <a class="btn" id="btnDownloadRemoteWgpPack" href="/api/remote_wgp/bundle.zip?include_token=1" download="AIMusicVideoStudio_PC2_Worker.zip" style="text-decoration:none;">📦 Download .zip</a>
        <button type="button" class="btn" id="btnUpdateRemoteWgp" disabled title="Push PC 1 worker code & scripts to PC 2 and restart automatically">⬆️ Sync Worker Code to PC 2</button>
        <button type="button" class="btn" id="btnCancelRemoteWgp" style="display:none;color:#fca5a5;border-color:rgba(239,68,68,0.45);" disabled title="Cancel the active job currently running on PC 2">⏹ Stop Remote Job</button>
        <button type="button" class="btn" id="btnClearRemoteWgpToken" style="color:#fca5a5;">Clear Token</button>
      </div>
      <p id="remoteWgpExportStatus" style="font-size:11px;color:var(--text-muted);margin:8px 0 0;">First time on PC 2: click <b>📁 Export PC 2 Folder</b> (saves to <code>Downloads\\AIMusicVideoStudio_PC2_Worker</code>), copy to PC 2, run <code>setup_remote_wgp.bat</code> once, then <code>start_remote_wgp.bat</code>.</p>
    `;
    tab.appendChild(card);

    document.getElementById("btnSaveRemoteWgp")?.addEventListener("click", () => _saveConfig(false));
    document.getElementById("btnClearRemoteWgpToken")?.addEventListener("click", () => _saveConfig(true));
    document.getElementById("btnTestRemoteWgp")?.addEventListener("click", () => _testConnection(false));
    document.getElementById("btnExportRemoteWgpFolder")?.addEventListener("click", _exportFolder);
    document.getElementById("btnUpdateRemoteWgp")?.addEventListener("click", _pushUpdate);
    document.getElementById("btnCancelRemoteWgp")?.addEventListener("click", _cancelRemoteJob);
    document.getElementById("btnPresetRemote3070")?.addEventListener("click", () => {
      const setV = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
      const setC = (id, v) => { const el = document.getElementById(id); if (el) el.checked = v; };
      setV("rwgpMaxWidth", "1280"); setV("rwgpMaxHeight", "720"); setV("rwgpMaxFrames", "180");
      setC("rwgpAllowUpsample", false); setC("rwgpAllowChainedRefiners", false); setC("rwgpAllowP2", true);
      window.showToast?.("⚡ Applied RTX 3070 (8 GB) safe limits — click 💾 Save Remote GPU to apply.");
    });
  }

  function _populateForm(cfg, health) {
    if (!cfg) return;
    const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v ?? ""; };
    const setChk = (id, v) => { const el = document.getElementById(id); if (el) el.checked = Boolean(v); };
    setVal("rwgpLabel", cfg.label || "RTX 3070");
    setVal("rwgpUrl", cfg.url || "");
    setVal("rwgpToken", "");
    setVal("rwgpTimeout", cfg.timeout_s || 7200);
    setVal("rwgpMaxWidth", cfg.max_width || "");
    setVal("rwgpMaxHeight", cfg.max_height || "");
    setVal("rwgpMaxFrames", cfg.max_frames || "");
    setChk("rwgpAssistLocal", cfg.assist_local_queue !== false);
    const prefs = Array.isArray(cfg.prefer_stages) ? cfg.prefer_stages : ["anchor", "scene"];
    setChk("rwgpPreferAnchors", prefs[0] === "anchor");
    setChk("rwgpPreferShortest", cfg.prefer_shortest_first !== false);
    setChk("rwgpFallbackOom", cfg.fallback_to_local_on_oom !== false);
    setChk("rwgpAllowUpsample", cfg.allow_spatial_upsampling !== false);
    setChk("rwgpAllowChainedRefiners", cfg.allow_chained_refiners !== false);
    setChk("rwgpAllowP2", cfg.allow_two_pass_p2 !== false);
    const hint = document.getElementById("rwgpTokenHint");
    if (hint) hint.textContent = cfg.token_configured ? `(saved ${cfg.token_hint})` : "(none)";
    _updateStatusIndicators(cfg, health);
  }

  async function _syncBusyStateFromProbe(health, wasBusy = false) {
    if (!health?.busy && !wasBusy) return;
    try {
      if (health?.busy && !window.state?.renderTimerInterval && typeof window.updateRenderTimer === "function") {
        window.state.renderTimerInterval = setInterval(window.updateRenderTimer, 1000);
      }
      const stRes = await fetch("/api/render/status").catch(() => null);
      const stJson = stRes ? await stRes.json().catch(() => null) : null;
      if (stJson) {
        if (health?.busy && stJson.engines?.remote_wgp) {
          stJson.engines.remote_wgp.remote_health = { ...stJson.engines.remote_wgp.remote_health, ...health };
        }
        window.syncMultiEngineStatusUI?.(stJson);
        window.syncRenderStatusWithQueue?.(stJson);
      }
    } catch (_) {}
  }

  async function _loadConfig(probeIfConfigured = true) {
    try {
      const wasBusy = Boolean(_lastRemoteHealth?.busy);
      const res = await fetch("/api/remote_wgp/config");
      const data = await res.json().catch(() => null);
      if (data?.success) {
        _populateForm(data.config, data.health);
        if (data.health?.busy) void _syncBusyStateFromProbe(data.health, wasBusy);
        if (probeIfConfigured && data.config?.url) {
          _testConnection(true);
        }
      }
    } catch (e) {}
  }

  async function _saveConfig(clearToken = false) {
    const val = (id) => document.getElementById(id)?.value ?? "";
    const chk = (id) => Boolean(document.getElementById(id)?.checked);
    const payload = {
      label: val("rwgpLabel").trim() || "RTX 3070",
      url: val("rwgpUrl").trim(),
      timeout_s: Number(val("rwgpTimeout") || 7200),
      assist_local_queue: chk("rwgpAssistLocal"),
      prefer_stages: chk("rwgpPreferAnchors") ? ["anchor", "scene"] : ["scene", "anchor"],
      prefer_shortest_first: chk("rwgpPreferShortest"),
      fallback_to_local_on_oom: chk("rwgpFallbackOom"),
      max_width: val("rwgpMaxWidth") ? Number(val("rwgpMaxWidth")) : null,
      max_height: val("rwgpMaxHeight") ? Number(val("rwgpMaxHeight")) : null,
      max_frames: val("rwgpMaxFrames") ? Number(val("rwgpMaxFrames")) : null,
      allow_spatial_upsampling: chk("rwgpAllowUpsample"),
      allow_chained_refiners: chk("rwgpAllowChainedRefiners"),
      allow_two_pass_p2: chk("rwgpAllowP2"),
    };
    const tok = val("rwgpToken").trim();
    if (clearToken) payload.token = "";
    else if (tok) payload.token = tok;
    try {
      const res = await fetch("/api/remote_wgp/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => null);
      if (res.ok && data?.success) {
        _populateForm(data.config, data.health);
        window.showToast?.("🌐 Saved Remote GPU settings");
      } else {
        window.showToast?.(`Remote GPU save failed: ${data?.error || `HTTP ${res.status}`}`);
      }
    } catch (e) {
      window.showToast?.(`Remote GPU save error: ${e}`);
    }
  }

  async function _testConnection(silent = false) {
    const url = (document.getElementById("rwgpUrl")?.value || "").trim();
    const token = (document.getElementById("rwgpToken")?.value || "").trim();
    const wasBusy = Boolean(_lastRemoteHealth?.busy);
    try {
      const res = await fetch("/api/remote_wgp/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, token }),
      });
      const data = await res.json().catch(() => null);
      const curLabel = (document.getElementById("rwgpLabel")?.value || "Remote").trim();
      _updateStatusIndicators({ label: curLabel, url: url || "configured" }, data?.health);
      if (data?.health) void _syncBusyStateFromProbe(data.health, wasBusy);
      if (!silent) {
        window.showToast?.(data?.success ? `✅ Connected to Remote GPU (${data.health?.gpu_name || data.health?.hostname || "OK"})` : `❌ Remote GPU unreachable: ${data?.error || "error"}`);
      }
    } catch (e) {
      if (!silent) window.showToast?.(`❌ Connection test error: ${e}`);
    }
  }

  async function _exportFolder() {
    const url = (document.getElementById("rwgpUrl")?.value || "").trim();
    const token = (document.getElementById("rwgpToken")?.value || "").trim();
    try {
      const res = await fetch("/api/remote_wgp/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, token, include_token: true }),
      });
      const data = await res.json().catch(() => null);
      if (res.ok && data?.success) {
        const st = document.getElementById("remoteWgpExportStatus");
        if (st) st.textContent = `✅ Exported ${data.file_count} files to: ${data.path} — copy this folder to PC 2 and run setup_remote_wgp.bat.`;
        window.showToast?.(`📁 Exported PC 2 folder to ${data.path}`);
      } else {
        window.showToast?.(`❌ Export failed: ${data?.error || `HTTP ${res.status}`}`);
      }
    } catch (e) {
      window.showToast?.(`❌ Export error: ${e}`);
    }
  }

  async function _pushUpdate() {
    const url = (document.getElementById("rwgpUrl")?.value || "").trim();
    const token = (document.getElementById("rwgpToken")?.value || "").trim();
    const btn = document.getElementById("btnUpdateRemoteWgp");
    if (btn) btn.disabled = true;
    try {
      const res = await fetch("/api/remote_wgp/update", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, token }),
      });
      const data = await res.json().catch(() => null);
      if (res.ok && data?.success) {
        window.showToast?.(`⬆️ Updated ${(data.updated || []).length} file(s) on PC 2${data.restarting ? " — restarting worker..." : ""}`);
        setTimeout(() => _testConnection(true), 2500);
      } else {
        window.showToast?.(`❌ PC 2 update failed: ${data?.error || `HTTP ${res.status}`}`);
      }
    } catch (e) {
      window.showToast?.(`❌ PC 2 update error: ${e}`);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function _pollRemoteIdleStatus() {
    if (typeof document !== "undefined" && document.hidden) return;
    if (!_lastRemoteCfg?.url || window.state?.renderTimerInterval) return;
    try {
      const wasBusy = Boolean(_lastRemoteHealth?.busy);
      const res = await fetch("/api/remote_wgp/status?live=1");
      const data = await res.json().catch(() => null);
      if (!data?.success) return;
      _updateStatusIndicators(data.config || _lastRemoteCfg, data.health);
      await _syncBusyStateFromProbe(data.health, wasBusy);
    } catch (e) {}
  }

  window.onRemoteWgpStatusProbe = () => {
    if (_lastRemoteCfg?.url) setTimeout(() => _testConnection(true), 250);
  };

  _injectQueueToggle();
  _injectSettingsCard();
  _loadConfig(true);
  if (!_idleRemoteTimer && typeof setInterval === "function") {
    _idleRemoteTimer = setInterval(_pollRemoteIdleStatus, 6000);
  }
})();
