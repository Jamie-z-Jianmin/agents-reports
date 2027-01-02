"""Wave 2 Gate & E2E verification suite for agents-reports.

Covers:
  - API Contract Snapshot (/api/health, /api/events, /api/report/*, /api/doc, /api/save, /api/md/*)
  - Idempotent submit (`client_send_id`) + Detached Outbox (`review_patch.md`)
  - Gate W2-1: 8-tab single-leader SSE (`active_sse_clients <= 1`, tab #8 submit + upload < 200ms)
  - Gate W2-2: 3s idle-shutdown -> 10s zero zombie reconnects across 8 tabs
  - Gate W2-3: Two-Pass Block IR Diff anti-noise & exact `gone` detection (0 false positives)
  - Gate W2-4: Redacted standalone HTML export (`file://` isolated) + `oss_gate.py --pre-push` fail-closed
  - Publish `--strict` structural & image checks
  - Golden Paths #5 & #6: offline `file://` TextQuoteSelector + `stillToJudge` + `NEW v2` badge
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from agents_reports import bridge, compiler, diff_engine

REPO_ROOT = Path(__file__).resolve().parent.parent
OSS_GATE_PY = REPO_ROOT / "scripts" / "oss_gate.py"


def _make_png(width: int = 8, height: int = 8, rgb: Tuple[int, int, int] = (26, 86, 219)) -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


def _http_json(
    method: str,
    url: str,
    *,
    token: str = "",
    body: Any = None,
    timeout: float = 5.0,
) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: Dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-AR-Token"] = token
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            return err.code, json.loads(raw)
        except Exception:
            return err.code, {"raw": raw}


def _start_test_bridge(tmp_path: Path) -> Tuple[bridge.BridgeServer, threading.Thread, str, str]:
    reports_root = tmp_path / "reports"
    reports_root.mkdir(parents=True, exist_ok=True)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    token = "test-wave2-token-123456"
    srv = bridge.BridgeServer(
        ("127.0.0.1", 0),
        bridge.BridgeHandler,
        token=token,
        reports_root=reports_root,
        allowed_dirs=[reports_root, tmp_path],
        cache_dir=cache_dir,
    )
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    t.start()
    base_url = f"http://127.0.0.1:{srv.server_port}"
    return srv, t, base_url, token


def test_gate_w2_3_block_ir_diff_anti_noise_and_gone() -> None:
    """Gate W2-3: 30% title edit, inserted leading block, unannotated delete, annotated delete -> ONLY unrescued annotated delete triggers `gone`."""
    md_v1 = """---
schema: agents-reports/report/v1
title: Architecture Upgrade Spec
status: reviewing
tldr:
  - "Baseline summary line one."
---

## Architecture Overview {#sec-arch}
The compiler compiles Markdown into self-contained HTML snapshots with strict SHA-256 content security policies and zero bundler overhead.

## Unannotated Scratch Section {#sec-scratch}
This temporary brainstorming note has no comments or marks attached and can be deleted cleanly without triggering gone alerts.

## Annotated Risk Register {#sec-risk}
Risk R1 covers bridge idle shutdown leaks across eight concurrent browser tabs.

## Rescued Quote Section {#sec-rescued}
Legacy onboarding checklist covering workstation provisioning, certificate rotation, database backups, and QUICKSILVER_ANCHOR_77 before migration.

## Rewritten Same Anchor {#sec-rewritten}
Short v1 draft note.
"""
    md_v2 = """---
schema: agents-reports/report/v1
title: Architecture Upgrade Spec
status: reviewing
tldr:
  - "Baseline summary line one."
---

## Newly Inserted Preamble {#sec-new-top}
A brand new introductory paragraph inserted right before existing sections to verify order-preserving diff does not cascade false positives.

## Architecture Overview Revised Title {#sec-arch-renamed}
The compiler compiles Markdown into self-contained HTML snapshots with strict SHA-256 content security policies, incremental catalog locks, and zero bundler overhead.

## Consolidated Notes {#sec-consolidated}
Short appendix mentioning QUICKSILVER_ANCHOR_77 only.

## Rewritten Same Anchor {#sec-rewritten}
Completely rewritten multi-sentence specification covering deterministic lock ordering, SSE leadership, and zero-exfiltration standalone HTML export.
"""
    pre1 = compiler.preprocess_markdown(md_v1)
    _, h1, _ = compiler.compile_report_body(clean_md=pre1["clean_md"], slots=pre1["slots"], version_dir=Path("."), version_num=1, asset_pool={})
    ir1 = diff_engine.extract_blocks_ir(md_v1, frontmatter=pre1["frontmatter"], decisions=pre1["decisions"], headings=h1)

    pre2 = compiler.preprocess_markdown(md_v2)
    _, h2, _ = compiler.compile_report_body(clean_md=pre2["clean_md"], slots=pre2["slots"], version_dir=Path("."), version_num=2, asset_pool={})
    ir2 = diff_engine.extract_blocks_ir(md_v2, frontmatter=pre2["frontmatter"], decisions=pre2["decisions"], headings=h2)

    diff = diff_engine.diff_blocks_ir(
        ir1,
        ir2,
        annotated_block_ids={"sec-risk", "sec-rescued", "sec-rewritten"},
        annotated_quotes={
            "sec-risk": ["bridge idle shutdown leaks"],
            "sec-rescued": ["QUICKSILVER_ANCHOR_77"],
            "sec-rewritten": ["Short v1 draft note"],
        },
    )

    assert diff["counts"]["gone"] == 1, f"Expected exactly 1 gone block, got {diff}"
    assert [g["old_block_id"] for g in diff["gone_blocks"]] == ["sec-risk"]

    by_old = {it["old_block_id"]: it for it in diff["items"] if it["old_block_id"]}
    # Same explicit anchor with completely rewritten body is modified, NOT gone
    assert by_old["sec-rewritten"]["status"] == "modified"
    assert by_old["sec-rewritten"]["gone"] is False
    # 30% edited title & renamed heading matched via Pass 2 Jaccard >= 0.50
    assert by_old["sec-arch"]["status"] == "modified"
    assert by_old["sec-arch"]["new_block_id"] == "sec-arch-renamed"
    assert by_old["sec-arch"]["gone"] is False
    # Unannotated deleted section is removed, NOT gone
    assert by_old["sec-scratch"]["status"] == "removed"
    assert by_old["sec-scratch"]["gone"] is False
    # Annotated section whose quote survived elsewhere is rescued (NOT gone)
    assert by_old["sec-rescued"]["status"] == "removed"
    assert by_old["sec-rescued"]["gone"] is False
    # TL;DR unchanged despite new leading section
    assert by_old["blk-tldr"]["status"] == "unchanged"


def test_publish_strict_checks(tmp_path: Path) -> None:
    """Publish `--strict` blocks missing images, duplicate image SHA-256, malformed viz-ab, and sealing with unresolved decisions."""
    paths = compiler.get_paths(reports_dir=str(tmp_path / "reports"), cache_dir=str(tmp_path / "cache"))
    v1_dir = tmp_path / "reports" / "demo" / "2027-01-01_strict-check" / "v1"
    (v1_dir / "assets").mkdir(parents=True)
    png = _make_png()
    (v1_dir / "assets" / "a.png").write_bytes(png)
    (v1_dir / "assets" / "b.png").write_bytes(png)  # duplicate SHA-256

    bad_md = """---
