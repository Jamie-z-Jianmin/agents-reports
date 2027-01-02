(() => {
  "use strict";
  const S = window.__AR_SHELL__;
  const BAKED = S.readJsonScript("ar-baked-state", window.__BAKED_STATE__);
  const POOL = S.readJsonScript("ar-asset-pool", window.__ASSET_POOL__ || {});
  const I18N_BUNDLES = (BAKED && BAKED.i18n_bundles) || {};
  let themeCtrl = null;
  let onLocaleRefresh = null;
  const i18nCtrl = S.createI18n({
    bundles: I18N_BUNDLES,
    fallbackDict: (BAKED && BAKED.i18n) || {},
    defaultLocale: (BAKED && BAKED.locale) || "en",
    btn: document.getElementById("btn-lang-toggle"),
    onChange: () => {
      if (themeCtrl) themeCtrl.syncThemeTitle();
      if (typeof onLocaleRefresh === "function") onLocaleRefresh();
    }
  });
  const { tr, applyStaticI18n } = i18nCtrl;
  const TOKEN_HEADER = (BAKED && BAKED.bridge_token_header) || "X-AR-Token";
  const META_PREFIX = (BAKED && BAKED.bridge_meta_prefix) || "ar";
  const META = BAKED.meta;
  const BUNDLE_ID = META.bundle_id;
  const REVIEWER = BAKED.reviewer || "reviewer";
  const DEMO_MODE = Boolean(BAKED.demo_mode);
  const SCHEMA_PATCH = BAKED.patch_schema || "agents-reports/patch/v1";
  const DRAFT_KEY = "ar-draft::" + BUNDLE_ID;
  const COMPOSER_DRAFT_KEY = "ar-composer::" + BUNDLE_ID;
  const OPENED_KEY = "ar-opened-versions";
  const STJ_KEY = "ar-stj::" + BUNDLE_ID + "::v" + META.latest;
  const APPLIED = new Set(BAKED.applied_event_uids || []);

  const clone = (x) => JSON.parse(JSON.stringify(x));
  const nowIso = () => new Date().toISOString();
  const mkUid = (actor) => nowIso().replace(/[-:.]/g, "").slice(0, 15) + "Z-" + actor + "-" + Math.random().toString(16).slice(2, 6);
  const { esc, safeNum, fmtDateTime, shortWs } = S;

  const renderInlineMd = (raw) => {
    const codes = [];
    let s = esc(raw || "").replace(/`([^`\r\n]+)`/g, (_, c) => {
      const i = codes.push(`<code>${c}</code>`) - 1;
      return `\u0000CODE${i}\u0000`;
    });
    s = s.replace(/\*\*([^*\r\n]+?)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\r?\n/g, "<br>");
    return s.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codes[Number(i)] || "");
  };
  const renderRichNote = (raw) => {
    const lines = String(raw || "").split(/\r?\n/);
    const out = [];
    let listTag = null;
    let subOpen = false;
    let liOpen = false;
    const closeSub = () => { if (subOpen) { out.push("</ul>"); subOpen = false; } };
    const closeLi = () => { closeSub(); if (liOpen) { out.push("</li>"); liOpen = false; } };
    const closeList = () => { closeLi(); if (listTag) { out.push(`</${listTag}>`); listTag = null; } };
    for (const rawLine of lines) {
      const trimmed = rawLine.trim();
      if (!trimmed) { closeList(); continue; }
      const indent = (rawLine.match(/^(\s*)/) || ["", ""])[1].length;
      const om = trimmed.match(/^\d+\.\s+(.+)$/);
      const um = trimmed.match(/^[-*•]\s+(.+)$/);
      if (om) {
        if (listTag !== "ol") { closeList(); out.push("<ol>"); listTag = "ol"; }
        else { closeLi(); }
        out.push(`<li>${renderInlineMd(om[1])}`);
        liOpen = true;
      } else if (um) {
        if (listTag === "ol" && liOpen && indent >= 2) {
          if (!subOpen) { out.push("<ul>"); subOpen = true; }
          out.push(`<li>${renderInlineMd(um[1])}</li>`);
        } else {
          if (listTag !== "ul") { closeList(); out.push("<ul>"); listTag = "ul"; }
          else { closeLi(); }
          out.push(`<li>${renderInlineMd(um[1])}`);
          liOpen = true;
        }
      } else {
        closeList();
        out.push(`<p>${renderInlineMd(trimmed)}</p>`);
      }
    }
    closeList();
    return out.join("");
  };

  const state = {
    status: META.status || "reviewing",
    rev: Number(BAKED.rev || 0),
    owner_seq: BAKED.owner_seq || 1,
    decisions: clone(BAKED.decisions || {}),
    comments: clone(BAKED.comments || []),
    deletedMarkUids: clone(BAKED.deleted_mark_uids || []),
    deletedCommentUids: clone(BAKED.deleted_comment_uids || []),
    marks: clone(BAKED.marks || []),
    pendingEventUids: [],
    pendingAttachments: [],
    viewMode: "latest",
    targetV: META.latest,
    commentFilter: "open",
    payloadTab: "short",
    activeBlockIdx: 0,
    lightboxAsset: null,
    lightboxZoom: "fit",
    lbTool: "pin",
    pendingPin: null,
    pendingBox: null,
    pendingStrokes: [],
    pendingQuote: "",
    selDraft: null,
    markBrushOn: false,
    diffFromV: null,
    diffToV: META.latest,
    stjApproved: {},
    stjExpandedDiff: {},
    railTab: "comments",
    autoCollapsedToc: false,
    focusedCommentUid: null,
    pendingClientSendId: null,
    sseDormant: false,
    sseActive: false,
    orphanedMarks: []
  };

  function recordOpenedVersion() {
    try {
      const raw = localStorage.getItem(OPENED_KEY);
      const map = raw ? JSON.parse(raw) : {};
      const prev = Number(map[BUNDLE_ID] || 0);
      const cur = Number(META.latest || 1);
      if (cur > prev) {
        map[BUNDLE_ID] = cur;
        localStorage.setItem(OPENED_KEY, JSON.stringify(map));
      }
    } catch (_) {}
  }
  function loadStjApproved() {
    try {
      const raw = localStorage.getItem(STJ_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object") state.stjApproved = parsed;
      }
    } catch (_) {}
  }
  function saveStjApproved() {
    try { localStorage.setItem(STJ_KEY, JSON.stringify(state.stjApproved)); } catch (_) {}
  }
  recordOpenedVersion();
  loadStjApproved();

  const hashM = (location.hash || "").match(/v=v(\d+)/);
  if (hashM) {
    const reqV = parseInt(hashM[1], 10);
    if (BAKED.versions["v" + reqV]) {
      state.targetV = reqV;
      state.viewMode = reqV === META.latest ? "latest" : "prev";
    }
  }

  function reconcileDraft() {
    try {
      const raw = localStorage.getItem(DRAFT_KEY);
      if (!raw) return;
      const draft = JSON.parse(raw);
      let remaining = 0;
      const keptDecisions = {};
      for (const [k, v] of Object.entries(draft.decisions || {})) {
        const euid = draft.decision_euids && draft.decision_euids[k];
        if (euid && APPLIED.has(euid)) continue;
        if (BAKED.decisions[k] !== v) {
          state.decisions[k] = v;
          keptDecisions[k] = v;
          if (euid) state.pendingEventUids.push(euid);
          remaining++;
        }
      }
      const byUid = new Map(state.comments.map((c) => [c.uid, c]));
      const keptComments = [];
      for (const dc of draft.comments || []) {
        const keptEvents = (dc.events || []).filter((ev) => !ev.event_uid || !APPLIED.has(ev.event_uid));
        if (!keptEvents.length) continue;
        remaining++;
        keptComments.push({ ...dc, events: keptEvents });
        keptEvents.forEach((ev) => { if (ev.event_uid) state.pendingEventUids.push(ev.event_uid); });
        if (!byUid.has(dc.uid)) {
          const copy = clone(dc);
          copy.events = keptEvents;
          state.comments.push(copy);
          byUid.set(dc.uid, copy);
        } else {
          const tgt = byUid.get(dc.uid);
          for (const ev of keptEvents) tgt.events.push(ev);
        }
      }
      if (typeof draft.owner_seq === "number") state.owner_seq = Math.max(state.owner_seq, draft.owner_seq);
      const delSet = new Set(state.deletedCommentUids || []);
      for (const du of draft.deleted_comment_uids || []) {
        if (du && !delSet.has(du)) { delSet.add(du); remaining++; }
      }
      state.deletedCommentUids = Array.from(delSet);
      if (delSet.size) state.comments = state.comments.filter((c) => !delSet.has(c.uid));
      for (const dm of draft.marks || []) {
        if (!state.marks.some((m) => m.id === dm.id)) state.marks.push(dm);
      }
      if (remaining === 0 && !(draft.marks && draft.marks.length) && !delSet.size) {
        localStorage.removeItem(DRAFT_KEY);
      } else {
        localStorage.setItem(DRAFT_KEY, JSON.stringify({
          ts: Date.now(), owner_seq: state.owner_seq, decisions: keptDecisions,
          decision_euids: draft.decision_euids || {}, comments: keptComments.filter((c) => !delSet.has(c.uid)),
          deleted_comment_uids: state.deletedCommentUids, marks: state.marks
        }));
      }
    } catch (_) {}
  }

  function saveDraft(decisionEuids) {
    state.pendingClientSendId = null;
    try {
      const payload = JSON.stringify({
        ts: Date.now(), owner_seq: state.owner_seq, decisions: state.decisions,
        decision_euids: decisionEuids || {}, comments: state.comments,
        deleted_comment_uids: state.deletedCommentUids, marks: state.marks
      });
      try {
        localStorage.setItem(DRAFT_KEY, payload);
      } catch (_) {
        const keys = [];
        for (let i = 0; i < localStorage.length; i++) {
          const k = localStorage.key(i);
          if (k && k.startsWith("ar-draft::") && k !== DRAFT_KEY) keys.push(k);
        }
        if (keys.length) { localStorage.removeItem(keys[0]); localStorage.setItem(DRAFT_KEY, payload); }
      }
      const lbl = document.getElementById("draft-status-label");
      if (lbl) lbl.textContent = "Draft saved " + new Date().toTimeString().slice(0, 5);
    } catch (_) {}
  }

  reconcileDraft();

  const decisionEuids = {};
  const el = {
    breadcrumb: document.getElementById("topbar-breadcrumb"),
    surface: document.getElementById("a2ui-surface-root"),
    leftToc: document.getElementById("left-toc-panel"),
    leftSessions: document.getElementById("left-sessions-panel"),
    lblSessionsTab: document.getElementById("lbl-sessions-tab"),
    railDecisions: document.getElementById("rail-decisions-wrap"),
    railTabsBar: document.getElementById("rail-tabs-bar"),
    lblRtComments: document.getElementById("lbl-rt-comments"),
    lblRtDecisions: document.getElementById("lbl-rt-decisions"),
    commentList: document.getElementById("comment-list"),
    railHeading: document.getElementById("rail-heading"),
    railCountPill: document.getElementById("rail-count-pill"),
    shortcutsDialog: document.getElementById("shortcuts-dialog"),
    btnCloseShortcuts: document.getElementById("btn-close-shortcuts"),
    composerForm: document.getElementById("comment-form"),
    composerBlock: document.getElementById("composer-block"),
    composerAssignee: document.getElementById("composer-assignee"),
    composerText: document.getElementById("composer-text"),
    composerAttStrip: document.getElementById("composer-att-strip"),
    composerAttInput: document.getElementById("composer-att-input"),
    btnAttCapture: document.getElementById("btn-att-capture"),
    btnAttPick: document.getElementById("btn-att-pick"),
    btnReload: document.getElementById("btn-capsule-reload"),
    btnSaveOnly: document.getElementById("btn-capsule-save-only"),
    btnSubmit: document.getElementById("btn-capsule-save-copy"),
    kbdSubmitHint: document.getElementById("kbd-submit-hint"),
    inspector: document.getElementById("inspector-dialog"),
    dialogCode: document.getElementById("dialog-payload-code"),
    dialogBytes: document.getElementById("dialog-byte-stat"),
    dialogNote: document.getElementById("dialog-transport-note"),
    guardLine: document.getElementById("guard-status-line"),
    lightbox: document.getElementById("lightbox-dialog"),
    lbTitle: document.getElementById("lightbox-title"),
    lbStage: document.getElementById("lightbox-stage"),
    lbCoord: document.getElementById("lightbox-pin-coord"),
    lbNote: document.getElementById("lightbox-pin-note"),
    lbAssignee: document.getElementById("lightbox-pin-assignee"),
    toast: document.getElementById("toast"),
    paneMain: document.getElementById("pane-main"),
    paneRail: document.getElementById("pane-rail"),
    railBackdrop: document.getElementById("rail-backdrop"),
    btnToggleRail: document.getElementById("btn-toggle-rail"),
    btnPinRail: document.getElementById("btn-pin-rail"),
    btnCloseRail: document.getElementById("btn-close-rail"),
    btnToggleTreeDesktop: document.getElementById("btn-toggle-tree-desktop"),
    btnExpandTree: document.getElementById("btn-expand-tree"),
    btnToggleWidth: document.getElementById("btn-toggle-width"),
    btnFontDec: document.getElementById("btn-font-dec"),
    btnFontInc: document.getElementById("btn-font-inc"),
    btnLightboxZoom: document.getElementById("btn-lightbox-zoom"),
    btnToggleMarkMode: document.getElementById("btn-toggle-mark-mode"),
    rsReviewing: document.getElementById("rs-reviewing"),
    rsSealed: document.getElementById("rs-sealed"),
    rsVoided: document.getElementById("rs-voided"),
    selPopover: document.getElementById("sel-popover"),
    btnSelMark: document.getElementById("btn-sel-mark"),
    btnSelComment: document.getElementById("btn-sel-comment"),
    composerQuoteBox: document.getElementById("composer-quote-box"),
    composerQuoteTxt: document.getElementById("composer-quote-txt"),
    btnClearQuote: document.getElementById("btn-clear-quote"),
    btnLbUndo: document.getElementById("btn-lb-undo"),
    btnLbClear: document.getElementById("btn-lb-clear"),
    workbenchRoot: document.getElementById("workbench-root")
  };

  const latestEv = (c) => (c.events && c.events[c.events.length - 1]) || { state: "waiting", note: "" };
  const openComments = () => state.comments.filter((c) => latestEv(c).state !== "resolved");

  const setRailOpen = (open, focusComposer) => {
    const isOpen = !!open;
    el.paneRail.classList.toggle("is-open", isOpen);
    el.paneRail.setAttribute("aria-hidden", isOpen ? "false" : "true");
    if (el.workbenchRoot) el.workbenchRoot.classList.toggle("rail-open", isOpen);
    if (el.railBackdrop) el.railBackdrop.classList.toggle("is-open", isOpen);
    document.body.classList.toggle("rail-open", isOpen);
    if (el.btnToggleRail) {
      el.btnToggleRail.setAttribute("aria-expanded", isOpen ? "true" : "false");
      el.btnToggleRail.classList.toggle("is-active", isOpen);
    }
    // Adaptive dual-column (<1520px desktop): auto-collapse left TOC when opening rail to protect prose width
    if (el.workbenchRoot && window.innerWidth > 860 && window.innerWidth < 1520) {
      if (isOpen && !el.workbenchRoot.classList.contains("tree-collapsed")) {
        el.workbenchRoot.classList.add("tree-collapsed");
        if (el.btnToggleTreeDesktop) el.btnToggleTreeDesktop.setAttribute("aria-expanded", "false");
        state.autoCollapsedToc = true;
      } else if (!isOpen && state.autoCollapsedToc) {
        el.workbenchRoot.classList.remove("tree-collapsed");
        if (el.btnToggleTreeDesktop) el.btnToggleTreeDesktop.setAttribute("aria-expanded", "true");
        state.autoCollapsedToc = false;
      }
    }
    if (isOpen && focusComposer) {
      setRailTab("comments");
      setTimeout(() => el.composerText.focus(), 60);
    }
  };

  const setRailTab = (tab) => {
    state.railTab = tab === "decisions" ? "decisions" : "comments";
    const rtC = document.getElementById("rt-comments");
    const rtD = document.getElementById("rt-decisions");
    if (rtC) rtC.checked = state.railTab === "comments";
    if (rtD) rtD.checked = state.railTab === "decisions";
    syncRailTabVisibility();
  };

  const syncRailTabVisibility = () => {
    const vObj = BAKED.versions["v" + META.latest] || {};
    const decCount = (vObj.decisions || []).length;
    const openCnt = openComments().length;
    if (el.railTabsBar) el.railTabsBar.style.display = decCount > 0 ? "" : "none";
    if (el.lblRtComments) el.lblRtComments.textContent = `${tr("rail_tab_comments", "Comments")} (${openCnt})`;
    if (el.lblRtDecisions) el.lblRtDecisions.textContent = `${tr("rail_tab_decisions", "Decisions")} (${decCount})`;
    if (decCount === 0 && state.railTab === "decisions") state.railTab = "comments";
    if (el.commentList) el.commentList.style.display = state.railTab === "comments" ? "flex" : "none";
    if (el.railDecisions) el.railDecisions.style.display = (decCount > 0 && state.railTab === "decisions") ? "flex" : "none";
  };

  const WKEY = "ar-wide-reading";
  const SKEY = "ar-tree-collapsed";
  const FKEY = "ar-font-scale";
  const PKEY = "ar-rail-pinned";
  const TKEY = "ar-color-scheme";
  const FONT_STEPS = [0.92, 1.0, 1.08, 1.16];
  const isRailPinned = () => {
    try { return localStorage.getItem(PKEY) === "1"; } catch (_) { return false; }
  };
  const syncPinRailBtn = () => {
    if (!el.btnPinRail) return;
    const pinned = isRailPinned();
    el.btnPinRail.classList.toggle("is-active", pinned);
    el.btnPinRail.setAttribute("aria-pressed", pinned ? "true" : "false");
    el.btnPinRail.title = pinned ? "Review rail pinned (click to unpin)" : "Pin review rail across reports";
  };
  syncPinRailBtn();

  const applyReadingPrefs = () => {
    let wide = false, treeCollapsed = false, fScale = 1.0;
    try {
      wide = localStorage.getItem(WKEY) === "1";
      treeCollapsed = localStorage.getItem(SKEY) === "1";
      const parsed = parseFloat(localStorage.getItem(FKEY) || "1");
      if (FONT_STEPS.includes(parsed)) fScale = parsed;
    } catch (_) {}
    document.documentElement.style.setProperty("--font-scale", String(fScale));
    document.body.classList.toggle("is-wide-reading", wide);
    if (el.btnToggleWidth) {
      el.btnToggleWidth.setAttribute("aria-pressed", wide ? "true" : "false");
      el.btnToggleWidth.classList.toggle("is-active", wide);
    }
    if (el.workbenchRoot) el.workbenchRoot.classList.toggle("tree-collapsed", treeCollapsed);
    if (el.btnToggleTreeDesktop) el.btnToggleTreeDesktop.setAttribute("aria-expanded", treeCollapsed ? "false" : "true");
  };
  const stepFontScale = (delta) => {
    let cur = 1.0;
    try { cur = parseFloat(localStorage.getItem(FKEY) || "1") || 1.0; } catch (_) {}
    let idx = FONT_STEPS.indexOf(cur);
    if (idx < 0) idx = 1;
    const next = FONT_STEPS[Math.max(0, Math.min(FONT_STEPS.length - 1, idx + delta))];
    try { localStorage.setItem(FKEY, String(next)); } catch (_) {}
    applyReadingPrefs();
    showToast(`${tr("toast_font_size", "Font size")}: ${Math.round(next * 100)}%`);
  };
  const toggleWideReading = () => {
    const next = !document.body.classList.contains("is-wide-reading");
    try { localStorage.setItem(WKEY, next ? "1" : "0"); } catch (_) {}
    applyReadingPrefs();
  };
  const toggleTreeDesktop = () => {
    if (!el.workbenchRoot) return;
    const next = !el.workbenchRoot.classList.contains("tree-collapsed");
    try { localStorage.setItem(SKEY, next ? "1" : "0"); } catch (_) {}
    applyReadingPrefs();
  };
  applyReadingPrefs();

  const showToast = S.createToast(el.toast, 2600);

  const buildPatchName = () => `__ar_patch__${META.project}__${META.date}_${META.slug}.json`;
  const buildPatchObj = () => ({
    schema: SCHEMA_PATCH,
    bundle_id: BUNDLE_ID,
    base_v: META.latest,
    status: state.status,
    exported_at_ms: Date.now(),
    owner_seq: state.owner_seq,
    decisions: state.decisions,
    applied_event_uids: Array.from(new Set([...APPLIED, ...state.pendingEventUids])),
    comments: state.comments,
    deleted_comment_uids: state.deletedCommentUids,
    deleted_mark_uids: state.deletedMarkUids,
    marks: state.marks
  });
  const buildShortCmd = () => {
    const openList = openComments();
    const ids = openList.map((c) => c.short_id).join(" ") || "none";
    const decs = Object.entries(state.decisions).map(([k, v]) => `${k.replace(/^dec-/, "")}=${v}`).join(",");
    const attN = openList.reduce((acc, c) => acc + (Array.isArray(c.attachments) ? c.attachments.length : 0), 0);
    const baseInspect = (BAKED && BAKED.inspect_cmd_base) || `agents-reports inspect ${BUNDLE_ID}`;
    return `${baseInspect} --ingest-downloads --base-v ${META.latest} --open "${ids}" --decisions "${decs}"${attN ? ` --att ${attN}` : ""}`;
  };

  const BRIDGE_TOKEN = (document.querySelector(`meta[name="${META_PREFIX}-bridge-token"]`) || document.querySelector('meta[name="ar-bridge-token"]') || {}).content || "";
  const NATIVE_CAPTURE = ((document.querySelector(`meta[name="${META_PREFIX}-native-capture"]`) || document.querySelector('meta[name="ar-native-capture"]') || {}).content || "") === "1";
  const IS_BRIDGE = !!BRIDGE_TOKEN && location.protocol.startsWith("http") && !DEMO_MODE;
  let watchTimer = null;
  let watchDeadline = 0;

  if (DEMO_MODE) {
    el.btnSubmit.textContent = tr("preview_payload", "Preview Payload");
    if (el.kbdSubmitHint) el.kbdSubmitHint.innerHTML = "<kbd>Cmd+Enter</kbd> Preview";
    const dlbl = document.getElementById("draft-status-label");
    if (dlbl) dlbl.textContent = tr("demo_preview_lbl", "Demo mode (local preview)");
  } else if (IS_BRIDGE) {
    el.btnSubmit.textContent = tr("submit_review", "Submit Review");
    el.btnSaveOnly.style.display = "";
    if (el.btnAttCapture && NATIVE_CAPTURE) el.btnAttCapture.style.display = "";
    if (el.btnAttPick) el.btnAttPick.style.display = "";
    if (el.kbdSubmitHint) el.kbdSubmitHint.innerHTML = "<kbd>Cmd+Enter</kbd> Submit";
    const dlbl = document.getElementById("draft-status-label");
    if (dlbl) dlbl.textContent = tr("bridge_connected", "Local bridge connected");
  }

  function downloadPatch() {
    const fn = buildPatchName();
    const blob = new Blob([JSON.stringify(buildPatchObj(), null, 2)], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = fn; document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    return fn;
  }

  function stopVersionWatch() { if (watchTimer) { clearInterval(watchTimer); watchTimer = null; } }
  function startVersionWatch() {
    if (!IS_BRIDGE) return;
    stopVersionWatch();
    watchDeadline = Date.now() + 10 * 60 * 1000;
    watchTimer = setInterval(async () => {
      if (Date.now() > watchDeadline) { stopVersionWatch(); return; }
      if (document.hidden) return;
      try {
        const r = await fetch(`/api/report/status?bundle_id=${encodeURIComponent(BUNDLE_ID)}`, { headers: { [TOKEN_HEADER]: BRIDGE_TOKEN } });
        if (!r.ok) return;
        const st = await r.json();
        if (st.ok && Number(st.latest) > Number(META.latest)) {
          stopVersionWatch();
          const hasTyped = (el.composerText.value || "").trim().length > 0 || state.pendingEventUids.length > 0;
          if (!hasTyped) {
            showToast(`v${st.latest} is ready, refreshing...`);
            setTimeout(() => location.reload(), 650);
          } else {
            el.btnReload.textContent = `Load v${st.latest}`;
            el.btnReload.style.display = "";
            showToast(`v${st.latest} is ready`);
          }
        }
      } catch (_) {}
    }, 2500);
  }

  async function submitViaBridge(dispatch) {
    flushVoidDraftNote();
    el.btnSubmit.disabled = true;
    el.btnSaveOnly.disabled = true;
    if (dispatch) el.btnSubmit.textContent = "Submitting...";
    const cmd = buildShortCmd();
    if (!state.pendingClientSendId) state.pendingClientSendId = "send-" + mkUid(REVIEWER);
    try {
      const r = await fetch("/api/report/submit", {
        method: "POST",
        headers: { "Content-Type": "application/json", [TOKEN_HEADER]: BRIDGE_TOKEN },
        body: JSON.stringify({
          patch: buildPatchObj(),
          dispatch: !!dispatch,
          short_cmd: cmd,
          client_send_id: state.pendingClientSendId,
          expected_rev: state.rev
        })
      });
      const data = await r.json();
      if (r.status === 409 && data && data.conflict) {
        saveDraft(decisionEuids);
        state.pendingClientSendId = null;
        if (el.btnReload) {
          el.btnReload.textContent = data.disk_latest ? `Load v${data.disk_latest}` : tr("load_new", "Load latest");
          el.btnReload.style.display = "";
        }
        showToast(data.error || "Conflict: report changed externally; reload to merge");
        return;
      }
      if (!r.ok || !data.ok) throw new Error(data.error || `HTTP ${r.status}`);
      if (typeof data.rev === "number") state.rev = data.rev;
      try { localStorage.removeItem(DRAFT_KEY); } catch (_) {}
      state.pendingEventUids = [];
      state.pendingClientSendId = null;
      const dlbl = document.getElementById("draft-status-label");
      if (dlbl) dlbl.textContent = "Saved " + new Date().toTimeString().slice(0, 5);
      if (!dispatch) {
        showToast("Saved directly to comments.json");
      } else if (data.dispatched) {
        showToast(`Saved and dispatched via ${data.route || "hook"}`);
        if (!state.sseActive) startVersionWatch();
      } else {
        try { await navigator.clipboard.writeText(data.inspect_cmd || cmd); } catch (_) {}
        showToast(
          data.delivery_status === "detached_pending"
            ? tr("detached_pending_toast", "Saved & wrote review_patch.md; copied inspect command")
            : "Saved to comments.json; copied inspect command"
        );
      }
    } catch (_) {
      saveDraft(decisionEuids);
      const fn = downloadPatch();
      try { await navigator.clipboard.writeText(cmd); } catch (_) {}
      showToast(`Bridge offline: saved ~/Downloads/${fn} and copied command`);
    } finally {
      el.btnSubmit.disabled = false;
      el.btnSaveOnly.disabled = false;
      syncSubmitButtonLabel();
    }
  }

  function syncSubmitButtonLabel() {
    if (!el.btnSubmit) return;
    const isVoid = state.status === "voided";
    const isSeal = state.status === "sealed";
    if (DEMO_MODE) {
      el.btnSubmit.textContent = isVoid ? tr("preview_void_payload", "Preview Void Payload") : (isSeal ? tr("preview_seal_payload", "Preview Seal Payload") : tr("preview_payload", "Preview Payload"));
    } else if (IS_BRIDGE) {
      el.btnSubmit.textContent = isVoid ? tr("void_notify", "Void & Notify") : (isSeal ? tr("seal_notify", "Seal & Notify") : tr("submit_notify", "Submit & Notify"));
    } else {
      el.btnSubmit.textContent = isVoid ? "Export Void Patch" : (isSeal ? "Export Seal Patch" : "Export Patch & Copy");
    }
    el.btnSubmit.classList.toggle("is-void-action", isVoid);
  }

  function flushVoidDraftNote() {
    if (state.status !== "voided") return;
    const draftNote = (el.composerText && el.composerText.value || "").trim();
    if (!draftNote) return;
    const uid = mkUid(REVIEWER), euid = mkUid(REVIEWER), sid = "#" + (state.owner_seq++);
    const finalNote = draftNote.startsWith("[Void") ? draftNote : `[Void Note] ${draftNote}`;
    state.comments.push({
      short_id: sid, uid, block_id: (el.composerBlock && el.composerBlock.value) || "blk-tldr",
      version: META.latest, author: REVIEWER, assignee: (el.composerAssignee && el.composerAssignee.value) || "agent",
      ...(state.pendingQuote ? { quote: state.pendingQuote } : {}),
      ...(state.pendingAttachments.length ? { attachments: state.pendingAttachments.slice() } : {}),
      events: [{ event_uid: euid, ts: nowIso(), state: "waiting", actor: REVIEWER, note: finalNote }]
    });
    state.pendingEventUids.push(uid, euid);
    el.composerText.value = "";
    setComposerQuote("");
    state.pendingAttachments = [];
    renderComposerAttachments();
    try { localStorage.removeItem(COMPOSER_DRAFT_KEY); } catch (_) {}
    saveDraft(decisionEuids);
    renderAll();
  }

  async function saveAndCopy() {
    if (DEMO_MODE) {
      flushVoidDraftNote();
      saveDraft(decisionEuids);
      state.payloadTab = "patch";
      const ptPatch = document.getElementById("pt-patch");
      if (ptPatch) ptPatch.checked = true;
      renderInspector();
      el.inspector.showModal();
      showToast("Demo mode: previewing generated review payload");
      return;
    }
    if (IS_BRIDGE) { await submitViaBridge(true); return; }
    flushVoidDraftNote();
    saveDraft(decisionEuids);
    const fn = downloadPatch();
    const cmd = buildShortCmd();
    const b = new TextEncoder().encode(cmd).length;
    try {
      await navigator.clipboard.writeText(cmd);
      showToast(`Saved ~/Downloads/${fn} and copied command (${b} B)`);
    } catch (_) {
      showToast(`Saved ${fn} (open MD inspector to copy command)`);
    }
  }

  function hydrateAssets() {
    el.surface.querySelectorAll("img[data-asset-key]").forEach((img) => {
      const key = img.getAttribute("data-asset-key");
      const localSrc = img.getAttribute("data-local-src");
      if (POOL[key]) img.src = POOL[key];
      else if (localSrc) img.src = localSrc;
      if (localSrc && (location.protocol === "file:" || location.protocol === "http:" || location.protocol === "https:")) {
        const probe = new Image();
        probe.onload = () => { img.src = localSrc; img.dataset.upgraded = "1"; };
        probe.src = localSrc;
      }
    });
  }

  function setDecision(did, val) {
    const euid = mkUid(REVIEWER);
    state.decisions[did] = val;
    decisionEuids[did] = euid;
    state.pendingEventUids.push(euid);
    saveDraft(decisionEuids);
    el.surface.querySelectorAll(`input[data-dec-id="${CSS.escape(did)}"]`).forEach((inp) => {
      inp.checked = inp.value === val;
    });
    const vKeys = Object.keys(BAKED.versions).map((k) => parseInt(k.slice(1), 10)).sort((a, b) => a - b);
    const prevNum = vKeys.length > 1 ? vKeys[vKeys.length - 2] : vKeys[0];
    const vNum = state.viewMode === "prev" ? (state.targetV < META.latest ? state.targetV : prevNum) : META.latest;
    const vObj = BAKED.versions["v" + vNum] || BAKED.versions["v" + META.latest];
    renderRailDecisions(vObj);
    showToast("Decision updated");
  }

  function renderLeftToc(vObj, countOpen) {
    if (!el.leftToc) return;
    const summaryItems = [
      { id: "blk-tldr", label: tr("tldr_heading", "30-Second Summary") },
      ...(vObj.decisions && vObj.decisions.length ? [{ id: "blk-decisions", label: tr("decisions_heading", "Key Decisions") }] : [])
    ];
    const headingItems = (vObj.headings || []).map((h) => ({ id: h.id, label: h.text }));
    const mkBtn = (o, idx) => {
      const c = countOpen(o.id);
      return `<button type="button" class="toc-item ${idx === 0 ? "is-active" : ""}" data-jump-block="${esc(o.id)}" title="${esc(o.label)}"><span>${esc(o.label)}</span>${c ? `<span class="toc-badge">${c}</span>` : ""}</button>`;
    };
    let h = `<div class="toc-group-lbl">${esc(tr("summary_grp", "Summary"))}</div>${summaryItems.map((o, i) => mkBtn(o, i)).join("")}`;
    if (headingItems.length) {
      h += `<div class="toc-group-lbl">${esc(tr("spec_grp", "Specification"))}</div>${headingItems.map((o) => mkBtn(o, -1)).join("")}`;
    }
    el.leftToc.innerHTML = h;
  }

  function renderRailDecisions(vObj) {
    if (!el.railDecisions) return;
    const decs = vObj.decisions || [];
    if (!decs.length) { el.railDecisions.innerHTML = ""; return; }
    el.railDecisions.innerHTML = decs.map((d, di) => {
      const cur = state.decisions[d.id] || d.default;
      const optsHtml = d.options.map((o) => {
        const sel = cur === o.value;
        return `<button type="button" class="rail-dec-opt ${sel ? "is-selected" : ""}" data-rail-dec="${esc(d.id)}" data-rail-val="${esc(o.value)}"><span class="rail-radio-dot" aria-hidden="true"></span><span>${esc(o.label)}</span></button>`;
      }).join("");
      const headLbl = /^\d+\./.test(String(d.title || "").trim()) ? d.title : `${di + 1}. ${d.title}`;
      return `<div class="rail-card"><div class="rail-card-head"><span>${esc(headLbl)}</span><button type="button" class="btn-link" data-jump-block="blk-decisions">${esc(tr("jump", "Jump"))}</button></div>${optsHtml}</div>`;
    }).join("");
  }

  const normStr = (s) => String(s || "").trim().replace(/\s+/g, " ").toLowerCase();
  const resolveDiffData = (fV, tV, annIds, annQuotes, newVObj) => {
    const key = `${fV}->${tV}`;
    const pre = (BAKED.diffs && BAKED.diffs[key])
      || (BAKED.latest_diff && BAKED.latest_diff.from_v === fV && BAKED.latest_diff.to_v === tV ? BAKED.latest_diff : null);
    if (!pre) return { counts: { unchanged: 0, modified: 0, added: 0, removed: 0, gone: 0 }, items: [], gone_blocks: [] };
    if (!state.pendingEventUids.length && !state.marks.length) return pre;
    const newFullNorm = normStr((newVObj && (newVObj.report_md || newVObj.body_html)) || "");
    const counts = { ...(pre.counts || { unchanged: 0, modified: 0, added: 0, removed: 0, gone: 0 }), gone: 0 };
    const gone_blocks = [];
    const items = (pre.items || []).map((it) => {
      if (it.status !== "removed") return it;
      const bid = String(it.old_block_id || "");
      const isAnn = annIds.has(bid);
      const quotes = annQuotes.get(bid) || [];
      const rescued = quotes.some((q) => {
        const nq = normStr(q);
        if (nq.length < 16) return false;
        const first = newFullNorm.indexOf(nq);
        return first >= 0 && newFullNorm.indexOf(nq, first + 1) < 0;
      });
      const isGone = Boolean(it.gone || (isAnn && !rescued));
      const next = isGone === it.gone ? it : { ...it, gone: isGone };
      if (isGone) { counts.gone++; gone_blocks.push(next); }
      return next;
    });
    return { ...pre, counts, items, gone_blocks };
  };

  function collectLiveAnnotations() {
    const annIds = new Set();
    const annQuotes = new Map();
    for (const c of openComments()) {
      if (c.block_id) {
        annIds.add(c.block_id);
        if (c.quote) {
          const arr = annQuotes.get(c.block_id) || [];
          arr.push(c.quote);
          annQuotes.set(c.block_id, arr);
        }
      }
    }
    for (const mk of state.marks || []) {
      if (mk.block_id) {
        annIds.add(mk.block_id);
        const qt = mk.exact || mk.text;
        if (qt) {
          const arr = annQuotes.get(mk.block_id) || [];
          arr.push(qt);
          annQuotes.set(mk.block_id, arr);
        }
      }
    }
    return { annIds, annQuotes };
  }

  function buildStillToJudge(vNum) {
    if (vNum < 2 || vNum !== META.latest || !BAKED.latest_diff) return [];
    const diff = BAKED.latest_diff;
    const byOldId = new Map();
    for (const it of diff.items || []) {
      if (it.old_block_id) byOldId.set(it.old_block_id, it);
    }
    const items = [];
    const seenBlocks = new Set();
    for (const c of openComments()) {
      if (Number(c.version || 0) >= vNum) continue;
      const d = byOldId.get(c.block_id);
      const firstNote = (c.events && c.events[0] && c.events[0].note) || "";
      let tag = "unchanged";
      let jumpBlock = c.block_id;
      if (d) {
        if (d.gone || d.status === "removed") { tag = "gone"; jumpBlock = ""; }
        else if (d.status === "modified") { tag = "changed"; jumpBlock = d.new_block_id || c.block_id; }
        else { tag = "unchanged"; jumpBlock = d.new_block_id || c.block_id; }
      }
      seenBlocks.add(c.block_id);
      items.push({
        id: `comment:${c.uid}`,
        uid: c.uid,
        short_id: c.short_id,
        block_id: c.block_id,
        quote: c.quote || "",
        tag,
        hunks: (d && Array.isArray(d.hunks)) ? d.hunks : [],
        label: `${c.short_id} · ${(d && (d.new_title || d.old_title)) || c.block_id}: ${firstNote.slice(0, 72)}`,
        jumpBlock
      });
    }
    for (const gb of diff.gone_blocks || []) {
      if (seenBlocks.has(gb.old_block_id)) continue;
      items.push({
        id: `gone:${gb.old_block_id}`,
        uid: "",
        short_id: "",
        block_id: gb.old_block_id,
        quote: "",
        tag: "gone",
        hunks: [],
        label: `${gb.old_title || gb.old_block_id}`,
        jumpBlock: ""
      });
    }
    return items;
  }

  function renderDiffHunksHtml(hunks, fallbackOld, fallbackNew) {
    if (Array.isArray(hunks) && hunks.length) {
      return hunks.map((hk) => {
        const rowsHtml = (hk.rows || []).map((row) => {
          const k = row.kind || "ctx";
          const ln = k === "ins" ? (row.new_ln || "") : (row.old_ln || "");
          const sign = k === "del" ? "-" : (k === "ins" ? "+" : " ");
          let content = "";
          if (Array.isArray(row.spans)) {
            content = row.spans.map((sp) => {
              const t = esc(sp.text || "");
              if (sp.op === "del") return `<del class="diff-del">${t}</del>`;
              if (sp.op === "ins") return `<ins class="diff-ins">${t}</ins>`;
              return t;
            }).join("");
          } else {
            content = esc(row.text || "");
          }
          return `<div class="diff-line is-${esc(k)}"><span class="diff-ln">${esc(ln)}</span><span class="diff-sign">${sign}</span><span>${content}</span></div>`;
        }).join("");
        return `<div class="diff-hunk-box"><div class="diff-hunk-hdr">@@ -${safeNum(hk.old_start)} +${safeNum(hk.new_start)} @@</div><div class="diff-hunk-scroll">${rowsHtml}</div></div>`;
      }).join("");
    }
    if (fallbackOld || fallbackNew) {
      return `<div class="diff-row"><div class="diff-col old"><pre class="diff-excerpt">${esc((fallbackOld || "").slice(0, 600))}</pre></div><div class="diff-col new"><pre class="diff-excerpt">${esc((fallbackNew || "").slice(0, 600))}</pre></div></div>`;
    }
    return `<p class="comment-meta">${esc(tr("no_line_diff_hint", "No text diff in this block (unchanged)."))}</p>`;
  }

  function verifyAndResolveComment(uid, stjId) {
    const c = state.comments.find((x) => x.uid === uid);
    if (!c) return false;
    if (latestEv(c).state !== "resolved") {
      const euid = mkUid(REVIEWER);
      if (!Array.isArray(c.events)) c.events = [];
      c.events.push({ event_uid: euid, ts: nowIso(), state: "resolved", actor: REVIEWER, note: "Verified in latest revision" });
      state.pendingEventUids.push(euid);
    }
    const sid = stjId || `comment:${uid}`;
    state.stjApproved[sid] = true;
    saveStjApproved();
    saveDraft(decisionEuids);
    renderAll();
    showToast(`${tr("verified_resolved_toast", "Verified & resolved")} ${c.short_id}`);
    return true;
  }

  function startFollowupOnComment(uid) {
    const c = state.comments.find((x) => x.uid === uid);
    if (!c) return;
    if (c.block_id) el.composerBlock.value = c.block_id;
    const firstNote = (Array.isArray(c.events) && c.events[0] && c.events[0].note) || "";
    setComposerQuote(c.quote || `${c.short_id}: ${firstNote.slice(0, 120)}`);
    setRailOpen(true, true);
  }

  function renderSurface() {
    const vKeys = Object.keys(BAKED.versions).map((k) => parseInt(k.slice(1), 10)).sort((a, b) => a - b);
    const hasPrev = vKeys.length > 1;
    const prevNum = hasPrev ? vKeys[vKeys.length - 2] : vKeys[0];
    if (state.diffFromV == null || !BAKED.versions["v" + state.diffFromV]) state.diffFromV = prevNum;
    if (!BAKED.versions["v" + state.diffToV]) state.diffToV = META.latest;
    const vmCtrl = document.getElementById("view-mode-control");
    if (vmCtrl) vmCtrl.style.display = hasPrev ? "" : "none";
    document.getElementById("vm-prev").disabled = !hasPrev;
    document.getElementById("vm-diff").disabled = !hasPrev;
    if (!hasPrev && state.viewMode !== "latest") {
      state.viewMode = "latest";
      document.getElementById("vm-latest").checked = true;
    }
    const vNum = state.viewMode === "prev" ? (state.targetV < META.latest ? state.targetV : prevNum) : META.latest;
    const vObj = BAKED.versions["v" + vNum] || BAKED.versions["v" + META.latest];
    const sess = vObj.session || META.active_session || { agent: "agent", session_short: "main", session_title: "Unbound session", resume_cmd: "" };
    const fm = vObj.frontmatter || {};
    const hMap = new Map((vObj.headings || []).map((h) => [h.id, h.text]));

    el.breadcrumb.innerHTML = `<strong>${esc(META.project)}</strong><span aria-hidden="true">›</span><span>#${esc(sess.session_short)}</span><span aria-hidden="true">·</span><span>v${vNum}</span>`;

    const countOpen = (blk) => state.comments.filter((c) => c.block_id === blk && latestEv(c).state !== "resolved").length;
    const anchorBtn = (blk) => {
      const n = countOpen(blk);
      return `<button type="button" class="anchor-trigger ${n ? "has-open" : ""}" data-anchor-block="${esc(blk)}">${n ? `${n} ${esc(tr("open_unit", "open"))}` : esc(tr("add_comment", "+ Comment"))}</button>`;
    };
    const stTxt = state.status === "sealed" ? tr("status_sealed", "Sealed") : (state.status === "voided" ? tr("status_voided", "Voided") : tr("status_reviewing", "In Review"));
    const tsFmt = fmtDateTime(vObj.created_at);

    let html = `
      <div class="report-header">
        <h1 class="report-h1">${esc(fm.title || META.slug)}</h1>
        <div class="session-banner">
          <div class="session-banner-meta">
            <span class="state-label ${esc(state.status)}">${stTxt}</span>
            <span>v${vNum} / ${META.latest}</span>
            ${tsFmt ? `<span title="${esc(vObj.created_at)}">${esc(tsFmt)}</span>` : ""}
            <span class="session-banner-path">#${esc(sess.session_short)} · ${esc(shortWs(META.workspace_path || META.project))}</span>
          </div>
          ${sess.resume_cmd ? `<button type="button" class="btn-quiet" data-copy-cmd="${esc(sess.resume_cmd)}">${esc(tr("copy_session_cmd", "Copy Session Cmd"))}</button>` : ""}
        </div>
      </div>
    `;

    if (state.viewMode === "diff" && hasPrev) {
      const fV = state.diffFromV;
      const tV = state.diffToV;
      const oldV = BAKED.versions["v" + fV] || BAKED.versions["v" + prevNum];
      const newV = BAKED.versions["v" + tV] || BAKED.versions["v" + META.latest];
      const { annIds, annQuotes } = collectLiveAnnotations();
      const diffData = resolveDiffData(fV, tV, annIds, annQuotes, newV);
      const cnt = diffData.counts || { added: 0, modified: 0, unchanged: 0, removed: 0, gone: 0 };
      const vOpts = (selV) => vKeys.map((vk) => `<option value="${vk}" ${vk === selV ? "selected" : ""}>v${vk}</option>`).join("");
      const changedItems = (diffData.items || []).filter((it) => it.status !== "unchanged");
      const diffCardsHtml = changedItems.length
        ? changedItems.map((it, idx) => {
            const badgeCls = it.gone ? "is-gone" : (it.status === "modified" ? "is-changed" : "is-unchanged");
            const badgeTxt = it.gone ? tr("diff_gone", "Gone") : (it.status === "added" ? tr("diff_added", "Added") : (it.status === "removed" ? tr("diff_removed", "Removed") : `${tr("diff_modified", "Modified")} (${Math.round((it.score || 0) * 100)}%)`));
            const title = it.new_title || it.old_title || it.new_block_id || it.old_block_id || "Section";
            const body = it.status === "modified"
              ? renderDiffHunksHtml(it.hunks, it.old_text, it.new_text)
              : `<pre class="diff-excerpt">${esc((it.new_text || it.old_text || "").slice(0, 1200))}</pre>`;
            return `<article class="diff-block-card ${it.gone ? "is-gone" : ""}" data-block-id="blk-diff-card-${idx}">
              <div class="diff-block-head"><span class="diff-block-title">${esc(title)}</span><span class="stj-tag ${badgeCls}">${esc(badgeTxt)}</span></div>
              ${body}
            </article>`;
          }).join("")
        : `<p class="comment-meta">${esc(tr("no_structural_changes", "No structural changes between"))} v${fV} -> v${tV}.</p>`;

      html += `<section class="a2ui-block" data-block-id="blk-diff">
        <div class="block-head"><h2>${esc(tr("version_diff", "Version Diff"))} (v${fV} -> v${tV})</h2>${anchorBtn("blk-tldr")}</div>
        <div class="diff-picker-bar">
          <div class="diff-picker-controls">
            <span>${esc(tr("diff_compare_lbl", "Compare"))}</span>
            <select id="diff-from-sel" aria-label="From version">${vOpts(fV)}</select>
            <span aria-hidden="true">-></span>
            <select id="diff-to-sel" aria-label="To version">${vOpts(tV)}</select>
          </div>
          <div class="diff-summary-pills">
            <span class="meta-chip">+${cnt.added} ${esc(tr("diff_added", "Added"))}</span>
            <span class="meta-chip">~${cnt.modified} ${esc(tr("diff_modified", "Modified"))}</span>
            <span class="meta-chip">=${cnt.unchanged} ${esc(tr("diff_unchanged", "Unchanged"))}</span>
            <span class="meta-chip">-${cnt.removed} ${esc(tr("diff_removed", "Removed"))}</span>
            ${cnt.gone ? `<span class="gone-badge">${cnt.gone} ${esc(tr("diff_gone", "Gone"))}</span>` : ""}
          </div>
        </div>
        ${diffCardsHtml}
      </section>`;
    } else {
      const stjItems = buildStillToJudge(vNum);
      if (stjItems.length) {
        const remaining = stjItems.filter((x) => !state.stjApproved[x.id]).length;
        const hasGone = stjItems.some((x) => x.tag === "gone");
        const tagLabel = (t) => t === "gone" ? tr("stj_gone", "Block deleted (gone)") : (t === "changed" ? tr("stj_changed", "Changed: verify") : tr("stj_unchanged", "Unchanged: check if missed"));
        html += `<section class="still-to-judge ${hasGone ? "has-gone" : ""}" id="still-to-judge-bar" aria-label="Still to judge checklist">
          <div class="stj-head">
            <span class="stj-title">${esc(tr("still_to_judge_title", "Still to Judge"))} <span class="meta-chip">${remaining}/${stjItems.length}</span></span>
            <button type="button" class="btn-quiet" id="btn-stj-approve-all">${esc(tr("approve_all", "Approve All"))}</button>
          </div>
          <div class="stj-list">${stjItems.map((it) => {
            const done = !!state.stjApproved[it.id];
            const hasHunks = Array.isArray(it.hunks) && it.hunks.length > 0;
            const expanded = Boolean(state.stjExpandedDiff[it.id]);
            const diffBtn = hasHunks
              ? `<button type="button" class="btn-link" data-stj-toggle-diff="${esc(it.id)}">${esc(tr("verify_diff_toggle", "Inspect Diff"))}</button>`
              : "";
            const verifyBtn = (it.uid && !done)
              ? `<button type="button" class="stj-verify-btn" data-stj-verify-uid="${esc(it.uid)}" data-stj-item-id="${esc(it.id)}">${esc(tr("verify_resolve", "Verify & Resolve"))}</button>`
              : "";
            const followBtn = (it.uid && !done)
              ? `<button type="button" class="btn-link" data-stj-followup-uid="${esc(it.uid)}">${esc(tr("still_needs_work", "Follow-up"))}</button>`
              : "";
            const drawerHtml = (hasHunks && expanded)
              ? `<div class="stj-diff-drawer">${renderDiffHunksHtml(it.hunks, "", "")}</div>`
              : "";
            return `<div class="stj-item-wrap ${done ? "is-done" : ""}">
              <div class="stj-item-row">
                <div class="stj-item-left">
                  <label><input type="checkbox" data-stj-id="${esc(it.id)}" ${done ? "checked" : ""}><span class="stj-tag is-${esc(it.tag)}">${esc(tagLabel(it.tag))}</span><span class="stj-item-text" title="${esc(it.label)}">${esc(it.label)}</span></label>
                </div>
                <div class="stj-item-actions">
                  ${diffBtn}${verifyBtn}${followBtn}${it.jumpBlock ? `<button type="button" class="btn-link" data-jump-block="${esc(it.jumpBlock)}">${esc(tr("jump", "Jump"))}</button>` : ""}
                </div>
              </div>
              ${drawerHtml}
            </div>`;
          }).join("")}</div>
        </section>`;
      }
      html += `<div id="orphan-marks-slot"></div>`;
      if (fm.metrics && fm.metrics.length) {
        html += `<div class="metric-strip">${fm.metrics.map((m) => `<div class="metric-cell"><span class="metric-label">${esc(m.label || "")}</span><span class="metric-value ${esc(m.tone || "")}">${esc(m.value || "")}</span><span class="metric-sub">${esc(m.sub || "")}</span></div>`).join("")}</div>`;
      }

      html += `<section class="a2ui-block" id="blk-tldr" data-block-id="blk-tldr">
        <div class="block-head"><h2>${esc(tr("tldr_heading", "Executive Summary"))}</h2>${anchorBtn("blk-tldr")}</div>
        <ul class="prose-list">${(fm.tldr && fm.tldr.length ? fm.tldr : ["Review the full specification below."]).map((t) => `<li>${renderInlineMd(t)}</li>`).join("")}</ul>
        ${vObj.delta && vObj.delta.length ? `<div class="delta-strip"><div class="delta-strip-title" title="${esc(vObj.created_at)}">v${vNum} ${esc(tr("changelog", "Changelog"))} · ${esc(tsFmt)}</div><ul class="prose-list">${vObj.delta.map((d) => `<li>${renderInlineMd(d)}</li>`).join("")}</ul></div>` : ""}
      </section>`;

      for (const vh of vObj.cockpit_viz_html || []) html += vh;

      if (vObj.decisions && vObj.decisions.length) {
        html += `<section class="a2ui-block" id="blk-decisions" data-block-id="blk-decisions">
          <div class="block-head"><h2>${esc(tr("decisions_heading", "Pending Decisions"))}</h2>${anchorBtn("blk-decisions")}</div>
          <div>${vObj.decisions.map((d) => {
            const cur = state.decisions[d.id] || d.default;
            const refLabel = d.ref ? (hMap.get(d.ref) || "Related section") : "";
            return `<div class="decision-row"><div class="decision-row-top"><span class="decision-title">${esc(d.title)}</span>
              <div class="segmented" role="radiogroup">${d.options.map((o, i) => `<input type="radio" name="dec_${esc(d.id)}" id="${esc(d.id)}-${i}" value="${esc(o.value)}" data-dec-id="${esc(d.id)}" ${cur === o.value ? "checked" : ""}><label for="${esc(d.id)}-${i}">${esc(o.label)}</label>`).join("")}</div></div>
              <div class="decision-foot"><div class="decision-note">${renderRichNote(d.note)}</div>${d.ref ? `<button type="button" class="btn-link" data-jump-block="${esc(d.ref)}">${esc(tr("see_ref", "See"))}: ${esc(refLabel)}</button>` : ""}</div></div>`;
          }).join("")}</div></section>`;
      }

      html += `<div class="zone-divider">${esc(tr("full_spec", "Full Specification"))} · ${vObj.prose_chars} ${esc(tr("chars_unit", "chars"))}</div>`;
      html += `<section class="a2ui-block spec-body">${vObj.body_html}</section>`;

      if (BAKED.older_versions && BAKED.older_versions.length) {
        html += `<div class="zone-divider">${esc(tr("earlier_versions", "Earlier Versions"))}</div><section class="a2ui-block">${BAKED.older_versions.map((ov) => `<p class="prose-para">v${ov.v} · ${esc(fmtDateTime(ov.created_at))} · <a class="btn-link" href="${esc(ov.md_rel)}">${esc(ov.md_rel)}</a></p>`).join("")}</section>`;
      }
    }

    el.surface.innerHTML = html;
    el.surface.querySelectorAll(".spec-section-head .anchor-trigger").forEach((btn) => {
      const blk = btn.getAttribute("data-anchor-block");
      const n = countOpen(blk);
      btn.textContent = n ? `${n} ${tr("open_unit", "open")}` : tr("add_comment", "+ Comment");
      btn.classList.toggle("has-open", n > 0);
    });
    hydrateAssets();
    applyUserMarks();
    syncMediaBadges();
    renderLeftToc(vObj, countOpen);
    renderRailDecisions(vObj);
    syncRailTabVisibility();
    initOutlineSpy();

    const opts = [
      { id: "blk-tldr", label: tr("tldr_heading", "30-Second Summary") },
      ...(vObj.decisions.length ? [{ id: "blk-decisions", label: tr("decisions_heading", "Key Decisions") }] : []),
      ...(vObj.headings || []).map((h) => ({ id: h.id, label: h.text }))
    ];
    const prevVal = el.composerBlock.value;
    el.composerBlock.innerHTML = `<button><selectedcontent></selectedcontent></button>` + opts.map((o) => {
      return `<option value="${esc(o.id)}" title="${esc(o.label)}">${esc(o.label)}</option>`;
    }).join("");
    if (opts.some((o) => o.id === prevVal)) el.composerBlock.value = prevVal;

    const isSealed = state.status === "sealed";
    const isVoided = state.status === "voided";
    if (el.rsReviewing) el.rsReviewing.checked = !isSealed && !isVoided;
    if (el.rsSealed) el.rsSealed.checked = isSealed;
    if (el.rsVoided) el.rsVoided.checked = isVoided;
    syncSubmitButtonLabel();
    el.guardLine.textContent = vObj.abridgement_warning
      ? `[WARN] Body has ${vObj.prose_chars} chars (below 500-char anti-abridgement threshold)`
      : `Anti-abridgement check passed: ${vObj.prose_chars} chars`;
  }

  function renderComments() {
    const open = openComments();
    if (el.railCountPill) {
      el.railCountPill.textContent = open.length ? String(open.length) : "";
      el.railCountPill.title = open.length ? `${open.length} open comments` : "";
      el.railCountPill.classList.toggle("is-show", open.length > 0);
    }
    if (el.btnToggleRail) el.btnToggleRail.textContent = open.length ? `${tr("review", "Review")} (${open.length})` : tr("review", "Review");
    syncRailTabVisibility();
    const visible = state.comments.filter((c) => state.commentFilter === "all" || latestEv(c).state !== "resolved");
    if (!visible.length) {
      el.commentList.innerHTML = `<p class="comment-meta" style="padding:4px 2px;">${esc(state.commentFilter === "open" ? tr("no_open_comments", "No open comments yet.") : tr("no_comments", "No comments yet."))}</p>`;
      return;
    }
    el.commentList.innerHTML = visible.map((c) => {
      const last = latestEv(c);
      const res = last.state === "resolved";
      const isFocused = state.focusedCommentUid === c.uid;
      const firstNote = (Array.isArray(c.events) && c.events[0] && c.events[0].note) || "";
      let pinTxt = "";
      if (c.pin) {
        const tags = [];
        if (c.pin.x != null) tags.push(`(${safeNum(c.pin.x)}%, ${safeNum(c.pin.y)}%)`);
        if (c.pin.box) tags.push("box");
        if (c.pin.strokes && c.pin.strokes.length) tags.push(`pen x${c.pin.strokes.length}`);
        pinTxt = tags.length ? " · " + tags.join(" + ") : "";
      }
      const quoteHtml = c.quote ? `<div class="comment-quote">"${esc(c.quote)}"</div>` : "";
      const atts = Array.isArray(c.attachments) ? c.attachments : [];
      const attHtml = atts.length ? `<div class="comment-att-row">${atts.map((a, idx) => {
        const src = `./${String(a.path || "").replace(/^\.\//, "")}`;
        const key = `att:${a.id || idx}`;
        return `<button type="button" class="comment-att-thumb" data-open-att-src="${esc(src)}" data-open-att-key="${esc(key)}" data-open-att-title="${esc(c.short_id)} Attachment ${idx + 1}" title="Inspect or annotate screenshot"><img src="${esc(src)}" alt="${esc(c.short_id)} screenshot ${idx + 1}"></button>`;
      }).join("")}</div>` : "";
      const assetBtn = c.pin && c.pin.asset ? `<button type="button" class="btn-link" data-open-asset="${esc(c.pin.asset)}">${esc(tr("view_pin", "View Pin"))}</button>` : "";
      return `<article class="comment-item ${res ? "resolved" : ""} ${isFocused ? "is-kbd-focused" : ""}" data-comment-uid="${esc(c.uid)}">
        <div class="comment-top"><span class="comment-num">${esc(c.short_id)}</span><span class="comment-meta">@${esc(c.assignee)} · v${safeNum(c.version)}${esc(pinTxt)}</span></div>
        ${quoteHtml}
        <p class="comment-text" data-jump-block="${esc(c.block_id)}" title="${esc(tr("jump", "Jump"))}">${esc(firstNote)}</p>
        ${attHtml}
        ${res && last.note !== firstNote ? `<div class="comment-resolution">${esc(tr("resolved", "Resolved"))}: ${esc(last.note)}</div>` : ""}
        <div class="comment-foot"><span style="display:inline-flex;gap:10px;"><button type="button" class="btn-link" data-jump-block="${esc(c.block_id)}">${esc(tr("jump", "Jump"))}</button>${assetBtn}</span><span style="display:inline-flex;gap:10px;"><button type="button" class="btn-link" data-toggle-uid="${esc(c.uid)}">${esc(res ? tr("reopen", "Reopen") : tr("resolve", "Resolve"))}</button><button type="button" class="btn-link is-danger" data-delete-uid="${esc(c.uid)}">${esc(tr("delete", "Delete"))}</button></span></div>
      </article>`;
    }).join("");
  }

  function renderInspector() {
    const vObj = BAKED.versions["v" + META.latest];
    let text = "", note = "";
    if (state.payloadTab === "short") { text = buildShortCmd(); note = "Paste this command into your agent session to ingest Downloads patches."; }
    else if (state.payloadTab === "patch") { text = JSON.stringify(buildPatchObj(), null, 2); note = DEMO_MODE ? "Demo mode preview: in local mode this persists directly via bridge or ~/Downloads." : `Patch filename: ~/Downloads/${buildPatchName()}`; }
    else { text = vObj.report_md; note = "Single source of truth: v" + META.latest + "/report.md"; }
    el.dialogCode.textContent = text;
    el.dialogBytes.textContent = `${new TextEncoder().encode(text).length} B`;
    el.dialogNote.textContent = note;
  }

  function syncMediaBadges() {
    el.surface.querySelectorAll(".media-thumb-btn[data-asset-key]").forEach((btn) => {
      const key = btn.getAttribute("data-asset-key");
      const n = state.comments.filter((c) => c.pin && c.pin.asset === key && latestEv(c).state !== "resolved").length;
      const capStrong = btn.querySelector(".media-caption strong");
      if (!capStrong) return;
      const old = capStrong.querySelector(".media-badge");
      if (old) old.remove();
      if (n > 0) {
        const sp = document.createElement("span");
        sp.className = "media-badge";
        sp.textContent = `${n} pins`;
        capStrong.appendChild(sp);
      }
    });
  }

  function _normMarkWs(s) {
    return String(s || "").replace(/\s+/g, " ");
  }

  function _collectNodesTextIndex(containers) {
    const segments = [];
    let full = "";
    const list = Array.isArray(containers) ? containers : [containers];
    let prevCell = null;
    for (const container of list) {
      if (!container) continue;
      const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
      let n;
      while ((n = walker.nextNode())) {
        const pe = n.parentElement;
        if (!pe || pe.closest("script, style, button, .anchor-trigger")) continue;
        const raw = n.nodeValue || "";
        if (!raw) continue;
        const curCell = pe.closest("td, th");
        if (prevCell && curCell && curCell !== prevCell && full.length > 0 && !/\s$/.test(full)) {
          full += " ";
        }
        prevCell = curCell;
        const insideMark = Boolean(pe.closest("mark.user-mark"));
        let start = full.length;
        let normVal = "";
        const map = [];
        for (let i = 0; i < raw.length; i++) {
          const ch = raw[i];
          if (/\s/.test(ch)) {
            if (normVal.length === 0 ? (full.length > 0 && !/\s$/.test(full)) : normVal[normVal.length - 1] !== " ") {
              normVal += " ";
              map.push(i);
            }
          } else {
            normVal += ch;
            map.push(i);
          }
        }
        if (!normVal) continue;
        segments.push({ node: n, start, end: start + normVal.length, map, rawLen: raw.length, insideMark });
        full += normVal;
      }
      if (full.length > 0 && !/\s$/.test(full)) full += " ";
    }
    return { segments, full };
  }

  function _matchInTextIndex(indexObj, targetText, prefix, suffix, allowInsideMark) {
    const normTarget = _normMarkWs(targetText).trim();
    if (!normTarget || !indexObj || !indexObj.full) return null;
    const { segments, full } = indexObj;
    const normPfx = _normMarkWs(prefix || "");
    const normSfx = _normMarkWs(suffix || "");
    const positions = [];
    let pos = full.indexOf(normTarget);
    while (pos >= 0) {
      positions.push(pos);
      pos = full.indexOf(normTarget, pos + 1);
    }
    if (!positions.length) return null;
    let idx = positions[0];
    if (positions.length > 1) {
      if (!normPfx && !normSfx) return null;
      let bestScore = -1;
      let tieCount = 0;
      for (const p of positions) {
        let sc = 0;
        if (normPfx) {
          const before = full.slice(Math.max(0, p - normPfx.length), p);
          if (before === normPfx) sc += normPfx.length * 2;
          else {
            const tail = normPfx.slice(-Math.min(12, normPfx.length)).trim();
            if (tail.length >= 4 && before.endsWith(tail)) sc += tail.length;
          }
        }
        if (normSfx) {
          const after = full.slice(p + normTarget.length, p + normTarget.length + normSfx.length);
          if (after === normSfx) sc += normSfx.length * 2;
          else {
            const head = normSfx.slice(0, Math.min(12, normSfx.length)).trim();
            if (head.length >= 4 && after.startsWith(head)) sc += head.length;
          }
        }
        if (sc > bestScore) { bestScore = sc; idx = p; tieCount = 1; }
        else if (sc === bestScore) { tieCount += 1; }
      }
      // Strict zero-silent-mis-anchor invariant: reject zero-score or tied ambiguous duplicates
      if (bestScore <= 0 || tieCount > 1) return null;
    }
    const endIdx = idx + normTarget.length;
    const hits = segments.filter((s) => s.end > idx && s.start < endIdx);
    if (!hits.length || (!allowInsideMark && hits.some((s) => s.insideMark))) return null;
    const slices = [];
    for (const seg of hits) {
      const nStart = Math.max(0, idx - seg.start);
      const nEnd = Math.min(seg.map.length, endIdx - seg.start);
      if (nEnd <= nStart) continue;
      const sOff = seg.map[nStart];
      const eOff = nEnd < seg.map.length ? seg.map[nEnd] : seg.rawLen;
      if (eOff > sOff) slices.push({ node: seg.node, sOff, eOff });
    }
    return slices.length ? slices : null;
  }

  function findBlockContainers(blockId) {
    if (!blockId) return [];
    const exact = el.surface.querySelector(`#${CSS.escape(blockId)}`) || el.surface.querySelector(`[data-block-id="${CSS.escape(blockId)}"]`);
    if (!exact) return [];
    if (exact.classList.contains("spec-section-head")) {
      const nodes = [exact];
      let cur = exact.nextElementSibling;
      while (cur && !cur.classList.contains("spec-section-head")) {
        nodes.push(cur);
        cur = cur.nextElementSibling;
      }
      return nodes;
    }
    return [exact];
  }

  function applyUserMarks() {
    state.orphanedMarks = [];
    if (typeof CSS !== "undefined" && CSS.highlights) {
      try { CSS.highlights.delete("ar-overlap-marks"); } catch (_) {}
    }
    const slot = document.getElementById("orphan-marks-slot");
    if (state.viewMode === "diff" || !state.marks || !state.marks.length) {
      if (slot) slot.innerHTML = "";
      return;
    }
    // Single-pass index cache: build per-block & surface-wide text indexes at most once per render
    const blockIdxCache = new Map();
    let surfaceIdx = null;
    const getBlockIdx = (bid) => {
      if (!bid) return null;
      if (!blockIdxCache.has(bid)) {
        const blkNodes = findBlockContainers(bid);
        blockIdxCache.set(bid, blkNodes.length ? _collectNodesTextIndex(blkNodes) : null);
      }
      return blockIdxCache.get(bid);
    };
    const getSurfaceIdx = () => {
      if (surfaceIdx === null) surfaceIdx = _collectNodesTextIndex([el.surface]);
      return surfaceIdx;
    };
    const nodeRanges = new Map();
    const overlapMarks = [];
    const overlapsExisting = (slices) => slices.some(({ node, sOff, eOff }) => {
      const arr = nodeRanges.get(node);
      return Boolean(arr && arr.some((r) => sOff < r.eOff && eOff > r.sOff));
    });
    for (const mk of state.marks) {
      const exact = mk.exact || mk.text || "";
      if (exact.length < 2) continue;
      const pfx = mk.prefix || "";
      const sfx = mk.suffix || "";
      let slices = null;
      const bIdx = getBlockIdx(mk.block_id);
      if (bIdx) slices = _matchInTextIndex(bIdx, exact, pfx, sfx, false);
      if (!slices) slices = _matchInTextIndex(getSurfaceIdx(), exact, pfx, sfx, false);
      if (!slices) {
        state.orphanedMarks.push(mk);
        continue;
      }
      if (overlapsExisting(slices)) {
        overlapMarks.push(mk);
        continue;
      }
      for (const sl of slices) {
        let arr = nodeRanges.get(sl.node);
        if (!arr) { arr = []; nodeRanges.set(sl.node, arr); }
        arr.push({ sOff: sl.sOff, eOff: sl.eOff, markId: mk.id });
      }
    }
    // Apply all primary marks in reverse offset order per TextNode so offsets never shift
    for (const [node, ranges] of nodeRanges.entries()) {
      ranges.sort((a, b) => b.sOff - a.sOff);
      for (const rg of ranges) {
        const r = document.createRange();
        r.setStart(node, rg.sOff);
        r.setEnd(node, rg.eOff);
        const mEl = document.createElement("mark");
        mEl.className = "user-mark";
        mEl.dataset.markId = rg.markId;
        mEl.title = "Click to comment or remove highlight";
        try { r.surroundContents(mEl); } catch (_) {}
      }
    }
    // Render overlapping/nested marks via native CSS Custom Highlight API (zero DOM mutation, zero orphan loss)
    if (overlapMarks.length) {
      const hasCssHl = typeof CSS !== "undefined" && CSS.highlights && typeof Highlight !== "undefined";
      if (hasCssHl) {
        const postIdx = _collectNodesTextIndex([el.surface]);
        const hlRanges = [];
        for (const mk of overlapMarks) {
          const exact = mk.exact || mk.text || "";
          const slices = _matchInTextIndex(postIdx, exact, mk.prefix || "", mk.suffix || "", true);
          if (!slices) { state.orphanedMarks.push(mk); continue; }
          for (const sl of slices) {
            try {
              const r = document.createRange();
              r.setStart(sl.node, sl.sOff);
              r.setEnd(sl.node, sl.eOff);
              hlRanges.push(r);
            } catch (_) {}
          }
        }
        if (hlRanges.length) {
          try { CSS.highlights.set("ar-overlap-marks", new Highlight(...hlRanges)); } catch (_) {}
        }
      } else {
        for (const mk of overlapMarks) state.orphanedMarks.push(mk);
      }
    }
    if (slot) {
      if (!state.orphanedMarks.length) {
        slot.innerHTML = "";
      } else {
        slot.innerHTML = `<section class="orphan-marks-strip" aria-label="Detached highlights">
          <div class="stj-head"><span class="stj-title">${esc(tr("orphan_marks_title", "Detached Highlights"))} <span class="meta-chip">${state.orphanedMarks.length}</span></span></div>
          ${state.orphanedMarks.map((mk) => `<div class="orphan-mark-row">
            <span class="orphan-mark-quote">"${esc(mk.exact || mk.text || "")}"</span>
            <button type="button" class="btn-link is-danger" data-rm-orphan-mark="${esc(mk.id)}">${esc(tr("remove", "Remove"))}</button>
          </div>`).join("")}
        </section>`;
      }
    }
  }

  function setComposerQuote(q) {
    state.pendingQuote = (q || "").trim().slice(0, 220);
    if (el.composerQuoteBox && el.composerQuoteTxt) {
      el.composerQuoteTxt.textContent = state.pendingQuote ? `"${state.pendingQuote}"` : "";
      el.composerQuoteBox.classList.toggle("show", !!state.pendingQuote);
    }
    if (typeof saveComposerDraft === "function") saveComposerDraft();
  }

  function addMarkFromDraft(draft) {
    if (!draft || !(draft.exact || draft.text)) return null;
    const id = mkUid("mark");
    const exact = draft.exact || draft.text;
    const mk = {
      id,
      block_id: draft.block_id || "blk-tldr",
      exact,
      text: exact,
      prefix: draft.prefix || "",
      suffix: draft.suffix || "",
      ts: nowIso()
    };
    state.marks.push(mk);
    saveDraft(decisionEuids);
    renderSurface();
    return mk;
  }

  function showSelPopoverAt(rect, mode) {
    if (!el.selPopover) return;
    el.selPopover.dataset.mode = mode;
    if (el.btnSelMark) el.btnSelMark.textContent = mode === "mark" ? tr("remove_mark", "Remove Mark") : tr("highlight", "Highlight");
    if (el.btnSelComment) el.btnSelComment.textContent = mode === "mark" ? tr("add_note", "Add Note") : tr("comment_selection", "Comment Selection");
    const useDock = window.matchMedia("(pointer: coarse)").matches || window.innerWidth <= 860;
    el.selPopover.classList.toggle("is-docked", useDock);
    if (!useDock) {
      el.selPopover.style.left = Math.max(12, Math.min(window.innerWidth - 220, rect.left + rect.width / 2 - 92)) + "px";
      el.selPopover.style.top = Math.max(56, rect.top - 44) + "px";
    }
    el.selPopover.classList.add("show");
  }

  function renderLightboxStage() {
    if (!state.lightboxAsset) return;
    const src = state.lightboxAsset.src;
    const key = state.lightboxAsset.key;
    const pins = state.comments.filter((c) => c.pin && c.pin.asset === key && latestEv(c).state !== "resolved");
    const zCls = state.lightboxZoom === "100" ? "zoom-100" : (state.lightboxZoom === "150" ? "zoom-150" : "");
    let svgParts = "";
    for (const p of pins) {
      if (p.pin.box) {
        const b = p.pin.box;
        svgParts += `<rect x="${safeNum(b.x)}" y="${safeNum(b.y)}" width="${safeNum(b.w)}" height="${safeNum(b.h)}"/>`;
      }
      for (const st of p.pin.strokes || []) {
        if (Array.isArray(st) && st.length >= 2) {
          svgParts += `<polyline points="${st.map((pt) => `${safeNum(pt[0])},${safeNum(pt[1])}`).join(" ")}"/>`;
        }
      }
    }
    if (state.pendingBox) {
      const b = state.pendingBox;
      svgParts += `<rect class="is-draft" x="${safeNum(b.x)}" y="${safeNum(b.y)}" width="${safeNum(b.w)}" height="${safeNum(b.h)}"/>`;
    }
    for (const st of state.pendingStrokes || []) {
      if (Array.isArray(st) && st.length >= 2) {
        svgParts += `<polyline class="is-draft" points="${st.map((pt) => `${safeNum(pt[0])},${safeNum(pt[1])}`).join(" ")}"/>`;
      }
    }
    let html = `<div class="lightbox-canvas ${zCls}" id="lightbox-canvas"><img src="${esc(src)}" alt="${esc(state.lightboxAsset.title)}"><svg class="lb-svg-overlay" id="lb-svg-overlay" viewBox="0 0 100 100" preserveAspectRatio="none">${svgParts}</svg>`;
    for (const p of pins) {
      if (p.pin.x != null && p.pin.y != null) html += `<span class="pin-marker" style="left:${safeNum(p.pin.x)}%;top:${safeNum(p.pin.y)}%;">${esc(p.short_id)}</span>`;
    }
    if (state.pendingPin) html += `<span class="pin-marker" style="left:${safeNum(state.pendingPin.x)}%;top:${safeNum(state.pendingPin.y)}%;">+</span>`;
    html += `</div>`;
    el.lbStage.innerHTML = html;
    if (el.btnLightboxZoom) {
      el.btnLightboxZoom.textContent = state.lightboxZoom === "100" ? "Zoom: 100%" : (state.lightboxZoom === "150" ? "Zoom: 150%" : tr("zoom_fit", "Zoom: Fit"));
    }
  }

  let outlineObs = null;
  const setActiveOutline = (blk) => {
    if (!el.leftToc) return;
    el.leftToc.querySelectorAll(".toc-item").forEach((btn) => {
      btn.classList.toggle("is-active", btn.getAttribute("data-jump-block") === blk);
    });
  };
  const initOutlineSpy = () => {
    if (outlineObs) outlineObs.disconnect();
    if (!el.leftToc || !("IntersectionObserver" in window)) return;
    const targets = Array.from(el.surface.querySelectorAll("[data-block-id]"));
    if (!targets.length) return;
    outlineObs = new IntersectionObserver((entries) => {
      const visible = entries.filter((en) => en.isIntersecting).sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
      if (visible.length) setActiveOutline(visible[0].target.getAttribute("data-block-id"));
    }, { root: el.paneMain, rootMargin: "-10% 0px -74% 0px", threshold: 0 });
    targets.forEach((t) => outlineObs.observe(t));
  };

  const jumpTo = (blk) => {
    if (!blk) return;
    const escBlk = CSS.escape(blk);
    const t = el.surface.querySelector(`#${escBlk}`) || el.surface.querySelector(`[data-block-id="${escBlk}"]`) || document.getElementById(blk);
    if (!t) return;
    const allBlks = Array.from(el.surface.querySelectorAll("[data-block-id]"));
    const hitIdx = allBlks.findIndex((n) => n === t || n.getAttribute("data-block-id") === blk);
    if (hitIdx >= 0) state.activeBlockIdx = hitIdx;
    setActiveOutline(blk);
    const pmOverflow = el.paneMain ? getComputedStyle(el.paneMain).overflowY : "visible";
    if (el.paneMain && pmOverflow !== "visible" && el.paneMain.scrollHeight > el.paneMain.clientHeight + 4) {
      const pRect = el.paneMain.getBoundingClientRect();
      const tRect = t.getBoundingClientRect();
      el.paneMain.scrollTo({ top: Math.max(0, el.paneMain.scrollTop + (tRect.top - pRect.top) - 24), behavior: "smooth" });
    } else {
      t.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  };

  let multiSessionBound = false;
  function renderMultiSessionSidebar() {
    const CAT = window.__AGENTS_REPORTS_CATALOG__;
    const treeEl = document.getElementById("project-tree");
    if (!CAT || !Array.isArray(CAT.bundles) || !treeEl) return;
    const sessOf = (b) => b.active_session || { agent: "agent", session_id: "unbound", session_short: "main", session_title: "Unbound session", resume_cmd: "" };
    const sessKey = (b) => `${sessOf(b).agent || "agent"}:${sessOf(b).session_id || "unbound"}`;
    const groupBySession = (list) => {
      const map = new Map();
      for (const b of list) {
        const k = sessKey(b);
        if (!map.has(k)) map.set(k, { key: k, session: sessOf(b), workspace_path: b.workspace_path, latest_at: b.updated_at || b.date || "", open_comments: 0, bundles: [] });
        const g = map.get(k);
        g.bundles.push(b);
        g.open_comments += (b.open_comments || 0);
        if ((b.updated_at || b.date || "") > g.latest_at) g.latest_at = b.updated_at || b.date || "";
      }
      return Array.from(map.values()).sort((a, b) => String(b.latest_at).localeCompare(String(a.latest_at)));
    };
    const allGroups = groupBySession(CAT.bundles);
    if (el.lblSessionsTab) el.lblSessionsTab.textContent = `${tr("sessions", "Sessions")} (${allGroups.length})`;
    const searchEl = document.getElementById("shelf-search");
    const ql = ((searchEl && searchEl.value) || "").trim().toLowerCase();
    const filtered = CAT.bundles.filter((b) => {
      if (!ql) return true;
      const s = sessOf(b);
      return [b.project, b.title, b.date, s.session_title, "#" + (s.session_short || "")].join(" ").toLowerCase().includes(ql);
    });
    const groups = groupBySession(filtered);
    if (!groups.length) { treeEl.innerHTML = `<p class="comment-meta" style="padding:8px;">${esc(tr("no_matching_sessions", "No matching sessions."))}</p>`; return; }
    treeEl.innerHTML = groups.map((g) => {
      const s = g.session;
      const stat = g.open_comments ? `${g.bundles.length} ${tr("reports_unit", "reports")} · ${g.open_comments} ${tr("open_unit", "open")}` : `${g.bundles.length} ${tr("reports_unit", "reports")}`;
      const items = g.bundles.map((b) => {
        const isCur = b.bundle_id === BUNDLE_ID;
        const st = b.status === "sealed" ? tr("status_sealed", "Sealed") : (b.status === "voided" ? tr("status_voided", "Voided") : (b.open_comments ? `${b.open_comments} ${tr("open_unit", "open")}` : tr("status_reviewing", "In Review")));
        return `<a class="bundle-item" href="../../${esc(b.bundle_id)}/view.html" aria-current="${isCur ? "true" : "false"}">
          <span class="bundle-item-title">${esc(b.title)}</span>
          <span class="bundle-item-meta"><span class="status-dot ${esc(b.status)}"></span><span>v${b.latest}</span><span>${esc(st)}</span></span>
        </a>`;
      }).join("");
      return `<details class="session-group" open>
        <summary>
          <div class="session-top-row"><span class="session-chevron" aria-hidden="true"></span><span class="session-id-tag">#${esc(s.session_short || "main")}</span><span class="session-stat">${esc(stat)}</span></div>
          <div class="session-title-full">${esc(s.session_title || "Untitled session")}</div>
          <div class="session-sub-row"><span class="session-ws-tag">${esc(shortWs(g.workspace_path))}</span>${s.resume_cmd ? `<button type="button" class="session-copy-btn" data-copy-cmd="${esc(s.resume_cmd)}">${esc(tr("copy", "Copy"))}</button>` : ""}</div>
        </summary>
        <div class="session-items">${items}</div>
      </details>`;
    }).join("");
  }
  function initMultiSessionSidebar() {
    renderMultiSessionSidebar();
    if (multiSessionBound) return;
    const treeEl = document.getElementById("project-tree");
    if (!treeEl) return;
    multiSessionBound = true;
    const searchEl = document.getElementById("shelf-search");
    if (searchEl) searchEl.addEventListener("input", () => renderMultiSessionSidebar());
    treeEl.addEventListener("click", (e) => {
      const cp = e.target.closest("[data-copy-cmd]");
      if (cp) {
        e.preventDefault(); e.stopPropagation();
        navigator.clipboard.writeText(cp.getAttribute("data-copy-cmd") || "").then(() => showToast("Copied session command")).catch(() => showToast("Clipboard unavailable"));
      }
    });
  }

  const renderAll = () => { renderSurface(); renderComments(); };

  document.getElementById("left-tab-control").addEventListener("change", (e) => {
    if (e.target.name !== "leftTab") return;
    const isToc = e.target.value === "toc";
    el.leftToc.style.display = isToc ? "flex" : "none";
    el.leftSessions.style.display = isToc ? "none" : "flex";
  });
  el.leftToc.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-jump-block]");
    if (btn) { jumpTo(btn.getAttribute("data-jump-block")); if (window.matchMedia("(max-width: 860px)").matches) document.getElementById("pane-tree").classList.remove("is-open"); }
  });
  el.railDecisions.addEventListener("click", (e) => {
    const opt = e.target.closest("[data-rail-dec]");
    if (opt) { setDecision(opt.getAttribute("data-rail-dec"), opt.getAttribute("data-rail-val")); return; }
    const jp = e.target.closest("[data-jump-block]");
    if (jp) jumpTo(jp.getAttribute("data-jump-block"));
  });

  const railTabCtrl = document.getElementById("rail-tab-control");
  if (railTabCtrl) railTabCtrl.addEventListener("change", (e) => {
    if (e.target.name === "railTab") setRailTab(e.target.value);
  });
  document.getElementById("view-mode-control").addEventListener("change", (e) => {
    if (e.target.name === "viewMode") { state.viewMode = e.target.value; renderSurface(); }
  });
  document.querySelectorAll('input[name="commentFilter"]').forEach((r) => r.addEventListener("change", (e) => { state.commentFilter = e.target.value; renderComments(); }));
  el.surface.addEventListener("change", (e) => {
    if (e.target.id === "diff-from-sel") { state.diffFromV = parseInt(e.target.value, 10); renderSurface(); return; }
    if (e.target.id === "diff-to-sel") { state.diffToV = parseInt(e.target.value, 10); renderSurface(); return; }
    const stjId = e.target.getAttribute("data-stj-id");
    if (stjId) {
      if (e.target.checked) state.stjApproved[stjId] = true;
      else delete state.stjApproved[stjId];
      saveStjApproved();
      renderSurface();
      return;
    }
    const did = e.target.getAttribute("data-dec-id");
    if (did) setDecision(did, e.target.value);
  });

  el.surface.addEventListener("click", (e) => {
    const stjToggle = e.target.closest("[data-stj-toggle-diff]");
    if (stjToggle) {
      const sid = stjToggle.getAttribute("data-stj-toggle-diff");
      state.stjExpandedDiff[sid] = !state.stjExpandedDiff[sid];
      renderSurface();
      return;
    }
    const stjVerify = e.target.closest("[data-stj-verify-uid]");
    if (stjVerify) {
      verifyAndResolveComment(stjVerify.getAttribute("data-stj-verify-uid"), stjVerify.getAttribute("data-stj-item-id"));
      return;
    }
    const stjFollow = e.target.closest("[data-stj-followup-uid]");
    if (stjFollow) {
      startFollowupOnComment(stjFollow.getAttribute("data-stj-followup-uid"));
      return;
    }
    if (e.target.closest("#btn-stj-approve-all")) {
      for (const it of buildStillToJudge(META.latest)) state.stjApproved[it.id] = true;
      saveStjApproved();
      renderSurface();
      showToast(tr("verified_resolved_toast", "Verified & resolved"));
      return;
    }
    const rmOrph = e.target.closest("[data-rm-orphan-mark]");
    if (rmOrph) {
      const mid = rmOrph.getAttribute("data-rm-orphan-mark");
      state.marks = state.marks.filter((m) => m.id !== mid);
      saveDraft(decisionEuids);
      renderSurface();
      showToast("Removed detached highlight");
      return;
    }
    const abTab = e.target.closest(".viz-ab-tab[data-ab-group]");
    if (abTab) {
      const grp = abTab.getAttribute("data-ab-group");
      const idx = abTab.getAttribute("data-ab-idx");
      el.surface.querySelectorAll(`.viz-ab-tab[data-ab-group="${CSS.escape(grp)}"]`).forEach((b) => b.classList.toggle("is-active", b.getAttribute("data-ab-idx") === idx));
      el.surface.querySelectorAll(`.viz-ab-pane[data-ab-pane="${CSS.escape(grp)}"]`).forEach((p) => p.classList.toggle("is-active", p.getAttribute("data-ab-idx") === idx));
      return;
    }
    const mkEl = e.target.closest("mark.user-mark[data-mark-id]");
    if (mkEl) {
      e.stopPropagation();
      const mk = state.marks.find((m) => m.id === mkEl.getAttribute("data-mark-id"));
      if (mk) { state.selDraft = { text: mk.text, block_id: mk.block_id || "blk-tldr", mark_id: mk.id }; showSelPopoverAt(mkEl.getBoundingClientRect(), "mark"); }
      return;
    }
    const cp = e.target.closest("[data-copy-cmd]");
    if (cp) { navigator.clipboard.writeText(cp.getAttribute("data-copy-cmd")).then(() => showToast("Copied session command")).catch(() => showToast("Clipboard unavailable")); return; }
    const jp = e.target.closest("[data-jump-block]");
    if (jp) { jumpTo(jp.getAttribute("data-jump-block")); return; }
    const an = e.target.closest("[data-anchor-block]");
    if (an) { el.composerBlock.value = an.getAttribute("data-anchor-block"); setRailOpen(true, true); return; }
    const lb = e.target.closest(".media-thumb-btn");
    if (lb) {
      const img = lb.querySelector("img");
      const key = lb.getAttribute("data-asset-key") || lb.getAttribute("data-open-lightbox") || "img";
      state.lightboxAsset = { key, src: (img && img.src) || POOL[key] || lb.getAttribute("data-local-src") || "", title: lb.getAttribute("data-lightbox-title") || "Image Viewer" };
      state.lightboxZoom = "fit"; state.pendingPin = null; state.pendingBox = null; state.pendingStrokes = [];
      el.lbTitle.textContent = state.lightboxAsset.title;
      el.lbCoord.textContent = "Click image to place a pin, drag a box, or sketch";
      el.lbNote.value = "";
      renderLightboxStage();
      el.lightbox.showModal();
    }
  });

  const hideSelPopover = () => { if (el.selPopover) el.selPopover.classList.remove("show"); };
  if (el.selPopover) el.selPopover.addEventListener("mousedown", (e) => e.preventDefault());
  document.addEventListener("mousedown", (e) => {
    if (el.selPopover && el.selPopover.contains(e.target)) return;
    if (e.target && e.target.closest && e.target.closest("mark.user-mark")) return;
    hideSelPopover();
  });
  const captureCurrentSelection = (autoMark) => {
    const sel = window.getSelection();
    const txt = sel ? sel.toString().trim() : "";
    if (!txt || txt.length < 2 || !sel.rangeCount) { hideSelPopover(); return; }
    const range = sel.getRangeAt(0);
    const anc = range.commonAncestorContainer.nodeType === 1 ? range.commonAncestorContainer : range.commonAncestorContainer.parentElement;
    if (!anc || !el.surface.contains(anc)) { hideSelPopover(); return; }
    const r = range.getBoundingClientRect();
    const blkEl = anc.closest("[data-block-id]") || anc.closest(".spec-body");
    let blkId = (blkEl && blkEl.getAttribute("data-block-id")) || "blk-tldr";
    if (!blkEl || !blkEl.getAttribute("data-block-id")) {
      const heads = Array.from(el.surface.querySelectorAll(".spec-section-head[data-block-id]"));
      for (const h of heads) { if (h.getBoundingClientRect().top <= r.top + 20) blkId = h.getAttribute("data-block-id"); }
    }
    const exact = _normMarkWs(txt).trim().slice(0, 180);
    let prefix = "", suffix = "";
    try {
      const blkNodes = findBlockContainers(blkId);
      const ctxList = blkNodes.length ? blkNodes : [el.surface];
      const { segments, full } = _collectNodesTextIndex(ctxList);
      let startPos = -1;
      for (const seg of segments) {
        if (seg.node === range.startContainer) {
          let localIdx = seg.map.length;
          for (let k = 0; k < seg.map.length; k++) {
            if (seg.map[k] >= range.startOffset) { localIdx = k; break; }
          }
          startPos = seg.start + localIdx;
          break;
        }
      }
      if (startPos < 0) {
        const pre = document.createRange();
        const rootNode = ctxList.find((c) => c.contains(range.startContainer)) || el.surface;
        pre.setStart(rootNode, 0);
        pre.setEnd(range.startContainer, range.startOffset);
        const preNorm = _normMarkWs(pre.toString());
        const baseSeg = segments.find((s) => rootNode.contains(s.node));
        startPos = (baseSeg ? baseSeg.start : 0) + preNorm.length;
      }
      if (startPos >= 0) {
        const near = full.indexOf(exact, Math.max(0, startPos - 4));
        const hitPos = (near >= 0 && Math.abs(near - startPos) <= 8) ? near : startPos;
        prefix = full.slice(Math.max(0, hitPos - 32), hitPos);
        suffix = full.slice(hitPos + exact.length, hitPos + exact.length + 32);
      }
    } catch (_) {}
    const draft = { text: exact, exact, prefix, suffix, block_id: blkId };
    if (autoMark && state.markBrushOn) {
      sel.removeAllRanges();
      const mk = addMarkFromDraft(draft);
      if (mk) {
        state.selDraft = { text: mk.text, block_id: mk.block_id, mark_id: mk.id };
        const painted = el.surface.querySelector(`mark.user-mark[data-mark-id="${CSS.escape(mk.id)}"]`);
        showSelPopoverAt(painted ? painted.getBoundingClientRect() : r, "mark");
        showToast(tr("highlight", "Highlight"));
      }
      return;
    }
    state.selDraft = draft;
    showSelPopoverAt(r, "select");
  };
  document.addEventListener("mouseup", (e) => {
    if (el.selPopover && el.selPopover.contains(e.target)) return;
    if (e.target && e.target.closest && e.target.closest("mark.user-mark")) return;
    captureCurrentSelection(true);
  });
  let selChangeTimer = null;
  document.addEventListener("selectionchange", () => {
    clearTimeout(selChangeTimer);
    selChangeTimer = setTimeout(() => {
      if (el.selPopover && el.selPopover.classList.contains("show") && el.selPopover.dataset.mode === "mark") return;
      captureCurrentSelection(false);
    }, 150);
  });
  document.addEventListener("touchend", (e) => {
    if (el.selPopover && el.selPopover.contains(e.target)) return;
    setTimeout(() => captureCurrentSelection(false), 120);
  }, { passive: true });
  if (el.btnSelMark) el.btnSelMark.addEventListener("click", () => {
    const mode = el.selPopover ? el.selPopover.dataset.mode : "select";
    if (mode === "mark" && state.selDraft && state.selDraft.mark_id) {
      const rmId = state.selDraft.mark_id;
      if (!state.deletedMarkUids.includes(rmId)) state.deletedMarkUids.push(rmId);
      state.marks = state.marks.filter((m) => m.id !== rmId);
      saveDraft(decisionEuids); renderSurface(); showToast("Highlight removed");
    } else if (state.selDraft) {
      if (addMarkFromDraft(state.selDraft)) showToast("Highlighted");
    }
    window.getSelection()?.removeAllRanges();
    hideSelPopover();
  });
  if (el.btnSelComment) el.btnSelComment.addEventListener("click", () => {
    if (state.selDraft) {
      if (!state.selDraft.mark_id) addMarkFromDraft(state.selDraft);
      el.composerBlock.value = state.selDraft.block_id || "blk-tldr";
      setComposerQuote(state.selDraft.text);
      setRailOpen(true, true);
    }
    window.getSelection()?.removeAllRanges();
    hideSelPopover();
  });
  if (el.btnClearQuote) el.btnClearQuote.addEventListener("click", () => setComposerQuote(""));

  function openLightboxDirect(key, src, title) {
    state.lightboxAsset = { key, src, title: title || "Image Viewer" };
    state.lightboxZoom = "fit"; state.pendingPin = null; state.pendingBox = null; state.pendingStrokes = [];
    el.lbTitle.textContent = state.lightboxAsset.title;
    el.lbCoord.textContent = "Click image to place a pin, drag a box, or sketch";
    el.lbNote.value = "";
    renderLightboxStage();
    el.lightbox.showModal();
  }

  el.commentList.addEventListener("click", (e) => {
    const attBtn = e.target.closest("[data-open-att-src]");
    if (attBtn) {
      openLightboxDirect(
        attBtn.getAttribute("data-open-att-key") || "att",
        attBtn.getAttribute("data-open-att-src") || "",
        attBtn.getAttribute("data-open-att-title") || "Screenshot Attachment"
      );
      return;
    }
    const oa = e.target.closest("[data-open-asset]");
    if (oa) { const thumb = el.surface.querySelector(`.media-thumb-btn[data-asset-key="${CSS.escape(oa.getAttribute("data-open-asset"))}"]`); if (thumb) thumb.click(); return; }
    const jp = e.target.closest("[data-jump-block]");
    if (jp) { jumpTo(jp.getAttribute("data-jump-block")); if (window.matchMedia("(max-width: 1220px)").matches) setRailOpen(false, false); return; }
    const dl = e.target.closest("[data-delete-uid]");
    if (dl) {
      const duid = dl.getAttribute("data-delete-uid");
      const target = state.comments.find((x) => x.uid === duid);
      if (!target) return;
      state.comments = state.comments.filter((x) => x.uid !== duid);
      if (!state.deletedCommentUids.includes(duid)) state.deletedCommentUids.push(duid);
      state.pendingEventUids.push(mkUid("del"));
      saveDraft(decisionEuids); renderAll();
      if (el.lightbox && el.lightbox.open) renderLightboxStage();
      showToast(`Deleted ${target.short_id}`);
      return;
    }
    const tg = e.target.closest("[data-toggle-uid]");
    if (tg) {
      const c = state.comments.find((x) => x.uid === tg.getAttribute("data-toggle-uid"));
      if (!c) return;
      const euid = mkUid(REVIEWER);
      const cur = latestEv(c).state;
      c.events.push({ event_uid: euid, ts: nowIso(), state: cur === "resolved" ? "waiting" : "resolved", actor: REVIEWER, note: cur === "resolved" ? "Reopened" : "Resolved" });
      state.pendingEventUids.push(euid);
      saveDraft(decisionEuids); renderAll();
    }
  });

  const MAX_COMMENT_ATT = 4;
  function renderComposerAttachments() {
    if (!el.composerAttStrip) return;
    const list = state.pendingAttachments || [];
    el.composerAttStrip.classList.toggle("show", list.length > 0);
    if (!list.length) { el.composerAttStrip.innerHTML = ""; return; }
    el.composerAttStrip.innerHTML = list.map((a, i) => {
      const src = `./${String(a.path || "").replace(/^\.\//, "")}`;
      return `<div class="composer-att-chip"><img src="${esc(src)}" data-preview-att="${i}" alt="Attachment ${i + 1}" title="Click to preview"><button type="button" class="composer-att-del" data-rm-att="${i}" title="Remove attachment" aria-label="Remove attachment">×</button></div>`;
    }).join("");
  }

  async function deleteOrphanAttachment(att) {
    if (!IS_BRIDGE || !att || !att.path) return;
    try {
      await fetch("/api/report/attachment", {
        method: "DELETE",
        headers: { "Content-Type": "application/json", [TOKEN_HEADER]: BRIDGE_TOKEN },
        body: JSON.stringify({ bundle_id: BUNDLE_ID, path: att.path })
      });
    } catch (_) {}
  }

  if (el.composerAttStrip) {
    el.composerAttStrip.addEventListener("click", (e) => {
      const rm = e.target.closest("[data-rm-att]");
      if (rm) {
        const idx = Number(rm.getAttribute("data-rm-att"));
        const removed = state.pendingAttachments.splice(idx, 1)[0];
        renderComposerAttachments();
        saveComposerDraft();
        if (removed) deleteOrphanAttachment(removed);
        return;
      }
      const pv = e.target.closest("[data-preview-att]");
      if (pv) {
        const a = state.pendingAttachments[Number(pv.getAttribute("data-preview-att"))];
        if (a) openLightboxDirect(`att:${a.id}`, `./${String(a.path || "").replace(/^\.\//, "")}`, "Draft Attachment");
      }
    });
  }

  async function downscaleScreenshotBlob(file) {
    const MAX_DIM = 2048;
    const blobToDataUrl = (b) => new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result || ""));
      fr.onerror = () => reject(new Error("read failed"));
      fr.readAsDataURL(b);
    });
    const rawUrl = await blobToDataUrl(file);
    const img = await new Promise((resolve, reject) => {
      const im = new Image();
      im.onload = () => resolve(im);
      im.onerror = () => reject(new Error("decode failed"));
      im.src = rawUrl;
    });
    const w = img.naturalWidth || 0;
    const h = img.naturalHeight || 0;
    if (Math.max(w, h) <= MAX_DIM && file.size <= 2 * 1024 * 1024) return rawUrl;
    const ratio = Math.min(1, MAX_DIM / Math.max(w || 1, h || 1));
    const cw = Math.max(1, Math.round(w * ratio));
    const ch = Math.max(1, Math.round(h * ratio));
    const cv = document.createElement("canvas");
    cv.width = cw; cv.height = ch;
    const ctx = cv.getContext("2d");
    if (!ctx) return rawUrl;
    ctx.drawImage(img, 0, 0, cw, ch);
    const webpUrl = cv.toDataURL("image/webp", 0.88);
    const pngUrl = cv.toDataURL("image/png");
    if (webpUrl.startsWith("data:image/webp") && webpUrl.length < pngUrl.length) return webpUrl;
    return pngUrl;
  }

  async function uploadScreenshotFiles(fileList) {
    if (!IS_BRIDGE) { showToast("Connect local bridge (agents-reports serve) to attach screenshots"); return; }
    const files = Array.from(fileList || []).filter((f) => f && /^image\/(png|jpeg|webp)$/i.test(f.type || ""));
    if (!files.length) { showToast("Only PNG, JPEG, or WebP screenshots are supported"); return; }
    for (const f of files) {
      if (state.pendingAttachments.length >= MAX_COMMENT_ATT) {
        showToast(`Up to ${MAX_COMMENT_ATT} screenshots per comment`);
        break;
      }
      try {
        showToast("Uploading screenshot...");
        const dataUrl = await downscaleScreenshotBlob(f);
        const r = await fetch("/api/report/attachment", {
          method: "POST",
          headers: { "Content-Type": "application/json", [TOKEN_HEADER]: BRIDGE_TOKEN },
          body: JSON.stringify({ bundle_id: BUNDLE_ID, data_b64: dataUrl })
        });
        const data = await r.json();
        if (!r.ok || !data.ok || !data.attachment) throw new Error((data && data.error) || `HTTP ${r.status}`);
        state.pendingAttachments.push(data.attachment);
        renderComposerAttachments();
        saveComposerDraft();
        showToast(`Attached screenshot (${state.pendingAttachments.length}/${MAX_COMMENT_ATT})`);
      } catch (err) {
        showToast(`Upload failed: ${err.message || err}`);
      }
    }
  }

  if (el.btnAttPick && el.composerAttInput) {
    el.btnAttPick.addEventListener("click", () => el.composerAttInput.click());
    el.composerAttInput.addEventListener("change", async () => {
      await uploadScreenshotFiles(el.composerAttInput.files);
      el.composerAttInput.value = "";
    });
  }
  if (el.btnAttCapture) {
    el.btnAttCapture.addEventListener("click", async () => {
      if (!IS_BRIDGE || !NATIVE_CAPTURE) { showToast("Native screen capture unavailable"); return; }
      if (state.pendingAttachments.length >= MAX_COMMENT_ATT) {
        showToast(`Up to ${MAX_COMMENT_ATT} screenshots per comment`);
        return;
      }
      el.btnAttCapture.disabled = true;
      showToast("Drag to capture screen region (Esc to cancel)...");
      try {
        const r = await fetch("/api/report/capture", {
          method: "POST",
          headers: { "Content-Type": "application/json", [TOKEN_HEADER]: BRIDGE_TOKEN },
          body: JSON.stringify({ bundle_id: BUNDLE_ID })
        });
        const data = await r.json();
        if (data && data.cancelled) { showToast("Capture cancelled"); return; }
        if (!r.ok || !data.ok || !data.attachment) throw new Error((data && data.error) || `HTTP ${r.status}`);
        state.pendingAttachments.push(data.attachment);
        renderComposerAttachments();
        saveComposerDraft();
        showToast(`Captured screenshot (${state.pendingAttachments.length}/${MAX_COMMENT_ATT})`);
      } catch (err) {
        showToast(`Capture failed (use Cmd+V to paste): ${err.message || err}`);
      } finally {
        el.btnAttCapture.disabled = false;
      }
    });
  }
  el.composerText.addEventListener("paste", (e) => {
    const items = (e.clipboardData && e.clipboardData.items) || [];
    const imgs = [];
    for (const it of items) {
      if (it.kind === "file" && /^image\/(png|jpeg|webp)$/i.test(it.type || "")) {
        const f = it.getAsFile();
        if (f) imgs.push(f);
      }
    }
    if (imgs.length) { e.preventDefault(); uploadScreenshotFiles(imgs); }
  });
  if (el.composerForm) {
    el.composerForm.addEventListener("dragover", (e) => {
      if (!IS_BRIDGE) return;
      e.preventDefault();
      el.composerForm.classList.add("is-dragover");
    });
    el.composerForm.addEventListener("dragleave", () => el.composerForm.classList.remove("is-dragover"));
    el.composerForm.addEventListener("drop", (e) => {
      el.composerForm.classList.remove("is-dragover");
      if (!IS_BRIDGE) return;
      const files = e.dataTransfer && e.dataTransfer.files;
      if (files && files.length) { e.preventDefault(); uploadScreenshotFiles(files); }
    });
  }

  function saveComposerDraft() {
    try {
      const text = (el.composerText && el.composerText.value) || "";
      const quote = state.pendingQuote || "";
      const atts = state.pendingAttachments || [];
      if (!text.trim() && !quote && !atts.length) { localStorage.removeItem(COMPOSER_DRAFT_KEY); return; }
      localStorage.setItem(COMPOSER_DRAFT_KEY, JSON.stringify({ ts: Date.now(), text, blockId: el.composerBlock.value, assignee: el.composerAssignee.value, quote, attachments: atts }));
    } catch (_) {}
  }
  function clearComposerDraft() { try { localStorage.removeItem(COMPOSER_DRAFT_KEY); } catch (_) {} }
  function restoreComposerDraft() {
    try {
      const raw = localStorage.getItem(COMPOSER_DRAFT_KEY);
      if (!raw) return false;
      const d = JSON.parse(raw);
      const hasAtt = Array.isArray(d && d.attachments) && d.attachments.length > 0;
      if (!d || (!(d.text || "").trim() && !(d.quote || "").trim() && !hasAtt)) return false;
      if (d.blockId && Array.from(el.composerBlock.options).some((o) => o.value === d.blockId)) el.composerBlock.value = d.blockId;
      if (d.assignee && Array.from(el.composerAssignee.options).some((o) => o.value === d.assignee)) el.composerAssignee.value = d.assignee;
      if (d.quote) { state.pendingQuote = String(d.quote).slice(0, 220); el.composerQuoteTxt.textContent = `"${state.pendingQuote}"`; el.composerQuoteBox.classList.add("show"); }
      if (hasAtt) { state.pendingAttachments = d.attachments.slice(0, MAX_COMMENT_ATT); renderComposerAttachments(); }
      if (d.text) el.composerText.value = d.text;
      setRailOpen(true, false);
      return true;
    } catch (_) { return false; }
  }

  document.getElementById("comment-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const rawTxt = el.composerText.value.trim();
    const atts = (state.pendingAttachments || []).slice();
    if (!rawTxt && !atts.length) return;
    const txt = rawTxt || "See attached screenshot";
    const uid = mkUid(REVIEWER), euid = mkUid(REVIEWER), sid = "#" + (state.owner_seq++);
    state.comments.push({
      short_id: sid, uid, block_id: el.composerBlock.value || "blk-tldr", version: META.latest,
      author: REVIEWER, assignee: el.composerAssignee.value,
      ...(state.pendingQuote ? { quote: state.pendingQuote } : {}),
      ...(atts.length ? { attachments: atts } : {}),
      events: [{ event_uid: euid, ts: nowIso(), state: "waiting", actor: REVIEWER, note: txt }]
    });
    state.pendingEventUids.push(uid, euid);
    state.pendingAttachments = [];
    renderComposerAttachments();
    el.composerText.value = ""; setComposerQuote(""); clearComposerDraft();
    saveDraft(decisionEuids); renderAll(); showToast(`Added ${sid}`);
  });
  el.composerText.addEventListener("input", saveComposerDraft);
  el.composerBlock.addEventListener("change", saveComposerDraft);
  el.composerAssignee.addEventListener("change", saveComposerDraft);
  el.composerText.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); document.getElementById("comment-form").requestSubmit(); } });
  window.addEventListener("beforeunload", (e) => { if (el.composerText && el.composerText.value.trim().length > 0) { saveComposerDraft(); e.preventDefault(); e.returnValue = ""; } });

  document.getElementById("lb-tool-control").addEventListener("change", (e) => { if (e.target.name === "lbTool") state.lbTool = e.target.value; });
  el.btnLbUndo.addEventListener("click", () => { if (state.pendingStrokes.length) state.pendingStrokes.pop(); else if (state.pendingBox) state.pendingBox = null; else state.pendingPin = null; renderLightboxStage(); });
  el.btnLbClear.addEventListener("click", () => { state.pendingPin = null; state.pendingBox = null; state.pendingStrokes = []; el.lbCoord.textContent = "Cleared draft markup"; renderLightboxStage(); });

  let lbDrawing = false, lbStart = null;
  const lbPt = (e) => {
    const r = (document.getElementById("lightbox-canvas") || el.lbStage).getBoundingClientRect();
    return { x: Math.max(0, Math.min(100, +(((e.clientX - r.left) / r.width) * 100).toFixed(1))), y: Math.max(0, Math.min(100, +(((e.clientY - r.top) / r.height) * 100).toFixed(1))) };
  };
  el.lbStage.addEventListener("pointerdown", (e) => {
    if (!e.target.closest("#lightbox-canvas")) return;
    const pt = lbPt(e);
    if (state.lbTool === "pin") { state.pendingPin = { x: Math.round(pt.x), y: Math.round(pt.y) }; el.lbCoord.textContent = `Pinned (${state.pendingPin.x}%, ${state.pendingPin.y}%)`; renderLightboxStage(); el.lbNote.focus(); return; }
    lbDrawing = true; lbStart = pt;
    if (state.lbTool === "box") state.pendingBox = { x: pt.x, y: pt.y, w: 0, h: 0 };
    else if (state.lbTool === "pen") state.pendingStrokes.push([[pt.x, pt.y]]);
    renderLightboxStage();
  });
  el.lbStage.addEventListener("pointermove", (e) => {
    if (!lbDrawing || !lbStart) return;
    const pt = lbPt(e);
    if (state.lbTool === "box") { state.pendingBox = { x: +Math.min(lbStart.x, pt.x).toFixed(1), y: +Math.min(lbStart.y, pt.y).toFixed(1), w: +Math.abs(pt.x - lbStart.x).toFixed(1), h: +Math.abs(pt.y - lbStart.y).toFixed(1) }; renderLightboxStage(); }
    else if (state.lbTool === "pen") {
      const cur = state.pendingStrokes[state.pendingStrokes.length - 1];
      const prev = cur && cur[cur.length - 1];
      if (!prev || Math.hypot(pt.x - prev[0], pt.y - prev[1]) >= 0.7) { cur.push([pt.x, pt.y]); renderLightboxStage(); }
    }
  });
  const finishLbDraw = () => {
    if (!lbDrawing) return;
    lbDrawing = false;
    if (state.lbTool === "box" && state.pendingBox) {
      if (state.pendingBox.w < 1 && state.pendingBox.h < 1) state.pendingBox = null;
      else { state.pendingPin = { x: Math.round(state.pendingBox.x), y: Math.round(state.pendingBox.y) }; el.lbCoord.textContent = `Box (${state.pendingBox.x}%, ${state.pendingBox.y}%)`; }
    } else if (state.lbTool === "pen" && state.pendingStrokes.length) {
      const last = state.pendingStrokes[state.pendingStrokes.length - 1];
      if (last.length < 2) state.pendingStrokes.pop();
      else { state.pendingPin = { x: Math.round(last[0][0]), y: Math.round(last[0][1]) }; el.lbCoord.textContent = `Sketch (${state.pendingStrokes.length} strokes)`; }
    }
    renderLightboxStage(); el.lbNote.focus();
  };
  el.lbStage.addEventListener("pointerup", finishLbDraw);
  el.lbStage.addEventListener("pointerleave", finishLbDraw);
  document.getElementById("lightbox-pin-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const note = el.lbNote.value.trim();
    if (!note || !state.lightboxAsset) return;
    const uid = mkUid(REVIEWER), euid = mkUid(REVIEWER), sid = "#" + (state.owner_seq++);
    const pin = state.pendingPin || { x: 50, y: 50 };
    state.comments.push({
      short_id: sid, uid, block_id: "blk-tldr", version: META.latest, author: REVIEWER, assignee: el.lbAssignee.value,
      pin: { asset: state.lightboxAsset.key, x: pin.x, y: pin.y, ...(state.pendingBox ? { box: state.pendingBox } : {}), ...(state.pendingStrokes.length ? { strokes: state.pendingStrokes } : {}) },
      events: [{ event_uid: euid, ts: nowIso(), state: "waiting", actor: REVIEWER, note }]
    });
    state.pendingEventUids.push(uid, euid);
    el.lbNote.value = ""; state.pendingPin = null; state.pendingBox = null; state.pendingStrokes = [];
    saveDraft(decisionEuids); renderLightboxStage(); renderAll(); showToast(`Added image annotation ${sid}`);
  });

  el.btnSubmit.addEventListener("click", saveAndCopy);
  el.btnSaveOnly.addEventListener("click", () => submitViaBridge(false));
  el.btnReload.addEventListener("click", () => location.reload());
  const rsCtrl = document.getElementById("report-status-control");
  if (rsCtrl) rsCtrl.addEventListener("change", (e) => {
    if (e.target.name !== "reportStatus") return;
    const next = e.target.value === "sealed" ? "sealed" : (e.target.value === "voided" ? "voided" : "reviewing");
    const uncheckedStj = buildStillToJudge(META.latest).filter((x) => !state.stjApproved[x.id]);
    if (next === "sealed" && (openComments().length > 0 || uncheckedStj.length > 0)) {
      if (el.rsReviewing) el.rsReviewing.checked = state.status !== "voided";
      if (el.rsVoided) el.rsVoided.checked = state.status === "voided";
      showToast(openComments().length > 0 ? `${openComments().length} open comments remain before sealing` : `${uncheckedStj.length} still-to-judge items remain unchecked`);
      return;
    }
    state.status = next;
    saveDraft(decisionEuids);
    renderAll();
    const lbl = next === "sealed" ? "Sealed" : (next === "voided" ? "Voided (files & notes preserved)" : "In Review");
    showToast(`Status set to ${lbl}`);
  });

  document.getElementById("btn-open-inspector").addEventListener("click", () => { renderInspector(); el.inspector.showModal(); });
  document.getElementById("btn-close-inspector").addEventListener("click", () => el.inspector.close());
  document.getElementById("btn-close-lightbox").addEventListener("click", () => el.lightbox.close());
  if (el.btnCloseShortcuts && el.shortcutsDialog) el.btnCloseShortcuts.addEventListener("click", () => el.shortcutsDialog.close());
  document.getElementById("payload-tab-control").addEventListener("change", (e) => { if (e.target.name === "payloadTab") { state.payloadTab = e.target.value; renderInspector(); } });
  document.getElementById("btn-copy-dialog").addEventListener("click", () => navigator.clipboard.writeText(el.dialogCode.textContent).then(() => showToast(tr("toast_copied", "Copied"))).catch(() => showToast(tr("toast_clipboard_err", "Clipboard unavailable"))));
  document.getElementById("btn-reset-draft").addEventListener("click", () => { try { localStorage.removeItem(DRAFT_KEY); localStorage.removeItem(COMPOSER_DRAFT_KEY); } catch (_) {} location.reload(); });

  el.btnToggleRail.addEventListener("click", () => setRailOpen(!el.paneRail.classList.contains("is-open"), false));
  if (el.btnPinRail) el.btnPinRail.addEventListener("click", () => {
    const next = !isRailPinned();
    try { localStorage.setItem(PKEY, next ? "1" : "0"); } catch (_) {}
    syncPinRailBtn();
    if (next) setRailOpen(true, false);
    showToast(next ? tr("toast_rail_pinned", "Review rail pinned") : tr("toast_rail_unpinned", "Review rail unpinned"));
  });
  el.btnCloseRail.addEventListener("click", () => setRailOpen(false, false));
  el.railBackdrop.addEventListener("click", () => setRailOpen(false, false));
  el.btnToggleWidth.addEventListener("click", toggleWideReading);
  el.btnToggleTreeDesktop.addEventListener("click", toggleTreeDesktop);
  if (el.btnExpandTree) el.btnExpandTree.addEventListener("click", toggleTreeDesktop);
  const mobileTreeBtn = document.getElementById("btn-toggle-tree");
  if (mobileTreeBtn) mobileTreeBtn.addEventListener("click", () => { document.getElementById("pane-tree").classList.toggle("is-open"); setRailOpen(false, false); });

  const toggleMarkBrush = () => {
    state.markBrushOn = !state.markBrushOn;
    document.body.classList.toggle("mark-brush-on", state.markBrushOn);
    el.btnToggleMarkMode.classList.toggle("is-active", state.markBrushOn);
    el.btnToggleMarkMode.setAttribute("aria-pressed", state.markBrushOn ? "true" : "false");
    showToast(state.markBrushOn ? tr("toast_mark_on", "Highlighter mode enabled") : tr("toast_mark_off", "Highlighter mode off"));
  };
  el.btnToggleMarkMode.addEventListener("click", toggleMarkBrush);
  el.btnFontDec.addEventListener("click", () => stepFontScale(-1));
  el.btnFontInc.addEventListener("click", () => stepFontScale(1));
  el.btnLightboxZoom.addEventListener("click", () => { const o = ["fit", "100", "150"]; state.lightboxZoom = o[(o.indexOf(state.lightboxZoom) + 1) % o.length]; renderLightboxStage(); });

  let mermaidVendorFailed = false;
  const renderMermaidBlocks = () => S.renderMermaidBlocks({
    root: el.surface,
    selector: ".mermaid",
    getEffectiveTheme: () => (themeCtrl ? themeCtrl.getEffectiveTheme() : "light"),
    tr,
    vendorFailed: mermaidVendorFailed
  });
  themeCtrl = S.createTheme({
    btn: document.getElementById("btn-theme-toggle"),
    tr,
    onChange: () => renderMermaidBlocks()
  });
  const mrmScript = document.querySelector('script[data-mermaid-vendor="1"]');
  if (mrmScript) {
    mrmScript.addEventListener("load", () => { renderMermaidBlocks(); });
    mrmScript.addEventListener("error", () => {
      mermaidVendorFailed = true;
      S.renderMermaidFallback(Array.from(el.surface.querySelectorAll(".mermaid")), tr);
    });
  }
  const _origRenderSurface = renderSurface;
  const _renderAllWithMermaid = () => { _origRenderSurface(); renderComments(); renderMermaidBlocks(); };
  onLocaleRefresh = () => {
    _renderAllWithMermaid();
    renderMultiSessionSidebar();
    if (el.lightbox && el.lightbox.open) renderLightboxStage();
  };
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    [el.inspector, el.lightbox].forEach((d) => d.addEventListener("click", (ev) => {
      if (ev.target !== d) return;
      const r = d.getBoundingClientRect();
      if (!(r.top <= ev.clientY && ev.clientY <= r.bottom && r.left <= ev.clientX && ev.clientX <= r.right)) d.close();
    }));
  }
  const stepOpenComment = (delta) => {
    const open = openComments();
    if (!open.length) { showToast(tr("no_open_comments", "No open comments yet.")); return; }
    let idx = open.findIndex((c) => c.uid === state.focusedCommentUid);
    if (idx < 0) idx = delta > 0 ? 0 : open.length - 1;
    else idx = (idx + delta + open.length) % open.length;
    const tgt = open[idx];
    state.focusedCommentUid = tgt.uid;
    setRailOpen(true, false);
    setRailTab("comments");
    renderComments();
    if (tgt.block_id) jumpTo(tgt.block_id);
    const card = el.commentList && el.commentList.querySelector(`[data-comment-uid="${CSS.escape(tgt.uid)}"]`);
    if (card) card.scrollIntoView({ behavior: "smooth", block: "nearest" });
  };

  document.addEventListener("keydown", (e) => {
    const tag = (e.target && e.target.tagName) || "";
    const inField = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || Boolean(e.target && e.target.isContentEditable);
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") { e.preventDefault(); saveAndCopy(); return; }
    if ((e.metaKey || e.ctrlKey) && e.shiftKey && e.key.toLowerCase() === "c") { e.preventDefault(); saveAndCopy(); return; }
    if (e.key === "Escape") {
      // Two-stage Escape: blur input first without closing review rail
      if (inField && typeof e.target.blur === "function") { e.preventDefault(); e.target.blur(); return; }
      if (el.shortcutsDialog && el.shortcutsDialog.open) { e.preventDefault(); el.shortcutsDialog.close(); return; }
      if (el.paneRail.classList.contains("is-open") && !el.inspector.open && !el.lightbox.open) { e.preventDefault(); setRailOpen(false, false); return; }
      return;
    }
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (inField) return;
    const blocks = Array.from(el.surface.querySelectorAll("[data-block-id]"));
    if (e.key === "?" && el.shortcutsDialog) {
      e.preventDefault();
      if (el.shortcutsDialog.open) el.shortcutsDialog.close();
      else el.shortcutsDialog.showModal();
    } else if (e.key === "j" && blocks.length) {
      state.activeBlockIdx = Math.min(blocks.length - 1, state.activeBlockIdx + 1);
      jumpTo(blocks[state.activeBlockIdx].getAttribute("data-block-id"));
    } else if (e.key === "k" && blocks.length) {
      state.activeBlockIdx = Math.max(0, state.activeBlockIdx - 1);
      jumpTo(blocks[state.activeBlockIdx].getAttribute("data-block-id"));
    } else if (e.key === "n") {
      e.preventDefault(); stepOpenComment(1);
    } else if (e.key === "p") {
      e.preventDefault(); stepOpenComment(-1);
    } else if (e.key === "r") {
      const open = openComments();
      const cur = open.find((c) => c.uid === state.focusedCommentUid) || open[0];
      if (cur) {
        e.preventDefault();
        verifyAndResolveComment(cur.uid);
        const rem = openComments();
        state.focusedCommentUid = rem.length ? rem[0].uid : null;
        renderComments();
      }
    } else if (e.key === "f") {
      const open = openComments();
      const cur = open.find((c) => c.uid === state.focusedCommentUid) || open[0];
      if (cur) { e.preventDefault(); startFollowupOnComment(cur.uid); }
    } else if (e.key >= "1" && e.key <= "9") {
      const vObj = BAKED.versions["v" + META.latest] || {};
      const decs = vObj.decisions || [];
      const optIdx = parseInt(e.key, 10) - 1;
      if (decs.length) {
        const targetDec = decs.find((d) => !state.decisions[d.id]) || decs[0];
        if (targetDec && targetDec.options && targetDec.options[optIdx]) {
          e.preventDefault();
          setDecision(targetDec.id, targetDec.options[optIdx].value);
        }
      }
    } else if (e.key === "c" || e.key === "C") { e.preventDefault(); const opening = !el.paneRail.classList.contains("is-open"); setRailOpen(opening, opening); }
    else if (e.key === "w" || e.key === "W") { e.preventDefault(); toggleWideReading(); }
    else if (e.key === "t" || e.key === "T") { e.preventDefault(); toggleTreeDesktop(); }
    else if (e.key === "m" || e.key === "M") { e.preventDefault(); toggleMarkBrush(); }
    else if (e.key === "=" || e.key === "+") { e.preventDefault(); stepFontScale(1); }
    else if (e.key === "-") { e.preventDefault(); stepFontScale(-1); }
    else if (e.key === "d" && !document.getElementById("vm-diff").disabled) {
      state.viewMode = state.viewMode === "diff" ? "latest" : "diff";
      document.getElementById(state.viewMode === "diff" ? "vm-diff" : "vm-latest").checked = true;
      renderSurface();
    }
  });

  let viewSseBus = null;
  if (IS_BRIDGE) {
    viewSseBus = S.initSseBus({
      token: BRIDGE_TOKEN,
      events: ["ready", "bundle_updated", "shelf_updated"],
      onDormant: () => {
        state.sseDormant = true;
        state.sseActive = false;
        const dlbl = document.getElementById("draft-status-label");
        if (dlbl) dlbl.textContent = tr("bridge_dormant", "Bridge dormant");
      },
      onClose: () => { state.sseActive = false; },
      onEvent: (type, payload) => {
        if (type === "ready") { state.sseActive = true; return; }
        if (type === "bundle_updated" && payload && payload.bundle_id === BUNDLE_ID && Number(payload.latest || 0) > Number(META.latest)) {
          const hasTyped = (el.composerText && el.composerText.value.trim().length > 0) || state.pendingEventUids.length > 0;
          if (!hasTyped) {
            showToast(`v${payload.latest} is ready, refreshing...`);
            setTimeout(() => { if (viewSseBus) viewSseBus.markUnloading(); location.reload(); }, 650);
          } else {
            el.btnReload.textContent = `Load v${payload.latest}`;
            el.btnReload.style.display = "";
            showToast(`v${payload.latest} is ready`);
          }
        }
      },
      probeHealth: () => fetch("/api/health", { cache: "no-store" }).then((r) => r.ok)
    });
  }

  applyStaticI18n();
  _renderAllWithMermaid();
  initMultiSessionSidebar();
  const hadDraft = restoreComposerDraft();
  if (!hadDraft && window.matchMedia("(min-width: 1280px)").matches && isRailPinned()) {
    setRailOpen(true, false);
  }
})();
