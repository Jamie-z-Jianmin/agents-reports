---
schema: agents-reports/v1
title: "Local-First Agent Review Protocol (RFC-01)"
status: reviewing
base_v: null
tldr:
  - "Compile plain Markdown drafts into versioned, self-contained HTML review bundles with deterministic JSON patch round-trips."
  - "Keep zero mandatory background daemons: offline static bundles work over file:// and progressively enhance when connected to a 127.0.0.1 bridge."
metrics:
  - { label: "Version", value: "v1", sub: "Initial RFC draft", tone: "ok" }
  - { label: "Offline Ready", value: "100%", sub: "Zero network deps", tone: "ok" }
  - { label: "Sanitizer", value: "nh3", sub: "Strict allowlist", tone: "ok" }
  - { label: "Bridge Bind", value: "127.0.0.1", sub: "Loopback only", tone: "ok" }
---

```viz-flow title="End-to-End Review Lifecycle"
[report.md] Single SSOT -> [agents-reports publish] Compile + Sanitize -> [view.html] Review & Annotate -> [agents-reports inspect] Apply Feedback
```

:::decision{id="dec-transport" title="Default Feedback Persistence Transport" options="loopback_first:Loopback Bridge with Static Fallback (Recommended)|static_only:Static Patch Export Only" default="loopback_first" ref="blk-transport"}
Choose how browser review comments persist back to the repository workspace:

1. **Loopback Bridge with Static Fallback**: when `agents-reports serve` is active, submissions write atomically to `comments.json` and trigger optional `--on-submit` hooks; when offline, export falls back cleanly to JSON patch download.
2. **Static Patch Export Only**: requires manual file export on every review turn, avoiding any local HTTP listener.
:::

## 1. Motivation & Constraints {#blk-motivation}

Terminal chat transcripts excel at short code edits, but long-form technical specifications, migration RFCs, and security audits suffer from three structural bottlenecks when reviewed inline in a shell:

- **Loss of spatial anchors**: reviewers cannot attach comments to exact headings, selected quotes, or pixel coordinates on architecture diagrams.
- **Overwritten draft history**: editing a single Markdown file in place makes it difficult to verify whether prior feedback from `v1` was addressed in `v2`.
- **Fragile handoff payloads**: asking reviewers to summarize multiple decisions back into free-form prompts leads to dropped requirements.

Agents Reports solves all three constraints by treating `vN/report.md` as an immutable single source of truth and compiling each bundle into an interactive reading workbench.

## 2. Transport & Patch Model {#blk-transport}

Review state uses an event-sourced JSON schema (`agents-reports/comments/v1`). Every comment receives an immutable `uid`, and every state transition (`waiting`, `resolved`) carries a unique `event_uid`.

```python
from agents_reports.compiler import merge_comments_patch

merged, added_events = merge_comments_patch(existing_comments, incoming_patch)
```

Because merges deduplicate strictly by `uid` and `event_uid`, replaying duplicate browser downloads or concurrent submissions is completely idempotent.

## 3. Security Boundaries {#blk-security}

All untrusted Markdown is compiled through `markdown-it-py` and sanitized with `nh3.clean(...)` before restoring compiler-generated visualization panels. Any raw `<script>`, inline `<svg>`, event handler attribute, or `javascript:` URI is removed at build time.