schema: agents-reports/report/v1
title: Strict Audit Test
status: sealed
tldr:
  - "Testing strict checks."
---

```viz-ab
broken line without colon
```

:::decision{id="dec-1" title="Unresolved Decision" default="A"}
- A: Option A
- B: Option B
:::

## Body
![First](./assets/a.png)
![Dup](./assets/b.png)
![Missing](./assets/does-not-exist.png)
""" + ("Detailed prose content for anti-abridgement threshold. " * 25)

    md_path = v1_dir / "report.md"
    md_path.write_text(bad_md, encoding="utf-8")
    rc, res = compiler.cmd_publish(
        md_file=str(md_path),
        paths=paths,
        project="demo",
        slug="strict-check",
        date_str="2027-01-01",
        strict=True,
        no_ingest=True,
    )
    assert rc != 0
    joined = "\n".join(res.get("warnings") or [])
    assert "viz-ab" in joined
    assert "duplicate image SHA-256" in joined
    assert "missing local image" in joined
    assert "unresolved decisions" in joined


def test_api_contract_snapshot_and_idempotency(tmp_path: Path) -> None:
    """API contract snapshot for all bridge endpoints + client_send_id idempotency + detached review_patch.md + SSE eviction."""
    srv, thread, base_url, token = _start_test_bridge(tmp_path)
    try:
        # 1. /api/health
        st, h = _http_json("GET", f"{base_url}/api/health")
        assert st == 200 and h["ok"] is True
        for key in ("pid", "port", "native_capture", "active_sse_clients", "capabilities"):
            assert key in h
        for cap in ("sse_leader_v1", "idempotent_submit_v1", "detached_outbox_v1"):
            assert cap in h["capabilities"]

        # Publish a bundle
        paths = compiler.get_paths(reports_dir=str(tmp_path / "reports"), cache_dir=str(tmp_path / "cache"))
        v1_md = tmp_path / "reports" / "demo" / "2027-01-01_contract" / "v1" / "report.md"
        v1_md.parent.mkdir(parents=True)
        v1_md.write_text(
            "---\nschema: agents-reports/report/v1\ntitle: Contract Test\nstatus: reviewing\ntldr:\n  - \"Line 1\"\n---\n\n## Section One\nBody paragraph text here.\n",
            encoding="utf-8",
        )
        rc, pub = compiler.cmd_publish(
            md_file=str(v1_md), paths=paths, project="demo", slug="contract", date_str="2027-01-01", no_ingest=True
        )
        assert rc == 0
        bid = pub["bundle_id"]

        # 2. /api/report/status
        st, status_res = _http_json("GET", f"{base_url}/api/report/status?bundle_id={urllib.parse.quote(bid)}", token=token)
        assert st == 200 and status_res["ok"] is True
        for key in ("bundle_id", "latest", "status", "view_mtime_ns", "job"):
            assert key in status_res

        # 3. /api/report/submit (detached_pending + review_patch.md + idempotent replay)
        patch = {
            "schema": compiler.SCHEMA_PATCH,
            "bundle_id": bid,
            "base_v": 1,
            "status": "reviewing",
            "owner_seq": 2,
            "decisions": {},
            "comments": [
                {
                    "short_id": "#1",
                    "uid": "u-test-1",
                    "block_id": "section-one",
                    "version": 1,
                    "author": "reviewer",
                    "assignee": "agent",
                    "events": [{"event_uid": "e-test-1", "ts": "2027-01-01T00:00:00Z", "state": "waiting", "actor": "reviewer", "note": "Check edge case"}],
                }
            ],
            "marks": [],
        }
        send_id = "send-idempotent-abc"
        st1, sub1 = _http_json(
            "POST",
            f"{base_url}/api/report/submit",
            token=token,
            body={"patch": patch, "dispatch": True, "client_send_id": send_id},
        )
        assert st1 == 200 and sub1["ok"] is True
        assert sub1["delivery_status"] == "detached_pending"
        assert sub1["added_events"] >= 1
        rp = Path(sub1["review_patch_path"])
        assert rp.is_file()
        assert "Check edge case" in rp.read_text(encoding="utf-8")

        # Exact replay -> idempotent_replay=True, added_events=0
        st2, sub2 = _http_json(
            "POST",
            f"{base_url}/api/report/submit",
            token=token,
            body={"patch": patch, "dispatch": True, "client_send_id": send_id},
        )
        assert st2 == 200 and sub2["ok"] is True
        assert sub2.get("idempotent_replay") is True
        assert sub2["added_events"] == 0

        # 4. /api/report/attachment POST + DELETE
        b64_png = "data:image/png;base64," + base64.b64encode(_make_png()).decode("ascii")
        st_up, up = _http_json("POST", f"{base_url}/api/report/attachment", token=token, body={"bundle_id": bid, "data_b64": b64_png})
        assert st_up == 200 and up["ok"] is True and up["attachment"]["mime"] == "image/png"
        st_del, dl = _http_json("DELETE", f"{base_url}/api/report/attachment", token=token, body={"bundle_id": bid, "path": up["attachment"]["path"]})
        assert st_del == 200 and dl["ok"] is True

        # 5. /api/doc, /api/save, /api/md/recent, /api/md/pin, /api/md/remove, /api/md/promote
        md_note = tmp_path / "scratch_note.md"
        md_note.write_text("# Note Title\n\nInitial content.\n", encoding="utf-8")
        st_d, d = _http_json("GET", f"{base_url}/api/doc?path={urllib.parse.quote(str(md_note))}", token=token)
        assert st_d == 200 and d["ok"] is True and "Initial content." in d["content"]

        st_s, s = _http_json(
            "POST",
            f"{base_url}/api/save",
            token=token,
            body={"path": str(md_note), "content": "# Note Title\n\nUpdated content.\n", "expected_mtime_ns": d["mtime_ns"], "render_inline": True},
        )
        assert st_s == 200 and s["ok"] is True and "Updated content." in s["body_html"]

        st_p, p_res = _http_json("POST", f"{base_url}/api/md/pin", token=token, body={"path": str(md_note), "pinned": True})
        assert st_p == 200 and p_res["pinned"] is True
        st_rec, rec = _http_json("GET", f"{base_url}/api/md/recent", token=token)
        assert st_rec == 200 and rec["ok"] is True and isinstance(rec["docs"], list)
        st_prom, prom = _http_json("POST", f"{base_url}/api/md/promote", token=token, body={"path": str(md_note)})
        assert st_prom == 200 and prom["ok"] is True and prom["view_url"].startswith("/reports/")
        st_rm, rm = _http_json("POST", f"{base_url}/api/md/remove", token=token, body={"path": str(md_note)})
        assert st_rm == 200 and rm["ok"] is True

        # 6. /api/events SSE + MAX_SSE_CLIENTS=2 ring eviction
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        streams = []
        try:
            for _ in range(3):
                resp = opener.open(f"{base_url}/api/events", timeout=3.0)
                line1 = resp.readline()
                line2 = resp.readline()
                line3 = resp.readline()
                _ = resp.readline()
                assert b"ready" in line2 + line3
                streams.append(resp)
            # First stream should have been evicted by the 3rd connection
            evicted_chunk = streams[0].read(256)
            assert b"event: evicted" in evicted_chunk
            _, h2 = _http_json("GET", f"{base_url}/api/health")
            assert h2["active_sse_clients"] <= 2
        finally:
            for sp in streams:
                try:
                    sp.close()
                except Exception:
                    pass
    finally:
        srv.close_all_sse("idle-shutdown")
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)


def test_gate_w2_4_standalone_redacted_export_and_oss_gate(tmp_path: Path) -> None:
    """Gate W2-4: standalone --redact export has 0 /Users/ leaks, inline data-URI images, strict CSP; oss_gate --pre-push fails closed."""
    paths = compiler.get_paths(reports_dir=str(tmp_path / "reports"), cache_dir=str(tmp_path / "cache"))
    v1_dir = tmp_path / "reports" / "demo" / "2027-01-01_export-test" / "v1"
    (v1_dir / "assets").mkdir(parents=True)
    (v1_dir / "assets" / "chart.png").write_bytes(_make_png(16, 16, (19, 115, 51)))
    md_path = v1_dir / "report.md"
    md_path.write_text(
        "---\nschema: agents-reports/report/v1\ntitle: Export Security Check\nstatus: reviewing\ntldr:\n  - \"Clean redacted summary\"\n---\n\n## Visual Evidence\n![Chart](./assets/chart.png)\n\nProse body with enough content.\n",
        encoding="utf-8",
    )
    fake_home_ws = "/" + "Users" + "/secretperson/private_workspace"
    rc, pub = compiler.cmd_publish(
        md_file=str(md_path),
        paths=paths,
        project="demo",
        slug="export-test",
        date_str="2027-01-01",
        workspace=fake_home_ws,
        session_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        no_ingest=True,
    )
    assert rc == 0
    bid = pub["bundle_id"]

    out_html = tmp_path / "export_out" / "standalone.html"
    rc_exp, exp_res = compiler.cmd_export_standalone(
        bundle_id=bid,
        paths=paths,
        out_path=str(out_html),
        redact=True,
    )
    assert rc_exp == 0, exp_res
    assert out_html.is_file()
    html_text = out_html.read_text(encoding="utf-8")
    assert "/Users/" not in html_text
    assert "/home/" not in html_text
    assert "secretperson" not in html_text
    assert "aaaaaaaa-bbbb" not in html_text
    assert "data:image/" in html_text
    assert 'http-equiv="Content-Security-Policy"' in html_text
    assert "sha256-" in html_text
    assert "connect-src 'none'" in html_text

    # oss_gate.py --pre-push MUST fail closed (exit 2) when denylist is missing
    missing_deny = tmp_path / "nonexistent_denylist.txt"
    r_fail = subprocess.run(
        [sys.executable, str(OSS_GATE_PY), "--pre-push", "--blocklist-file", str(missing_deny), "--skip-gitleaks"],
        capture_output=True,
        text=True,
    )
    assert r_fail.returncode == 2, r_fail.stdout + r_fail.stderr

    # oss_gate.py CI mode (no --pre-push) passes on current repo
    r_ok = subprocess.run(
        [sys.executable, str(OSS_GATE_PY), "--skip-gitleaks"],
        capture_output=True,
        text=True,
    )
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr


# ------------------------------------------------------------------------------
# Playwright E2E Gates (W2-1, W2-2, W2-4 browser, Golden Paths #5 & #6)
# ------------------------------------------------------------------------------
try:
    from playwright.sync_api import sync_playwright  # type: ignore

    HAS_PLAYWRIGHT = True
except Exception:
    HAS_PLAYWRIGHT = False


def _launch_browser(p: Any) -> Any:
    try:
        return p.chromium.launch(channel="chrome", headless=True)
    except Exception:
        return p.chromium.launch(headless=True)


@pytest.mark.skipif(not HAS_PLAYWRIGHT, reason="playwright not installed in active interpreter")
def test_playwright_w2_1_8tab_sse_leader_and_submit_latency(tmp_path: Path) -> None:
    """Gate W2-1: 8 simultaneous tabs -> active_sse_clients <= 1; tab #8 submit + PNG upload < 200ms P99 & 0 hang."""
    srv, thread, base_url, token = _start_test_bridge(tmp_path)
    try:
        paths = compiler.get_paths(reports_dir=str(tmp_path / "reports"), cache_dir=str(tmp_path / "cache"))
        v1_md = tmp_path / "reports" / "demo" / "2027-01-01_sse-test" / "v1" / "report.md"
        v1_md.parent.mkdir(parents=True)
        v1_md.write_text(
            "---\nschema: agents-reports/report/v1\ntitle: SSE Leader Test\nstatus: reviewing\ntldr:\n  - \"Multi-tab test\"\n---\n\n## Alpha\nBody alpha text.\n",
            encoding="utf-8",
        )
        rc, pub = compiler.cmd_publish(
            md_file=str(v1_md), paths=paths, project="demo", slug="sse-test", date_str="2027-01-01", no_ingest=True
        )
        assert rc == 0
        bid = pub["bundle_id"]
        view_url = f"{base_url}/reports/{bid}/view.html"

        with sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context()
            pages = []
            try:
                for _ in range(8):
                    pg = context.new_page()
                    pg.goto(view_url, wait_until="domcontentloaded")
                    pages.append(pg)
                # Give navigator.locks leader election a moment to settle
                time.sleep(0.8)
                st_h, health = _http_json("GET", f"{base_url}/api/health")
                assert st_h == 200
                assert health["active_sse_clients"] <= 1, f"Expected <=1 SSE client across 8 tabs, got {health}"

                # From tab #8, execute submit + PNG attachment upload and measure latency
                b64_png = "data:image/png;base64," + base64.b64encode(_make_png()).decode("ascii")
                res = pages[7].evaluate(
                    """async ({ bid, b64 }) => {
                      const tok = document.querySelector('meta[name="ar-bridge-token"]')?.content || '';
                      const t0 = performance.now();
                      const r1 = await fetch('/api/report/attachment', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json', 'X-AR-Token': tok },
                        body: JSON.stringify({ bundle_id: bid, data_b64: b64 })
                      });
                      const d1 = await r1.json();
                      const t1 = performance.now();
                      const r2 = await fetch('/api/report/submit', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json', 'X-AR-Token': tok },
                        body: JSON.stringify({
                          dispatch: false,
                          client_send_id: 'tab8-send-1',
                          patch: {
                            schema: 'agents-reports/patch/v1',
                            bundle_id: bid,
                            base_v: 1,
                            status: 'reviewing',
                            owner_seq: 2,
                            decisions: {},
                            comments: [],
                            marks: []
                          }
                        })
                      });
                      const d2 = await r2.json();
                      const t2 = performance.now();
                      return { ok1: d1.ok, ok2: d2.ok, uploadMs: t1 - t0, submitMs: t2 - t1 };
                    }""",
                    {"bid": bid, "b64": b64_png},
                )
                assert res["ok1"] is True and res["ok2"] is True
                assert res["uploadMs"] < 200.0, f"Upload too slow: {res}"
                assert res["submitMs"] < 200.0, f"Submit too slow: {res}"
            finally:
                context.close()
                browser.close()
    finally:
        srv.close_all_sse("idle-shutdown")
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)


