# Changelog

All notable changes to `agents-reports` are documented in this file.

## [0.2.0] - 2027-01-01

### Added
- **Trilingual UI (`en` / `zh-Hant` / `zh-Hans`)**: complete key-aligned dictionaries in `i18n.py`, live `#btn-lang-toggle` switcher across shelf, report view, and `/md` editor with `localStorage["ar-locale"]` persistence and cross-tab sync, plus `README.zh-CN.md`.
- **Two-Pass Block IR Diff & Cross-Version Review**: `diff_engine.py` (Pass 1 exact `decision_id`/`block_id`/`norm_hash` + Pass 2 3-gram Jaccard `>= 0.50` order-preserving LCS), arbitrary `vA -> vB` picker, top `Still to Judge` checklist, and shelf `NEW vN` unopened version badge.
- **W3C `TextQuoteSelector` Marks**: prefix/suffix anchored highlights with 3-tier fallback and a `Detached Highlights` banner so highlights never vanish silently across versions.
- **Deadlock-Proof Single-Leader SSE**: `GET /api/events` with `MAX_SSE_CLIENTS=2` ring eviction, `idle-shutdown` broadcast, and client `navigator.locks` + `BroadcastChannel` leader election (zero HTTP/1.1 6-connection deadlocks and zero zombie reconnects after idle shutdown).
- **Idempotent Submit & Detached Outbox**: `client_send_id` 64-entry deduplication window, structured `delivery_status` (`delivered_live | dispatched_async | detached_pending`), and automatic `v<latest>/review_patch.md` fallback generation.
- **Zero-Exfiltration Standalone Export**: `agents-reports export <bundle_id> --standalone [--redact]` emitting a single HTML file with inline data-URI images, per-file SHA-256 `<meta>` CSP (`connect-src 'none'`), allowlist redaction, and hard local-path leak verification.
- **Deterministic `publish --strict` & `doctor --check-anchors`**: image existence/magic-byte/duplicate SHA-256 checks, `viz-ab` structure validation, sealing guard for unresolved decisions/open comments, and dry-run anchor diagnostics.
- **Concurrency Locks & Shared Mermaid Vendor**: strict non-nested `.bundle.lock` -> `.catalog.lock` POSIX locks, incremental `<5ms` `update_catalog_entry()`, and shared shelf-root `_vendor/mermaid.min.js` loaded only when `has_mermaid` is true.
- **Pluggable `BridgeHooks` Protocol & `oss_gate.py`**: clean extension hooks (including `resolve_live_session_title`) and fail-closed `--pre-push` OSS hygiene gate with tracked-file allowlist, residual pattern guard, and Markdown link checker.

### Security
- Eliminated `'unsafe-inline'` from HTTP `script-src` CSP via dynamic per-response SHA-256 script hashing (`build_html_csp()`).
- Upgraded `safe_json_for_script()` to escape `<`, `>`, `&`, `\u2028`, `\u2029` inside `<script type="application/json">` data blocks and hardened `SVG_SANDBOX_CSP`.
- Added `sealed` / `voided` recompile freeze guard (`--force-recompile-sealed` override).
- Pinned `linkify-it-py>=2.0,<3.0` for `markdown-it-py` compatibility.
