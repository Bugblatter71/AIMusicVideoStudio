"""Offline contract and Node VM tests for Studio Help Center & First-Run Welcome Onboarding."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
UI_DIR = WORKSPACE_ROOT / "work" / "ui" / "static"


class TestHelpAndOnboarding(unittest.TestCase):
    def test_01_assets_wired_and_strictly_under_850_lines(self):
        for rel in (
            "work/ui/static/index.html",
            "work/ui/static/css/help_studio.css",
            "work/ui/static/js/app.js",
            "work/ui/static/js/help_content_workflow.js",
            "work/ui/static/js/help_content_subwindows.js",
            "work/ui/static/js/help_studio.js",
        ):
            p = WORKSPACE_ROOT / rel
            self.assertTrue(p.is_file(), f"Missing expected file: {rel}")
            n = len(p.read_text(encoding="utf-8").splitlines())
            self.assertLess(n, 850, f"{rel} has {n} lines (must be < 850)")

        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        for needle in (
            "css/help_studio.css",
            'id="btnMainHelp"',
            "js/help_content_workflow.js",
            "js/help_content_subwindows.js",
            "js/help_studio.js",
        ):
            self.assertIn(needle, html)

        app_js = (UI_DIR / "js" / "app.js").read_text(encoding="utf-8")
        for needle in (
            "js/help_content_workflow.js",
            "js/help_content_subwindows.js",
            "js/help_studio.js",
        ):
            self.assertIn(needle, app_js)

        node_topics = subprocess.check_output(
            [
                "node", "-e",
                "const fs=require('fs'),vm=require('vm');const c={window:{}};"
                "vm.runInContext(fs.readFileSync('work/ui/static/js/help_content_workflow.js','utf8'),vm.createContext(c));"
                "vm.runInContext(fs.readFileSync('work/ui/static/js/help_content_subwindows.js','utf8'),c);"
                "console.log(JSON.stringify(c.window.MVG_HELP_TOPICS));",
            ],
            cwd=str(WORKSPACE_ROOT),
            text=True,
        )
        topics = json.loads(node_topics)
        for tid, t in topics.items():
            for fk in ("figure", "secondaryFigure"):
                fig = t.get(fk)
                if fig:
                    img_path = UI_DIR / fig["src"]
                    self.assertTrue(img_path.is_file(), f"Missing help figure for {tid}: {img_path}")
                    self.assertGreater(img_path.stat().st_size, 1024, f"Empty figure image: {img_path}")
                    self.assertTrue(fig.get("legend"), f"Missing numbered legend for {tid}.{fk}")

    def test_02_node_vm_welcome_persistence_search_topics_and_keys(self):
        node_script = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

function createEl(tag = "div", id = "") {
  const listeners = {};
  const attrs = {};
  let children = [];
  let _innerHtml = "";
  const classSet = new Set();
  const el = {
    tagName: String(tag).toUpperCase(),
    id,
    attrs,
    dataset: {},
    style: {},
    get children() { return children; },
    options: children,
    checked: false,
    value: "",
    textContent: "",
    parentElement: null,
    parentNode: null,
    get innerHTML() { return _innerHtml; },
    set innerHTML(v) {
      _innerHtml = String(v || "");
      children.length = 0;
      const re = /<([a-z0-9]+)[^>]*\bid="([^"]+)"/gi;
      let m;
      while ((m = re.exec(_innerHtml)) !== null) {
        const ch = createEl(m[1], m[2]);
        ch.parentElement = el;
        ch.parentNode = el;
        children.push(ch);
      }
    },
    classList: {
      add: (...cs) => cs.forEach((c) => classSet.add(c)),
      remove: (...cs) => cs.forEach((c) => classSet.delete(c)),
      toggle: (c, f) => (f === undefined ? (classSet.has(c) ? classSet.delete(c) : classSet.add(c)) : (f ? classSet.add(c) : classSet.delete(c))),
      contains: (c) => classSet.has(c),
    },
    setAttribute(k, v) { attrs[k] = String(v); if (k === "id") el.id = String(v); },
    getAttribute(k) { return attrs[k] ?? null; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatchEvent(ev) {
      const t = typeof ev === "string" ? ev : ev.type;
      (listeners[t] || []).forEach((fn) => fn(ev));
    },
    click() { el.dispatchEvent({ type: "click", target: el, stopPropagation() {}, preventDefault() {} }); },
    focus() { el._focused = true; },
    appendChild(c) { c.parentElement = el; c.parentNode = el; children.push(c); return c; },
    insertBefore(n, ref) {
      n.parentElement = el; n.parentNode = el;
      const idx = children.indexOf(ref);
      if (idx >= 0) children.splice(idx, 0, n); else children.push(n);
      return n;
    },
    querySelector(sel) {
      if (!sel) return null;
      if (sel.startsWith("#")) return findById(el, sel.slice(1));
      const m = sel.match(/^\[data-help-trigger="([^"]+)"\]$/);
      if (m) return findByPred(el, (x) => x.dataset?.helpTrigger === m[1]);
      return null;
    },
    querySelectorAll() { return []; },
  };
  return el;
}

function findByPred(root, pred) {
  if (!root) return null;
  if (pred(root)) return root;
  for (const c of root.children || []) {
    const hit = findByPred(c, pred);
    if (hit) return hit;
  }
  return null;
}

function findById(root, id) {
  return findByPred(root, (x) => x.id === id);
}

function runSession(initialStorage) {
  const storage = new Map(Object.entries(initialStorage || {}));
  const winListeners = [];
  const docBody = createEl("body", "body");
  const mainHelpBtn = createEl("button", "btnMainHelp");
  docBody.appendChild(mainHelpBtn);

  const switchedTabs = [];
  const activeTabBtn = createEl("button", "tabAnchorsBtn");
  activeTabBtn.dataset.tab = "anchors";
  activeTabBtn.classList.add("active");

  const ctx = {
    console, Math, JSON, Object, Array, Set, Map, String, Boolean, Number,
    requestAnimationFrame: (fn) => fn(),
    setTimeout, clearTimeout,
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    state: {
      currentSlug: "demo_song",
      projectData: { project: { name: "Demo Song", master_audio: "audio/song.mp3" }, scenes: [{ id: "S01" }], anchors: [{ id: "A01" }] },
      assets: { audio_files: ["song.mp3"], clips: {}, anchors: { A01: {} }, master_videos: [] },
      charactersData: { elena: { id: "elena" } },
    },
    switchTab: (tab) => switchedTabs.push(tab),
    document: {
      readyState: "complete",
      fullscreenElement: null,
      activeElement: mainHelpBtn,
      body: docBody,
      getElementById: (id) => findById(docBody, id),
      createElement: (tag) => createEl(tag),
      querySelector: (sel) => (sel === ".tab-btn.active" ? activeTabBtn : findById(docBody, sel.replace(/^#/, ""))),
      querySelectorAll: () => [],
      addEventListener() {},
    },
    window: null,
    addEventListener: (ev, fn, cap) => { if (ev === "keydown") winListeners.push({ fn, cap: Boolean(cap) }); },
  };
  ctx.window = ctx; ctx.global = ctx;
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync("work/ui/static/js/help_content_workflow.js", "utf8"), ctx);
  vm.runInContext(fs.readFileSync("work/ui/static/js/help_content_subwindows.js", "utf8"), ctx);
  vm.runInContext(fs.readFileSync("work/ui/static/js/help_studio.js", "utf8"), ctx);
  return { ctx, storage, switchedTabs, winListeners };
}

// 1. Verify complete help topic coverage
const s1 = runSession({});
const expectedTopics = [
  "getting-started", "concept-modes", "tab-timeline", "sub-inspector", "tab-scenes",
  "tab-characters", "tab-anchors", "tab-settings", "tab-console", "tab-master",
  "sub-char-mask", "sub-anchor-gallery", "sub-take-lightbox", "sub-crop-clip",
  "sub-checkpoints", "sub-marker-modal", "sub-split-scene", "sub-duet-repair",
  "sub-scene-takes", "sub-clip-import", "sub-cloud", "sub-model-compat",
];
for (const tid of expectedTopics) {
  const t = s1.ctx.MVG_HELP_TOPICS[tid];
  assert.ok(t && t.title && t.summary, `Missing topic metadata for ${tid}`);
  assert.ok((Array.isArray(t.cards) && t.cards.length > 0) || (Array.isArray(t.steps) && t.steps.length > 0), `Empty content for ${tid}`);
}

// 2. First-run welcome popup opens automatically via showWelcomePopup(false)
assert.strictEqual(s1.ctx.showWelcomePopup(false), true);
const wel = s1.ctx.document.getElementById("welcomeModal");
assert.strictEqual(wel.style.display, "flex");

// Clicking No WITHOUT checkbox closes popup and does NOT persist dont_ask
s1.ctx.document.getElementById("btnWelcomeNo").click();
assert.strictEqual(wel.style.display, "none");
assert.strictEqual(s1.storage.get("mvg_welcome_dont_ask_v1"), undefined);

// Re-open, tick Don't ask again + click Yes -> persists and opens Help Center on getting-started
assert.strictEqual(s1.ctx.showWelcomePopup(false), true);
s1.ctx.document.getElementById("chkWelcomeDontAsk").checked = true;
s1.ctx.document.getElementById("btnWelcomeYes").click();
assert.strictEqual(wel.style.display, "none");
assert.strictEqual(s1.storage.get("mvg_welcome_dont_ask_v1"), "1");
const helpEl = s1.ctx.document.getElementById("helpCenterModal");
assert.strictEqual(helpEl.style.display, "flex");
assert.ok(s1.ctx.document.getElementById("helpContentPane").innerHTML.includes("Basics &amp; End-to-End Workflow"));

// Capture-phase Escape closes Help Center and calls stopImmediatePropagation
let stopImm = false;
let prevDef = false;
s1.winListeners.forEach((l) => l.fn({ key: "Escape", preventDefault() { prevDef = true; }, stopImmediatePropagation() { stopImm = true; } }));
assert.strictEqual(helpEl.style.display, "none");
assert.ok(stopImm && prevDef);

// F1 opens contextual help for active tab (anchors) and renders its diagram + legend
s1.winListeners.forEach((l) => l.fn({ key: "F1", preventDefault() {}, stopImmediatePropagation() {} }));
assert.strictEqual(helpEl.style.display, "flex");
const helpPaneHtml = s1.ctx.document.getElementById("helpContentPane").innerHTML;
assert.ok(helpPaneHtml.includes("Scene Anchors Tab"));
assert.ok(helpPaneHtml.includes("help_img/tab_anchors.png"));
assert.ok(helpPaneHtml.includes("help-legend-grid"));

// Image Zoom Lightbox opens on openHelpImageZoom and Esc closes ONLY Zoom first
s1.ctx.openHelpImageZoom("help_img/sub_anchor_gallery.png", "Anchor Takes Gallery");
const zoomOv = s1.ctx.document.getElementById("helpImgZoomOverlay");
assert.strictEqual(zoomOv.style.display, "flex");
s1.winListeners.forEach((l) => l.fn({ key: "Escape", preventDefault() {}, stopImmediatePropagation() {} }));
assert.strictEqual(zoomOv.style.display, "none");
assert.strictEqual(helpEl.style.display, "flex");
s1.winListeners.forEach((l) => l.fn({ key: "Escape", preventDefault() {}, stopImmediatePropagation() {} }));
assert.strictEqual(helpEl.style.display, "none");

// 3. Subsequent startup with mvg_welcome_dont_ask_v1 === "1" stays suppressed
const s2 = runSession({ mvg_welcome_dont_ask_v1: "1" });
assert.strictEqual(s2.ctx.showWelcomePopup(false), false);
console.log("HELP_ONBOARDING_VM_OK:" + Object.keys(s1.ctx.MVG_HELP_TOPICS).length);
"""
        res = subprocess.run(["node", "-e", node_script], cwd=str(WORKSPACE_ROOT), capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Node VM failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}")
        self.assertIn("HELP_ONBOARDING_VM_OK:", res.stdout)


if __name__ == "__main__":
    unittest.main()