@pytest.mark.skipif(not HAS_PLAYWRIGHT, reason="playwright not installed in active interpreter")
def test_playwright_w2_2_idle_shutdown_zero_zombie_reconnects(tmp_path: Path) -> None:
    """Gate W2-2: 3s idle-shutdown bridge closes SSE across 8 tabs -> 0 reconnect requests over next 10s."""
    reports_root = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    paths = compiler.get_paths(reports_dir=str(reports_root), cache_dir=str(cache_dir))
    v1_md = reports_root / "demo" / "2027-01-01_idle-test" / "v1" / "report.md"
    v1_md.parent.mkdir(parents=True)
    v1_md.write_text(
        "---\nschema: agents-reports/report/v1\ntitle: Idle Shutdown Test\nstatus: reviewing\ntldr:\n  - \"Idle test\"\n---\n\n## Intro\nHello idle world.\n",
        encoding="utf-8",
    )
    rc, pub = compiler.cmd_publish(
        md_file=str(v1_md), paths=paths, project="demo", slug="idle-test", date_str="2027-01-01", no_ingest=True
    )
    assert rc == 0
    bid = pub["bundle_id"]

    # Pick a free port and launch Playwright browser BEFORE starting 3s idle-timeout bridge
    # so Chrome cold-start latency never consumes the bridge's 3s idle window before tab #1 connects.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    with sync_playwright() as p:
        browser = _launch_browser(p)
        context = browser.new_context()
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "agents_reports",
                "serve",
                "--reports-dir",
                str(reports_root),
                "--cache-dir",
                str(cache_dir),
                "--port",
                str(port),
                "--idle-timeout",
                "3",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        base_url = f"http://127.0.0.1:{port}"
        post_exit_events: List[str] = []
        bridge_exited = False

        def _on_req(req: Any) -> None:
            if bridge_exited and "/api/events" in req.url:
                post_exit_events.append(req.url)

        context.on("request", _on_req)
        try:
            # Wait for bridge health
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    st, _ = _http_json("GET", f"{base_url}/api/health", timeout=0.5)
                    if st == 200:
                        break
                except Exception:
                    time.sleep(0.1)
            else:
                pytest.fail("Bridge failed to start")

            pages = []
            for _ in range(8):
                pg = context.new_page()
                pg.goto(f"{base_url}/reports/{bid}/view.html", wait_until="domcontentloaded")
                pages.append(pg)

            # Wait for bridge to exit cleanly via idle timeout (3s + poll margin)
            proc.wait(timeout=10.0)
            bridge_exited = True

            # Observe for 10 seconds -> MUST see 0 reconnect requests!
            time.sleep(10.0)
            assert len(post_exit_events) == 0, f"Zombie SSE reconnects detected: {post_exit_events}"
            lbl = pages[0].locator("#draft-status-label").text_content() or ""
            assert "dormant" in lbl.lower() or "休眠" in lbl
        finally:
            context.close()
            browser.close()
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=3.0)


