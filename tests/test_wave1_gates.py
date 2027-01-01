"""Wave 1 hard gate tests: XSS/CSP, dual-layer non-nested locks, shared Mermaid vendor, frozen sealed bundles, and BridgeHooks."""
from __future__ import annotations

import json
import multiprocessing
import re
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest

from agents_reports import bridge, compiler
from agents_reports.hooks import DefaultBridgeHooks


def _extract_json_script(html_text: str, script_id: str) -> Dict[str, Any]:
    m = re.search(
        rf'<script\s+type="application/json"\s+id="{re.escape(script_id)}">([\s\S]*?)</script>',
        html_text,
    )
    assert m is not None, f"Missing JSON script #{script_id}"
    return json.loads(m.group(1))


def _worker_publish(args: Tuple[str, str, int]) -> Tuple[int, str]:
    reports_dir, cache_dir, idx = args
    root = Path(reports_dir)
    paths = compiler.get_paths(reports_dir=reports_dir, cache_dir=cache_dir)
    proj = f"p{idx % 5}"
    slug = f"job-{idx:02d}"
    rc_i, md_p = compiler.cmd_init(project=proj, slug=slug, title=f"Job {idx}", date_str="2027-01-01", paths=paths)
    if rc_i != 0:
        return rc_i, md_p
    rc_p, res = compiler.cmd_publish(md_file=md_p, paths=paths, no_ingest=True)
    return rc_p, str(res.get("bundle_id") or "")


def test_w1_1_json_script_breakout_and_sha256_csp_no_unsafe_inline(tmp_path: Path) -> None:
    """Gate W1-3 / W1-1: </script> and U+2028/U+2029 cannot break out of JSON data blocks; HTTP CSP drops script unsafe-inline."""
    reports_dir = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    reports_dir.mkdir()
    cache_dir.mkdir()
    paths = compiler.get_paths(reports_dir=str(reports_dir), cache_dir=str(cache_dir))

    rc_i, md_p = compiler.cmd_init(project="sec", slug="xss-breakout", date_str="2027-01-01", paths=paths)
    assert rc_i == 0
    poison = (
        "---\n"
        'schema: agents-reports/v1\n'
        'title: "Breakout </script><script>window.__XSS=1</script> Test"\n'
        "status: reviewing\n"
        "tldr:\n"
        '  - "Payload </script><script>window.__XSS=1</script> and line sep"\n'
        "---\n\n"
        "## Section One {#blk-one}\n\n"
        "Literal `</script><script>window.__XSS=1</script>` and \u2028 and \u2029 inside prose.\n"
    )
    Path(md_p).write_text(poison, encoding="utf-8")
    rc_p, res = compiler.cmd_publish(md_file=md_p, paths=paths, no_ingest=True)
    assert rc_p == 0, res

    view_html = Path(res["view_html"]).read_text(encoding="utf-8")
    # Raw </script> inside HTML/JSON payload must be neutralized; <script> JSON block has zero raw U+2028/U+2029
    assert "</script><script>window.__XSS=1</script>" not in view_html
    raw_baked_m = re.search(r'<script\s+type="application/json"\s+id="ar-baked-state">([\s\S]*?)</script>', view_html)
    assert raw_baked_m is not None
    raw_baked = raw_baked_m.group(1)
    assert "\u2028" not in raw_baked
    assert "\u2029" not in raw_baked
    assert "</" not in raw_baked
    baked = json.loads(raw_baked)
    assert "</script><script>window.__XSS=1</script>" in baked["versions"]["v1"]["report_md"]

    # Verify HTTP CSP uses SHA-256 script hashes with ZERO 'unsafe-inline' in script-src
    csp = bridge.build_html_csp(view_html.encode("utf-8"))
    script_part = next(p.strip() for p in csp.split(";") if p.strip().startswith("script-src"))
    assert "'unsafe-inline'" not in script_part
    assert "'sha256-" in script_part
    assert "default-src 'none'" in csp


