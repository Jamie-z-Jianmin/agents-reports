# Security Policy

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 0.3.x   | Yes       |
| 0.2.x   | Security fixes only |
| 0.1.x   | No        |

## Threat Model & Built-In Safeguards

`agents-reports` is designed for local developer workflows where untrusted or LLM-generated Markdown may be rendered in a browser alongside an optional loopback bridge (`agents-reports serve`).

### 1. Markdown & HTML Sanitization
- Compiled Markdown HTML is sanitized via `nh3.clean(...)` using an explicit tag and attribute allowlist **before** trusted compiler slots (`viz-*`, `:::details`, Mermaid containers) are restored.
- `<script>`, `<svg>`, `<iframe>`, `<object>`, `<embed>`, inline event handlers (`on*`), and `javascript:` / `vbscript:` URIs are stripped.
- User-referenced `.svg` images in reports are rendered only as `<img src="data:image/svg+xml;base64,...">` (never inline scriptable `<svg>`), and `.svg` files served over the bridge always carry `Content-Security-Policy: sandbox; default-src 'none'` and `Content-Disposition: attachment`.

### 2. Loopback Bridge Hardening (`agents-reports serve`)
- **Loopback only**: binds strictly to `127.0.0.1` (or `localhost` / `::1`), refusing wildcard interfaces.
- **DNS rebinding defense**: every HTTP verb (`GET`, `POST`, `DELETE`, `OPTIONS`) validates the `Host` header before routing.
- **Strict Origin policy**: only exact `http://127.0.0.1:<port>` and `http://localhost:<port>` origins are accepted. `Origin: null` is never reflected and returns `403`.
- **Anti-clickjacking & CSP**: all HTML responses include `X-Frame-Options: DENY` and `Content-Security-Policy` with `frame-ancestors 'none'; object-src 'none'; base-uri 'none'`.
- **Scoped token injection**: `X-AR-Token` is injected in memory only on root `index.html`, validated `<project>/<bundle>/view.html`, and server-rendered `/md` pages, and is never written to disk or injected into arbitrary `.html` files. Compiler template placeholders use per-compile cryptographic nonces (`secrets.token_hex(12)`).
- **Optimistic concurrency & freeze guards**: `/api/report/submit` enforces `expected_rev` CAS (`409 Conflict`), stale `base_v` protection, and `sealed`/`voided` write freeze; `/api/save` enforces cross-process POSIX file locks plus `expected_sha256`/`expected_mtime_ns` CAS.
- **Workspace allowlist & image confinement**: `/md`, `/api/doc`, and `/api/save` are confined to `--reports-dir` plus directories explicitly passed via `--allow-dir`, rejecting overlong (`>4096`) or symlink-escaping paths cleanly (`403`). Sensitive directories (`.ssh`, `.gnupg`, `.aws`, `.git`) are always blocked. Markdown image embedding and `/api/md/asset` are strictly confined inside `doc_path.parent` (ignoring fenced/inline code references).
- **Standalone redaction verification**: `--standalone --redact` strips sensitive metadata, paths, and identifiers across HTML and embedded JSON, then executes a 7-pattern post-export fail-closed leak verifier before writing output.
- **Attachment & capture limits**: magic-byte PNG/JPEG/WebP checks, 6 MB size cap, 20 attachments per bundle quota, orphan cleanup via `DELETE /api/report/attachment`, `0700` temporary capture directories, and a single-flight capture lock (`409 Conflict` if busy).

### 3. Safe Submit Hooks (`--on-submit`)
- Hook commands are parsed once at server startup with `shlex.split(...)` and executed strictly with `shell=False`.
- Event data is delivered as JSON over `stdin` plus allowlisted environment variables (`AR_BUNDLE_ID`, `AR_STATUS`, `AR_COMMENTS_PATH`).
- Untrusted strings from HTTP requests or Markdown are never interpolated into command lines, and `inspect_cmd` is always recomputed server-side from the validated `bundle_id`.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories on this repository rather than opening a public issue. Include reproduction steps and the affected version so we can verify and patch promptly.