@pytest.mark.skipif(not HAS_PLAYWRIGHT, reason="playwright not installed in active interpreter")
def test_playwright_golden_paths_5_6_and_standalone_file(tmp_path: Path) -> None:
    """Golden Path #5 (file:// TextQuoteSelector), #6 (v1->v2 stillToJudge + NEW v2 badge), and W2-4 isolated standalone.html."""
    paths = compiler.get_paths(reports_dir=str(tmp_path / "reports"), cache_dir=str(tmp_path / "cache"))
    bdir = tmp_path / "reports" / "demo" / "2027-01-01_golden"
    v1_dir = bdir / "v1"
    (v1_dir / "assets").mkdir(parents=True)
    (v1_dir / "assets" / "shot.png").write_bytes(_make_png(24, 24, (26, 86, 219)))
    v1_md = v1_dir / "report.md"
    v1_md.write_text(
        "---\nschema: agents-reports/report/v1\ntitle: Golden Path Spec\nstatus: reviewing\ntldr:\n  - \"Golden summary\"\n---\n\n## Core Pipeline {#sec-core}\nThe compiler generates crisp self-contained review bundles with exact anchor markers.\n\n## Deprecated Plan {#sec-old}\nThis section will be removed in version two after annotation.\n\n![Evidence](./assets/shot.png)\n",
        encoding="utf-8",
    )
    rc1, pub1 = compiler.cmd_publish(
        md_file=str(v1_md), paths=paths, project="demo", slug="golden", date_str="2027-01-01", no_ingest=True
    )
    assert rc1 == 0
    bid = pub1["bundle_id"]

    # Inject two open comments on v1 (one on sec-core, one on sec-old)
    c_obj = compiler.load_comments(bdir, bid)
    c_obj["comments"] = [
        {
            "short_id": "#1",
            "uid": "u-gp-1",
            "block_id": "sec-core",
            "version": 1,
            "author": "reviewer",
            "assignee": "agent",
            "events": [{"event_uid": "e-gp-1", "ts": "2027-01-01T00:00:00Z", "state": "waiting", "actor": "reviewer", "note": "Clarify compiler details"}],
        },
        {
            "short_id": "#2",
            "uid": "u-gp-2",
            "block_id": "sec-old",
            "version": 1,
            "author": "reviewer",
            "assignee": "agent",
            "events": [{"event_uid": "e-gp-2", "ts": "2027-01-01T00:00:01Z", "state": "waiting", "actor": "reviewer", "note": "Check deprecated section"}],
        },
    ]
    compiler.atomic_write_json(bdir / "comments.json", c_obj)

    # Publish v2: modifies sec-core, removes sec-old
    v2_dir = bdir / "v2"
    (v2_dir / "assets").mkdir(parents=True)
    shutil.copy2(str(v1_dir / "assets" / "shot.png"), str(v2_dir / "assets" / "shot.png"))
    v2_md = v2_dir / "report.md"
    v2_md.write_text(
        "---\nschema: agents-reports/report/v1\ntitle: Golden Path Spec\nstatus: reviewing\ntldr:\n  - \"Golden summary updated\"\n---\n\n## Core Pipeline {#sec-core}\nThe compiler generates crisp self-contained review bundles with exact anchor markers and deterministic two-pass diffs.\n\n![Evidence](./assets/shot.png)\n",
        encoding="utf-8",
    )
    rc2, _ = compiler.cmd_publish(
        md_file=str(v2_md), paths=paths, project="demo", slug="golden", date_str="2027-01-01", delta=["Updated core pipeline"], no_ingest=True
    )
    assert rc2 == 0

    # Export isolated standalone.html into a totally separate folder
    isolated_dir = tmp_path / "isolated_export_box"
    isolated_html = isolated_dir / "standalone.html"
    rc_exp, _ = compiler.cmd_export_standalone(bundle_id=bid, paths=paths, out_path=str(isolated_html), redact=True)
    assert rc_exp == 0

    with sync_playwright() as p:
        browser = _launch_browser(p)
        context = browser.new_context()
        try:
            # 1. Golden Path #6a: Shelf shows NEW v2 badge before report is opened
            pg = context.new_page()
            errors: List[str] = []
            pg.on("pageerror", lambda err: errors.append(str(err)))
            pg.goto((tmp_path / "reports" / "index.html").resolve().as_uri(), wait_until="domcontentloaded")
            assert pg.locator(".new-ver-badge").count() >= 1
            assert "v2" in (pg.locator(".new-ver-badge").first.text_content() or "")

            # 2. Golden Path #6b: Opening view.html renders stillToJudge bar with both Changed & Gone tags
            pg.goto((bdir / "view.html").resolve().as_uri(), wait_until="domcontentloaded")
            assert pg.locator("#still-to-judge-bar").is_visible()
            assert pg.locator(".stj-tag.is-changed").count() >= 1
            assert pg.locator(".stj-tag.is-gone").count() >= 1

            # 3. Golden Path #5: TextQuoteSelector highlight over file:// persists across reload
            pg.evaluate(
                """() => {
                  const p = document.querySelector('#a2ui-surface-root .spec-body p');
                  const tn = p.firstChild;
                  const idx = tn.nodeValue.indexOf('exact anchor markers');
                  const r = document.createRange();
                  r.setStart(tn, idx);
                  r.setEnd(tn, idx + 'exact anchor markers'.length);
                  const sel = window.getSelection();
                  sel.removeAllRanges();
                  sel.addRange(r);
                  document.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
                }"""
            )
            pg.locator("#btn-sel-mark").click()
            draft_raw = pg.evaluate("() => localStorage.getItem('ar-draft::demo/2027-01-01_golden')")
            draft = json.loads(draft_raw)
            assert len(draft["marks"]) == 1
            mk = draft["marks"][0]
            assert mk["exact"] == "exact anchor markers"
            assert len(mk["prefix"]) > 0 and len(mk["suffix"]) > 0

            pg.reload(wait_until="domcontentloaded")
            assert pg.locator("mark.user-mark").count() >= 1
            assert errors == []

            # 4. Shelf now has 0 NEW v2 badges after v2 was opened
            pg.goto((tmp_path / "reports" / "index.html").resolve().as_uri(), wait_until="domcontentloaded")
            assert pg.locator(".new-ver-badge").count() == 0

            # 5. W2-4 browser check: isolated standalone.html over file:// loads image + 0 errors
            pg2 = context.new_page()
            errs2: List[str] = []
            pg2.on("pageerror", lambda err: errs2.append(str(err)))
            pg2.goto(isolated_html.resolve().as_uri(), wait_until="domcontentloaded")
            img_ok = pg2.evaluate(
                """() => {
                  const imgs = Array.from(document.querySelectorAll('#a2ui-surface-root img'));
                  return imgs.length > 0 && imgs.every((i) => i.complete && i.naturalWidth > 0 && i.src.startsWith('data:image/'));
                }"""
            )
            assert img_ok is True
            assert errs2 == []
        finally:
            context.close()
            browser.close()