def test_w1_2_lock_hierarchy_and_50_concurrent_publishes_zero_lost_updates(tmp_path: Path) -> None:
    """Gate W1-2: Lock hierarchy prevents nesting; 10 parallel processes x 50 publishes lose 0 catalog entries."""
    reports_dir = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    reports_dir.mkdir()
    cache_dir.mkdir()
    bdir = reports_dir / "locktest" / "2027-01-01_hier"
    bdir.mkdir(parents=True)

    # Nesting catalog_lock inside bundle_lock MUST raise RuntimeError
    with compiler.bundle_lock(bdir):
        with pytest.raises(RuntimeError, match="Lock hierarchy violation"):
            with compiler.catalog_lock(reports_dir):
                pass

    # Run 50 concurrent publishes across 10 worker processes
    tasks = [(str(reports_dir), str(cache_dir), i) for i in range(50)]
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=10) as pool:
        results = pool.map(_worker_publish, tasks)

    assert all(rc == 0 for rc, _ in results), results
    expected_ids = {bid for _, bid in results}
    assert len(expected_ids) == 50

    cat_raw = (reports_dir / "catalog.js").read_text(encoding="utf-8")
    m = re.match(r"^window\.__AGENTS_REPORTS_CATALOG__ = (\{[\s\S]*\});\s*$", cat_raw)
    assert m is not None
    cat = json.loads(m.group(1))
    actual_ids = {b["bundle_id"] for b in cat["bundles"]}
    assert actual_ids == expected_ids

    # Verify disk index.html contains ZERO fetch(
    idx_html = (reports_dir / "index.html").read_text(encoding="utf-8")
    assert "fetch(" not in idx_html


def test_w1_3_shared_vendor_mermaid_on_demand_and_absent_when_unused(tmp_path: Path) -> None:
    """Gate W1-3: view.html links ../../_vendor/mermaid.min.js ONLY when report has mermaid fence."""
    reports_dir = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    reports_dir.mkdir()
    cache_dir.mkdir()
    fake_mrm = "window.mermaid = { initialize() {}, run() {} };\n"
    (cache_dir / "mermaid.min.js").write_text(fake_mrm, encoding="utf-8")
    paths = compiler.get_paths(reports_dir=str(reports_dir), cache_dir=str(cache_dir))

    # 1. Plain report without mermaid -> no mermaid script tag
    rc1, md1 = compiler.cmd_init(project="mrm", slug="no-diag", date_str="2027-01-01", paths=paths)
    assert rc1 == 0
    rc_p1, res1 = compiler.cmd_publish(md_file=md1, paths=paths, no_ingest=True)
    assert rc_p1 == 0
    html1 = Path(res1["view_html"]).read_text(encoding="utf-8")
    assert "../../_vendor/mermaid.min.js" not in html1

    # 2. Report with mermaid fence -> shared _vendor/mermaid.min.js copied + defer tag emitted
    rc2, md2 = compiler.cmd_init(project="mrm", slug="with-diag", date_str="2027-01-01", paths=paths)
    assert rc2 == 0
    Path(md2).write_text(
        "---\nschema: agents-reports/v1\ntitle: \"Mermaid Test\"\nstatus: reviewing\n---\n\n"
        "## Flow {#blk-flow}\n\n```mermaid\nflowchart LR\n  A[Start] --> B[End]\n```\n",
        encoding="utf-8",
    )
    rc_p2, res2 = compiler.cmd_publish(md_file=md2, paths=paths, no_ingest=True)
    assert rc_p2 == 0
    html2 = Path(res2["view_html"]).read_text(encoding="utf-8")
    assert '<script defer src="../../_vendor/mermaid.min.js" data-mermaid-vendor="1"></script>' in html2
    assert (reports_dir / "_vendor" / "mermaid.min.js").read_text(encoding="utf-8") == fake_mrm


