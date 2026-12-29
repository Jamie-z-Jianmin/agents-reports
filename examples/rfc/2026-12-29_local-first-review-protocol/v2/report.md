---
schema: agents-reports/v1
title: "Local-First Agent Review Protocol (RFC-01)"
status: reviewing
base_v: 1
tldr:
  - "Compile plain Markdown drafts into versioned, self-contained HTML review bundles with deterministic, idempotent JSON patch round-trips."
  - "Hardened 127.0.0.1 loopback bridge adds direct comments.json persistence, shell=False --on-submit hooks, and allowlisted /md editing without exposing the host filesystem."
metrics:
  - { label: "Version", value: "v2", sub: "Hardened spec", tone: "ok" }
  - { label: "Compile Time", value: "42 ms", sub: "Pure Python AST", tone: "ok" }
  - { label: "Sanitizer", value: "nh3", sub: "Strict allowlist", tone: "ok" }
  - { label: "Hook Exec", value: "shell=False", sub: "JSON over stdin", tone: "ok" }
---

```viz-bars title="Bundle Payload Size Comparison"
Inline Uncompressed Bundle | 5.40 MB | 100% | danger
Deduplicated Asset Pool (v1) | 0.38 MB | 12% | ok
Static Text-Only Report (v2) | 0.08 MB | 4% | ok
```

```viz-compare title="Markdown Compiler Engine Trade-Offs"
### markdown-it-py + nh3 [Recommended]
+ Identical output on macOS and Linux CI
+ AST heading renderer eliminates regex swallow bugs
+ Built-in strict allowlist XSS sanitization
---
### OS-Specific CLI Wrapper
- Platform lock-in breaks Linux containers
- Requires fragile regex post-processing for headings
```

:::decision{id="dec-transport" title="Default Feedback Persistence Transport" options="loopback_first:Loopback Bridge with Static Fallback (Recommended)|static_only:Static Patch Export Only" default="loopback_first" ref="blk-transport"}
Choose how browser review comments persist back to the repository workspace:

1. **Loopback Bridge with Static Fallback**:
   - Writes atomically to `comments.json` when `agents-reports serve` is running.
   - Dispatches structured JSON events over `stdin` to `--on-submit` hooks with `shell=False`.
   - Falls back to offline patch export or Demo Mode modal preview when no bridge is running.
2. **Static Patch Export Only**: avoids any local listener at the cost of manual patch downloads.
:::

:::decision{id="dec-allowlist" title="Standalone /md Filesystem Boundary" options="explicit_allowlist:Explicit --reports-dir + --allow-dir Only (Recommended)|home_wide:Implicit Home Directory Access" default="explicit_allowlist" ref="blk-security"}
Confirm the default directory allowlist enforced by the local `/md` viewer and in-place editor.
:::

## 1. Motivation & Constraints {#blk-motivation}

Terminal chat transcripts excel at short code edits, but long-form technical specifications, migration RFCs, and security audits suffer from three structural bottlenecks when reviewed inline in a shell:

- **Loss of spatial anchors**: reviewers cannot attach comments to exact headings, selected quotes, or pixel coordinates on architecture diagrams.
- **Overwritten draft history**: editing a single Markdown file in place makes it difficult to verify whether prior feedback from `v1` was addressed in `v2`.
- **Fragile handoff payloads**: asking reviewers to summarize multiple decisions back into free-form prompts leads to dropped requirements.

> [!IMPORTANT]
> Every version directory (`v1/`, `v2/`, ...) is treated as immutable after publication. Reviewers can switch between `Latest`, `Prev`, and `Diff` directly in the top bar without leaving the reading canvas.

## 2. Transport & Hook Protocol {#blk-transport}

Review state uses an event-sourced JSON schema (`agents-reports/comments/v1`). Every comment receives an immutable `uid`, and every state transition (`waiting`, `resolved`) carries a unique `event_uid`.

```python
from agents_reports.hooks import HookDispatcher, build_submit_event

dispatcher = HookDispatcher("python3 ./scripts/notify_agent.py")
event = build_submit_event(
    bundle_id="rfc/2026-12-29_local-first-review-protocol",
    version=2,
    status="reviewing",
    comments_obj=comments,
    comments_path=comments_path,
)
result = dispatcher.dispatch_sync(event)
```

When `--on-submit` is configured, the bridge parses the command once at startup using `shlex.split` and always spawns it with `shell=False`. Untrusted request fields are never interpolated into shell strings, and `inspect_cmd` is recomputed strictly server-side from the validated `bundle_id`.

## 3. Security Hardening Matrix {#blk-security}

| Threat Vector | Control Enforced | Verification Gate |
| --- | --- | --- |
| Markdown XSS (`<script>`, `<svg>`, `onerror`) | `nh3.clean(...)` allowlist before slot restore | `test_compiler.py` |
| DNS Rebinding | Global `_host_allowed()` on all HTTP verbs | `test_bridge_security.py` |
| Cross-Origin Abuse (`Origin: null`) | Strict exact loopback origin check, 403 on null | `test_bridge_security.py` |
| Inline SVG Script Execution | `CSP: sandbox; default-src 'none'` + attachment header | `test_bridge_security.py` |
| Hook Shell Injection | `shlex.split` + `shell=False` + JSON on `stdin` | `test_hooks.py` |

:::details{title="Evidence: Loopback Header Invariants"}
Every HTML response returned by `agents-reports serve` enforces:
```http
X-Frame-Options: DENY
X-Content-Type-Options: nosniff
Referrer-Policy: no-referrer
Content-Security-Policy: default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'
```
:::