def test_trilingual_i18n_key_parity_and_normalize() -> None:
    """Verify en / zh-Hant / zh-Hans dictionaries have 100% identical keys and clean locale normalization."""
    from agents_reports import i18n

    assert set(i18n.EN_STRINGS.keys()) == set(i18n.ZH_HANT_STRINGS.keys())
    assert set(i18n.EN_STRINGS.keys()) == set(i18n.ZH_HANS_STRINGS.keys())
    assert i18n.normalize_locale("zh-CN") == "zh-Hans"
    assert i18n.normalize_locale("zh_hans") == "zh-Hans"
    assert i18n.normalize_locale("zh-TW") == "zh-Hant"
    assert i18n.normalize_locale("zh") == "zh-Hant"
    assert i18n.normalize_locale("en-US") == "en"
    bundles = i18n.get_all_bundles()
    assert set(bundles.keys()) == {"en", "zh-Hant", "zh-Hans"}
    assert bundles["zh-Hant"]["tab_session"] == "依會話"
    assert bundles["zh-Hans"]["tab_session"] == "按会话"
    assert bundles["en"]["tab_session"] == "By Session"


@pytest.mark.skipif(not HAS_PLAYWRIGHT, reason="playwright not installed in active interpreter")
def test_playwright_trilingual_live_switch_shelf_and_view(tmp_path: Path) -> None:
    """Verify #btn-lang-toggle cycles zh-Hant -> zh-Hans -> en live on shelf & view.html with 0 errors and localStorage sync."""
    paths = compiler.get_paths(reports_dir=str(tmp_path / "reports"), cache_dir=str(tmp_path / "cache"))
    v1_md = tmp_path / "reports" / "demo" / "2027-01-01_i18n-live" / "v1" / "report.md"
    v1_md.parent.mkdir(parents=True)
    v1_md.write_text(
        "---\nschema: agents-reports/report/v1\ntitle: Trilingual Live Test\nstatus: reviewing\ntldr:\n  - \"Check 3-language live toggle\"\n---\n\n## Intro\nHello trilingual world.\n",
        encoding="utf-8",
    )
    rc, _ = compiler.cmd_publish(
        md_file=str(v1_md), paths=paths, project="demo", slug="i18n-live", date_str="2027-01-01", no_ingest=True, locale="zh-Hant"
    )
    assert rc == 0
    idx_text = (tmp_path / "reports" / "index.html").read_text(encoding="utf-8")
    assert "fetch(" not in idx_text

    with sync_playwright() as p:
        browser = _launch_browser(p)
        ctx = browser.new_context()
        try:
            pg = ctx.new_page()
            errs: List[str] = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.goto((tmp_path / "reports" / "index.html").resolve().as_uri(), wait_until="domcontentloaded")
            assert pg.locator("#btn-lang-toggle").text_content() == "繁"
            assert pg.locator("button[data-tab='session']").text_content() == "依會話"
            # Switch 繁 -> 简
            pg.locator("#btn-lang-toggle").click()
            assert pg.locator("#btn-lang-toggle").text_content() == "简"
            assert pg.locator("button[data-tab='session']").text_content() == "按会话"
            assert pg.evaluate("() => localStorage.getItem('ar-locale')") == "zh-Hans"
            # Navigate to view.html -> inherits zh-Hans automatically from localStorage!
            pg.goto((tmp_path / "reports" / "demo" / "2027-01-01_i18n-live" / "view.html").resolve().as_uri(), wait_until="domcontentloaded")
            assert pg.locator("#btn-lang-toggle").text_content() == "简"
            assert pg.locator("label[for='lt-toc']").text_content() == "大纲"
            # Switch 简 -> EN
            pg.locator("#btn-lang-toggle").click()
            assert pg.locator("#btn-lang-toggle").text_content() == "EN"
            assert pg.locator("label[for='lt-toc']").text_content() == "Outline"
            assert errs == []
        finally:
            ctx.close()
            browser.close()


