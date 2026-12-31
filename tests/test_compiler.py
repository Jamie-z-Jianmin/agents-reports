"""Comprehensive tests for markdown_engine and compiler."""
from __future__ import annotations

import json
import re
import struct
from pathlib import Path
from unittest import mock

from PIL import Image

from agents_reports import compiler
from agents_reports.cli import main as cli_main
from agents_reports.markdown_engine import compile_markdown


def _extract_baked_state(view_html: str) -> dict:
    m = re.search(r'<script\s+type="application/json"\s+id="ar-baked-state">([\s\S]*?)</script>', view_html)
    assert m is not None, "Missing ar-baked-state JSON script"
    return json.loads(m.group(1))


def _extract_asset_pool(view_html: str) -> dict:
    m = re.search(r'<script\s+type="application/json"\s+id="ar-asset-pool">([\s\S]*?)</script>', view_html)
    assert m is not None, "Missing ar-asset-pool JSON script"
    return json.loads(m.group(1))


def test_ast_headings_no_h3_h2_h3_swallow_and_code_fence_safe() -> None:
    md = (
        "### Intro Subheading\n\n"
        "Paragraph before main heading.\n\n"
        "## Primary Section {#blk-main}\n\n"
        "```markdown\n"
        "## Fake Heading Inside Fence\n"
        "### Fake Sub Inside Fence\n"
        "```\n\n"
        "### Trailing Subheading {#blk-sub-after}\n\n"
        "Closing paragraph.\n"
    )
    html, headings = compile_markdown(md, report_mode=True)
    assert [h["id"] for h in headings] == ["blk-main"]
    assert '<h3 class="spec-subhead">Intro Subheading</h3>' in html
    assert 'id="blk-main" data-block-id="blk-main"><h2>Primary Section</h2>' in html
    assert 'id="blk-sub-after" data-blk="blk-sub-after" class="spec-subhead">Trailing Subheading</h3>' in html
    assert "Fake Heading Inside Fence" in html
    assert 'data-block-id="blk-fake-heading' not in html


def test_nh3_xss_sanitization_before_trusted_slot_restore() -> None:
    md = (
        "## Security Check {#blk-sec}\n\n"
        "<script>alert('xss_script')</script>\n\n"
        "<svg onload=\"alert('xss_svg')\"><circle r=\"10\"/></svg>\n\n"
        "<img src=\"x\" onerror=\"alert('xss_img')\">\n\n"
        "<a href=\"javascript:alert('xss_js')\">evil link</a>\n\n"
        "ARSLOT0001X\n"
    )
    slots = {
        "ARSLOT0001X": '<div class="viz-panel"><div class="viz-title">Trusted Panel</div></div>'
    }
    html, _ = compile_markdown(md, report_mode=True, slots=slots)
    assert "<script" not in html
    assert "xss_script" not in html
    assert "<svg" not in html
    assert "onerror" not in html
    assert "onload" not in html
    assert "javascript:" not in html
    assert '<div class="viz-panel"><div class="viz-title">Trusted Panel</div></div>' in html


def test_slot_tokens_are_random_and_block_only_no_attribute_breakout() -> None:
    md_with_details = (
        "## Attack Test {#blk-atk}\n\n"
        '<img src="https://example.com/a.png" alt="ARSLOT0001X">\n\n'
        ':::details{title="Evidence"}\n'
        "Safe body.\n"
        ":::\n"
    )
    pre1 = compiler.preprocess_markdown(md_with_details)
    pre2 = compiler.preprocess_markdown(md_with_details)
    tok1 = next(iter(pre1["slots"].keys()))
    tok2 = next(iter(pre2["slots"].keys()))
    assert tok1 != tok2, "Slot tokens must contain a per-compile random nonce"
    assert tok1 != "ARSLOT0001X"

    # Even if an attacker somehow knew a token and placed it inside an HTML attribute,
    # block-only slot restoration must NEVER inject HTML inside attribute context.
    crafted = (
        "## Crafted {#blk-craft}\n\n"
        f'<img src="https://example.com/a.png" alt="{tok1}">\n\n'
        f"{tok1}\n"
    )
    html, _ = compile_markdown(crafted, report_mode=True, slots=pre1["slots"])
    assert f'alt="{tok1}"' in html
    assert 'alt="<details' not in html
    assert '<details class="evidence-drawer">' in html


