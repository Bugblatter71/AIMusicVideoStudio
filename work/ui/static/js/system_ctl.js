/**
 * Studio System Control — Restart ONLY the UI Web Server (:7860) while keeping
 * detached Render Coordinator (:7861) and Local GPU Daemon (:7864) running.
 */
(function initStudioSystemCtl() {
  async function waitForUiHealth(oldPid, maxWaitMs = 15000) {
    const deadline = Date.now() + maxWaitMs;
    let sawDownOrNew = false;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 300));
      try {
        const res = await fetch("/api/system/health", { cache: "no-store" });
        if (!res.ok) {
          sawDownOrNew = true;
          continue;
        }
        const info = await res.json();
        const newPid = info?.ui_server?.pid;
        if (info?.success && ((oldPid && newPid && newPid !== oldPid) || sawDownOrNew)) {
          return info;
        }
      } catch (_) {
        sawDownOrNew = true;
      }
    }
    return null;
  }

  async function restartUiServerOnly() {
    const btn = document.getElementById("btnRestartUiServer");
    if (!btn || btn.disabled) return;
    if (window.state?.isDirty && typeof window.saveProjectData === "function") {
      const saveFirst = confirm("You have unsaved project changes. Save before restarting the UI server?\n\n(Active renders and the GPU daemon will continue uninterrupted.)");
      if (saveFirst) {
        const ok = await window.saveProjectData(false);
        if (!ok) {
          window.showToast?.("⚠️ Save failed — aborted UI restart.", 5000);
          return;
        }
      }
    }
    const origHtml = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = "⏳ Restarting UI...";
    let oldPid = null;
    try {
      const pre = await fetch("/api/system/health", { cache: "no-store" }).then((r) => r.json()).catch(() => null);
      oldPid = pre?.ui_server?.pid || null;
      window.showToast?.("🔄 Restarting UI Server (:7860) — active renders continue uninterrupted...", 6000);
      const res = await fetch("/api/system/restart_ui", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const up = await waitForUiHealth(oldPid);
      if (up) {
        window.showToast?.("✅ UI Server restarted — reloading interface...", 2500);
        setTimeout(() => window.location.reload(), 200);
        return;
      }
      window.showToast?.("⚠️ UI restart timed out — check console window.", 6000);
    } catch (err) {
      window.showToast?.(`❌ Restart UI failed: ${err?.message || err}`, 6000);
    } finally {
      btn.disabled = false;
      btn.innerHTML = origHtml;
    }
  }

  document.getElementById("btnRestartUiServer")?.addEventListener("click", restartUiServerOnly);
  window.restartUiServerOnly = restartUiServerOnly;
})();
