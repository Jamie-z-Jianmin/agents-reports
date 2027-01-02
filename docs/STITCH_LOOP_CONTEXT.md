# Agents Reports — Stitch Loop Project Context, Guardrails & Monitoring Priorities

> **Audience**: Google Stitch Loop autonomous maintenance agents & human reviewers.
> **Repository**: `Jamie-z-Jianmin/agents-reports` (`main`, public MIT open-source).
> **Live Demo**: `https://jamie-z-jianmin.github.io/agents-reports/` (deployed via `.github/workflows/pages.yml`).
> **Human-in-the-Loop Policy**: Open focused, single-concern Pull Requests against `main` only. Never force-push, auto-merge, or bump the package release version autonomously.

---

## 1. Product Identity & Repository Architecture

**Agents Reports** (`agents-reports`) is a local-first, zero-bundler, pure-Python (`>= 3.10`) versioned review workbench and Markdown viewer/editor designed for AI coding agent workflows.

- **Zero-Bundler, Dual-Mode Delivery**:
  - **Static Offline Mode (`file://` & GitHub Pages `--demo`)**: `agents-reports publish` compiles `v<N>/report.md` into a self-contained Inset Rounded-Sheet `view.html` and updates the shelf `index.html` + `catalog.js` with zero network dependencies and zero `fetch(` calls on disk `index.html`.
  - **Progressive Local Bridge Mode (`agents-reports serve`)**: optional loopback-only HTTP server (`127.0.0.1` / `localhost` / `::1`) adding in-memory CSRF token injection, one-click review submission + async `--on-submit` hooks, screenshot upload/capture, single-leader SSE live reload, and allowlisted standalone Markdown editing (`/md`).
- **Package Layout (`src/agents_reports/`)**:
  - `cli.py` / `__main__.py`: CLI entrypoints (`init`, `publish` incl. `--open`, `inspect`, `status --json`, `seal`, `reopen`, `void`, `rebuild-index`, `export`, `doctor`, `serve`, `fetch-mermaid`) with `cli.main(argv, *, hooks=..., paths_factory=...)` dependency injection.
  - `compiler.py`: Frontmatter + directive (`viz-*`, `:::decision`, `:::details`) preprocessing, HTML compilation with disk version compile cache (`vcache`) and precomputed `BAKED.diffs`, confined Markdown image resolution, dual-layer non-nested POSIX locks (`bundle_lock`, `catalog_lock`), incremental `update_catalog_entry()`, header-only shelf frontmatter scanner, `rev`-based `merge_comments_patch()`, `ingest_downloads_patches()`, `cmd_publish()`, `cmd_inspect()`, `cmd_seal_reopen()`, `cmd_doctor_anchors()`, `write_review_patch_md()`, and zero-exfiltration `cmd_export_standalone()` with 7-pattern post-export verifier.
  - `markdown_engine.py`: `markdown-it-py` + `Pygments` compilation, AST heading anchor extraction, and `nh3.clean(...)` allowlist sanitization.
  - `diff_engine.py`: Two-Pass Block IR structural diff (`extract_blocks_ir`, `diff_blocks_ir`) with Pass-1a `norm_hash` short-circuit, Pass-1 exact `decision_id`/`block_id` matching, Pass-2 hoisted 3-gram Jaccard (`>= 0.50`) + $O(E \log U)$ Fenwick-tree `_lcs_pairs`, strict `rescued_by_quote` (`len >= 16` + unique match), and `compute_fine_hunks()` line- and CJK/Latin/table token-level inline diff.
  - `bridge.py`: Loopback `BridgeServer` / `BridgeHandler`, linear-time cached per-response SHA-256 CSP (`build_html_csp`), `SVG_SANDBOX_CSP`, `RecentDocsStore`, `HookDispatcher`, `MAX_SSE_CLIENTS = 2` ring-evicting SSE bus with 0.25s `select`/`MSG_PEEK` EOF detection, optimistic `409 Conflict` CAS on `/api/report/submit` (`expected_rev`, `base_v`, `sealed`/`voided` freeze) and `/api/save` (cross-process POSIX lock + `expected_sha256`/`expected_mtime_ns`), idempotent `client_send_id`, `>4096`-byte path guard, and `/md` + `/api/doc` + `/api/report/attachment` + `/api/report/capture`.
  - `hooks.py`: Clean-room `BridgeHooks` protocol & `DefaultBridgeHooks` (`resolve_session`, `resolve_live_session_title`, `deliver_review`, `inspect_cmd`, `on_after_publish`).
  - `i18n.py`: Complete trilingual UI dictionaries (`en`, `zh-Hant`, `zh-Hans`) and `normalize_locale()`.
  - `assets/`: `ar_shell.js` (shared zero-`fetch(` shell: i18n, theme, Mermaid dedup, Single-Leader SSE), `shared.css` (native CSS `light-dark()` tokens + `content-visibility: auto` + `::highlight(ar-overlap-marks)`), `view.js`, `shelf.js`, `md_editor.js`.
  - `scripts/`: `audit_oss_hygiene.py` and `oss_gate.py` (CI & fail-closed `--pre-push` OSS hygiene gate).