def test_github_alerts_tables_and_pygments_highlighting() -> None:
    md = (
        "## Alerts & Code {#blk-ac}\n\n"
        "> [!WARNING]\n"
        "> Watch out for boundary conditions.\n\n"
        "| Key | Value |\n"
        "| --- | --- |\n"
        "| Engine | markdown-it-py |\n\n"
        "```python\n"
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n"
        "```\n"
    )
    html, _ = compile_markdown(md, report_mode=True)
    assert "markdown-alert-warning" in html
    assert "Watch out for boundary conditions." in html
    assert 'class="table-wrapper"' in html
    assert 'class="hl-' in html


def test_pure_python_struct_image_dims_without_pillow(tmp_path: Path) -> None:
    png_p = tmp_path / "sample.png"
    jpg_p = tmp_path / "sample.jpg"
    webp_p = tmp_path / "sample.webp"
    Image.new("RGB", (320, 180), (26, 86, 219)).save(png_p, format="PNG")
    Image.new("RGB", (240, 120), (19, 115, 51)).save(jpg_p, format="JPEG")
    Image.new("RGB", (400, 200), (176, 96, 0)).save(webp_p, format="WEBP")

    with mock.patch.object(compiler, "PILImage", None):
        assert compiler.probe_image_dims(png_p) == (320, 180)
        assert compiler.probe_image_dims(jpg_p) == (240, 120)
        assert compiler.probe_image_dims(webp_p) == (400, 200)
        key, data_uri = compiler.encode_image_thumbnail(png_p, max_px=640)
        assert len(key) == 12
        assert data_uri is None  # graceful relative-link fallback when Pillow absent

    # Verify corrupt bytes return None safely
    assert compiler.detect_image_meta(b"not an image" + struct.pack(">I", 0)) is None