def test_w1_4_sealed_voided_freeze_guard_and_doctor_anchors(tmp_path: Path) -> None:
    """Gate W1-4: Sealed/voided bundles refuse accidental recompile and survive rebuild_global_shelf untouched."""
    reports_dir = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    reports_dir.mkdir()
    cache_dir.mkdir()
    paths = compiler.get_paths(reports_dir=str(reports_dir), cache_dir=str(cache_dir))

    rc_i, md_p = compiler.cmd_init(project="frz", slug="sealed-doc", date_str="2027-01-01", paths=paths)
    assert rc_i == 0
    rc_p, res_p = compiler.cmd_publish(md_file=md_p, paths=paths, no_ingest=True)
    assert rc_p == 0
    bid = res_p["bundle_id"]

    # Doctor checks active reviewing bundle anchors cleanly
    rc_doc, doc_res = compiler.cmd_doctor_anchors(paths)
    assert rc_doc == 0 and doc_res["checked_reviewing_bundles"] == 1

    # Seal bundle
    rc_s, _ = compiler.cmd_seal_reopen(bundle_id=bid, target_status="sealed", paths=paths)
    assert rc_s == 0
    view_p = Path(res_p["view_html"])
    before_bytes = view_p.read_bytes()

    # Accidental re-publish is blocked with rc=3 and 0-byte change
    rc_blocked, blocked_res = compiler.cmd_publish(md_file=md_p, paths=paths, no_ingest=True)
    assert rc_blocked == 3
    assert "frozen" in blocked_res["error"].lower()
    assert view_p.read_bytes() == before_bytes

    # rebuild_global_shelf never touches sealed view.html
    compiler.rebuild_global_shelf(paths)
    assert view_p.read_bytes() == before_bytes

    # Explicit override succeeds
    rc_force, _ = compiler.cmd_publish(
        md_file=md_p, paths=paths, no_ingest=True, force_recompile_sealed=True
    )
    assert rc_force == 0