---

## 2. Hard Guardrails (CI & Automated Test Enforced)

All PRs **must** preserve every invariant verified by `tests/test_bridge_security.py`, `tests/test_compiler.py`, `tests/test_hooks.py`, `tests/test_wave1_gates.py`, `tests/test_wave2_gates.py`, `tests/test_stage1_security_and_cas.py`, `tests/test_stage2_perf_and_shell.py`, `tests/test_stage3_ux_and_cli.py`, `tests/test_pbt_invariants.py`, `scripts/audit_oss_hygiene.py`, and `scripts/oss_gate.py`:

1. **Sanitization Ordering, JSON Breakout Safety & Zero `'unsafe-inline'` Script CSP**:
   - `nh3.clean(...)` MUST execute **before** trusted compiler slots (`viz-*`, `:::details`, Mermaid containers) are restored. Slot placeholder tokens must remain cryptographically random (`secrets.token_hex`) and block-only (never inside HTML attributes).
   - `safe_json_for_script()` must escape `<`, `>`, `&`, `\u2028`, and `\u2029` inside `<script type="application/json">` data blocks so `</script>` cannot break out.
   - HTTP HTML responses (`build_html_csp()`) and standalone exports (`_build_standalone_csp()`) MUST use exact per-script SHA-256 hashes with **zero `'unsafe-inline'` in `script-src`** (enforced by `test_wave1_gates.py` and `oss_gate.py`).
   - `.svg` files served by the bridge MUST always carry `SVG_SANDBOX_CSP` (`sandbox; default-src 'none'`) and `Content-Disposition: attachment`. User Markdown `.svg` images may only render via `<img src="data:image/svg+xml;base64,...">`, never inline scriptable `<svg>`.
2. **Zero-Fetch `file://` Shelf Purity**:
   - `src/agents_reports/assets/shelf.js`, `src/agents_reports/assets/ar_shell.js`, and compiled disk `index.html` must contain **zero `fetch(` calls** (enforced by `oss_gate.py` and `test_wave1_gates.py`). Bridge-only MD helpers are injected strictly in memory by `BridgeHandler._inject_bridge_meta()` over HTTP.