def test_full_publish_viz_decisions_dedup_demo_and_zero_fetch_index(tmp_path: Path) -> None:
    reports_dir = tmp_path / "reports"
    downloads_dir = tmp_path / "downloads"
    cache_dir = tmp_path / "cache"
    work = tmp_path / "work"
    for d in (reports_dir, downloads_dir, cache_dir, work):
        d.mkdir()

    png_p = work / "shot.png"
    Image.new("RGB", (640, 360), (24, 27, 33)).save(png_p, format="PNG")
    svg_p = work / "diag.svg"
    svg_p.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="40"><rect width="80" height="40"/></svg>',
        encoding="utf-8",
    )

    prose = "Detailed architecture reasoning and verification guarantees for the local-first review pipeline. " * 10
    md_src = work / "draft.md"
    md_src.write_text(
        f"""---
schema: agents-reports/v1
title: "End-to-End Compiler Verification"
status: reviewing
tldr:
  - "Validates viz-*, decisions, details, AST headings, and asset deduplication."
metrics:
  - {{ label: "Suite", value: "v1", sub: "Baseline", tone: "ok" }}
---

```viz-bars title="Latency"
Old | 500 ms | 100% | danger
New | 40 ms | 8% | ok
```

```viz-flow title="Pipeline"
[report.md] SSOT -> [publish] Compile -> [view.html] Review
```

```viz-compare title="Engines"
### AST Engine [Recommended]
+ Zero regex heading swallow
---
### Regex Engine
- Fragile edge cases
```

```viz-ab title="Shell Layout" mode="tab"
### Before
- Always open sidebar
---
### After
- Collapsible floating review rail
===
Result: +40% reading space
```

:::decision{{id="dec-arch" title="Primary Engine" options="ast:AST Engine|legacy:Legacy" default="ast" ref="blk-explicit"}}
Select the default Markdown compiler backend.
:::

## Explicit Anchor Section {{#blk-explicit}}

{prose}

<script>alert('xss')</script>

![Screenshot](shot.png)
![Vector Diagram](diag.svg)

:::details{{title="Raw Log Evidence"}}
Verification succeeded with zero warnings.
```text
pytest: 100% passed
```
:::

## Auto Anchor Section

Additional specification content.
""",
        encoding="utf-8",
    )

    paths = compiler.get_paths(
        reports_dir=str(reports_dir),
        downloads_dir=str(downloads_dir),
        cache_dir=str(cache_dir),
    )

    rc1, res1 = compiler.cmd_publish(
        md_file=str(md_src),
        paths=paths,
        project="demo-proj",
        slug="compiler-e2e",
        date_str="2026-12-29",
        demo_mode=True,
        no_ingest=True,
    )
    assert rc1 == 0, res1

    # Publish v2 with identical images to verify __ASSET_POOL__ deduplication
    rc2, res2 = compiler.cmd_publish(
        md_file=str(md_src),
        paths=paths,
        project="demo-proj",
        slug="compiler-e2e",
        date_str="2026-12-29",
        delta=["Upgraded to v2"],
        demo_mode=True,
        no_ingest=True,
    )
    assert rc2 == 0, res2

    bdir = reports_dir / "demo-proj" / "2026-12-29_compiler-e2e"
    view_html = (bdir / "view.html").read_text(encoding="utf-8")
    index_html = (reports_dir / "index.html").read_text(encoding="utf-8")
    catalog_js = (reports_dir / "catalog.js").read_text(encoding="utf-8")

    # Disk index.html must contain ZERO fetch( calls
    assert "fetch(" not in index_html
    assert "window.__AGENTS_REPORTS_CATALOG__" in catalog_js
    assert '"workspace_path": "~/projects/demo-proj"' in catalog_js

    baked = _extract_baked_state(view_html)
    assert baked["demo_mode"] is True
    v2 = baked["versions"]["v2"]
    assert 'id="blk-explicit"' in v2["body_html"]
    assert "<script>" not in v2["body_html"]
    assert "<svg " not in v2["body_html"]
    assert "viz-bars-list" in "".join(v2["cockpit_viz_html"])
    assert "viz-flow-track" in "".join(v2["cockpit_viz_html"])
    assert "viz-compare-grid" in "".join(v2["cockpit_viz_html"])
    assert "viz-ab" in "".join(v2["cockpit_viz_html"])
    assert "evidence-drawer" in v2["body_html"]

    pool = _extract_asset_pool(view_html)
    assert len(pool) == 2
    assert any(v.startswith("data:image/svg+xml;base64,") for v in pool.values())
    assert any(v.startswith("data:image/webp;base64,") for v in pool.values())