def test_w1_4_bridge_hooks_protocol_custom_header_and_zh_hant_locale(tmp_path: Path) -> None:
    """Verify BridgeHooks injects custom header/meta prefix and zh-Hant i18n without private coupling in OSS core."""
    class CustomHostHooks(DefaultBridgeHooks):
        token_header = "X-Host-Token"
        meta_prefix = "host"
        window_prefix = "HOST"
        locale = "zh-Hant"

    reports_dir = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    reports_dir.mkdir()
    cache_dir.mkdir()
    hooks = CustomHostHooks()
    paths = compiler.get_paths(reports_dir=str(reports_dir), cache_dir=str(cache_dir))

    rc_i, md_p = compiler.cmd_init(project="i18n", slug="zh-check", date_str="2027-01-01", paths=paths)
    assert rc_i == 0
    rc_p, res_p = compiler.cmd_publish(md_file=md_p, paths=paths, no_ingest=True, hooks=hooks)
    assert rc_p == 0
    view_html = Path(res_p["view_html"]).read_text(encoding="utf-8")
    assert '<html lang="zh-Hant">' in view_html
    assert "審閱與決策" in view_html

    token = bridge.get_or_create_token(cache_dir)
    srv = bridge.BridgeServer(
        ("127.0.0.1", 0),
        bridge.BridgeHandler,
        token=token,
        reports_root=reports_dir,
        cache_dir=cache_dir,
        hooks=hooks,
    )
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    t.start()
    try:
        port = srv.server_port
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/reports/{res_p['bundle_id']}/view.html", timeout=5) as resp:
            served = resp.read().decode("utf-8")
            csp = resp.headers.get("Content-Security-Policy", "")
        assert f'<meta name="host-bridge-token" content="{token}">' in served
        assert "'sha256-" in csp
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/report/status?bundle_id={res_p['bundle_id']}",
            headers={"X-Host-Token": token},
        )
        with opener.open(req, timeout=5) as resp2:
            st_data = json.loads(resp2.read().decode("utf-8"))
        assert st_data["ok"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_p1_1_frozen_bundle_blocks_before_downloads_ingest(tmp_path: Path) -> None:
    """P1-1: cmd_publish on sealed/voided bundle must fail with rc=3 BEFORE ingest_downloads_patches mutates state or deletes patches."""
    reports_dir = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    downloads_dir = tmp_path / "downloads"
    reports_dir.mkdir()
    cache_dir.mkdir()
    downloads_dir.mkdir()
    paths = compiler.get_paths(reports_dir=str(reports_dir), cache_dir=str(cache_dir))
    paths["downloads_dir"] = downloads_dir

    rc_i, md_p = compiler.cmd_init(project="frz", slug="no-ingest-sealed", date_str="2027-01-01", paths=paths)
    assert rc_i == 0
    rc_p, res_p = compiler.cmd_publish(md_file=md_p, paths=paths, no_ingest=True)
    assert rc_p == 0
    bid = res_p["bundle_id"]
    bdir = reports_dir / bid

    rc_s, _ = compiler.cmd_seal_reopen(bundle_id=bid, target_status="sealed", paths=paths)
    assert rc_s == 0

    meta_before = (bdir / "meta.json").read_bytes()
    comments_before = (bdir / "comments.json").read_bytes()
    view_before = (bdir / "view.html").read_bytes()

    patch_file = downloads_dir / "__ar_patch__20270101_01.json"
    patch_file.write_text(
        json.dumps({
            "schema": compiler.SCHEMA_PATCH,
            "bundle_id": bid,
            "base_v": 1,
            "status": "reviewing",
            "exported_at_ms": 1700000099000,
            "owner_seq": 2,
            "decisions": {},
            "comments": [{
                "short_id": "#1",
                "uid": "u-sealed-1",
                "block_id": "blk-context",
                "version": 1,
                "author": "reviewer",
                "assignee": "agent",
                "events": [{"event_uid": "ev-sealed-1", "ts": "2027-01-01T00:00:00Z", "state": "waiting", "actor": "reviewer", "note": "Should not be ingested"}],
            }],
            "marks": [],
        }),
        encoding="utf-8",
    )

    rc_blocked, blocked_res = compiler.cmd_publish(md_file=md_p, paths=paths, no_ingest=False)
    assert rc_blocked == 3
    assert "frozen" in blocked_res["error"].lower()
    assert (bdir / "meta.json").read_bytes() == meta_before
    assert (bdir / "comments.json").read_bytes() == comments_before
    assert (bdir / "view.html").read_bytes() == view_before
    assert patch_file.is_file(), "Patch file must NOT be consumed or deleted when bundle is frozen"


def test_p1_2_lock_reentrancy_guard_and_flock_error_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P1-2: Same-thread reentrancy raises RuntimeError instead of self-deadlock; failed LOCK_EX does not corrupt depth or call LOCK_UN."""
    reports_dir = tmp_path / "reports"
    bdir = reports_dir / "locktest" / "2027-01-01_reentrant"
    bdir.mkdir(parents=True)

    # Same-thread bundle_lock reentrancy raises RuntimeError immediately
    with compiler.bundle_lock(bdir):
        with pytest.raises(RuntimeError, match="non-reentrant"):
            with compiler.bundle_lock(bdir):
                pass

    # Same-thread catalog_lock reentrancy raises RuntimeError immediately
    with compiler.catalog_lock(reports_dir):
        with pytest.raises(RuntimeError, match="non-reentrant"):
            with compiler.catalog_lock(reports_dir):
                pass

    # Depth counters remain clean and locks can be acquired normally afterward
    assert compiler._lock_depth("bundle_depth") == 0
    assert compiler._lock_depth("catalog_depth") == 0

    if compiler.fcntl is not None:
        calls: list[int] = []
        orig_flock = compiler.fcntl.flock

        def _failing_flock(fd: int, op: int) -> None:
            calls.append(op)
            if op == compiler.fcntl.LOCK_EX:
                raise OSError("simulated LOCK_EX failure")
            orig_flock(fd, op)

        monkeypatch.setattr(compiler.fcntl, "flock", _failing_flock)

        with pytest.raises(OSError, match="simulated LOCK_EX failure"):
            with compiler.bundle_lock(bdir):
                pass
        assert compiler.fcntl.LOCK_UN not in calls
        assert compiler._lock_depth("bundle_depth") == 0

        calls.clear()
        with pytest.raises(OSError, match="simulated LOCK_EX failure"):
            with compiler.catalog_lock(reports_dir):
                pass
        assert compiler.fcntl.LOCK_UN not in calls
        assert compiler._lock_depth("catalog_depth") == 0
