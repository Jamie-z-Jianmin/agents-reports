# DESIGN.md - Agents Reports Visual & Interaction Specification

This document defines the locked visual language, reading typography, layout shell, and interaction contracts shared across all three surfaces of `Agents Reports`: the overview shelf (`index.html`), the report review workbench (`view.html`), and the standalone Markdown viewer/editor (`/md`).

---

## 1. Dual-Theme Surface & Ink System

Both themes share a single stylesheet (`src/agents_reports/assets/shared.css`) driven by native CSS `light-dark()` and `meta[name="color-scheme"]`. Hardcoded hex values are forbidden outside `:root`.

- **Theme Pairing**: Clean Editorial Light paired with Neutral Carbon Dark.
- **Brand Mark**: Spark Sheet folded-page SVG (`--logo-body` / `--logo-spark`), automatically adapting across light and dark schemes.
- **Surface Hierarchy**:
  - Outer canvas `--bg-canvas`: `#F1F4F9` (Light) / `#131314` (Dark)
  - Secondary inset pane `--glass-pane`: `#F9FAFE` (Light) / `#191919` (Dark)
  - Primary reading sheet `--bg-surface`: `#FFFFFF` (Light) / `#1E1F20` (Dark)
  - Active navigation pill `--bg-pill-active`: `#D3E3FD` (Light) / `#2D2E30` (Dark)
  - Hairline border `--border-subtle`: `#E2E6F0` (Light) / `#2A2B2D` (Dark)
- **4-Step High-Contrast Reading Ink Scale**:
  - Headings `--ink-heading`: `#111827` / `#F5F6F8`
  - Body prose `--text-primary`: `#1F2328` / `#E2E4E9`
  - Controls `--text-control`: `#2C313A` / `#DFE2E7`
  - Secondary & muted `--text-secondary` / `--text-muted`: `#4B5563`, `#6B7280` / `#A8AEB8`, `#888E99`
- **Primary Accent**: Cobalt Blue `#1A56DB` (Light) / Soft Sky Blue `#A8C7FA` (Dark). Semantic colors (amber for review, green for ok, red for danger) are reserved strictly for exception states.

---

## 2. Long-Form Reading Typography Contract

- **Font Stacks**:
  - Sans: `-apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang TC", "Noto Sans TC", "Segoe UI", sans-serif`
  - Mono: `"SF Mono", ui-monospace, Menlo, Consolas, monospace`
- **Prose Rhythm**:
  - Base size `0.9375rem` with 4-step scaling (`0.92 / 1.0 / 1.08 / 1.16`) synced across pages via `localStorage["ar-font-scale"]`.
  - Line height `1.86` to `1.88`, letter spacing `0.025em`, `text-wrap: pretty`.
- **Clean Inline Code**:
  - Inline `code` inside prose, lists, and decision notes uses zero background fill and zero pill padding (`background: transparent; padding: 0; color: var(--ink-heading); font-weight: 500`) to avoid visual clutter in mixed-script technical text.
- **Structured Decision Notes**:
  - `:::decision` notes preserve paragraphs, blank-line breaks, and nested ordered/unordered lists.
- **Wide Reading Sync**:
  - Controlled across both `view.html` and `/md` via `body.is-wide-reading` + `localStorage["ar-wide-reading"]` (standard `860px` column vs. wide `min(1480px, 98%)`).
- **Scroll Containment**:
  - `.segmented` establishes a containing block (`position: relative`) and desktop root uses `overflow: clip` (restored to `overflow: auto` at `<= 860px`) so radio inputs inside scrolled containers never scroll the root viewport into blank space.

---

## 3. Inset Rounded-Sheet AppShell Layout

All three surfaces share an identical three-zone architecture: edge-flush left navigation rail + inset rounded reading sheet + on-demand floating review sheet.

1. **Left Rail (`236px`, collapsible with `T`)**
   - Flush against `--bg-canvas` with no hard vertical divider; collapse state stored in `localStorage["ar-tree-collapsed"]`. Automatically collapses below `1520px` when the right review rail opens so the center prose column stays wide.
   - Footer reading toolbar provides single-row `A-`, `A+`, `Wide`, `Mark`, and `MD` / `Path` controls; language (`EN`/`繁`/`简`) and theme toggles live in `.topbar-right` so they remain reachable when the sidebar is collapsed.
2. **Center Reading Sheet (`20px` radius)**
   - Framed with `10px` breathing margin and `1px solid var(--border-subtle)`.
   - Compact `50px` top bar:
     - `view.html`: expand-sidebar trigger (when collapsed), concise breadcrumb (`project > #session · vN`), version switcher (hidden for single-version reports), language & theme toggles, and `Review (N)` toggle.
     - `index.html`: expand-sidebar trigger, left-aligned search pill (`Cmd+K`), active review pill, language toggle, and theme toggle.
3. **Right Floating Review & Decisions Sheet (`348px`, on-demand)**
   - Collapsed by default to maximize reading focus; opens on clicking `Review`, clicking `+ Comment`, commenting on selected text, pressing `C`, or pinning across reports via `localStorage["ar-rail-pinned"]`.
   - Tabbed into `Comments (N)` and `Decisions (M)` so open review threads stay immediately visible above the fold; `Still to Judge` rows expand Verify-in-Place inline diff hunks with atomic `Verify & Resolve`.
   - Fixed single-row header typography (`0.875rem` / `0.75rem`, decoupled from `--font-scale`) guarantees zero collision even at `116%` body font scaling.
   - Overlapping or nested `TextQuoteSelector` marks render through the native CSS Custom Highlight API (`::highlight(ar-overlap-marks)`) with zero orphan loss, and mobile text selection uses a bottom-docked action bar (`.sel-popover.is-docked`).

---

## 4. Shelf Navigation Rules

- **Strict Sealed & Voided Isolation**: selecting `All Active`, `In Review`, an Agent filter, or a Project filter never mixes sealed or voided reports into active work; sealed and voided history are visible only when `Sealed` or `Voided` is selected. The right review rail provides a single 3-state control (`In Review | Sealed | Voided`) with zero duplicate buttons and a single-row status-aware primary action bar (`Void` allowed even with open comments while preserving all disk files).
- **Single Active Pill**: across Views, Documents, Agents, and Projects in the left sidebar, exactly one navigation pill is highlighted at any time.
- **Progressive Bridge Enhancement**: local Markdown viewer controls appear automatically when served over `agents-reports serve` and stay hidden in static `file://` or demo deployments.

---

## 5. Screenshot Attachments & Lightbox Markup

- **Four Zero-Friction Inputs (when connected to local bridge)**:
  1. Clipboard paste (`Cmd+V` / `Ctrl+V`) directly inside the comment composer.
  2. Drag-and-drop PNG/JPEG/WebP files onto the composer.
  3. `Image` file picker button.
  4. `Capture` button (macOS only, backed by `/usr/sbin/screencapture -i -x`; automatically hidden on Linux).
- **Quotas & Orphan Cleanup**: client downscales screenshots over `2048px`; server enforces magic-byte verification, `<= 6 MB` per file, max `20` attachments per bundle, and `DELETE /api/report/attachment` cleanup when draft chips are removed.
- **Keyboard Labels & Review Loop**: all shortcut hints use plain ASCII (`J`/`K` blocks, `N`/`P` open comments, `R` verify & resolve, `F` follow-up, `1`..`9` decision pick, `?` help, `Esc` two-stage close, `Cmd+K`, `Cmd+V`, `Cmd+Enter` submit).