def test_patch_traversal_quarantine_idempotent_ingest_and_seal_reopen(tmp_path: Path) -> None:
    reports_dir = tmp_path / "reports"
    downloads_dir = tmp_path / "downloads"
    cache_dir = tmp_path / "cache"
    for d in (reports_dir, downloads_dir, cache_dir):
        d.mkdir()

    paths = compiler.get_paths(
        reports_dir=str(reports_dir),
        downloads_dir=str(downloads_dir),
        cache_dir=str(cache_dir),
    )

    rc_i, md_path_str = compiler.cmd_init(
        project="sec-proj", slug="patch-gate", date_str="2026-12-29", paths=paths
    )
    assert rc_i == 0
    rc_p, _ = compiler.cmd_publish(md_file=md_path_str, paths=paths, no_ingest=True)
    assert rc_p == 0
    bid = "sec-proj/2026-12-29_patch-gate"

    # Malicious traversal patch -> quarantined
    evil = downloads_dir / "__ar_patch__evil.json"
    evil.write_text(json.dumps({
        "schema": compiler.SCHEMA_PATCH,
        "bundle_id": "../../etc/passwd",
        "exported_at_ms": 1700000000000,
        "comments": [],
    }), encoding="utf-8")

    # Duplicate valid patches -> idempotent merge + unlink
    valid_patch = {
        "schema": compiler.SCHEMA_PATCH,
        "bundle_id": bid,
        "base_v": 1,
        "exported_at_ms": 1700000001000,
        "owner_seq": 2,
        "decisions": {"dec-primary": "Option_A"},
        "applied_event_uids": ["euid-100"],
        "comments": [{
            "short_id": "#1",
            "uid": "uid-100",
            "block_id": "blk-context",
            "version": 1,
            "author": "reviewer",
            "assignee": "agent",
            "events": [{
                "event_uid": "euid-100",
                "ts": "2026-12-29T00:10:00Z",
                "state": "waiting",
                "actor": "reviewer",
                "note": "Check edge case handling.",
            }],
        }],
    }
    p1 = downloads_dir / "__ar_patch__sec-proj__2026-12-29_patch-gate.json"
    p2 = downloads_dir / "__ar_patch__sec-proj__2026-12-29_patch-gate (1).json"
    p1.write_text(json.dumps(valid_patch), encoding="utf-8")
    p2.write_text(json.dumps(valid_patch), encoding="utf-8")

    rc_ins, ins_data = compiler.cmd_inspect(bundle_id=bid, paths=paths, ingest_downloads=True)
    assert rc_ins == 0
    assert len(ins_data["open_comments"]) == 1
    assert not p1.exists() and not p2.exists() and not evil.exists()
    assert any(paths["bad_patches_dir"].glob("*__ar_patch__evil.json"))

    # Seal without --force fails while open comments exist
    rc_seal_blocked, _ = compiler.cmd_seal_reopen(bundle_id=bid, target_status="sealed", paths=paths)
    assert rc_seal_blocked == 2

    # Seal with --force succeeds, then reopen succeeds
    rc_seal_ok, _ = compiler.cmd_seal_reopen(bundle_id=bid, target_status="sealed", paths=paths, force=True)
    assert rc_seal_ok == 0
    rc_reopen, _ = compiler.cmd_seal_reopen(bundle_id=bid, target_status="reviewing", paths=paths)
    assert rc_reopen == 0

    # Void succeeds even while open comments exist, preserves all disk files, and exposes void_reason
    rc_void, void_res = compiler.cmd_seal_reopen(
        bundle_id=bid, target_status="voided", paths=paths, reason="Dropped in favor of simpler plan"
    )
    assert rc_void == 0 and void_res["status"] == "voided"
    bdir = reports_dir / bid
    assert (bdir / "v1" / "report.md").is_file()
    assert (bdir / "comments.json").is_file()
    view_txt = (bdir / "view.html").read_text(encoding="utf-8")
    assert 'id="rs-reviewing"' in view_txt
    assert 'id="rs-sealed"' in view_txt
    assert 'id="rs-voided"' in view_txt
    assert 'id="btn-lgtm"' not in view_txt
    assert 'id="btn-void"' not in view_txt
    assert "Voided" in (reports_dir / "index.html").read_text(encoding="utf-8")
    rc_ins2, ins2 = compiler.cmd_inspect(bundle_id=bid, paths=paths)
    assert rc_ins2 == 0 and ins2["status"] == "voided"
    assert ins2.get("void_reason") == "Dropped in favor of simpler plan"
    assert len(ins2["open_comments"]) == 1


def test_cli_init_publish_rebuild_index(tmp_path: Path) -> None:
    reports_dir = tmp_path / "cli_reports"
    assert cli_main(["init", "cli-proj", "smoke", "--date", "2026-12-29", "--reports-dir", str(reports_dir)]) == 0
    md_p = reports_dir / "cli-proj" / "2026-12-29_smoke" / "v1" / "report.md"
    assert md_p.is_file()
    assert cli_main(["publish", str(md_p), "--reports-dir", str(reports_dir), "--no-ingest"]) == 0
    assert cli_main(["void", "cli-proj/2026-12-29_smoke", "--reason", "CLI void check", "--reports-dir", str(reports_dir)]) == 0
    assert cli_main(["reopen", "cli-proj/2026-12-29_smoke", "--reports-dir", str(reports_dir)]) == 0
    assert cli_main(["rebuild-index", "--reports-dir", str(reports_dir), "--demo"]) == 0
    assert (reports_dir / "index.html").is_file()
