"""Stage 2 (v0.3.0-alpha) regression & performance guardrail tests."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from agents_reports import bridge, compiler, diff_engine


def _extract_baked_state(view_html: str) -> dict:
    m = re.search(
        r'<script\s+type="application/json"\s+id="ar-baked-state">([\s\S]*?)</script>',
        view_html,
    )
    assert m is not None
    return json.loads(m.group(1))


def test_diff_engine_pass1a_short_circuit_and_pass2_hoisted_trigrams() -> None:
    """Pass-1a norm_hash skips trigram work on identical docs; Pass-2 100%-renamed 80-section doc stays well under 3s."""
    old_blocks = []
    new_blocks_same = []
    new_blocks_renamed = []
    for i in range(80):
        body = "\n".join(
            f"| Row-{r:02d} | Section {i} metric value {r * 17} | PASS | 14/14 | Benchmark note {i}-{r} |"
            for r in range(15)
        )
        nh = diff_engine._norm_hash(f"Section {i}\n{body}")
        old_blocks.append({
            "block_id": f"blk-sec-{i}",
            "kind": "table",
            "title": f"Section {i}",
            "text": body,
            "norm_hash": nh,
        })
        new_blocks_same.append(dict(old_blocks[-1]))
        # Mutate 1 line + rename heading & block_id so ALL 80 blocks enter Pass-2 fuzzy matching
        body_mut = body.replace(f"Benchmark note {i}-7", f"Updated benchmark note {i}-7")
        new_blocks_renamed.append({
            "block_id": f"blk-renamed-{i}",
            "kind": "table",
            "title": f"Renamed Chapter {i}",
            "text": body_mut,
            "norm_hash": diff_engine._norm_hash(f"Renamed Chapter {i}\n{body_mut}"),
        })

    t0 = time.perf_counter()
    d_same = diff_engine.diff_blocks_ir(old_blocks, new_blocks_same)
    dt_same_ms = (time.perf_counter() - t0) * 1000.0
    assert d_same["counts"]["unchanged"] == 80
    assert dt_same_ms < 50.0, f"Pass-1a identical diff too slow: {dt_same_ms:.1f}ms"

    t1 = time.perf_counter()
    d_ren = diff_engine.diff_blocks_ir(old_blocks, new_blocks_renamed)
    dt_ren_s = time.perf_counter() - t1
    assert d_ren["counts"]["modified"] == 80
    assert d_ren["counts"]["added"] == 0 and d_ren["counts"]["removed"] == 0
    assert dt_ren_s < 3.0, f"Pass-2 100%-renamed 80-section diff too slow: {dt_ren_s:.2f}s"


def test_lcs_pairs_fenwick_matches_exact_order_preserving_weight() -> None:
    """O(E log U) Fenwick _lcs_pairs produces exact max-weight monotonic matching."""
    pairs = [
        (0, 2, 0.9),
        (0, 0, 0.6),
        (1, 1, 0.7),
        (1, 3, 0.4),
        (2, 2, 0.8),
        (3, 4, 0.5),
    ]
    res = diff_engine._lcs_pairs(pairs)
    # Optimal chain: (0,0,0.6) -> (1,1,0.7) -> (2,2,0.8) -> (3,4,0.5) = 2.6
    assert sum(sc for _, _, sc in res) == pytest.approx(2.6)
    # Strictly increasing in both oi and ni
    assert all(res[i][0] < res[i + 1][0] and res[i][1] < res[i + 1][1] for i in range(len(res) - 1))


def test_build_html_csp_linear_speed_and_server_cache_invalidation(tmp_path: Path) -> None:
    """Linear-time build_html_csp avoids regex backtracking on large JSON scripts and caches cleanly by (mtime_ns, size)."""
    big_json = json.dumps({"html": "<span>" * 20000 + "</span>" * 20000})
    html = (
        "<!doctype html><html><head><script>const a = 1;</script></head>"
        f'<body><script type="application/json" id="ar-baked-state">{big_json}</script>'
        '<script src="./catalog.js"></script>'
        "<script>const b = 2;</script></body></html>"
    ).encode("utf-8")

    t0 = time.perf_counter()
    csp = bridge.build_html_csp(html)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
    assert csp.count("'sha256-") == 2
    assert dt_ms < 80.0, f"Linear build_html_csp took {dt_ms:.1f}ms"

    f = tmp_path / "view.html"
    f.write_bytes(html)
    srv = bridge.BridgeServer(
        ("127.0.0.1", 0),
        bridge.BridgeHandler,
        token="tok-test",
        reports_root=tmp_path,
        cache_dir=tmp_path / "cache",
    )
    try:
        c1 = srv.get_cached_html_csp(f, html)
        c2 = srv.get_cached_html_csp(f, html)
        assert c1 == c2 == csp
        html2 = html.replace(b"const b = 2;", b"const b = 33;")
        f.write_bytes(html2)
        c3 = srv.get_cached_html_csp(f, html2)
        assert c3 != c1
    finally:
        srv.server_close()


def test_slim_view_html_precomputed_diffs_vcache_and_header_read(tmp_path: Path) -> None:
    """view.html embeds ar_shell.js + precomputed diffs, strips blocks_ir/duplicate i18n/full noscript, and uses vcache + header-only catalog read."""
    paths = compiler.get_paths(reports_dir=str(tmp_path / "reports"), cache_dir=str(tmp_path / "cache"))
    v1_dir = tmp_path / "reports" / "demo" / "2027-01-02_stage2-slim" / "v1"
    v2_dir = tmp_path / "reports" / "demo" / "2027-01-02_stage2-slim" / "v2"
    v1_dir.mkdir(parents=True)
    v2_dir.mkdir(parents=True)

    huge_code = "\n".join(f"def fn_{i}(x: int) -> int:\n    return x + {i}" for i in range(40))
    v1_md = (
        "---\nschema: agents-reports/report/v1\ntitle: Stage 2 Slim Test\nstatus: reviewing\n"
        'tldr:\n  - "Verify slim view.html, vcache, and precomputed diffs."\n---\n\n'
        "## 1. Unchanged Section\n\n"
        + ("Stable prose line for testing unchanged diff slimming.\n" * 12)
        + f"\n```python\n{huge_code}\n```\n\n"
        "## 2. Modified Section\n\nOriginal paragraph text before v2 update.\n"
    )
    v2_md = v1_md.replace("Original paragraph text before v2 update.", "Updated paragraph text in v2 with improvement.")
    (v1_dir / "report.md").write_text(v1_md, encoding="utf-8")
    rc1, pub1 = compiler.cmd_publish(
        md_file=str(v1_dir / "report.md"),
        paths=paths,
        project="demo",
        slug="stage2-slim",
        date_str="2027-01-02",
        no_ingest=True,
    )
    assert rc1 == 0, pub1
    vcache_dir = Path(paths["cache_dir"]) / "vcache"
    assert vcache_dir.is_dir() and len(list(vcache_dir.glob("*.json"))) >= 1

    (v2_dir / "report.md").write_text(v2_md, encoding="utf-8")
    rc2, pub2 = compiler.cmd_publish(
        md_file=str(v2_dir / "report.md"),
        paths=paths,
        project="demo",
        slug="stage2-slim",
        date_str="2027-01-02",
        no_ingest=True,
    )
    assert rc2 == 0, pub2
    view_html = (paths["reports_root"] / pub2["bundle_id"] / "view.html").read_text(encoding="utf-8")
    assert "window.__AR_SHELL__" in view_html
    baked = _extract_baked_state(view_html)
    assert "i18n" not in baked
    assert "blocks_ir" not in baked["versions"]["v1"]
    assert "1->2" in baked["diffs"]
    unchanged_items = [it for it in baked["diffs"]["1->2"]["items"] if it["status"] == "unchanged"]
    assert unchanged_items and all(it["old_text"] == "" and it["new_text"] == "" for it in unchanged_items)
    # Compact <noscript> must not duplicate the full code block HTML
    ns_m = re.search(r"<noscript>([\s\S]*?)</noscript>", view_html)
    assert ns_m is not None and "def fn_39" not in ns_m.group(1)
    # safe_json_for_script must still break </script> while keeping <span> unbloated
    escaped_probe = compiler.safe_json_for_script({"a": "<span>hi</span></script><!--x-->"})
    assert "</script>" not in escaped_probe
    assert "<!--" not in escaped_probe
    assert "<span>" in escaped_probe

    # Header-only reader must parse frontmatter without scanning a 200 KB body
    big_md = tmp_path / "huge.md"
    big_md.write_text("---\ntitle: Huge Report\ntldr:\n  - \"Short summary\"\n---\n\n" + ("x" * 250_000), encoding="utf-8")
    hdr = compiler._read_frontmatter_header(big_md)
    assert len(hdr) < 1024
    fm, _ = compiler.parse_frontmatter(hdr)
    assert fm["title"] == "Huge Report"