3. **Loopback-Only Bridge, DNS Rebinding Defense & Safe Submit Hooks**:
   - `run_server()` binds exclusively to `127.0.0.1`, `localhost`, or `::1`.
   - Every HTTP verb handler (`do_GET`, `do_POST`, `do_DELETE`, `do_OPTIONS`, `do_PUT`, `do_PATCH`, `do_HEAD`) MUST validate `self._host_allowed()` before routing.
   - `_allowed_origin()` accepts only exact `http://127.0.0.1:<port>` or `http://localhost:<port>` and **never** reflects `Origin: null` (`403`).
   - `_is_trusted_token_target()` restricts in-memory bridge token injection strictly to root `index.html`, validated `<project>/<bundle>/view.html`, and server-rendered `/md` pages (never arbitrary `.html` files under `reports_root`).
   - `HookDispatcher` parses `--on-submit` once with `shlex.split(...)` and executes strictly with `shell=False`. `_handle_report_submit` MUST always pass server-recomputed `event["inspect_cmd"]` to `hooks.deliver_review(...)` — **never** forward unvalidated client `body.get("short_cmd")` (enforced by `test_hooks.py`).
   - Workspace file access (`/md`, `/api/doc`, `/api/save`, `/api/md/asset`) stays confined to `--reports-dir` + explicit `--allow-dir`, blocking `.ssh`, `.gnupg`, `.aws`, `.git` (`BLOCKED_SEGMENTS`).
4. **Dual-Layer Non-Nested, Non-Reentrant Locks & Frozen Bundle Protection**:
   - `bundle_lock` (`.bundle.lock`) and `catalog_lock` (`.catalog.lock`) MUST NEVER nest across layers or re-enter on the same thread (raises `RuntimeError` immediately to prevent POSIX `flock` self-deadlock), and MUST gate depth decrement / `LOCK_UN` with an `acquired` flag in `finally` (enforced by `test_wave1_gates.py`).
   - `cmd_publish()` MUST pre-check frozen status (`status in ("sealed", "voided")` with existing `view.html`, returning `rc=3`) **before** invoking `ingest_downloads_patches(...)`, and MUST NOT invoke `ingest_downloads_patches(...)` while holding `bundle_lock`.
   - `rebuild_global_shelf()` must never recompile or mutate sealed/voided `view.html`.
5. **Single-Leader SSE, Eviction Semantics & Non-Blocking Signal Shutdown**:
   - Server enforces `MAX_SSE_CLIENTS = 2` ring eviction; clients coordinate one active SSE per origin via `navigator.locks` + `BroadcastChannel("ar-live-bus")`.
   - `idle-shutdown` marks the origin/token dormant in `localStorage["ar-sse-dormant-origin"]` and broadcasts dormancy (0 zombie reconnects over 10s, Gate W2-2).
   - `evicted` MUST ONLY close its own `EventSource` and release its Web Lock — **never** write `ar-sse-dormant-origin` or broadcast global dormancy across `view.js`, `shelf.js`, or `md_editor.js` (enforced by `test_wave2_gates.py`).
   - `_shutdown_handler` for `SIGTERM`/`SIGINT` MUST NOT acquire `server.sse_lock` synchronously on the main thread; `stop_event.set()`, `server.close_all_sse("idle-shutdown")`, and `server.shutdown()` run in a single-shot background thread.
6. **Trilingual UI Parity (`en` / `zh-Hant` / `zh-Hans`) & Design System (`DESIGN.md`)**:
   - `EN_STRINGS`, `ZH_HANT_STRINGS`, and `ZH_HANS_STRINGS` in `src/agents_reports/i18n.py` must maintain **100% key parity** (`test_trilingual_i18n_key_parity_and_normalize`), keeping action keys (`resolve`) distinct from state labels (`resolved`).
   - `setLocale()` across `view.js`, `shelf.js`, and `md_editor.js` must be idempotent (zero duplicate DOM listeners on repeated switches, updating dynamic regions including `renderMultiSessionSidebar`, `renderRecentList`, and open lightbox state).
   - Follow `DESIGN.md`: `light-dark()` tokens in `shared.css` (no hardcoded hex outside `:root`), plain ASCII shortcut labels (`Cmd+K`, `Cmd+S`, `Esc`), and strict `Sealed` / `Voided` shelf isolation.
