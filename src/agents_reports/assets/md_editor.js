(() => {
  "use strict";
  const _readJsonScript = (id, fallback) => {
    const node = document.getElementById(id);
    if (node && node.textContent) {
      try { return JSON.parse(node.textContent); } catch (_) {}
    }
    return fallback;
  };
  const CFG = _readJsonScript("ar-md-config", window.__AR_MD_CONFIG__ || {});
  const LOCALE_ORDER = ["zh-Hant", "zh-Hans", "en"];
  const LOCALE_KEY = "ar-locale";
  const I18N_BUNDLES = CFG.i18n_bundles || {};
  let curLocale = CFG.locale || "en";
  try {
    const savedLoc = localStorage.getItem(LOCALE_KEY);
    if (savedLoc && I18N_BUNDLES[savedLoc]) curLocale = savedLoc;
  } catch (_) {}
  const tr = (k, fb) => {
    const dict = I18N_BUNDLES[curLocale] || CFG.i18n || {};
    return dict[k] || fb;
  };
  const applyStaticI18n = () => {
    document.documentElement.lang = tr("lang", curLocale);
    document.querySelectorAll("[data-i18n]").forEach((n) => {
      const val = tr(n.getAttribute("data-i18n"), "");
      if (val) n.textContent = val;
    });
    document.querySelectorAll("[data-i18n-title]").forEach((n) => {
      const val = tr(n.getAttribute("data-i18n-title"), "");
      if (val) n.title = val;
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach((n) => {
      const val = tr(n.getAttribute("data-i18n-placeholder"), "");
      if (val) n.placeholder = val;
    });
  };
  const TOKEN_HEADER = CFG.bridgeTokenHeader || "X-AR-Token";
  const META_PREFIX = CFG.bridgeMetaPrefix || "ar";
  const metaTok = document.querySelector(`meta[name="${META_PREFIX}-bridge-token"]`) || document.querySelector('meta[name="ar-bridge-token"]');
  const metaPort = document.querySelector(`meta[name="${META_PREFIX}-bridge-port"]`) || document.querySelector('meta[name="ar-bridge-port"]');
  const bridgeToken = (metaTok && metaTok.content) || CFG.editToken || "";
  const bridgePort = (metaPort && metaPort.content) || String(CFG.editPort || "");
  const isHttp = window.location.protocol === "http:" || window.location.protocol === "https:";
  const apiBase = isHttp ? "" : (bridgePort ? `http://127.0.0.1:${bridgePort}` : "");
  const canEdit = Boolean(bridgeToken && (isHttp || bridgePort));

  const esc = (s) => String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const toast = document.getElementById("toast");
  let toastTimer = null;
  const showToast = (msg) => {
    if (!toast) return;
    toast.textContent = msg;
    toast.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove("show"), 2200);
  };

  const TKEY = "ar-color-scheme";
  const FKEY = "ar-font-scale";
  const WKEY = "ar-wide-reading";
  const SKEY = "ar-tree-collapsed";
  const metaScheme = document.querySelector('meta[name="color-scheme"]');
  const themeBtn = document.getElementById("btn-theme-toggle");
  const getEffectiveTheme = () => {
    const sys = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    return (metaScheme && (metaScheme.content === "dark" || metaScheme.content === "light")) ? metaScheme.content : sys;
  };
  const syncThemeTitle = () => {
    if (themeBtn) themeBtn.title = getEffectiveTheme() === "dark" ? "Switch to light theme" : "Switch to dark theme";
  };
  syncThemeTitle();

  const renderMermaidBlocks = async () => {
    const nodes = Array.from(document.querySelectorAll("#md-spec-body .mermaid"));
    if (!nodes.length || typeof window.mermaid === "undefined") return;
    const dark = getEffectiveTheme() === "dark";
    nodes.forEach((el) => {
      if (typeof el._mermaidSrc !== "string") el._mermaidSrc = el.textContent || "";
      el.removeAttribute("data-processed");
      el.textContent = el._mermaidSrc;
    });
    const resolveColor = (cssVar) => {
      const probe = document.createElement("span");
      probe.style.color = `var(${cssVar})`;
      document.body.appendChild(probe);
      const val = getComputedStyle(probe).color;
      probe.remove();
      return val;
    };
    window.mermaid.initialize({
      startOnLoad: false,
      theme: "base",
      themeVariables: {
        darkMode: dark,
        background: resolveColor("--bg-surface"),
        primaryColor: resolveColor("--bg-subtle"),
        primaryTextColor: resolveColor("--text-primary"),
        primaryBorderColor: resolveColor("--border-strong"),
        lineColor: resolveColor("--accent-pin"),
        secondaryColor: resolveColor("--bg-canvas"),
        tertiaryColor: resolveColor("--bg-hover"),
        edgeLabelBackground: resolveColor("--bg-surface"),
        textColor: resolveColor("--text-primary"),
        nodeTextColor: resolveColor("--ink-heading"),
        fontFamily: '-apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", sans-serif'
      },
      securityLevel: "strict"
    });
    try {
      if (typeof window.mermaid.run === "function") await window.mermaid.run({ nodes });
      else if (typeof window.mermaid.init === "function") window.mermaid.init(undefined, nodes);
    } catch (_) {}
  };

  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const sys = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
      let curSt = null;
      try { curSt = localStorage.getItem(TKEY); } catch (_) {}
      const next = (curSt || sys) === "dark" ? "light" : "dark";
      if (next === sys) {
        try { localStorage.removeItem(TKEY); } catch (_) {}
        metaScheme.content = "light dark";
      } else {
        try { localStorage.setItem(TKEY, next); } catch (_) {}
        metaScheme.content = next;
      }
      syncThemeTitle();
      renderMermaidBlocks();
    });
  }
  window.addEventListener("storage", (ev) => {
    if (ev.key === TKEY) {
      metaScheme.content = (ev.newValue === "dark" || ev.newValue === "light") ? ev.newValue : "light dark";
      syncThemeTitle();
      renderMermaidBlocks();
    }
  });
  const _mqlDarkMd = window.matchMedia("(prefers-color-scheme: dark)");
  if (_mqlDarkMd && typeof _mqlDarkMd.addEventListener === "function") {
    _mqlDarkMd.addEventListener("change", () => { syncThemeTitle(); renderMermaidBlocks(); });
  }

  const SCALES = [0.92, 1, 1.08, 1.16];
  const applyScale = (val) => {
    document.documentElement.style.setProperty("--font-scale", String(val));
    try { localStorage.setItem(FKEY, String(val)); } catch (_) {}
  };
  const stepScale = (dir) => {
    const cur = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--font-scale")) || 1;
    let idx = SCALES.findIndex((x) => Math.abs(x - cur) < 0.02);
    if (idx < 0) idx = 1;
    applyScale(SCALES[Math.max(0, Math.min(SCALES.length - 1, idx + dir))]);
  };
  const btnDec = document.getElementById("btn-font-dec");
  const btnInc = document.getElementById("btn-font-inc");
  if (btnDec) btnDec.addEventListener("click", () => stepScale(-1));
  if (btnInc) btnInc.addEventListener("click", () => stepScale(1));

  const btnWide = document.getElementById("btn-toggle-width");
  const applyWide = (on) => {
    document.body.classList.toggle("is-wide-reading", Boolean(on));
    if (btnWide) {
      btnWide.classList.toggle("is-active", Boolean(on));
      btnWide.setAttribute("aria-pressed", on ? "true" : "false");
    }
    try { localStorage.setItem(WKEY, on ? "1" : "0"); } catch (_) {}
  };
  try { if (localStorage.getItem(WKEY) === "1") applyWide(true); } catch (_) {}
  if (btnWide) btnWide.addEventListener("click", () => applyWide(!document.body.classList.contains("is-wide-reading")));

  const wbRoot = document.getElementById("workbench-root");
  const treeEl = document.getElementById("pane-tree");
  const btnCollapseTree = document.getElementById("btn-toggle-tree-desktop");
  const btnExpandTree = document.getElementById("btn-expand-tree");
  const btnMobileTree = document.getElementById("btn-toggle-tree");
  const applyTreeCollapsed = (collapsed) => {
    if (!wbRoot) return;
    wbRoot.classList.toggle("tree-collapsed", Boolean(collapsed));
    if (btnCollapseTree) btnCollapseTree.setAttribute("aria-expanded", collapsed ? "false" : "true");
    try { localStorage.setItem(SKEY, collapsed ? "1" : "0"); } catch (_) {}
  };
  try { if (localStorage.getItem(SKEY) === "1") applyTreeCollapsed(true); } catch (_) {}
  const toggleTreeDesktop = () => {
    if (!wbRoot) return;
    applyTreeCollapsed(!wbRoot.classList.contains("tree-collapsed"));
  };
  if (btnCollapseTree) btnCollapseTree.addEventListener("click", toggleTreeDesktop);
  if (btnExpandTree) btnExpandTree.addEventListener("click", toggleTreeDesktop);
  if (btnMobileTree && treeEl) btnMobileTree.addEventListener("click", () => treeEl.classList.toggle("is-open"));

  const tocPanel = document.getElementById("left-toc-panel");
  const recentPanel = document.getElementById("left-recent-panel");
  document.querySelectorAll('input[name="leftTab"]').forEach((r) => {
    r.addEventListener("change", () => {
      const showRec = r.value === "recent";
      if (tocPanel) tocPanel.style.display = showRec ? "none" : "";
      if (recentPanel) recentPanel.style.display = showRec ? "flex" : "none";
      if (showRec) loadRecentList();
    });
  });

  let headings = Array.isArray(CFG.headings) ? CFG.headings : [];
  let activeTocIdx = 0;
  const renderToc = () => {
    if (!tocPanel) return;
    if (!headings.length) {
      tocPanel.innerHTML = `<div class="toc-group-lbl">${esc(tr("outline", "Outline"))}</div><p class="comment-meta" style="padding:8px 12px;">${esc(tr("no_headings", "No headings in this document."))}</p>`;
      return;
    }
    const minLvl = Math.min(...headings.map((h) => Number(h.level) || 2));
    tocPanel.innerHTML = `<div class="toc-group-lbl">${esc(tr("outline", "Outline"))}</div>` + headings.map((h, i) => {
      const pad = Math.min(3, Math.max(0, (Number(h.level) || 2) - minLvl)) * 12;
      return `<button type="button" class="toc-item${i === activeTocIdx ? " is-active" : ""}" data-jump-id="${esc(h.id)}" data-toc-idx="${i}" style="padding-left:${12 + pad}px;" title="${esc(h.text)}"><span>${esc(h.text)}</span></button>`;
    }).join("");
  };
  const jumpToHeading = (idx) => {
    if (!headings.length) return;
    activeTocIdx = Math.max(0, Math.min(headings.length - 1, idx));
    const h = headings[activeTocIdx];
    const target = document.getElementById(h.id);
    if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
    renderToc();
  };
  if (tocPanel) {
    tocPanel.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-toc-idx]");
      if (!btn) return;
      jumpToHeading(Number(btn.getAttribute("data-toc-idx")));
      if (treeEl) treeEl.classList.remove("is-open");
    });
  }
  renderToc();

  let recentDocsCache = [];
  const renderRecentList = (q = "") => {
    const host = document.getElementById("md-recent-list");
    if (!host) return;
    const kw = q.trim().toLowerCase();
    const list = recentDocsCache.filter((d) => !kw || `${d.title} ${d.filename} ${d.compact_path}`.toLowerCase().includes(kw));
    if (!list.length) {
      host.innerHTML = `<p class="comment-meta" style="padding:8px 10px;">${esc(tr("no_other_recent", "No other recent files."))}</p>`;
      return;
    }
    host.innerHTML = list.map((d) => {
      const cur = d.path === CFG.path;
      return `<a class="md-recent-item${cur ? " is-active" : ""}" href="/md?path=${encodeURIComponent(d.path)}" title="${esc(d.compact_path)}">
        <span class="md-recent-title">${d.pinned ? "★ " : ""}${esc(d.title || d.filename)}</span>
        <span class="md-recent-sub">${esc(d.compact_path)}</span>
      </a>`;
    }).join("");
  };
  const loadRecentList = async () => {
    if (!isHttp || !bridgeToken) return;
    try {
      const res = await fetch("/api/md/recent", { headers: { [TOKEN_HEADER]: bridgeToken } });
      const data = await res.json();
      if (res.ok && data.ok && Array.isArray(data.docs)) {
        recentDocsCache = data.docs;
        const tabLbl = document.getElementById("lbl-recent-tab");
        if (tabLbl) tabLbl.textContent = `${tr("recent", "Recent")} (${data.docs.length})`;
        const inp = document.getElementById("md-recent-search");
        renderRecentList(inp ? inp.value : "");
      }
    } catch (_) {}
  };
  const recSearch = document.getElementById("md-recent-search");
  if (recSearch) recSearch.addEventListener("input", (e) => renderRecentList(e.target.value));
  if (isHttp && bridgeToken) loadRecentList();

  const btnCopyPath = document.getElementById("btn-copy-path");
  if (btnCopyPath) {
    btnCopyPath.addEventListener("click", () => {
      navigator.clipboard.writeText(CFG.path || "").then(() => showToast("Copied file path")).catch(() => showToast("Clipboard unavailable"));
    });
  }

  let isPinned = Boolean(CFG.isPinned);
  const btnPin = document.getElementById("btn-toggle-pin");
  const syncPinBtn = () => {
    if (!btnPin) return;
    btnPin.textContent = isPinned ? tr("pinned", "Pinned") : tr("pin_file", "Pin");
    btnPin.classList.toggle("is-active", isPinned);
    btnPin.setAttribute("aria-pressed", isPinned ? "true" : "false");
  };
  syncPinBtn();
  if (btnPin && isHttp && bridgeToken) {
    btnPin.addEventListener("click", async () => {
      try {
        const res = await fetch("/api/md/pin", {
          method: "POST",
          headers: { "Content-Type": "application/json", [TOKEN_HEADER]: bridgeToken },
          body: JSON.stringify({ path: CFG.path, pinned: !isPinned })
        });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
        isPinned = Boolean(data.pinned);
        syncPinBtn();
        showToast(isPinned ? "Pinned to Markdown list" : "Unpinned");
        loadRecentList();
      } catch (err) {
        showToast(`Pin failed: ${err.message}`);
      }
    });
  }

  const btnPromote = document.getElementById("btn-promote-report");
  if (btnPromote && isHttp && bridgeToken) {
    btnPromote.addEventListener("click", async () => {
      if (isDirty) { showToast("Save pending edits before promoting to a report"); return; }
      btnPromote.disabled = true;
      const oldTxt = btnPromote.textContent;
      btnPromote.textContent = "Promoting...";
      try {
        const res = await fetch("/api/md/promote", {
          method: "POST",
          headers: { "Content-Type": "application/json", [TOKEN_HEADER]: bridgeToken },
          body: JSON.stringify({ path: CFG.path })
        });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
        showToast("Promoted to versioned report...");
        window.location.href = data.view_url;
      } catch (err) {
        showToast(`Promote failed: ${err.message}`);
        btnPromote.disabled = false;
        btnPromote.textContent = oldTxt;
      }
    });
  }

  const modeCtrl = document.getElementById("md-mode-control");
  const rPreview = document.getElementById("mm-preview");
  const rEdit = document.getElementById("mm-edit");
  const ta = document.getElementById("md-editor-textarea");
  const metricsEl = document.getElementById("md-editor-metrics");
  const dirtyBadge = document.getElementById("md-dirty-badge");
  const saveBtn = document.getElementById("md-editor-save");
  const cancelBtn = document.getElementById("md-editor-cancel");
  const conflictBanner = document.getElementById("md-conflict-banner");
  const conflictMsg = document.getElementById("md-conflict-msg");
  const reloadBtn = document.getElementById("md-conflict-reload");
  const forceBtn = document.getElementById("md-conflict-force");
  const mtimeLabel = document.getElementById("md-mtime-label");
  const specBody = document.getElementById("md-spec-body");

  let loadedText = "";
  let loadedMtimeNs = String(CFG.mtimeNs || "");
  let isDirty = false;
  let isSaving = false;

  if (!canEdit && modeCtrl) modeCtrl.style.display = "none";

  const updateMetrics = () => {
    if (!ta) return;
    const val = ta.value;
    const lines = val ? val.split("\n").length : 0;
    if (metricsEl) metricsEl.textContent = `${lines} lines · ${val.length} chars`;
    isDirty = val !== loadedText;
    if (dirtyBadge) dirtyBadge.classList.toggle("is-show", isDirty);
  };

  let loadedSha256 = "";
  const loadDocFromDisk = async () => {
    const res = await fetch(`${apiBase}/api/doc?path=${encodeURIComponent(CFG.path)}`, {
      headers: { [TOKEN_HEADER]: bridgeToken }
    });
    const data = await res.json();
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
    loadedText = data.content;
    loadedMtimeNs = String(data.mtime_ns || "");
    loadedSha256 = String(data.content_sha256 || "");
    if (ta) {
      ta.value = loadedText;
      ta.setSelectionRange(0, 0);
      ta.scrollTop = 0;
    }
    if (conflictBanner) conflictBanner.classList.remove("is-show");
    updateMetrics();
  };

  const enterEdit = async () => {
    if (!canEdit || !ta) return;
    try {
      await loadDocFromDisk();
      document.body.classList.add("md-editing");
      if (rEdit) rEdit.checked = true;
      ta.focus();
    } catch (err) {
      if (rPreview) rPreview.checked = true;
      showToast(`Failed to load source: ${err.message}`);
    }
  };

  const exitEdit = () => {
    if (isDirty && !window.confirm("Discard unsaved changes and return to preview?")) {
      if (rEdit) rEdit.checked = true;
      return;
    }
    isDirty = false;
    if (conflictBanner) conflictBanner.classList.remove("is-show");
    document.body.classList.remove("md-editing");
    if (rPreview) rPreview.checked = true;
  };

  const saveDoc = async (force = false) => {
    if (!canEdit || !ta || isSaving) return;
    isSaving = true;
    if (saveBtn) saveBtn.disabled = true;
    try {
      const payload = {
        path: CFG.path,
        content: ta.value,
        expected_mtime_ns: loadedMtimeNs,
        expected_sha256: loadedSha256,
        force: Boolean(force),
        render_inline: isHttp
      };
      const res = await fetch(`${apiBase}/api/save`, {
        method: "POST",
        headers: { "Content-Type": "application/json", [TOKEN_HEADER]: bridgeToken },
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (res.status === 409 && data.conflict) {
        if (conflictMsg) conflictMsg.textContent = `${data.error} (reload latest from disk or force overwrite)`;
        if (conflictBanner) conflictBanner.classList.add("is-show");
        showToast("External file conflict detected");
        return;
      }
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);

      isDirty = false;
      loadedText = ta.value;
      loadedMtimeNs = String(data.mtime_ns || "");
      loadedSha256 = String(data.content_sha256 || "");
      if (conflictBanner) conflictBanner.classList.remove("is-show");
      updateMetrics();

      if (isHttp && typeof data.body_html === "string") {
        if (data.has_mermaid && typeof window.mermaid === "undefined") {
          window.location.reload();
          return;
        }
        if (specBody) specBody.innerHTML = data.body_html;
        if (Array.isArray(data.headings)) { headings = data.headings; renderToc(); }
        if (mtimeLabel && data.mtime_str) mtimeLabel.textContent = data.mtime_str;
        if (data.title) document.title = `${data.title} · Agents Reports`;
        document.body.classList.remove("md-editing");
        if (rPreview) rPreview.checked = true;
        await renderMermaidBlocks();
        showToast("Saved and updated preview");
      } else {
        window.location.reload();
      }
    } catch (err) {
      showToast(`Save failed: ${err.message}`);
    } finally {
      isSaving = false;
      if (saveBtn) saveBtn.disabled = false;
    }
  };

  if (rPreview) rPreview.addEventListener("change", () => { if (rPreview.checked && document.body.classList.contains("md-editing")) exitEdit(); });
  if (rEdit) rEdit.addEventListener("change", () => { if (rEdit.checked && !document.body.classList.contains("md-editing")) enterEdit(); });
  if (cancelBtn) cancelBtn.addEventListener("click", exitEdit);
  if (saveBtn) saveBtn.addEventListener("click", () => saveDoc(false));
  if (reloadBtn) {
    reloadBtn.addEventListener("click", async () => {
      if (isDirty && !window.confirm("Reloading from disk will discard your current edits. Continue?")) return;
      try { await loadDocFromDisk(); ta && ta.focus(); showToast("Reloaded latest from disk"); }
      catch (err) { showToast(`Reload failed: ${err.message}`); }
    });
  }
  if (forceBtn) forceBtn.addEventListener("click", () => saveDoc(true));

  if (ta) {
    ta.addEventListener("input", updateMetrics);
    ta.addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        saveDoc(false);
        return;
      }
      if (e.key === "Tab" && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault();
        const s = ta.selectionStart;
        const end = ta.selectionEnd;
        ta.setRangeText("  ", s, end, "end");
        updateMetrics();
      }
    });
  }

  window.addEventListener("beforeunload", (e) => {
    if (isDirty) { e.preventDefault(); e.returnValue = ""; }
  });

  const lbDialog = document.getElementById("md-lightbox");
  const lbBody = document.getElementById("md-lightbox-body");
  const lbTitle = document.getElementById("md-lightbox-title");
  const lbClose = document.getElementById("btn-close-md-lightbox");
  const closeLb = () => {
    if (lbDialog && lbDialog.open) lbDialog.close();
    if (lbBody) lbBody.innerHTML = "";
  };
  if (lbClose) lbClose.addEventListener("click", closeLb);
  if (lbDialog) {
    lbDialog.addEventListener("click", (e) => { if (e.target === lbDialog) closeLb(); });
  }
  if (specBody) {
    specBody.addEventListener("click", (e) => {
      const img = e.target.closest("img");
      const mSvg = e.target.closest(".mermaid svg");
      if (!img && !mSvg) return;
      if (!lbDialog || !lbBody) return;
      lbBody.innerHTML = "";
      if (img) {
        const clone = img.cloneNode(true);
        clone.removeAttribute("class");
        lbBody.appendChild(clone);
        if (lbTitle) lbTitle.textContent = img.alt || "Image Preview";
      } else if (mSvg) {
        const clone = mSvg.cloneNode(true);
        clone.style.minWidth = "min(960px, 84vw)";
        lbBody.appendChild(clone);
        if (lbTitle) lbTitle.textContent = "Diagram Preview";
      }
      lbDialog.showModal();
    });
  }

  document.addEventListener("keydown", (e) => {
    if (document.body.classList.contains("md-editing")) {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        saveDoc(false);
      } else if (e.key === "Escape") {
        e.preventDefault();
        exitEdit();
      }
      return;
    }
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const tag = (e.target && e.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA" || (e.target && e.target.isContentEditable)) return;
    const k = e.key.toLowerCase();
    if (k === "e" && canEdit) { e.preventDefault(); enterEdit(); }
    else if (k === "t") { e.preventDefault(); toggleTreeDesktop(); }
    else if (k === "w") { e.preventDefault(); if (btnWide) btnWide.click(); }
    else if (k === "j") { e.preventDefault(); jumpToHeading(activeTocIdx + 1); }
    else if (k === "k") { e.preventDefault(); jumpToHeading(activeTocIdx - 1); }
    else if (e.key === "+" || e.key === "=") { e.preventDefault(); stepScale(1); }
    else if (e.key === "-") { e.preventDefault(); stepScale(-1); }
  });

  const SSE_DORMANT_KEY = "ar-sse-dormant-origin";
  function initMdSseBus() {
    if (!isHttp || !bridgeToken || typeof EventSource === "undefined") return;
    const isDormant = () => {
      try {
        const obj = JSON.parse(localStorage.getItem(SSE_DORMANT_KEY) || "null");
        return Boolean(obj && obj.origin === location.origin && obj.token === bridgeToken);
      } catch (_) { return false; }
    };
    const markDormant = () => {
      try { localStorage.setItem(SSE_DORMANT_KEY, JSON.stringify({ origin: location.origin, token: bridgeToken, ts: Date.now() })); } catch (_) {}
    };
    if (isDormant()) return;
    const bc = typeof BroadcastChannel !== "undefined" ? new BroadcastChannel("ar-live-bus") : null;
    let isUnloading = false;
    const onBus = (type, payload) => {
      if (type === "md_updated" && payload && payload.path === CFG.path && !isDirty && !document.body.classList.contains("md-editing")) {
        isUnloading = true;
        window.location.reload();
      }
    };
    if (bc) bc.onmessage = (ev) => { if (ev.data && ev.data.type) onBus(ev.data.type, ev.data.payload); };
    const runLeader = () => new Promise((resolve) => {
      if (isDormant()) { resolve(); return; }
      const es = new EventSource("/api/events");
      let closed = false;
      const done = (dormant, reason) => {
        if (closed) return;
        closed = true;
        try { es.close(); } catch (_) {}
        if (dormant) {
          markDormant();
          if (bc) bc.postMessage({ type: reason || "idle-shutdown", payload: { token: bridgeToken } });
        }
        resolve();
      };
      const markUnloading = () => { isUnloading = true; done(false); };
      window.addEventListener("beforeunload", markUnloading, { once: true });
      window.addEventListener("pagehide", markUnloading, { once: true });
      es.addEventListener("md_updated", (e) => {
        let data = {};
        try { data = JSON.parse(e.data || "{}"); } catch (_) {}
        onBus("md_updated", data);
        if (bc) bc.postMessage({ type: "md_updated", payload: data });
      });
      es.addEventListener("idle-shutdown", () => done(true, "idle-shutdown"));
      es.addEventListener("evicted", () => done(false, "evicted"));
      es.onerror = () => {
        if (isUnloading) { done(false); return; }
        fetch("/api/health", { cache: "no-store" })
          .then((res) => done(!res.ok, res.ok ? "transient" : "idle-shutdown"))
          .catch(() => done(true, "idle-shutdown"));
      };
    });
    if (navigator.locks && typeof navigator.locks.request === "function") {
      navigator.locks.request("ar-sse-leader", runLeader).catch(() => {});
    } else {
      runLeader();
    }
  }

  const langBtn = document.getElementById("btn-lang-toggle");
  const setLocale = (loc, persist) => {
    if (!I18N_BUNDLES[loc]) return;
    curLocale = loc;
    if (persist) { try { localStorage.setItem(LOCALE_KEY, loc); } catch (_) {} }
    applyStaticI18n();
    syncThemeTitle();
    syncPinBtn();
    renderToc();
    const tabLbl = document.getElementById("lbl-recent-tab");
    if (tabLbl) tabLbl.textContent = recentDocsCache.length ? `${tr("recent", "Recent")} (${recentDocsCache.length})` : tr("recent", "Recent");
    const recInp = document.getElementById("md-recent-search");
    renderRecentList(recInp ? recInp.value : "");
  };
  if (langBtn) {
    langBtn.addEventListener("click", () => {
      const idx = LOCALE_ORDER.indexOf(curLocale);
      setLocale(LOCALE_ORDER[(idx + 1) % LOCALE_ORDER.length], true);
    });
  }
  window.addEventListener("storage", (ev) => {
    if (ev.key === LOCALE_KEY && ev.newValue && I18N_BUNDLES[ev.newValue]) { setLocale(ev.newValue, false); }
  });

  applyStaticI18n();
  renderMermaidBlocks();
  initMdSseBus();
})();
