# Agents Reports

**Local-first versioned review workbench and Markdown viewer for AI coding agents.**

[![CI](https://github.com/Jamie-z-Jianmin/agents-reports/actions/workflows/ci.yml/badge.svg)](https://github.com/Jamie-z-Jianmin/agents-reports/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[Live Interactive Demo](https://jamie-z-jianmin.github.io/agents-reports/) · [繁體中文](README.zh-TW.md) · [简体中文](README.zh-CN.md) · [Design Spec](DESIGN.md) · [Security Model](SECURITY.md) · [Changelog](CHANGELOG.md) · [Discussions](https://github.com/Jamie-z-Jianmin/agents-reports/discussions)

---

## Why Agents Reports?

AI coding agents write long architecture proposals, system audits, and visual UI plans in Markdown. Reviewing those artifacts inside a terminal scrollback breaks down quickly: you lose version history, cannot pin feedback to exact paragraphs or screenshots, and end up re-explaining decisions in prose.

`agents-reports` compiles plain `report.md` files into a clean, self-contained HTML review workbench with:

- **Immutable version history (`v1`, `v2`, `v3`, ...) with Two-Pass Block IR Diff & Verify-in-Place**: compare any `vA -> vB` with line- and CJK/Latin token-level inline `<del>`/`<ins>` hunks, expand `Still to Judge` rows in place with one-click atomic `Verify & Resolve`, highlight unread `NEW vN` updates on the shelf, and freeze `sealed`/`voided` snapshots against accidental recompile.
- **Structured decision cards (`:::decision`) & inline visuals (`viz-bars`, `viz-flow`, `viz-compare`, `viz-ab`)**: lock architectural choices right alongside the full specification, with `publish --strict` structural & image validation.
- **Pin-point review, W3C `TextQuoteSelector`, native CSS Highlights & keyboard loop**: highlight text with prefix/suffix anchoring (plus `CSS.highlights` zero-orphan overlap rendering and mobile bottom dock), navigate and triage entirely by keyboard (`J`/`K`, `N`/`P`, `R`, `F`, `1`..`9`, `?`, `Cmd+Enter`), and annotate images with pins, boxes, or freehand pen strokes in a built-in lightbox.
- **Trilingual UI (`EN` / `繁` / `简`)**: switch between English, Traditional Chinese (`zh-Hant`), and Simplified Chinese (`zh-Hans`) live without reloading, synced across tabs via `localStorage`, or set defaults via `--locale`.
- **Standalone zero-exfiltration export**: bundle any report into a single self-contained HTML file (`agents-reports export <bundle> --standalone --redact`) with inline images, strict SHA-256 `<meta>` CSP (`connect-src 'none'`), and fail-closed post-export local-path leak verification.
- **Two operating modes**:
  1. **Zero-daemon static HTML (`file://` or GitHub Pages)**: open compiled `index.html` (zero `fetch(`) and `view.html` anywhere offline; export patches as deterministic JSON.
  2. **Hardened `127.0.0.1` loopback bridge (`agents-reports serve`)**: single-leader SSE (`navigator.locks` + `BroadcastChannel`, zero HTTP/1.1 connection exhaustion), optimistic `409 Conflict` CAS concurrency (`expected_rev` / `expected_sha256`), idempotent `client_send_id` submit with durable `review_patch.md` detached outbox, screenshot attachments (`Cmd+V`, drag-and-drop, file picker, or macOS capture), `--on-submit` hooks (`shell=False`, JSON on `stdin`), `agents-reports status --json`, and `/md` live Markdown editing.
- **Cross-platform by default**: runs on macOS and Linux (Python `>= 3.10`) using `markdown-it-py`, `Pygments`, and `nh3` strict allowlist HTML sanitization with per-response SHA-256 `script-src` CSP (zero `'unsafe-inline'` for scripts).

---

## Quickstart

### Run with `uvx` (zero install)

```bash
# 1. Scaffold a new report bundle
uvx agents-reports init my-project api-migration --title "API Gateway Migration RFC"

# 2. Edit ./reports/my-project/<date>_api-migration/v1/report.md, then publish & open
uvx agents-reports publish ./reports/my-project/*/v1/report.md --strict --open

# 3. Inspect active review queues across all bundles in JSON
uvx agents-reports status --reports-dir ./reports --json

# 4. Serve locally with live persistence & standalone /md editing
uvx agents-reports serve --reports-dir ./reports --open

# 5. Export a single-file redacted snapshot for external sharing
uvx agents-reports export my-project/<date>_api-migration --standalone --redact
```

### Or install with `pip` / `uv`

```bash
pip install agents-reports
# Optional: enable WebP thumbnail encoding via Pillow
pip install "agents-reports[thumbnails]"
```

Optional local Mermaid diagram bundle (cached in `~/.cache/agents-reports/mermaid.min.js` with SHA-256 verification; never bundled into Git):

```bash
agents-reports fetch-mermaid
```

---

## Architecture

```text
  report.md (Single SSOT)
       │
       ▼  agents-reports publish
  markdown-it-py (AST headings + Pygments + GitHub Alerts)
       │
       ▼  nh3.clean(...) strict allowlist sanitization
  Trusted slot restoration (viz-*, :::details, Mermaid)
       │
       ▼
  ┌──────────────────────────┐      ┌────────────────────────────────────┐
  │ Static Artifacts (disk)  │      │ Optional Local Bridge (127.0.0.1)  │
  │ - index.html + catalog.js│─────▶│ - Same-origin X-AR-Token injection │
  │ - <bundle>/view.html     │      │ - Direct comments.json persistence │
  │ - <bundle>/meta.json     │      │ - Screenshot uploads & /md editor  │
  └──────────────────────────┘      │ - --on-submit hook (shell=False)   │
                                    └────────────────────────────────────┘
```

---

## Agent Integration Snippets

Drop this snippet into your agent's instructions (`AGENTS.md` or system prompt):

### Any AI Coding Agent (Terminal or IDE)

```markdown
When delivering a deep technical RFC, architecture proposal, or system audit:
1. Initialize or update a versioned bundle under `./reports`:
   `agents-reports init <project> <slug> --title "<Title>"`
2. Write the full report in `vN/report.md` using `schema: agents-reports/v1`,
   `:::decision{...}` blocks for sign-off items, and `viz-bars`/`viz-flow`/`viz-compare` where helpful.
3. Compile the workbench:
   `agents-reports publish <path/to/vN/report.md> --agent <your-agent-name>`
4. When the reviewer submits feedback, read open items and locked decisions via:
   `agents-reports inspect <project>/<date>_<slug> --ingest-downloads`
```

### Automatic Submit Hooks (`--on-submit`)

Wire `agents-reports serve` to any local script or notifier. The command is parsed once via `shlex.split` and always executed with `shell=False`. A structured JSON event is piped over `stdin`:

```bash
agents-reports serve \
  --reports-dir ./reports \
  --allow-dir ./docs \
  --on-submit "python3 ./scripts/notify_agent.py"
```

Example `stdin` event payload:

```json
{
  "event": "report.submitted",
  "bundle_id": "rfc/2026-12-29_local-first-review-protocol",
  "version": 2,
  "status": "reviewing",
  "open_comments": [
    {
      "short_id": "#1",
      "uid": "20261229T000000Z-reviewer-a1b2",
      "block_id": "blk-architecture",
      "assignee": "agent",
      "note": "Clarify retry backoff under disk contention."
    }
  ],
  "decisions": {
    "dec-transport": "loopback_first"
  },
  "attachments_count": 0,
  "comments_path": "/abs/path/to/comments.json",
  "inspect_cmd": "agents-reports inspect rfc/2026-12-29_local-first-review-protocol"
}
```

---

## Security & Platform Notes

- **Strict XSS defense**: all compiled Markdown passes through `nh3.clean(...)` before trusted `viz-*` or `:::details` slots are restored. `<script>`, `<svg>`, event handlers, and `javascript:` URIs are stripped.
- **Loopback-only bridge**: `agents-reports serve` binds strictly to `127.0.0.1` (foreground by default; `--daemon` opt-in), validates `Host` on every endpoint, rejects `Origin: null` and foreign origins, sets `X-Frame-Options: DENY` and strict CSP headers, sandboxes `.svg` downloads, and restricts `/md` access to explicitly allowlisted directories (`--reports-dir` + `--allow-dir`).
- **macOS & Linux**: runs identically on macOS and Linux. Interactive screen capture (`Capture` button via `/usr/sbin/screencapture`) is advertised and enabled only on macOS; Linux hides the capture button cleanly while keeping clipboard paste (`Ctrl+V`), drag-and-drop, and file-picker screenshot attachments.

See [SECURITY.md](SECURITY.md) for the complete threat model and hardening checklist.

---

## Development

```bash
git clone https://github.com/Jamie-z-Jianmin/agents-reports.git
cd agents-reports
uv run --with-editable '.[dev]' pytest -v
python3 scripts/audit_oss_hygiene.py
python3 scripts/oss_gate.py --skip-gitleaks
# Before pushing publicly (requires local ~/.config/agents-reports/private_denylist.txt):
python3 scripts/oss_gate.py --pre-push
```

Build the static demo showcase locally:

```bash
uv run --with-editable '.[dev]' python3 -c "
from pathlib import Path
import subprocess
for md in sorted(Path('examples').glob('*/*/v*/report.md')):
    subprocess.run(['agents-reports', 'publish', str(md), '--reports-dir', 'examples', '--demo', '--no-ingest'], check=True)
"
```

---

## License

MIT License. Copyright (c) 2026 Jamie-z-Jianmin.