def test_bridge_server_bind_avoids_blocking_getfqdn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS CI regression: BridgeServer.server_bind must not call socket.getfqdn() (35s reverse-DNS stall)."""
    reports_root = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    reports_root.mkdir()
    cache_dir.mkdir()

    def _forbid_getfqdn(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("BridgeServer.server_bind() must not invoke blocking socket.getfqdn()")

    monkeypatch.setattr(socket, "getfqdn", _forbid_getfqdn)
    srv = bridge.BridgeServer(
        ("127.0.0.1", 0),
        bridge.BridgeHandler,
        token="test-bind-token-123456",
        reports_root=reports_root,
        cache_dir=cache_dir,
    )
    try:
        assert srv.server_name == "127.0.0.1"
        assert srv.server_port > 0
    finally:
        srv.server_close()


def test_p1_4_signal_shutdown_non_blocking_while_sse_lock_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P1-4: SIGTERM handler must not acquire sse_lock synchronously on the main thread (no self-deadlock)."""
    import signal

    reports_root = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    reports_root.mkdir()
    cache_dir.mkdir()

    # 1. Verify signal handler returns immediately and _bg_shutdown starts while main thread still holds server.sse_lock
    handler_returned = threading.Event()
    bg_entered_close = threading.Event()
    lock_held_when_bg_entered = False
    orig_serve_forever = bridge.BridgeServer.serve_forever
    orig_close_all_sse = bridge.BridgeServer.close_all_sse

    def _wrapped_close_all_sse(self_srv: bridge.BridgeServer, reason: str = "idle-shutdown") -> None:
        nonlocal lock_held_when_bg_entered
        lock_held_when_bg_entered = self_srv.sse_lock.locked()
        bg_entered_close.set()
        orig_close_all_sse(self_srv, reason)

    def _serve_and_self_signal(self_srv: bridge.BridgeServer, poll_interval: float = 0.5) -> None:
        with self_srv.sse_lock:
            os.kill(os.getpid(), signal.SIGTERM)
            assert bg_entered_close.wait(timeout=3.0), "_bg_shutdown did not start while sse_lock was held"
            assert lock_held_when_bg_entered is True
            handler_returned.set()
        orig_serve_forever(self_srv, poll_interval=0.05)

    monkeypatch.setattr(bridge.BridgeServer, "close_all_sse", _wrapped_close_all_sse)
    monkeypatch.setattr(bridge.BridgeServer, "serve_forever", _serve_and_self_signal)
    old_sigterm = signal.getsignal(signal.SIGTERM)
    old_sigint = signal.getsignal(signal.SIGINT)
    try:
        rc = bridge.run_server(
            reports_root=reports_root,
            cache_dir=cache_dir,
            host="127.0.0.1",
            port=0,
            idle_timeout_sec=0,
        )
        assert rc == 0
        assert handler_returned.is_set()
        assert bg_entered_close.is_set()
        assert lock_held_when_bg_entered is True
    finally:
        signal.signal(signal.SIGTERM, old_sigterm)
        signal.signal(signal.SIGINT, old_sigint)