7. **OSS Clean-Room Hygiene & Cross-Platform Portability**:
   - Keep all source, tests, comments, and docs 100% brand-neutral and portable across macOS and Linux (Python `>= 3.10`).
   - Zero local home paths, `.local` emails, secrets, or oversized binaries (`> 500 KB`); tracked files must stay within `ALLOWED_TOP_DIRS`, `ALLOWED_ROOT_FILES`, and `ALLOWED_EXTS` in `scripts/oss_gate.py`.

---

## 3. Strict No-Touch Zones (Human Maintainer Only)

Do **not** modify these areas in autonomous Stitch Loop PRs (open an analysis note or issue comment instead):

1. **Release & CI Governance Files**: `scripts/audit_oss_hygiene.py`, `scripts/oss_gate.py`, `.github/workflows/ci.yml`, `.github/workflows/pages.yml`, `LICENSE`, `SECURITY.md`.
2. **Version & Release Metadata**: `pyproject.toml` (`version`), `src/agents_reports/__init__.py` (`__version__`), `uv.lock`, and release headings in `CHANGELOG.md` (package version remains locked at `0.3.0` until maintainer cuts the next release).
3. **Core Security Boundaries** (do not weaken or bypass):
   - `bridge.py`: `_host_allowed`, `_allowed_origin`, `_is_trusted_token_target`, `validate_md_path`, `validate_md_asset_path`, `BLOCKED_SEGMENTS`, `SVG_SANDBOX_CSP`, `build_html_csp`, `HookDispatcher` (`shell=False`).
   - `compiler.py` / `markdown_engine.py`: `nh3.clean` allowlist, `safe_json_for_script`, `validate_bundle_id`, `_build_standalone_csp`, `_REDACT_HOME_RE`.
4. **Public Hook Protocol Compatibility**: Do not make breaking changes to `BridgeHooks` method signatures in `src/agents_reports/hooks.py`.

---

## 4. Mandatory Verification Commands

Every PR must pass all checks locally before being marked ready for review:

```bash
python3 scripts/audit_oss_hygiene.py
python3 scripts/oss_gate.py --skip-gitleaks
uv run --extra dev pytest -v
```

When Chromium / Playwright is available in the environment, also run the full browser E2E suite:

```bash
uv run --extra dev --with playwright pytest -v
```

---

## 5. Shipped Baseline & Active Monitoring Priorities

### Already Shipped on `main` (Do Not Re-Propose)

- **`v0.3.0` Release Baseline (`1088378..65d0c15`, tagged `v0.3.0`)**:
  - **Stage 1 (`1088378`) — Security, CAS Concurrency & PBT**: confined Markdown image resolution (ignoring fenced/inline code), cryptographic template nonces, 13-vector `--standalone --redact` hardening + 7-pattern post-export verifier, `expected_rev`/`base_v`/freeze `409 Conflict` CAS on `/api/report/submit`, cross-process POSIX lock + `expected_sha256`/`expected_mtime_ns` CAS on `/api/save`, strict `rescued_by_quote` (`len >= 16` + unique), `>4096` path `403` guard, 0.25s SSE EOF detection, 3 `file://` XSS sink fixes, and Hypothesis PBT suite (`tests/test_pbt_invariants.py`).
  - **Stage 2 (`ffc0474`) — Subtraction & 100x Scale Performance**: extracted zero-`fetch(` `ar_shell.js`, Pass-1a `norm_hash` short-circuit (`~75x`), hoisted Pass-2 trigrams + $O(E \log U)$ Fenwick `_lcs_pairs`, precomputed `BAKED.diffs` + `vcache` + `-85%` slimmer `view.html`, linear-time cached `build_html_csp()` (`~48x`), header-only shelf scanner (`~4.7x`), `content-visibility: auto`, and single-pass cached text-index mark injection.
  - **Stage 3 (`b1c2a9b`, `4092a42`, `79248a9`, `65d0c15`) — Review Loop UX, CLI DI & Python 3.10 Compat**: `compute_fine_hunks()` line + CJK/Latin/table token inline diff, `Still to Judge` Verify-in-Place drawers + atomic `Verify & Resolve`, `<1520px` auto-collapse TOC, `Comments`/`Decisions` rail tabs, topbar `.topbar-right` lang/theme toggles, native `CSS.highlights` overlap marks (0 orphans), mobile bottom selection dock, full keyboard triage (`J/K/N/P/R/F/1..9/?/Esc/Cmd+Enter`), `cli.main(..., hooks=..., paths_factory=...)` DI, `publish --open`, `status --json`, right-rail `overflow-wrap: anywhere` fix, Python 3.10 `pytest.approx`/`fromisoformat` compat, and PEP 639 SPDX license metadata (58/58 tests passing across Python 3.10/3.12 Linux + macOS).
