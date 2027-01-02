(() => {
  "use strict";
  const _readJsonScript = (id, fallback) => {
    const node = document.getElementById(id);
    if (node && node.textContent) {
      try { return JSON.parse(node.textContent); } catch (_) {}
    }
    return fallback;
  };
  const SHELF_CFG = _readJsonScript("ar-shelf-config", {});
  const LOCALE_ORDER = ["zh-Hant", "zh-Hans", "en"];
  const LOCALE_KEY = "ar-locale";
  const I18N_BUNDLES = SHELF_CFG.i18n_bundles || {};
  let curLocale = SHELF_CFG.locale || "en";
  try {
    const savedLoc = localStorage.getItem(LOCALE_KEY);
    if (savedLoc && I18N_BUNDLES[savedLoc]) curLocale = savedLoc;
  } catch (_) {}
  const tr = (k, fb) => {
    const dict = I18N_BUNDLES[curLocale] || SHELF_CFG.i18n || {};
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
  const META_PREFIX = SHELF_CFG.bridgeMetaPrefix || "ar";
  const WIN_PREFIX = SHELF_CFG.bridgeWindowPrefix || "AR";
  const CAT = window.__AGENTS_REPORTS_CATALOG__ || { bundles: [], sessions: [] };
  const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const fmtDateTime = (raw) => {
    const s = String(raw || "").trim();
    if (!s) return "";
    const m = s.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/);
    if (m) return `${m[1]} ${m[2]}`;
    const d = s.match(/^(\d{4}-\d{2}-\d{2})/);
    return d ? d[1] : s;
  };
  const shortWs = (ws) => String(ws || "").replace(/^~\/projects\//i, "");
  const aLbl = (a) => String(a || "agent");
  const toast = document.getElementById("toast");
  let tt = null;
  const showToast = (m) => { toast.textContent = m; toast.classList.add("show"); clearTimeout(tt); tt = setTimeout(() => toast.classList.remove("show"), 2200); };

  const LKEY = "ar-shelf-layout";
  const SKEY = "ar-tree-collapsed";
  const TKEY = "ar-color-scheme";
  const OPENED_KEY = "ar-opened-versions";
  const SSE_DORMANT_KEY = "ar-sse-dormant-origin";
  const readOpenedMap = () => {
    try { const raw = localStorage.getItem(OPENED_KEY); return raw ? (JSON.parse(raw) || {}) : {}; } catch (_) { return {}; }
  };
  let openedVersions = readOpenedMap();
  const isUnopened = (b) => isActiveReport(b) && Number(b.latest || 1) > Number(openedVersions[b.bundle_id] || 0);
  let initLayout = "grid";
  try { const saved = localStorage.getItem(LKEY); if (saved === "grid" || saved === "list") initLayout = saved; } catch (_) {}
  const bridgeMetaTok = document.querySelector(`meta[name="${META_PREFIX}-bridge-token"]`) || document.querySelector('meta[name="ar-bridge-token"]');
  const BRIDGE_TOKEN = (bridgeMetaTok && bridgeMetaTok.content) || "";
  const MD_BRIDGE = window[`__${WIN_PREFIX}_MD_BRIDGE__`] || window.__AR_MD_BRIDGE__ || null;
  const HAS_MD_BRIDGE = Boolean(MD_BRIDGE && BRIDGE_TOKEN && (window.location.protocol === "http:" || window.location.protocol === "https:"));
  const initRecentMd = window[`__${WIN_PREFIX}_RECENT_MD__`] || window.__AR_RECENT_MD__;
  const st = {
    q: "",
    scope: { type: "all", value: "" },
    tab: "latest",
    layout: initLayout,
    mdDocs: Array.isArray(initRecentMd) ? initRecentMd : []
  };
  const sessOf = (b) => b.active_session || { agent: "agent", session_id: "unbound", session_short: "main", session_title: "Unbound session", resume_cmd: "" };
  const isActiveReport = (b) => b.status !== "sealed" && b.status !== "voided";

  async function refreshRecentMdDocs() {
    if (!HAS_MD_BRIDGE || typeof MD_BRIDGE.recent !== "function") return;
    try {
      const data = await MD_BRIDGE.recent();
      if (data && data.ok && Array.isArray(data.docs)) {
        st.mdDocs = data.docs;
        renderAll();
      }
    } catch (_) {}
  }

  function filteredMdDocs() {
    const q = st.q.trim().toLowerCase();
    return (st.mdDocs || []).filter((d) => {
      if (!q) return true;
      return [d.title, d.filename, d.compact_path, d.dir].join(" ").toLowerCase().includes(q);
    });
  }

  function mdCardHtml(d) {
    const href = `/md?path=${encodeURIComponent(d.path)}`;
    const ts = fmtDateTime(d.mtime_str || d.opened_at);
    return `<a class="shelf-card" href="${esc(href)}">
      <div class="shelf-card-top">
        ${d.pinned ? `<span class="state-label reviewing">${esc(tr("pinned", "Pinned"))}</span>` : `<span class="meta-chip">MD</span>`}
        <span class="md-card-actions">
          <button type="button" class="md-icon-btn${d.pinned ? " is-pinned" : ""}" data-md-pin="${esc(d.path)}" data-pinned="${d.pinned ? "1" : "0"}" title="${d.pinned ? "Unpin file" : "Pin file"}">${d.pinned ? "★" : "☆"}</button>
          <button type="button" class="md-icon-btn" data-md-remove="${esc(d.path)}" title="Remove from recent list">×</button>
        </span>
      </div>
      <h3>${esc(d.title || d.filename)}</h3>
      <p class="shelf-card-desc">${esc(d.compact_path)}</p>
      <div class="shelf-card-foot"><span>${esc(ts)} · ${esc(d.parent_name || "")}</span><span class="circle-arrow" aria-hidden="true">→</span></div>
    </a>`;
  }

  function mdListRowHtml(d) {
    const href = `/md?path=${encodeURIComponent(d.path)}`;
    const ts = fmtDateTime(d.mtime_str || d.opened_at);
    return `<a class="shelf-list-row" href="${esc(href)}">
      <div class="shelf-list-main">
        <div class="shelf-list-head">${d.pinned ? `<span class="state-label reviewing">${esc(tr("pinned", "Pinned"))}</span>` : `<span class="meta-chip">MD</span>`}<span class="shelf-list-title">${esc(d.title || d.filename)}</span></div>
        <div class="shelf-list-desc">${esc(d.compact_path)}</div>
      </div>
      <div class="shelf-list-right">
        <span class="md-card-actions">
          <button type="button" class="md-icon-btn${d.pinned ? " is-pinned" : ""}" data-md-pin="${esc(d.path)}" data-pinned="${d.pinned ? "1" : "0"}" title="${d.pinned ? "Unpin file" : "Pin file"}">${d.pinned ? "★" : "☆"}</button>
          <button type="button" class="md-icon-btn" data-md-remove="${esc(d.path)}" title="Remove from recent list">×</button>
        </span>
        <span>${esc(ts)}</span><span class="circle-arrow" aria-hidden="true">→</span>
      </div>
    </a>`;
  }

  function renderMdItemsHtml(arr) {
    if (st.layout === "list") return `<div class="shelf-list">${arr.map(mdListRowHtml).join("")}</div>`;
    return `<div class="shelf-cards">${arr.map(mdCardHtml).join("")}</div>`;
  }

  function scopedBundles() {
    const all = CAT.bundles || [];
    const sc = st.scope;
    // Sealed and Voided reports are strictly isolated to their dedicated views
    if (sc.type === "sealed") return all.filter((b) => b.status === "sealed");
    if (sc.type === "voided") return all.filter((b) => b.status === "voided");
    const active = all.filter(isActiveReport);
    if (sc.type === "reviewing") return active;
    if (sc.type === "agent") return active.filter((b) => aLbl(sessOf(b).agent).toLowerCase() === sc.value);
    if (sc.type === "project") return active.filter((b) => b.project === sc.value);
    return active;
  }

  function filteredBundles() {
    const q = st.q.trim().toLowerCase();
    return scopedBundles().filter((b) => {
      if (!q) return true;
      const s = sessOf(b);
      return [b.project, b.workspace_path, b.title, b.date, b.bundle_id, s.session_title, "#" + (s.session_short || ""), ...(b.tldr || [])].join(" ").toLowerCase().includes(q);
    });
  }

  function scopeLabel() {
    const sc = st.scope;
    if (sc.type === "reviewing") return tr("status_reviewing", "In Review");
    if (sc.type === "sealed") return tr("status_sealed", "Sealed");
    if (sc.type === "voided") return tr("status_voided", "Voided");
    if (sc.type === "agent") return sc.value;
    if (sc.type === "project") return sc.value;
    return tr("all_active", "All Active");
  }

  function statusBadgeHtml(b) {
    if (b.status === "sealed") return `<span class="state-label sealed">${esc(tr("status_sealed", "Sealed"))}</span>`;
    if (b.status === "voided") return `<span class="state-label voided">${esc(tr("status_voided", "Voided"))}</span>`;
    return `<span class="state-label reviewing">${b.open_comments ? `${b.open_comments} ${esc(tr("open_unit", "open"))}` : esc(tr("status_reviewing", "In Review"))}</span>`;
  }

  function cardHtml(b) {
    const s = sessOf(b);
    const isRev = isActiveReport(b);
    const badge = statusBadgeHtml(b);
    const newBadge = isUnopened(b) ? `<span class="new-ver-badge">${esc(tr("new_version_badge", "NEW"))} v${b.latest}</span>` : "";
    const ts = fmtDateTime(b.updated_at || b.date);
    return `<a class="shelf-card" href="${esc(b.view_href)}">
      <div class="shelf-card-top">${isRev ? badge : ""}${newBadge}<span class="meta-chip">#${esc(s.session_short || "main")}</span><span class="meta-chip">v${b.latest}</span>${!isRev ? badge : ""}</div>
      <h3>${esc(b.title)}</h3>
      <p class="shelf-card-desc">${esc((b.tldr && b.tldr[0]) || shortWs(b.workspace_path))}</p>
      <div class="shelf-card-foot"><span>${esc(ts)} · ${esc(b.project)}</span><span class="circle-arrow" aria-hidden="true">→</span></div>
    </a>`;
  }

  function listRowHtml(b) {
    const s = sessOf(b);
    const isRev = isActiveReport(b);
    const badge = statusBadgeHtml(b);
    const newBadge = isUnopened(b) ? `<span class="new-ver-badge">${esc(tr("new_version_badge", "NEW"))} v${b.latest}</span>` : "";
    const ts = fmtDateTime(b.updated_at || b.date);
    return `<a class="shelf-list-row" href="${esc(b.view_href)}">
      <div class="shelf-list-main">
        <div class="shelf-list-head">${isRev ? badge : ""}${newBadge}<span class="meta-chip">#${esc(s.session_short || "main")}</span><span class="meta-chip">v${b.latest}</span><span class="shelf-list-title">${esc(b.title)}</span></div>
        <div class="shelf-list-desc">${esc((b.tldr && b.tldr[0]) || shortWs(b.workspace_path))}</div>
      </div>
      <div class="shelf-list-right">${!isRev ? badge : ""}<span>${esc(b.project)}</span><span>${esc(ts)}</span><span class="circle-arrow" aria-hidden="true">→</span></div>
    </a>`;
  }

  function renderItemsHtml(arr) {
    if (st.layout === "list") return `<div class="shelf-list">${arr.map(listRowHtml).join("")}</div>`;
    return `<div class="shelf-cards">${arr.map(cardHtml).join("")}</div>`;
  }

  function syncLayoutButtons() {
    document.querySelectorAll("#shelf-layout-toggle .layout-btn").forEach((btn) => {
      const act = btn.getAttribute("data-layout") === st.layout;
      btn.classList.toggle("is-active", act);
      btn.setAttribute("aria-pressed", act ? "true" : "false");
    });
  }

  function renderLeftNav() {
    const all = CAT.bundles || [];
    const active = all.filter(isActiveReport);
    const revN = active.length;
    const sealN = all.filter((b) => b.status === "sealed").length;
    const voidN = all.filter((b) => b.status === "voided").length;
    const topPill = document.getElementById("top-review-pill");
    if (topPill) {
      if (revN > 0) { topPill.textContent = `${revN} ${tr("in_review_count", "in review")}`; topPill.style.display = ""; }
      else { topPill.style.display = "none"; }
    }

    const isAct = (t, v = "") => st.scope.type === t && st.scope.value === v;

    document.getElementById("nav-view-list").innerHTML = [
      { t: "all", lbl: tr("all_active", "All Active"), n: revN },
      { t: "reviewing", lbl: tr("status_reviewing", "In Review"), n: revN },
      { t: "sealed", lbl: tr("status_sealed", "Sealed"), n: sealN },
      { t: "voided", lbl: tr("status_voided", "Voided"), n: voidN }
    ].map((x) => `
      <button type="button" class="nav-pill ${isAct(x.t) ? "is-active" : ""}" data-scope-type="${x.t}" data-scope-val="">
        <span class="nav-pill-left"><span>${esc(x.lbl)}</span></span>
        <span class="nav-pill-cnt">${x.n}</span>
      </button>
    `).join("");

    const docsSec = document.getElementById("nav-docs-sec");
    if (docsSec) {
      docsSec.style.display = HAS_MD_BRIDGE ? "" : "none";
      if (HAS_MD_BRIDGE) {
        document.getElementById("nav-docs-list").innerHTML = `
          <button type="button" class="nav-pill ${isAct("md") ? "is-active" : ""}" data-scope-type="md" data-scope-val="">
            <span class="nav-pill-left"><span>Markdown</span></span>
            <span class="nav-pill-cnt">${(st.mdDocs || []).length}</span>
          </button>
        `;
      }
    }

    const agMap = new Map();
    for (const b of active) {
      const a = aLbl(sessOf(b).agent).toLowerCase();
      agMap.set(a, (agMap.get(a) || 0) + 1);
    }
    const agentSec = document.getElementById("nav-agent-sec");
    const agentNodes = Array.from(agMap.entries()).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    if (agentSec) agentSec.style.display = agentNodes.length ? "" : "none";
    document.getElementById("nav-agent-list").innerHTML = agentNodes.map(([k, n]) => `
      <button type="button" class="nav-pill ${isAct("agent", k) ? "is-active" : ""}" data-scope-type="agent" data-scope-val="${esc(k)}">
        <span class="nav-pill-left"><span>${esc(k)}</span></span>
        <span class="nav-pill-cnt">${n}</span>
      </button>
    `).join("");

    const projOrder = new Map();
    for (const b of all) projOrder.set(b.project, (projOrder.get(b.project) || 0) + 1);
    const projActive = new Map();
    for (const b of active) projActive.set(b.project, (projActive.get(b.project) || 0) + 1);
    const projs = Array.from(projOrder.keys()).sort((a, b) => (projActive.get(b) || 0) - (projActive.get(a) || 0) || (projOrder.get(b) || 0) - (projOrder.get(a) || 0));
    document.getElementById("nav-project-list").innerHTML = projs.map((p) => `
      <button type="button" class="nav-pill ${isAct("project", p) ? "is-active" : ""}" data-scope-type="project" data-scope-val="${esc(p)}">
        <span class="nav-pill-left"><span>${esc(p)}</span></span>
        <span class="nav-pill-cnt">${projActive.get(p) || 0}</span>
      </button>
    `).join("");
  }

  function renderRightBento() {
    if (st.scope.type === "md") {
      const docs = st.mdDocs || [];
      const pinned = docs.filter((d) => d.pinned);
      const pinHtml = pinned.slice(0, 6).map((d) => `<div class="bento-sess-row">
        <div style="min-width:0;">
          <div class="bento-sess-name" title="${esc(d.title || d.filename)}">${esc(d.title || d.filename)}</div>
          <div class="bento-sess-sub">${esc(d.compact_path)}</div>
        </div>
        <a class="btn-quiet" style="padding:4px 10px;text-decoration:none;" href="/md?path=${encodeURIComponent(d.path)}">${esc(tr("open_btn", "Open"))}</a>
      </div>`).join("");
      document.getElementById("shelf-bento-right").innerHTML = `
        <div class="bento-kpi-row">
          <div class="bento-card"><span class="bento-lbl">${esc(tr("recent_files", "Recent Files"))}</span><span class="bento-big is-accent">${docs.length}</span></div>
          <div class="bento-card"><span class="bento-lbl">${esc(tr("pinned", "Pinned"))}</span><span class="bento-big">${pinned.length}</span></div>
        </div>
        <div class="bento-card">
          <span class="bento-lbl" style="color:var(--ink-heading);">${esc(tr("pinned_shortcuts", "Pinned Shortcuts"))}</span>
          <div>${pinHtml || `<p class="comment-meta">${esc(tr("no_pinned_md", "Star any Markdown card to pin it here."))}</p>`}</div>
        </div>
        <div class="bento-card">
          <span class="bento-lbl" style="color:var(--ink-heading);">${esc(tr("shortcuts_lbl", "Shortcuts"))}</span>
          <div class="decision-note"><p>${esc(tr("md_shortcuts_hint", "Press E inside any document to edit in place, Cmd+S to save atomically with conflict detection, or promote it into a versioned report."))}</p></div>
        </div>
      `;
      return;
    }

    const all = CAT.bundles || [];
    const pool = scopedBundles();
    const sc = st.scope;
    const statPool = sc.type === "project"
      ? all.filter((b) => b.project === sc.value)
      : (sc.type === "agent" ? all.filter((b) => aLbl(sessOf(b).agent).toLowerCase() === sc.value) : all);
    const revN = statPool.filter(isActiveReport).length;
    const sealN = statPool.filter((b) => b.status === "sealed").length;
    const nonVoid = statPool.filter((b) => b.status !== "voided");
    const pct = nonVoid.length ? Math.round((sealN / nonVoid.length) * 100) : 100;
    const scopeTag = (sc.type === "project" || sc.type === "agent") ? ` · ${scopeLabel()}` : "";
    const sessHeading = sc.type === "sealed" ? tr("sealed_sessions", "Sealed Sessions") : (sc.type === "voided" ? tr("voided_sessions", "Voided Sessions") : `${tr("active_sessions", "Active Sessions")}${scopeTag}`);

    const sessMap = new Map();
    for (const b of pool) {
      const s = sessOf(b);
      const k = `${s.agent || "agent"}:${s.session_id || "unbound"}`;
      if (!sessMap.has(k)) {
        sessMap.set(k, {
          session_short: s.session_short || "main",
          session_title: s.session_title || "Untitled session",
          workspace_path: b.workspace_path || "",
          resume_cmd: s.resume_cmd || "",
          latest_updated_at: b.updated_at || b.date || "",
          bundle_count: 0
        });
      }
      const e = sessMap.get(k);
      e.bundle_count++;
      if ((b.updated_at || b.date || "") > e.latest_updated_at) e.latest_updated_at = b.updated_at || b.date || "";
    }
    const sessions = Array.from(sessMap.values()).sort((a, b) => String(b.latest_updated_at).localeCompare(String(a.latest_updated_at))).slice(0, 5);
    const sessHtml = sessions.map((s) => `<div class="bento-sess-row">
      <div style="min-width:0;">
        <div class="bento-sess-name" title="${esc(s.session_title)}">${esc(s.session_title)}</div>
        <div class="bento-sess-sub">#${esc(s.session_short)} · ${esc(shortWs(s.workspace_path))}${s.bundle_count > 1 ? ` · ${s.bundle_count} ${esc(tr("reports_unit", "reports"))}` : ""}</div>
      </div>
      ${s.resume_cmd ? `<button type="button" class="btn-quiet" style="padding:4px 10px;" data-copy-cmd="${esc(s.resume_cmd)}">${esc(tr("copy", "Copy"))}</button>` : ""}
    </div>`).join("");

    const projStats = new Map();
    for (const b of nonVoid) {
      const cur = projStats.get(b.project) || { total: 0, sealed: 0 };
      cur.total++; if (b.status === "sealed") cur.sealed++;
      projStats.set(b.project, cur);
    }
    const barRows = [
      `<div class="viz-bar-row"><span class="viz-bar-label">${scopeTag ? `${esc(scopeLabel())} (${nonVoid.length})` : `${esc(tr("active_and_sealed", "Active & Sealed"))} (${nonVoid.length})`}</span><div class="viz-bar-track"><div class="viz-bar-fill" style="width:${pct}%;"></div></div><span class="viz-bar-val">${pct}%</span></div>`,
      ...(projStats.size > 1 ? Array.from(projStats.entries()).slice(0, 3).map(([p, c]) => {
        const pp = Math.round((c.sealed / c.total) * 100);
        return `<div class="viz-bar-row"><span class="viz-bar-label">${esc(p)}</span><div class="viz-bar-track"><div class="viz-bar-fill neutral" style="width:${pp}%;"></div></div><span class="viz-bar-val">${pp}%</span></div>`;
      }) : [])
    ].join("");

    document.getElementById("shelf-bento-right").innerHTML = `
      <div class="bento-kpi-row">
        <div class="bento-card"><span class="bento-lbl">${esc(tr("status_reviewing", "In Review"))}${esc(scopeTag)}</span><span class="bento-big ${revN ? "is-accent" : ""}">${revN}</span></div>
        <div class="bento-card"><span class="bento-lbl">${esc(tr("status_sealed", "Sealed"))}${esc(scopeTag)}</span><span class="bento-big">${sealN}</span></div>
      </div>
      <div class="bento-card">
        <span class="bento-lbl" style="color:var(--ink-heading);">${esc(sessHeading)}</span>
        <div>${sessHtml || `<p class="comment-meta">${esc(tr("no_active_sessions", "No active sessions in this view."))}</p>`}</div>
      </div>
      <div class="bento-card">
        <span class="bento-lbl" style="color:var(--ink-heading);">${esc(tr("signoff_progress", "Sign-Off Progress"))}${esc(scopeTag)}</span>
        <div class="viz-bars-list">${barRows}</div>
      </div>
    `;
  }

  function renderBoard() {
    const tabsWrap = document.getElementById("shelf-view-tabs");
    if (st.scope.type === "md") {
      if (tabsWrap) tabsWrap.style.visibility = "hidden";
      document.getElementById("shelf-hero-slot").innerHTML = "";
      const docs = filteredMdDocs();
      document.getElementById("shelf-scope-slot").innerHTML = `<div class="scope-bar">
        <div class="scope-title"><span>${esc(tr("md_viewer_title", "Markdown Viewer"))}</span><span class="meta-chip">${docs.length}</span></div>
        <form class="md-quick-open-form" id="md-quick-open-form">
          <input type="text" class="md-quick-open-input" id="md-quick-open-input" placeholder="${esc(tr("md_quick_open_ph", "Paste an allowlisted .md path and press Enter..."))}" aria-label="Local Markdown file path">
          <button type="submit" class="btn-quiet">${esc(tr("open_btn", "Open"))}</button>
        </form>
      </div>`;
      const qForm = document.getElementById("md-quick-open-form");
      if (qForm) {
        qForm.addEventListener("submit", (ev) => {
          ev.preventDefault();
          const inp = document.getElementById("md-quick-open-input");
          const raw = (inp && inp.value || "").trim().replace(/^["']|["']$/g, "");
          if (!raw) return;
          window.location.href = `/md?path=${encodeURIComponent(raw)}`;
        });
      }
      const slot = document.getElementById("shelf-board-slot");
      if (!docs.length) {
        slot.innerHTML = `<div class="bento-card"><p class="decision-note">${esc(tr("no_recent_md", "No recent Markdown files yet."))}</p></div>`;
        return;
      }
      slot.innerHTML = renderMdItemsHtml(docs);
      return;
    }
    if (tabsWrap) tabsWrap.style.visibility = "";

    const isSingleProject = st.scope.type === "project";
    const projTabBtn = document.querySelector('#shelf-view-tabs .shelf-tab[data-tab="project"]');
    if (projTabBtn) {
      projTabBtn.style.display = isSingleProject ? "none" : "";
      if (isSingleProject && st.tab === "project") {
        st.tab = "latest";
        document.querySelectorAll("#shelf-view-tabs .shelf-tab").forEach((el) => {
          const act = el.getAttribute("data-tab") === "latest";
          el.classList.toggle("is-active", act);
          el.setAttribute("aria-selected", act ? "true" : "false");
        });
      }
    }

    const scopeSlot = document.getElementById("shelf-scope-slot");
    if (st.scope.type === "project" || st.scope.type === "agent" || st.scope.type === "sealed" || st.scope.type === "voided") {
      const pool = scopedBundles();
      scopeSlot.innerHTML = `<div class="scope-bar">
        <div class="scope-title"><span>${esc(scopeLabel())}</span><span class="meta-chip">${pool.length}</span></div>
      </div>`;
    } else {
      scopeSlot.innerHTML = "";
    }

    const list = filteredBundles();
    const heroSlot = document.getElementById("shelf-hero-slot");
    const topRev = list.find(isActiveReport);
    if (topRev && !st.q.trim() && st.scope.type !== "sealed" && st.scope.type !== "voided") {
      const s = sessOf(topRev);
      heroSlot.innerHTML = `<section class="hero-card">
        <div style="min-width:0;">
          <div class="hero-kicker">${esc(tr("ready_for_review", "Ready for Review"))} · v${topRev.latest}${topRev.open_comments ? ` · ${topRev.open_comments} ${esc(tr("open_unit", "open"))}` : ""}</div>
          <div class="hero-title">${esc(topRev.title)}</div>
          <div class="hero-sub">#${esc(s.session_short)} · ${esc(topRev.project)} · ${esc(fmtDateTime(topRev.updated_at || topRev.date))}</div>
        </div>
        <a class="btn-primary" href="${esc(topRev.view_href)}">${esc(tr("open_review", "Open Review"))} →</a>
      </section>`;
    } else {
      heroSlot.innerHTML = "";
    }

    const slot = document.getElementById("shelf-board-slot");
    if (!list.length) {
      const totalSealed = (CAT.bundles || []).filter((b) => b.status === "sealed").length;
      const totalVoided = (CAT.bundles || []).filter((b) => b.status === "voided").length;
      if (!st.q.trim() && st.scope.type !== "sealed" && st.scope.type !== "voided" && (totalSealed > 0 || totalVoided > 0)) {
        slot.innerHTML = `<div class="bento-card" style="flex-direction:row;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;">
          <div>
            <div class="hero-title" style="font-size:1rem;">${esc(tr("all_reviews_clear", "All active reviews are clear"))}</div>
            <p class="decision-note">${esc(tr("isolated_hint", "Sealed and voided reports are isolated in their sidebar views"))} (${totalSealed} ${esc(tr("status_sealed", "Sealed"))}${totalVoided ? ` · ${totalVoided} ${esc(tr("status_voided", "Voided"))}` : ""}).</p>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            ${totalSealed > 0 ? `<button type="button" class="btn-quiet" data-jump-sealed="1">${esc(tr("view_sealed", "View Sealed"))} (${totalSealed})</button>` : ""}
            ${totalVoided > 0 ? `<button type="button" class="btn-quiet" data-jump-voided="1">${esc(tr("view_voided", "View Voided"))} (${totalVoided})</button>` : ""}
          </div>
        </div>`;
      } else {
        slot.innerHTML = `<div class="bento-card"><p class="decision-note">${esc(tr("no_matching_reports", "No matching reports found."))}</p></div>`;
      }
      return;
    }
    if (st.tab === "latest") {
      slot.innerHTML = renderItemsHtml(list);
    } else if (st.tab === "session") {
      const map = new Map();
      for (const b of list) {
        const s = sessOf(b);
        const k = `${s.agent || "agent"}:${s.session_id || "unbound"}`;
        if (!map.has(k)) map.set(k, { s, ws: b.workspace_path, arr: [] });
        map.get(k).arr.push(b);
      }
      slot.innerHTML = Array.from(map.values()).map((g) => `<section class="shelf-group-block">
        <div class="shelf-group-head">
          <div>
            <div class="shelf-group-title"><span class="meta-chip">#${esc(g.s.session_short)}</span><span>${esc(g.s.session_title || "Untitled session")}</span></div>
            <div class="shelf-group-sub">${esc(shortWs(g.ws))} · ${g.arr.length} ${esc(tr("reports_unit", "reports"))}</div>
          </div>
          ${g.s.resume_cmd ? `<button type="button" class="btn-quiet" data-copy-cmd="${esc(g.s.resume_cmd)}">${esc(tr("copy_cmd", "Copy Cmd"))}</button>` : ""}
        </div>
        ${renderItemsHtml(g.arr)}
      </section>`).join("");
    } else {
      const map = new Map();
      for (const b of list) {
        if (!map.has(b.project)) map.set(b.project, []);
        map.get(b.project).push(b);
      }
      slot.innerHTML = Array.from(map.entries()).map(([p, arr]) => `<section class="shelf-group-block">
        <div class="shelf-group-head">
          <div class="shelf-group-title"><span>${esc(p)}</span><span class="meta-chip">${arr.length}</span></div>
        </div>
        ${renderItemsHtml(arr)}
      </section>`).join("");
    }
  }

  const renderAll = () => { syncLayoutButtons(); renderLeftNav(); renderBoard(); renderRightBento(); };

  document.getElementById("pane-tree").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-scope-type]");
    if (!btn) return;
    st.scope = { type: btn.getAttribute("data-scope-type"), value: btn.getAttribute("data-scope-val") || "" };
    renderAll();
  });
  document.getElementById("shelf-board-slot").addEventListener("click", async (e) => {
    const pinBtn = e.target.closest("[data-md-pin]");
    if (pinBtn) {
      e.preventDefault(); e.stopPropagation();
      const path = pinBtn.getAttribute("data-md-pin") || "";
      const curPinned = pinBtn.getAttribute("data-pinned") === "1";
      try {
        const data = MD_BRIDGE && typeof MD_BRIDGE.pin === "function" ? await MD_BRIDGE.pin(path, !curPinned) : null;
        if (data && data.ok) {
          showToast(data.pinned ? "Pinned file" : "Unpinned file");
          await refreshRecentMdDocs();
        }
      } catch (_) {}
      return;
    }
    const rmBtn = e.target.closest("[data-md-remove]");
    if (rmBtn) {
      e.preventDefault(); e.stopPropagation();
      const path = rmBtn.getAttribute("data-md-remove") || "";
      try {
        const data = MD_BRIDGE && typeof MD_BRIDGE.remove === "function" ? await MD_BRIDGE.remove(path) : null;
        if (data && data.ok) {
          showToast("Removed from recent list");
          await refreshRecentMdDocs();
        }
      } catch (_) {}
      return;
    }
    if (e.target.closest("[data-jump-sealed]")) {
      st.scope = { type: "sealed", value: "" };
      renderAll();
    }
    if (e.target.closest("[data-jump-voided]")) {
      st.scope = { type: "voided", value: "" };
      renderAll();
    }
  });
  document.getElementById("shelf-view-tabs").addEventListener("click", (e) => {
    const t = e.target.closest("[data-tab]");
    if (!t) return;
    st.tab = t.getAttribute("data-tab");
    document.querySelectorAll("#shelf-view-tabs .shelf-tab").forEach((el) => {
      const act = el === t;
      el.classList.toggle("is-active", act);
      el.setAttribute("aria-selected", act ? "true" : "false");
    });
    renderBoard();
  });
  document.getElementById("shelf-layout-toggle").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-layout]");
    if (!btn) return;
    st.layout = btn.getAttribute("data-layout") === "list" ? "list" : "grid";
    try { localStorage.setItem(LKEY, st.layout); } catch (_) {}
    syncLayoutButtons();
    renderBoard();
  });
  document.getElementById("shelf-search").addEventListener("input", (e) => { st.q = e.target.value; renderBoard(); });
  document.addEventListener("click", (e) => {
    const cp = e.target.closest("[data-copy-cmd]");
    if (cp) {
      navigator.clipboard.writeText(cp.getAttribute("data-copy-cmd") || "").then(() => showToast("Copied session command")).catch(() => showToast("Clipboard unavailable"));
    }
  });

  const shelfShell = document.getElementById("shelf-shell-root");
  const btnTreeDesk = document.getElementById("btn-toggle-tree-desktop");
  const btnTreeExpand = document.getElementById("btn-expand-tree");
  const applyShelfTree = (collapsed) => {
    if (!shelfShell) return;
    shelfShell.classList.toggle("tree-collapsed", Boolean(collapsed));
    if (btnTreeDesk) btnTreeDesk.setAttribute("aria-expanded", collapsed ? "false" : "true");
  };
  try { if (localStorage.getItem(SKEY) === "1") applyShelfTree(true); } catch (_) {}
  const toggleShelfTree = () => {
    if (!shelfShell) return;
    const next = !shelfShell.classList.contains("tree-collapsed");
    try { localStorage.setItem(SKEY, next ? "1" : "0"); } catch (_) {}
    applyShelfTree(next);
  };
  if (btnTreeDesk) btnTreeDesk.addEventListener("click", toggleShelfTree);
  if (btnTreeExpand) btnTreeExpand.addEventListener("click", toggleShelfTree);
  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); document.getElementById("shelf-search").focus(); return; }
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const tag = (e.target && e.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (e.key.toLowerCase() === "t") { e.preventDefault(); toggleShelfTree(); }
  });
  const toggleBtn = document.getElementById("btn-toggle-tree");
  if (toggleBtn) toggleBtn.addEventListener("click", () => document.getElementById("pane-tree").classList.toggle("is-open"));

  const metaScheme = document.querySelector('meta[name="color-scheme"]');
  const themeBtn = document.getElementById("btn-theme-toggle");
  const syncThemeTitle = () => {
    const sys = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    const cur = (metaScheme.content === "dark" || metaScheme.content === "light") ? metaScheme.content : sys;
    themeBtn.title = cur === "dark" ? "Switch to light theme" : "Switch to dark theme";
  };
  syncThemeTitle();
  themeBtn.addEventListener("click", () => {
    const sys = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    let curSt = null; try { curSt = localStorage.getItem(TKEY); } catch (_) {}
    const next = (curSt || sys) === "dark" ? "light" : "dark";
    if (next === sys) { try { localStorage.removeItem(TKEY); } catch (_) {} metaScheme.content = "light dark"; }
    else { try { localStorage.setItem(TKEY, next); } catch (_) {} metaScheme.content = next; }
    syncThemeTitle();
  });
  const langBtn = document.getElementById("btn-lang-toggle");
  const setLocale = (loc, persist) => {
    if (!I18N_BUNDLES[loc]) return;
    curLocale = loc;
    if (persist) { try { localStorage.setItem(LOCALE_KEY, loc); } catch (_) {} }
    applyStaticI18n();
    syncThemeTitle();
    renderAll();
  };
  if (langBtn) {
    langBtn.addEventListener("click", () => {
      const idx = LOCALE_ORDER.indexOf(curLocale);
      setLocale(LOCALE_ORDER[(idx + 1) % LOCALE_ORDER.length], true);
    });
  }

  window.addEventListener("storage", (ev) => {
    if (ev.key === OPENED_KEY) { openedVersions = readOpenedMap(); renderBoard(); return; }
    if (ev.key === LOCALE_KEY && ev.newValue && I18N_BUNDLES[ev.newValue]) { setLocale(ev.newValue, false); return; }
    if (ev.key !== TKEY) return;
    metaScheme.content = (ev.newValue === "dark" || ev.newValue === "light") ? ev.newValue : "light dark";
    syncThemeTitle();
  });

  function initShelfSseBus() {
    if (!BRIDGE_TOKEN || !(window.location.protocol === "http:" || window.location.protocol === "https:") || typeof EventSource === "undefined") return;
    const isDormant = () => {
      try {
        const obj = JSON.parse(localStorage.getItem(SSE_DORMANT_KEY) || "null");
        return Boolean(obj && obj.origin === location.origin && obj.token === BRIDGE_TOKEN);
      } catch (_) { return false; }
    };
    const markDormant = () => {
      try { localStorage.setItem(SSE_DORMANT_KEY, JSON.stringify({ origin: location.origin, token: BRIDGE_TOKEN, ts: Date.now() })); } catch (_) {}
    };
    if (isDormant()) return;
    const bc = typeof BroadcastChannel !== "undefined" ? new BroadcastChannel("ar-live-bus") : null;
    let isUnloading = false;
    const onBus = (type) => {
      if (type === "shelf_updated" || type === "bundle_updated") {
        if (!st.q.trim()) { isUnloading = true; window.location.reload(); }
      }
    };
    if (bc) bc.onmessage = (ev) => { if (ev.data && ev.data.type) onBus(ev.data.type); };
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
          if (bc) bc.postMessage({ type: reason || "idle-shutdown", payload: { token: BRIDGE_TOKEN } });
        }
        resolve();
      };
      const markUnloading = () => { isUnloading = true; done(false); };
      window.addEventListener("beforeunload", markUnloading, { once: true });
      window.addEventListener("pagehide", markUnloading, { once: true });
      const relay = (type, raw) => {
        let data = {};
        try { data = raw ? JSON.parse(raw) : {}; } catch (_) {}
        if (bc) bc.postMessage({ type, payload: data });
        onBus(type);
      };
      es.addEventListener("ready", (e) => relay("ready", e.data));
      es.addEventListener("shelf_updated", (e) => relay("shelf_updated", e.data));
      es.addEventListener("bundle_updated", (e) => relay("bundle_updated", e.data));
      es.addEventListener("idle-shutdown", () => done(true, "idle-shutdown"));
      es.addEventListener("evicted", () => done(false, "evicted"));
      es.onerror = () => {
        if (isUnloading) { done(false); return; }
        done(true, "idle-shutdown");
      };
    });
    if (navigator.locks && typeof navigator.locks.request === "function") {
      navigator.locks.request("ar-sse-leader", runLeader).catch(() => {});
    } else {
      runLeader();
    }
  }

  applyStaticI18n();
  renderAll();
  if (HAS_MD_BRIDGE) refreshRecentMdDocs();
  initShelfSseBus();
})();