def test_p1_4_subprocess_sigterm_closes_sse_cleanly(tmp_path: Path) -> None:
    """P1-4 E2E: Sending SIGTERM to live bridge closes active SSE clients with idle-shutdown and exits rc=0."""
    import signal

    reports_root = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    stderr_log = tmp_path / "bridge_stderr.log"
    reports_root.mkdir()
    cache_dir.mkdir()

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    with stderr_log.open("wb") as err_fh:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "agents_reports",
                "serve",
                "--reports-dir",
                str(reports_root),
                "--cache-dir",
                str(cache_dir),
                "--port",
                str(port),
                "--idle-timeout",
                "0",
            ],
            stdout=subprocess.DEVNULL,
            stderr=err_fh,
        )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err_txt = stderr_log.read_text(encoding="utf-8", errors="replace")
                pytest.fail(f"Bridge exited early (rc={proc.returncode}): {err_txt}")
            try:
                st, _ = _http_json("GET", f"{base_url}/api/health", timeout=0.5)
                if st == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            err_txt = stderr_log.read_text(encoding="utf-8", errors="replace")
            pytest.fail(f"Bridge failed to start within 15s (poll={proc.poll()}): {err_txt}")

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        stream = opener.open(f"{base_url}/api/events", timeout=10.0)
        try:
            header_lines: List[bytes] = []
            while len(header_lines) < 16:
                line = stream.readline()
                if not line:
                    break
                header_lines.append(line)
                if b"ready" in line:
                    break
            assert any(b"ready" in ln for ln in header_lines), f"Missing ready event: {header_lines!r}"

            proc.send_signal(signal.SIGTERM)
            shutdown_seen = False
            tail_lines: List[bytes] = []
            while len(tail_lines) < 32:
                line = stream.readline()
                if not line:
                    break
                tail_lines.append(line)
                if b"event: idle-shutdown" in line:
                    shutdown_seen = True
                    break
            assert shutdown_seen, f"Missing event: idle-shutdown in SSE stream: {tail_lines!r}"
        finally:
            stream.close()

        rc = proc.wait(timeout=10.0)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


def test_p1_5_sse_eviction_and_i18n_static_guards() -> None:
    """Headless CI guard for P1-5 SSE eviction handling and f1357db trilingual i18n fixes (runs without Playwright)."""
    from agents_reports import i18n

    assets_dir = REPO_ROOT / "src" / "agents_reports" / "assets"
    ar_shell_js = (assets_dir / "ar_shell.js").read_text(encoding="utf-8")
    view_js = (assets_dir / "view.js").read_text(encoding="utf-8")
    md_editor_js = (assets_dir / "md_editor.js").read_text(encoding="utf-8")
    compiler_py = (REPO_ROOT / "src" / "agents_reports" / "compiler.py").read_text(encoding="utf-8")

    # P1-5: evicted must close locally without marking global dormant (unified in ar_shell.js)
    assert 'es.addEventListener("evicted", () => done(false, "evicted"));' in ar_shell_js
    assert 'type === "idle-shutdown" || type === "evicted"' not in ar_shell_js
    assert 'type === "idle-shutdown" || type === "evicted"' not in view_js

    # i18n gaps: distinct resolved status key, sidebar dedup, md_editor recent list refresh, lightbox zoom data-i18n
    for loc, expected_resolved in (("en", "Resolved"), ("zh-Hant", "已解決"), ("zh-Hans", "已解决")):
        bundle = i18n.get_strings(loc)
        assert bundle["resolved"] == expected_resolved
        assert bundle["resolved"] != bundle["resolve"]
    assert 'tr("resolved", "Resolved")' in view_js
    assert "renderMultiSessionSidebar();" in view_js
    assert "if (el.lightbox && el.lightbox.open) renderLightboxStage();" in view_js
    assert "renderRecentList(recInp ? recInp.value : \"\");" in md_editor_js
    assert 'id="btn-lightbox-zoom" data-i18n="zoom_fit"' in compiler_py