- **`v0.2.0` Release Baseline (`1761ebb..f668d8e`)**:
  - Wave 1 (`1761ebb`): SHA-256 script CSP (zero `'unsafe-inline'`), hardened `safe_json_for_script()`, dual-layer `.bundle.lock` / `.catalog.lock`, incremental `update_catalog_entry()`, shared shelf-root `_vendor/mermaid.min.js`, frozen `sealed`/`voided` guard, `BridgeHooks` protocol, and `zh-Hant` i18n.
  - Wave 2 (`915029e`): Two-Pass Block IR diff (`diff_engine.py`), `Still to Judge` checklist, `NEW vN` shelf badge, W3C `TextQuoteSelector` highlights + `Detached Highlights`, single-leader SSE (`MAX_SSE_CLIENTS = 2`, `navigator.locks` + `BroadcastChannel`, `idle-shutdown`), idempotent `/api/report/submit` (`client_send_id` + detached `review_patch.md`), zero-exfiltration `cmd_export_standalone --redact`, `publish --strict`, `doctor --check-anchors`, and `scripts/oss_gate.py`.
  - Live Session Title Hook & Trilingual UI (`920937d`, `f1357db`, `efc9959`, `f668d8e`): `resolve_live_session_title` hook, full `en` / `zh-Hant` / `zh-Hans` live `#btn-lang-toggle` with `localStorage["ar-locale"]` cross-tab sync, trilingual READMEs, `CHANGELOG.md`, and CI `oss_gate.py`.
- **Post-`v0.2.0` P1 Hardening & i18n Closure (`f0665e3`, `014bdf6`)**:
  - **P1-1**: Frozen `sealed`/`voided` pre-check in `cmd_publish()` before `ingest_downloads_patches()` so frozen bundles never mutate `comments.json`/`meta.json` or consume `~/Downloads` patches.
  - **P1-2**: Same-thread reentrancy `RuntimeError` guards and `acquired` cleanup flags in `bundle_lock()` and `catalog_lock()`.
  - **P1-3**: `_handle_report_submit()` always passes server-recomputed `event["inspect_cmd"]` to `hooks.deliver_review(...)`, never client-supplied `short_cmd`.
  - **P1-4**: `_shutdown_handler` offloads `stop_event.set()`, `server.close_all_sse("idle-shutdown")`, and `server.shutdown()` to a single-shot background thread (eliminating main-thread `sse_lock` signal deadlock).
  - **P1-5**: SSE `evicted` handler in `view.js`, `shelf.js`, and `md_editor.js` closes only its own `EventSource` and releases its Web Lock without poisoning `localStorage["ar-sse-dormant-origin"]` or broadcasting dormancy.
  - **Trilingual i18n Fixes**: added distinct `"resolved"` state key across all 3 locales for `.comment-resolution`, split `renderMultiSessionSidebar()` with `multiSessionBound` listener dedup + open lightbox refresh in `view.js`, wired `renderRecentList()` into `md_editor.js` `setLocale()`, added `data-i18n="zoom_fit"` on `#btn-lightbox-zoom`, and added headless CI regression guards (`test_p1_1`..`test_p1_5`).

