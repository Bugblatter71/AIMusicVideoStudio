# Two-PC Remote Wan2GP Setup (RTX 4080 + RTX 3070)

This adds a `remote_wgp` execution lane to **AIMusicVideoStudio** so both PCs pull from your single shared Studio render queue over LAN HTTP while keeping all project files, Render Vault takes, audio slicing, and master video stitching cleanly on PC 1.

PC 2 does **not** need a full repository clone or git installed—just a tiny (~35 KB) standalone worker pack.

---

## How It Works
* **PC 1 (RTX 4080 — Studio Coordinator):** Runs Studio UI (`http://127.0.0.1:7860`) and renders on the **Local GPU** lane via `server_local_worker.py`.
* **PC 2 (RTX 3070 — Remote Worker):** Runs `work/remote_wgp_daemon.py` (+ `work/remote_wgp_helpers.py`) inside PC 2's existing Pinokio Wan2GP Python environment, holding a warm `WanGPSession` with PC 2's own `wgp_config.json`.
* **Shared Queue + Speed-Aware Work-Stealing:** Leave queue items on `Auto (Local)`. When both **Local** and **Remote** checkboxes are ticked, PC 1 pulls in normal queue order while PC 2 prefers warm-model matches, Stage 1 anchors, and shortest clips first.
* **Safety & Failover:** Input assets transfer over LAN HTTP with SHA-256 deduplication. If PC 2 hits CUDA OOM or goes offline mid-batch, clips automatically re-queue for PC 1 (RTX 4080).

---

## Option A (Recommended): Lightweight PC 2 Worker Pack (~35 KB, Zero Git Required)

1. On **PC 1**, open Studio UI → **⚙️ Project & Models** → **🌐 Remote GPU Worker**, enter your chosen **Shared Auth Token**, click **💾 Save Remote GPU**, then click **📁 Export PC 2 Folder** (writes directly to `Downloads\AIMusicVideoStudio_PC2_Worker` with zero browser AV download warnings—or use `python scripts/export_remote_wgp_pack.py --include-token` from CLI).
2. Copy and extract `AIMusicVideoStudio_PC2_Worker.zip` onto **PC 2** (e.g. `C:\RemoteWGP\`).
3. Double-click **`setup_remote_wgp.bat`** once on PC 2:
   * Auto-detects PC 2's Pinokio `wan.git` / `Wan2GP.git` folder and `python.exe` across drives (`C:`–`F:`),
   * Saves `remote_wgp_worker.env` (port, token, Wan2GP paths),
   * Adds the Windows Defender Firewall inbound rule for Private LAN TCP port `7865`,
   * Prints PC 2's LAN IP/URL and offers to start the daemon immediately.
4. On any later reboot on PC 2, double-click **`start_remote_wgp.bat`** (no env vars needed).
5. On **PC 1**, enter `http://<PC2_IP>:7865` in **⚙️ Project & Models** → **PC 2 Daemon URL**, click **💾 Save Remote GPU**, and **🔌 Test Connection**.

---

## Updating PC 2 After Studio Code Changes

Once PC 2 is configured with a `REMOTE_WGP_TOKEN` and running via **`start_remote_wgp.bat`** (or `scripts\start_remote_wgp_daemon.bat` / `.sh`):

1. When Studio detects that PC 2 is running an older `remote_wgp_daemon.py`, the badge shows **`Update available`**.
2. Click **⬆️ Update Available — Push to PC 2** in Studio Settings (or run `python scripts/export_remote_wgp_pack.py --push` from CLI).
3. PC 1 sends verified SHA-256-checked worker files over your authenticated token to PC 2 (`POST /v1/update`), and PC 2 atomically applies them and restarts automatically in the same console window.

---

## Option B: Full Git Clone on PC 2

If PC 2 already has a full git checkout of `AIMusicVideoStudio`:
1. `git pull` on PC 2.
2. Run `scripts\setup_remote_wgp.bat` once (or set `REMOTE_WGP_TOKEN` manually and run `scripts\start_remote_wgp_daemon.bat`).