@pytest.mark.skipif(not HAS_PLAYWRIGHT, reason="playwright not installed in active interpreter")
def test_p1_5_playwright_sse_eviction_does_not_poison_dormant_and_i18n_fixes(tmp_path: Path) -> None:
    """P1-5 + i18n gaps: SSE evicted must NOT set global ar-sse-dormant-origin; verify resolved label, zoom_fit, sidebar listener dedup, and md_editor recent list i18n."""
    srv, thread, base_url, _token = _start_test_bridge(tmp_path)
    try:
        paths = compiler.get_paths(reports_dir=str(tmp_path / "reports"), cache_dir=str(tmp_path / "cache"))
        v1_md = tmp_path / "reports" / "demo" / "2027-01-01_evict-i18n" / "v1" / "report.md"
        v1_md.parent.mkdir(parents=True)
        v1_md.write_text(
            "---\nschema: agents-reports/report/v1\ntitle: Eviction & i18n Check\nstatus: reviewing\ntldr:\n  - \"Verify evicted SSE and trilingual polish\"\n---\n\n## Section One\nBody paragraph.\n",
            encoding="utf-8",
        )
        rc, pub = compiler.cmd_publish(
            md_file=str(v1_md), paths=paths, project="demo", slug="evict-i18n", date_str="2027-01-01", no_ingest=True, locale="zh-Hant"
        )
        assert rc == 0
        bid = pub["bundle_id"]
        bdir = tmp_path / "reports" / bid

        # Add a resolved comment with a resolution note distinct from the opening note
        c_obj = compiler.load_comments(bdir, bid)
        c_obj["comments"] = [{
            "short_id": "#1",
            "uid": "u-res-1",
            "block_id": "section-one",
            "version": 1,
            "author": "reviewer",
            "assignee": "agent",
            "events": [
                {"event_uid": "e-res-1", "ts": "2027-01-01T00:00:00Z", "state": "waiting", "actor": "reviewer", "note": "Initial question"},
                {"event_uid": "e-res-2", "ts": "2027-01-01T00:01:00Z", "state": "resolved", "actor": "agent", "note": "Fixed in v1"},
            ],
        }]
        compiler.atomic_write_json(bdir / "comments.json", c_obj)
        rc2, _ = compiler.cmd_publish(
            md_file=str(v1_md), paths=paths, project="demo", slug="evict-i18n", date_str="2027-01-01", no_ingest=True, locale="zh-Hant"
        )
        assert rc2 == 0
        assert 'id="btn-lightbox-zoom" data-i18n="zoom_fit"' in (bdir / "view.html").read_text(encoding="utf-8")

        md_doc = tmp_path / "standalone_i18n.md"
        md_doc.write_text("# Standalone Doc\n\nHello i18n.\n", encoding="utf-8")

        view_url = f"{base_url}/reports/{bid}/view.html"
        shelf_url = f"{base_url}/reports/"
        md_url = f"{base_url}/md?path={urllib.parse.quote(str(md_doc))}"

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with sync_playwright() as p:
            browser = _launch_browser(p)
            ctx1 = browser.new_context()
            ctx2 = browser.new_context()
            extra_streams = []
            try:
                # 1. Open view.html in ctx1 -> becomes SSE client #1
                pg1 = ctx1.new_page()
                errs: List[str] = []
                pg1.on("pageerror", lambda e: errs.append(str(e)))
                pg1.goto(view_url, wait_until="domcontentloaded")
                time.sleep(0.4)

                # Open 2 more SSE connections to force eviction of pg1 (MAX_SSE_CLIENTS = 2)
                for _ in range(2):
                    sp = opener.open(f"{base_url}/api/events", timeout=3.0)
                    _ = sp.readline() + sp.readline() + sp.readline() + sp.readline()
                    extra_streams.append(sp)
                time.sleep(0.4)

                # P1-5: pg1 was evicted, yet localStorage ar-sse-dormant-origin MUST remain null!
                dormant_val = pg1.evaluate("() => localStorage.getItem('ar-sse-dormant-origin')")
                assert dormant_val is None, f"Eviction wrongly poisoned dormant flag: {dormant_val}"
                lbl = pg1.locator("#draft-status-label").text_content() or ""
                assert "dormant" not in lbl.lower() and "休眠" not in lbl

                # Also verify shelf.js does not mark dormant on eviction
                pg_shelf = ctx2.new_page()
                pg_shelf.goto(shelf_url, wait_until="domcontentloaded")
                time.sleep(0.4)
                for _ in range(2):
                    sp = opener.open(f"{base_url}/api/events", timeout=3.0)
                    _ = sp.readline() + sp.readline() + sp.readline() + sp.readline()
                    extra_streams.append(sp)
                time.sleep(0.4)
                assert pg_shelf.evaluate("() => localStorage.getItem('ar-sse-dormant-origin')") is None

                # 2. Verify i18n fixes on view.html (resolved prefix, #btn-lightbox-zoom, no duplicate sidebar listeners)
                pg1.locator("#btn-toggle-rail").click()
                pg1.locator("label[for='cf-all']").click()
                res_txt_hant = pg1.locator(".comment-resolution").first.text_content() or ""
                assert res_txt_hant.startswith("已解決:"), f"Expected 已解決:, got {res_txt_hant!r}"
                assert pg1.locator("#btn-lightbox-zoom").text_content() == "縮放：適配"

                # Switch 繁 -> 简
                pg1.locator("#btn-lang-toggle").click()
                res_txt_hans = pg1.locator(".comment-resolution").first.text_content() or ""
                assert res_txt_hans.startswith("已解决:"), f"Expected 已解决:, got {res_txt_hans!r}"
                assert pg1.locator("#btn-lightbox-zoom").text_content() == "缩放：适配"

                # Switch 简 -> EN
                pg1.locator("#btn-lang-toggle").click()
                res_txt_en = pg1.locator(".comment-resolution").first.text_content() or ""
                assert res_txt_en.startswith("Resolved:"), f"Expected Resolved:, got {res_txt_en!r}"
                assert pg1.locator("#btn-lightbox-zoom").text_content() == "Zoom: Fit"

                # 3. Verify md_editor.js updates renderRecentList() on locale switch + no dormant on eviction
                pg_md = ctx1.new_page()
                pg_md.goto(md_url, wait_until="domcontentloaded")
                time.sleep(0.4)
                for _ in range(2):
                    sp = opener.open(f"{base_url}/api/events", timeout=3.0)
                    _ = sp.readline() + sp.readline() + sp.readline() + sp.readline()
                    extra_streams.append(sp)
                time.sleep(0.4)
                assert pg_md.evaluate("() => localStorage.getItem('ar-sse-dormant-origin')") is None

                # Filter recent list to an unmatched query so empty-state text renders
                pg_md.locator("#lbl-recent-tab").click()
                pg_md.locator("#md-recent-search").fill("__no_such_file__")
                assert "No other recent files." in (pg_md.locator("#md-recent-list").text_content() or "")
                pg_md.locator("#btn-lang-toggle").click()  # EN -> zh-Hant
                assert "尚無其他最近檔案。" in (pg_md.locator("#md-recent-list").text_content() or "")
                pg_md.locator("#btn-lang-toggle").click()  # zh-Hant -> zh-Hans
                assert "暂无其他最近文件。" in (pg_md.locator("#md-recent-list").text_content() or "")
                assert errs == []
            finally:
                for sp in extra_streams:
                    try:
                        sp.close()
                    except Exception:
                        pass
                ctx1.close()
                ctx2.close()
                browser.close()
    finally:
        srv.close_all_sse("idle-shutdown")
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)
