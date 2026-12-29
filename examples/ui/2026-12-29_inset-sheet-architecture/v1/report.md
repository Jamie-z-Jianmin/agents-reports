---
schema: agents-reports/v1
title: "Inset Rounded-Sheet Reading Shell & Lightbox Markup"
status: reviewing
base_v: null
tldr:
  - "Unify the overview shelf, report workbench, and standalone Markdown editor on a single Inset Rounded-Sheet layout with dual-theme light-dark() tokens."
  - "Keep the right review rail collapsed by default so long-form technical specs enjoy calm full-width reading until annotation begins."
metrics:
  - { label: "Theme Tokens", value: "light-dark()", sub: "Zero JS hex", tone: "ok" }
  - { label: "Font Scale", value: "4 Steps", sub: "92% to 116%", tone: "ok" }
  - { label: "Reading Width", value: "860 / 1480", sub: "Standard or Wide", tone: "ok" }
  - { label: "Lightbox Tools", value: "Pin / Box / Pen", sub: "Vector overlay", tone: "ok" }
---

```viz-ab title="Workbench Layout Ergonomics" mode="tab"
### Before (Always-Open 3-Column)
- Right sidebar consumed 348px even during initial reading
- Duplicate action buttons competed in both topbar and footer
- Body font zoom inflated header labels and caused wrapping
---
### After (Inset Rounded-Sheet)
- Right review rail collapses by default and floats cleanly on demand
- Topbar holds only breadcrumb, version switcher, and Review trigger
- Rail header typography is decoupled from --font-scale (zero collision at 116%)
===
Impact: +40% usable reading width on 13-inch laptops
```

:::decision{id="dec-rail-default" title="Default State of the Right Review Rail" options="collapsed_default:Collapsed by Default with Optional Pin (Recommended)|always_open:Always Open on Wide Screens" default="collapsed_default" ref="blk-shell"}
Decide whether reports open in calm reading mode with a one-click pin toggle (`ar-rail-pinned`), or always open with the review rail expanded.
:::

## 1. Three-Zone Inset Shell {#blk-shell}

Click the diagram below to open the interactive Lightbox and test **Pin**, **Box**, and **Pen** markup right inside this demo.

![Inset Rounded-Sheet Architecture Preview](./assets/architecture_preview.png)

The layout separates persistent chrome from active reading surfaces using subtle contrast rather than heavy drop shadows:

1. **Edge-flush left rail (`236px`)**: hosts the document outline, session switcher, and compact reading controls (`A-`, `A+`, `Wide`, `Mark`, Theme, `MD`).
2. **Inset center reading sheet (`20px` radius)**: sits on a `10px` outer canvas margin with `1px solid var(--border-subtle)` framing.
3. **Floating right review rail (`348px`)**: slides in on demand (`C` key, `+ Comment`, or selecting text) and can be pinned across reports.

## 2. Long-Form Typography & Accessibility {#blk-typography}

Body copy uses `0.9375rem` with `1.86` line height, `0.025em` tracking, and `text-wrap: pretty`. Inline `code` spans intentionally omit gray pill backgrounds so technical identifiers flow smoothly inside mixed prose and tables.

> [!TIP]
> Try pressing `W` to toggle wide reading mode, `T` to collapse the left outline rail, `M` to enable the highlighter brush, or `C` to open the review rail.

## 3. Keyboard & Focus Safety {#blk-keyboard}

Single-key shortcuts (`J`, `K`, `C`, `W`, `T`, `M`, `+`, `-`) are strictly ignored whenever a modifier key (`Cmd`, `Ctrl`, `Alt`) is held or focus sits inside an input/textarea, guaranteeing native `Cmd+C` copy and browser tab shortcuts are never intercepted.
