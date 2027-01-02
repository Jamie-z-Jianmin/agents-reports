# Changelog

All notable changes to `agents-reports` are documented in this file.

## [0.3.0] - 2027-01-02

### Added
- **Fine-Grained Inline Diff & Verify-in-Place**: `diff_engine.py` adds `compute_fine_hunks()` line- and CJK/Latin/table token-level inline `<del>`/`<ins>` hunks (removing the 600-character diff truncation). Each `Still to Judge` item now expands an inline diff drawer with one-click atomic `Verify & Resolve` and `Follow-up` actions.
- **Adaptive Review Rail & Native Highlight API**: automatically collapses the left TOC below `1520px` when the review rail opens so prose stays wide; splits the rail into `Comments (N)` and `Decisions (M)` tabs; moves language and theme toggles to `.topbar-right`; renders overlapping or nested `TextQuoteSelector` marks via native `CSS.highlights` (`::highlight(ar-overlap-marks)`) with zero orphan loss; adds a mobile bottom selection dock (`.sel-popover.is-docked`).
- **Full Keyboard Review Loop**: `j`/`k` block and diff stepping, `n`/`p` open-comment stepping, `r` atomic resolve, `f` follow-up, `1`..`9` decision pick, `?` shortcuts dialog, two-stage `Escape`, and `Cmd+Enter` submit (retaining `Cmd+Shift+C` compatibility).
- **CLI Dependency Injection & Fleet Status**: `cli.main(argv, *, hooks=..., paths_factory=...)` enables zero-drift downstream adapters, `publish --open` opens the published report directly, and `agents-reports status --json [--project ...] [--status ...]` reports cross-bundle review counts.
- **Shared Zero-`fetch(` Shell (`ar_shell.js`)**: unified i18n, theme, Mermaid deduplication, and Single-Leader SSE (`evicted` + `isUnloading` guards) shared across `index.html`, `view.html`, and `/md`, enforced zero-`fetch(` by `scripts/oss_gate.py`.
- **Property-Based Testing Suite**: added Hypothesis PBT coverage (`tests/test_pbt_invariants.py`) for sanitizer XSS invariance, standalone redaction zero-leak guarantees, `TextQuoteSelector` ambiguity safety, and stateful concurrent submit/save CAS invariants.

### Performance
- **100x Scale Engine Optimizations**: Pass-1a `norm_hash` short-circuit (`~75x` faster on large unchanged docs), hoisted Pass-2 trigram + length-ratio pruning, $O(E \log U)$ Fenwick-tree `_lcs_pairs`, precomputed `BAKED.diffs` with disk version compile cache (`vcache`), `-85%` slimmer `view.html` payloads, linear-time cached `build_html_csp()` (`~48x` warm), header-only shelf frontmatter scanning (`~4.7x` at 500 bundles), `content-visibility: auto` on shelf cards/rows, and single-pass cached text-index mark injection.

### Security & Concurrency
- **Optimistic Concurrency (`409 Conflict` CAS)**: added `expected_rev` + stale `base_v` + `sealed`/`voided` freeze enforcement on `/api/report/submit`, server-side monotonic `short_id` + `deleted_mark_uids` tombstones in `merge_comments_patch()`, and cross-process POSIX file locking + `expected_sha256`/`expected_mtime_ns` CAS on `/api/save`.
- **Image Sandbox, Redaction & XSS Hardening**: confined Markdown image resolution strictly inside version assets (ignoring fenced/inline code and blocking sensitive segments), randomized template injection placeholders with `secrets.token_hex(12)`, closed 3 `file://` DOM XSS sinks, hardened `--standalone --redact` across 13 leak vectors with a 7-regex post-export verifier, required `len >= 16` + unique match for `rescued_by_quote`, guarded `>4096`-byte paths with clean `403`, and added 0.25s `select`/`MSG_PEEK` SSE EOF detection to eliminate 15s zombie client slots.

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