### Active Monitoring Targets (Candidate Focused PRs)

1. **Compiler, Lock Concurrency & Patch Ingestion Edge Cases** (`compiler.py`, `markdown_engine.py`, `cli.py`):
   - Monitor `ingest_downloads_patches()` handling of corrupt/truncated patches, rapid multi-patch chronological replay, cross-platform path normalization, and quarantine cleanup.
   - Monitor `update_catalog_entry()` cold-start/corrupted `catalog.js` recovery, `cmd_publish --strict` diagnostic accuracy, and `cmd_export_standalone --redact` residual path/metadata redaction.
2. **Bridge Reliability, SSE Handover, Idempotency & Conflict Handling** (`bridge.py`, `hooks.py`, `view.js`, `shelf.js`, `md_editor.js`):
   - Monitor `/api/report/submit` idempotency window (`client_send_id`), detached `review_patch.md` persistence under concurrent submits, and `delivery_status` transitions.
   - Monitor multi-tab SSE leader handover (`navigator.locks` + `BroadcastChannel`), graceful teardown on `pagehide` / `SIGTERM` / `idle-shutdown`, `/api/save` optimistic `expected_mtime_ns` `409` conflict recovery, and `/api/report/attachment` quota & orphan cleanup.
3. **Block IR Diff, `TextQuoteSelector` Anchoring & Mermaid Resilience** (`diff_engine.py`, `view.js`):
   - Monitor Two-Pass Block IR diff precision on CJK-heavy, table-heavy, and code-heavy documents (3-gram Jaccard thresholds, rescued quotes, zero false `gone` alerts).
   - Monitor 3-tier `TextQuoteSelector` re-anchoring across DOM mutations, `Detached Highlights` presentation, `Still to Judge` state persistence, and Mermaid theme-switch re-rendering / vendor-load failure fallback.
4. **Trilingual i18n Completeness, Accessibility & Responsive Polish** (`i18n.py`, `shared.css`, `view.js`, `shelf.js`, `md_editor.js`):
   - Monitor remaining dynamic toast/dialog/status copy for tri-locale parity (without renaming existing curated terms), keyboard shortcut ergonomics (`j/k/c/w/t/m/d/e/Cmd+K/Esc`), WCAG contrast across `light-dark()` tokens, and mobile (`<= 860px`) drawer/rail ergonomics.
5. **Headless Test & Regression Coverage** (`tests/`):
   - Expand unit/integration test coverage for `diff_engine.py` CJK/edge cases, `markdown_engine.py` malformed directive/fence resilience, `bridge.py` `409` save conflicts & `/api/md/promote` edge cases, and `cli.py` argument/exit-code contracts.

### Explicitly Rejected Patterns & Intentional Non-Changes (Do Not Propose)

1. Never introduce a JS build toolchain (Node/npm/Vite/Webpack/Rollup) or external CDN runtime dependencies (`view.html` and `index.html` must stay pure-Python compiled and offline-capable).
2. Never add `'unsafe-inline'` back to `script-src` CSP, move `nh3.clean()` after slot restoration, or inline raw user `<svg>`.
3. Never add `fetch(` to `shelf.js` or `ar_shell.js`, or break zero-fetch `file://` shelf loading.
4. Never bind `agents-reports serve` to wildcard interfaces (`0.0.0.0` / `::`) or reflect `Origin: null`.
5. Never move `ingest_downloads_patches()` inside `bundle_lock(bdir)` or weaken same-thread lock reentrancy guards.
6. Never mark `localStorage["ar-sse-dormant-origin"]` or broadcast global dormancy on SSE `evicted`.
7. Never bump package version (`pyproject.toml`, `__init__.py`, `CHANGELOG.md`) or modify `scripts/oss_gate.py` / `scripts/audit_oss_hygiene.py` autonomously.
