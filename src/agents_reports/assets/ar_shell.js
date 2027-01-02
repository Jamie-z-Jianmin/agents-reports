(() => {
  "use strict";
  const LOCALE_ORDER = ["zh-Hant", "zh-Hans", "en"];
  const LOCALE_KEY = "ar-locale";
  const TKEY = "ar-color-scheme";
  const SSE_DORMANT_KEY = "ar-sse-dormant-origin";

  const readJsonScript = (id, fallback) => {
    const node = document.getElementById(id);
    if (node && node.textContent) {
      try { return JSON.parse(node.textContent); } catch (_) {}
    }
    return fallback;
  };

  const esc = (s) => String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

  const safeNum = (v) => {
    const n = Number(v);
    return Number.isFinite(n) ? n : 0;
  };

  const fmtDateTime = (raw) => {
    const s = String(raw || "").trim();
    if (!s) return "";
    const m = s.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/);
    if (m) return `${m[1]} ${m[2]}`;
    const d = s.match(/^(\d{4}-\d{2}-\d{2})/);
    return d ? d[1] : s;
  };

  const shortWs = (ws) => String(ws || "").replace(/^~\/projects\//i, "");

  const createToast = (el, durationMs) => {
    let timer = null;
    const ms = durationMs || 2200;
    return (msg) => {
      if (!el) return;
      el.textContent = msg;
      el.classList.add("show");
      clearTimeout(timer);
      timer = setTimeout(() => el.classList.remove("show"), ms);
    };
  };

  const createI18n = (opts) => {
    const bundles = (opts && opts.bundles) || {};
    const fallbackDict = (opts && opts.fallbackDict) || {};
    let curLocale = (opts && opts.defaultLocale) || "en";
    try {
      const saved = localStorage.getItem(LOCALE_KEY);
      if (saved && bundles[saved]) curLocale = saved;
    } catch (_) {}
    const tr = (k, fb) => {
      const dict = bundles[curLocale] || fallbackDict || {};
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
    const setLocale = (loc, persist) => {
      if (!bundles[loc]) return;
      curLocale = loc;
      if (persist) { try { localStorage.setItem(LOCALE_KEY, loc); } catch (_) {} }
      applyStaticI18n();
      if (opts && typeof opts.onChange === "function") opts.onChange(curLocale);
    };
    if (opts && opts.btn) {
      opts.btn.addEventListener("click", () => {
        const idx = LOCALE_ORDER.indexOf(curLocale);
        setLocale(LOCALE_ORDER[(idx + 1) % LOCALE_ORDER.length], true);
      });
    }
    window.addEventListener("storage", (ev) => {
      if (ev.key === LOCALE_KEY && ev.newValue && bundles[ev.newValue]) {
        setLocale(ev.newValue, false);
      }
    });
    return { tr, getLocale: () => curLocale, setLocale, applyStaticI18n };
  };

  const createTheme = (opts) => {
    const metaScheme = (opts && opts.metaScheme) || document.querySelector('meta[name="color-scheme"]');
    const btn = opts && opts.btn;
    const tr = (opts && opts.tr) || ((_, fb) => fb);
    const getEffectiveTheme = () => {
      const sys = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
      return (metaScheme && (metaScheme.content === "dark" || metaScheme.content === "light")) ? metaScheme.content : sys;
    };
    const syncThemeTitle = () => {
      if (!btn) return;
      const cur = getEffectiveTheme();
      btn.title = cur === "dark"
        ? tr("theme_to_light", "Switch to light theme")
        : tr("theme_to_dark", "Switch to dark theme");
    };
    const notify = () => {
      syncThemeTitle();
      if (opts && typeof opts.onChange === "function") opts.onChange(getEffectiveTheme());
    };
    syncThemeTitle();
    if (btn) {
      btn.addEventListener("click", () => {
        const sys = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
        let curSt = null;
        try { curSt = localStorage.getItem(TKEY); } catch (_) {}
        const next = (curSt || sys) === "dark" ? "light" : "dark";
        if (next === sys) {
          try { localStorage.removeItem(TKEY); } catch (_) {}
          if (metaScheme) metaScheme.content = "light dark";
        } else {
          try { localStorage.setItem(TKEY, next); } catch (_) {}
          if (metaScheme) metaScheme.content = next;
        }
        notify();
      });
    }
    window.addEventListener("storage", (ev) => {
      if (ev.key !== TKEY) return;
      if (metaScheme) metaScheme.content = (ev.newValue === "dark" || ev.newValue === "light") ? ev.newValue : "light dark";
      notify();
    });
    const mql = window.matchMedia("(prefers-color-scheme: dark)");
    if (mql && typeof mql.addEventListener === "function") {
      mql.addEventListener("change", notify);
    }
    return { getEffectiveTheme, syncThemeTitle };
  };

  const renderMermaidFallback = (nodes, tr) => {
    const msg = (tr || ((_, fb) => fb))("mermaid_fallback", "Mermaid renderer unavailable; showing diagram source.");
    nodes.forEach((node) => {
      const src = typeof node._mermaidSrc === "string" ? node._mermaidSrc : (node.textContent || "");
      node._mermaidSrc = src;
      node.innerHTML = `<div class="comment-meta" style="margin-bottom:6px;">${esc(msg)}</div><pre class="code-pre"><code>${esc(src)}</code></pre>`;
    });
  };

  const renderMermaidBlocks = async (opts) => {
    const root = (opts && opts.root) || document;
    const selector = (opts && opts.selector) || ".mermaid";
    const nodes = Array.from(root.querySelectorAll(selector));
    if (!nodes.length) return;
    nodes.forEach((node) => {
      if (typeof node._mermaidSrc !== "string") node._mermaidSrc = node.textContent || "";
    });
    if (typeof window.mermaid === "undefined") {
      if (opts && opts.vendorFailed) renderMermaidFallback(nodes, opts.tr);
      return;
    }
    const dark = opts && typeof opts.getEffectiveTheme === "function" ? opts.getEffectiveTheme() === "dark" : false;
    const themeKey = dark ? "dark" : "light";
    const toRender = nodes.filter((node) => node.getAttribute("data-processed") !== "true" || node._mermaidTheme !== themeKey);
    if (!toRender.length) return;
    toRender.forEach((node) => {
      node.removeAttribute("data-processed");
      node._mermaidTheme = themeKey;
      node.textContent = node._mermaidSrc;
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
        fontFamily: '-apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang TC", "Segoe UI", sans-serif'
      },
      securityLevel: "strict"
    });
    try {
      if (typeof window.mermaid.run === "function") await window.mermaid.run({ nodes: toRender });
      else if (typeof window.mermaid.init === "function") window.mermaid.init(undefined, toRender);
    } catch (_) {
      renderMermaidFallback(toRender, opts && opts.tr);
    }
  };

  const initSseBus = (opts) => {
    const token = (opts && opts.token) || "";
    const isDormant = () => {
      try {
        const obj = JSON.parse(localStorage.getItem(SSE_DORMANT_KEY) || "null");
        return Boolean(obj && obj.origin === location.origin && obj.token === token);
      } catch (_) { return false; }
    };
    const markDormant = () => {
      try { localStorage.setItem(SSE_DORMANT_KEY, JSON.stringify({ origin: location.origin, token, ts: Date.now() })); } catch (_) {}
      if (opts && typeof opts.onDormant === "function") opts.onDormant();
    };
    let isUnloading = false;
    const markUnloading = () => { isUnloading = true; };
    if (!token || !(window.location.protocol === "http:" || window.location.protocol === "https:") || typeof EventSource === "undefined" || isDormant()) {
      return { isDormant, markDormant, markUnloading };
    }
    const bc = typeof BroadcastChannel !== "undefined" ? new BroadcastChannel("ar-live-bus") : null;
    const dispatch = (type, payload) => {
      if (type === "idle-shutdown") {
        if (!payload || !payload.token || payload.token === token) markDormant();
        return;
      }
      if (opts && typeof opts.onEvent === "function") opts.onEvent(type, payload || {});
    };
    if (bc) bc.onmessage = (ev) => { if (ev.data && ev.data.type) dispatch(ev.data.type, ev.data.payload); };
    const events = (opts && opts.events) || ["ready", "shelf_updated", "bundle_updated", "md_updated"];
    const runLeader = () => new Promise((resolve) => {
      if (isDormant()) { resolve(); return; }
      const es = new EventSource("/api/events");
      let closed = false;
      const done = (dormant, reason) => {
        if (closed) return;
        closed = true;
        try { es.close(); } catch (_) {}
        if (opts && typeof opts.onClose === "function") opts.onClose(dormant, reason);
        if (dormant) {
          markDormant();
          if (bc) bc.postMessage({ type: reason || "idle-shutdown", payload: { token } });
        }
        resolve();
      };
      const onUnload = () => { isUnloading = true; done(false); };
      window.addEventListener("beforeunload", onUnload, { once: true });
      window.addEventListener("pagehide", onUnload, { once: true });
      const relay = (type, raw) => {
        let data = {};
        try { data = raw ? JSON.parse(raw) : {}; } catch (_) {}
        dispatch(type, data);
        if (bc) bc.postMessage({ type, payload: data });
      };
      events.forEach((evName) => es.addEventListener(evName, (e) => relay(evName, e.data)));
      es.addEventListener("idle-shutdown", () => done(true, "idle-shutdown"));
      es.addEventListener("evicted", () => done(false, "evicted"));
      es.onerror = () => {
        if (isUnloading) { done(false); return; }
        if (opts && typeof opts.probeHealth === "function") {
          Promise.resolve(opts.probeHealth())
            .then((ok) => done(!ok, ok ? "transient" : "idle-shutdown"))
            .catch(() => done(true, "idle-shutdown"));
        } else {
          done(true, "idle-shutdown");
        }
      };
    });
    if (navigator.locks && typeof navigator.locks.request === "function") {
      navigator.locks.request("ar-sse-leader", runLeader).catch(() => {});
    } else {
      runLeader();
    }
    return { isDormant, markDormant, markUnloading };
  };

  window.__AR_SHELL__ = {
    LOCALE_ORDER,
    LOCALE_KEY,
    TKEY,
    SSE_DORMANT_KEY,
    readJsonScript,
    esc,
    safeNum,
    fmtDateTime,
    shortWs,
    createToast,
    createI18n,
    createTheme,
    renderMermaidFallback,
    renderMermaidBlocks,
    initSseBus
  };
})();
