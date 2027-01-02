"""Stage 1 (v0.2.1) security, CAS concurrency, TextQuote/diff, layout & SSE regression gates."""
from __future__ import annotations

import base64
import http.client
import json
import os
import socket
import threading
import time
import urllib.parse
from pathlib import Path

from agents_reports import bridge, compiler, diff_engine
from agents_reports.hooks import DefaultBridgeHooks

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _start_server(tmp_path: Path, *, hooks=None):
    reports_root = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    docs_dir = tmp_path / "docs"
    reports_root.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    docs_dir.mkdir(parents=True, exist_ok=True)
    token = "test-stage1-token-" + "a" * 24
    eff_hooks = hooks or DefaultBridgeHooks()
    srv = bridge.BridgeServer(
        ("127.0.0.1", 0),
        bridge.BridgeHandler,
        token=token,
        reports_root=reports_root,
        allowed_dirs=[reports_root, docs_dir],
        cache_dir=cache_dir,
        hooks=eff_hooks,
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t, token, reports_root, cache_dir, docs_dir


def _http_req(port: int, method: str, path: str, *, token: str = "", body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": f"127.0.0.1:{port}"}
    if token:
        headers["X-AR-Token"] = token
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(raw.decode("utf-8"))
    except Exception:
        return resp.status, raw.decode("utf-8", errors="replace")


def test_compiler_blocks_outside_file_copy_and_svg_exfil(tmp_path: Path) -> None:
    """P0-1: cmd_publish & compile_report_body never copy or base64-inline files outside workspace/version_dir."""
    outside = tmp_path / "outside_secret_zone"
    outside.mkdir()
    (outside / "secret_creds.txt").write_text("SECRET_API_KEY=sk-live-SUPERSECRET999\n", encoding="utf-8")
    (outside / "top_secret.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'><text>TOPSECRET_SVG</text></svg>", encoding="utf-8")

    ws = tmp_path / "workspace"
    ws.mkdir()
    md = ws / "draft.md"
    md.write_text(
        "---\n"
        "schema: agents-reports/report/v1\n"
        "title: Confinement Check\n"
        "status: reviewing\n"
        "tldr:\n"
        '  - "Verify outside image traversal is blocked."\n'
        "---\n\n"
        "## Section 1 {#blk-1}\n\n"
        "![txt](../outside_secret_zone/secret_creds.txt)\n"
        "![svg](../outside_secret_zone/top_secret.svg)\n\n"
        "Inline code example should not be parsed as image: `![](../outside_secret_zone/nonexistent.png)`\n",
        encoding="utf-8",
    )
    paths = compiler.get_paths(reports_dir=str(tmp_path / "reports"), cache_dir=str(tmp_path / "cache"))
    rc, res = compiler.cmd_publish(
        md_file=str(md), paths=paths, project="sec", slug="confinement", date_str="2027-01-02", no_ingest=True
    )
    assert rc == 0 and res["ok"] is True
    bdir = tmp_path / "reports" / "sec" / "2027-01-02_confinement"
    assert not (bdir / "v1" / "assets" / "secret_creds.txt").exists()
    assert not (bdir / "v1" / "assets" / "top_secret.svg").exists()
    view_html = (bdir / "view.html").read_text(encoding="utf-8")
    assert "TOPSECRET_SVG" not in view_html
    assert base64.b64encode(b"TOPSECRET_SVG").decode("ascii") not in view_html
    assert "SUPERSECRET999" not in view_html


def test_random_template_markers_no_dos(tmp_path: Path) -> None:
    """P0-1: Literal template marker strings inside Markdown never crash publish or /md."""
    srv, t, token, reports_root, cache_dir, docs_dir = _start_server(tmp_path)
    try:
        paths = compiler.get_paths(reports_dir=str(reports_root), cache_dir=str(cache_dir))
        evil_md = docs_dir / "markers.md"
        evil_md.write_text(
            "---\nschema: agents-reports/report/v1\ntitle: Marker Check\nstatus: reviewing\n"
            'tldr:\n  - "Contains marker literals."\n---\n\n'
            "## Markers {#blk-m}\n\n"
            "Literal markers: `__AR_BAKED_STATE_DATA__`, `__AR_ASSET_POOL_DATA__`, `__AR_MD_CONFIG_DATA__`.\n",
            encoding="utf-8",
        )
        rc, res = compiler.cmd_publish(
            md_file=str(evil_md), paths=paths, project="sec", slug="markers", date_str="2027-01-02", strict=True, no_ingest=True
        )
        assert rc == 0 and res["ok"] is True

        st, html_body = _http_req(srv.server_port, "GET", f"/md?path={urllib.parse.quote(str(evil_md))}", token=token)
        assert st == 200
        assert "__AR_MD_CONFIG_DATA__" in html_body
    finally:
        srv.close_all_sse("idle-shutdown")
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def test_comment_and_pin_sanitization_blocks_xss(tmp_path: Path) -> None:
    """P0-1: Untrusted version/pin fields are coerced/stripped at persistence and escaped in view.js."""
    base = compiler.load_comments(tmp_path, "sec/2027-01-02_xss")
    patch = {
        "schema": compiler.SCHEMA_PATCH,
        "bundle_id": "sec/2027-01-02_xss",
        "owner_seq": 2,
        "comments": [
            {
                "short_id": "#1",
                "uid": "u-xss-1",
                "block_id": "blk-tldr",
                "version": '1<img src=x onerror="window.__XSS=1">',
                "assignee": "agent",
                "pin": {
                    "asset": "img-1",
                    "x": '10%"><img src=x onerror="window.__XSS=1">',
                    "y": 50,
                    "box": {"x": '0"/><svg onload="window.__XSS=1">', "y": 1, "w": 20, "h": 20},
                    "strokes": [[['1"/><svg onload=1>', 2], [3, 4]]],
                },
                "events": [{"event_uid": "e-1", "ts": "2027-01-02T00:00:00Z", "state": "waiting", "actor": "reviewer", "note": "check"}],
            }
        ],
    }
    merged, _ = compiler.merge_comments_patch(base, patch)
    c = merged["comments"][0]
    assert c["version"] == 1
    assert "x" not in (c.get("pin") or {})
    assert "box" not in (c.get("pin") or {})
    assert "strokes" not in (c.get("pin") or {})

    view_js = (Path(__file__).resolve().parents[1] / "src" / "agents_reports" / "assets" / "view.js").read_text(encoding="utf-8")
    assert "v${safeNum(c.version)}${esc(pinTxt)}" in view_js
    assert 'x="${safeNum(b.x)}"' in view_js


def test_standalone_redact_closes_all_13_leak_vectors(tmp_path: Path, monkeypatch) -> None:
    """P0-2: --standalone --redact blocks bare home, file://, %2F, C:\\\\, /private/var/folders, /Volumes, HTML comments, env vars, project name, secrets, private IPs."""
    monkeypatch.setenv("AR_REVIEWER", "alice_private_reviewer")
    monkeypatch.setenv("AR_AGENTS", "internal_bot_alpha,secret_ops_agent")
    paths = compiler.get_paths(reports_dir=str(tmp_path / "reports"), cache_dir=str(tmp_path / "cache"))
    v1_dir = tmp_path / "reports" / "089_SecretProj" / "2027-01-02_redact-all" / "v1"
    (v1_dir / "assets").mkdir(parents=True)
    (v1_dir / "assets" / "ok.png").write_bytes(_TINY_PNG)
    fake_home = "/" + "Users" + "/alice"
    fake_pct = "%2F" + "Users" + "%2Falice%2Fkeys"
    fake_win = "C:\\" + "Users" + "\\alice\\secret.txt"
    fake_sk = "sk-" + "proj-AAAABBBBCCCCDDDDEEEE"
    fake_gh1 = "ghp" + "_1234567890abcdefghij"
    fake_gh2 = "ghp" + "_COMMENTSECRET987654321"
    md = v1_dir / "report.md"
    md.write_text(
        "---\n"
        "schema: agents-reports/report/v1\n"
        "title: Redact Test\n"
        "status: reviewing\n"
        "tldr:\n"
        f'  - "Bare home {fake_home} and URI file://{fake_home}/doc.md"\n'
        "---\n\n"
        "<!-- INTERNAL_HTML_COMMENT_SECRET_999 -->\n\n"
        "## Details {#blk-1}\n\n"
        f"Encoded: {fake_pct}\n"
        f"Windows: {fake_win}\n"
        "Temp: /private/var/folders/xx/abc123/T/leak.log\n"
        "Vol: /Volumes/SecretVault/keys.pem\n\n"
        "```python\n"
        f'API_KEY = "{fake_sk}"\n'
        f'GH_TOK = "{fake_gh1}"\n'
        "```\n\n"
        "![ok](./assets/ok.png)\n",
        encoding="utf-8",
    )
    rc_p, res_p = compiler.cmd_publish(
        md_file=str(md), paths=paths, project="089_SecretProj", slug="redact-all", date_str="2027-01-02", no_ingest=True
    )
    assert rc_p == 0
    bid = res_p["bundle_id"]
    bdir = tmp_path / "reports" / "089_SecretProj" / "2027-01-02_redact-all"
    c_obj = compiler.load_comments(bdir, bid)
    c_obj["decisions"] = {"dec-ip": "Route via 10.0.42.99"}
    c_obj["comments"] = [{
        "short_id": "#1", "uid": "u1", "block_id": "blk-1", "version": 1, "assignee": "agent",
        "quote": f"token {fake_gh2}",
        "events": [{"ts": "2027-01-02T12:00:00+08:00", "state": "waiting", "actor": "alice_private_reviewer", "note": f"check {fake_home}"}],
    }]
    compiler.atomic_write_json(bdir / "comments.json", c_obj)

    out = tmp_path / "out" / "standalone.html"
    rc_e, exp = compiler.cmd_export_standalone(bundle_id=bid, paths=paths, out_path=str(out), redact=True)
    assert rc_e == 0 and exp["ok"] is True
    html_text = out.read_text(encoding="utf-8")
    for forbidden in (
        fake_home,
        "file://",
        "%2F" + "Users" + "%2Falice",
        "C:\\\\" + "Users" + "\\\\alice",
        "C:\\" + "Users" + "\\alice",
        "/private/var/folders/",
        "/Volumes/SecretVault",
        "INTERNAL_HTML_COMMENT_SECRET_999",
        "089_SecretProj",
        "alice_private_reviewer",
        "internal_bot_alpha",
        "secret_ops_agent",
        fake_sk,
        fake_gh1,
        fake_gh2,
        "10.0.42.99",
    ):
        assert forbidden not in html_text, f"Redaction leaked: {forbidden}"


def test_submit_cas_prevents_stale_v1_unsealing_and_short_id_collision(tmp_path: Path) -> None:
    """P0-3: Stale v1 / frozen sealed / stale rev submits return 409; concurrent merge assigns unique short_ids and preserves marks."""
    srv, t, token, reports_root, cache_dir, docs_dir = _start_server(tmp_path)
    try:
        paths = compiler.get_paths(reports_dir=str(reports_root), cache_dir=str(cache_dir))
        md1 = docs_dir / "r1.md"
        md1.write_text("---\nschema: agents-reports/report/v1\ntitle: CAS Test\nstatus: reviewing\ntldr:\n  - \"v1\"\n---\n\n## S1 {#blk-1}\nBody v1.\n", encoding="utf-8")
        rc1, r1 = compiler.cmd_publish(md_file=str(md1), paths=paths, project="cas", slug="race", date_str="2027-01-02", no_ingest=True)
        assert rc1 == 0
        bid = r1["bundle_id"]

        # Publish v2
        md2 = docs_dir / "r2.md"
        md2.write_text("---\nschema: agents-reports/report/v1\ntitle: CAS Test\nstatus: reviewing\ntldr:\n  - \"v2\"\n---\n\n## S1 {#blk-1}\nBody v2.\n", encoding="utf-8")
        rc2, _ = compiler.cmd_publish(md_file=str(md2), paths=paths, project="cas", slug="race", date_str="2027-01-02", no_ingest=True)
        assert rc2 == 0

        # 1. Stale base_v=1 rejected with 409
        stale_patch = {
            "schema": compiler.SCHEMA_PATCH, "bundle_id": bid, "base_v": 1, "status": "reviewing",
            "owner_seq": 2, "decisions": {"dec-1": "A"}, "comments": [], "marks": [],
        }
        st_stale, res_stale = _http_req(srv.server_port, "POST", "/api/report/submit", token=token, body={"patch": stale_patch, "dispatch": False})
        assert st_stale == 409 and res_stale["reason"] == "stale_version"

        # 2. Valid v2 submit succeeds and increments rev 0 -> 1
        fresh_patch = dict(stale_patch, base_v=2, status="sealed")
        st_ok, res_ok = _http_req(srv.server_port, "POST", "/api/report/submit", token=token, body={"patch": fresh_patch, "dispatch": False, "expected_rev": 0})
        assert st_ok == 200 and res_ok["rev"] == 1 and res_ok["status"] == "sealed"

        # 3. Submitting against sealed bundle without allow_unseal -> 409 (never silently unsealed!)
        unseal_patch = dict(stale_patch, base_v=2, status="reviewing", decisions={"dec-1": "CLOBBER"})
        st_frz, res_frz = _http_req(srv.server_port, "POST", "/api/report/submit", token=token, body={"patch": unseal_patch, "dispatch": False, "expected_rev": 1})
        assert st_frz == 409 and res_frz["reason"] == "bundle_frozen"
        meta_after = json.loads((reports_root / bid / "meta.json").read_text(encoding="utf-8"))
        assert meta_after["status"] == "sealed"

        # 4. Concurrent merge_comments_patch never collides short_id or wipes marks
        base_c = compiler.load_comments(tmp_path / "fresh_merge", bid)
        p_a = {
            "owner_seq": 2,
            "comments": [{"short_id": "#1", "uid": "u-a", "block_id": "blk-1", "version": 2, "assignee": "agent", "events": [{"event_uid": "e-a", "ts": "2027-01-02T00:00:01Z", "state": "waiting", "actor": "r", "note": "A"}]}],
            "marks": [{"id": "mk-a", "block_id": "blk-1", "exact": "Body"}],
        }
        p_b = {
            "owner_seq": 2,
            "comments": [{"short_id": "#1", "uid": "u-b", "block_id": "blk-1", "version": 2, "assignee": "agent", "events": [{"event_uid": "e-b", "ts": "2027-01-02T00:00:02Z", "state": "waiting", "actor": "r", "note": "B"}]}],
            "marks": [{"id": "mk-b", "block_id": "blk-1", "exact": "v2"}],
        }
        m1, _ = compiler.merge_comments_patch(base_c, p_a)
        m2, _ = compiler.merge_comments_patch(m1, p_b)
        sids = sorted(c["short_id"] for c in m2["comments"])
        assert sids == ["#1", "#2"]
        mids = sorted(m["id"] for m in m2["marks"])
        assert mids == ["mk-a", "mk-b"]
    finally:
        srv.close_all_sse("idle-shutdown")
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def test_md_save_cas_rejects_missing_and_same_mtime_clobber(tmp_path: Path) -> None:
    """P0-3: /api/save rejects missing CAS tokens and detects same-mtime content clobbers via expected_sha256."""
    srv, t, token, _reports_root, _cache_dir, docs_dir = _start_server(tmp_path)
    try:
        doc = docs_dir / "note.md"
        doc.write_text("# Original\n", encoding="utf-8")
        st_r, r_data = _http_req(srv.server_port, "GET", f"/api/doc?path={urllib.parse.quote(str(doc))}", token=token)
        assert st_r == 200 and r_data.get("content_sha256")

        # 1. Omitting both expected_mtime_ns and expected_sha256 with force=False -> 409
        st_no_cas, _ = _http_req(srv.server_port, "POST", "/api/save", token=token, body={"path": str(doc), "content": "# Clobber\n", "force": False})
        assert st_no_cas == 409

        # 2. Same-mtime external edit caught by expected_sha256 -> 409
        orig_stat = doc.stat()
        doc.write_text("# Agent concurrent edit\n", encoding="utf-8")
        os.utime(doc, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        st_sha, _ = _http_req(
            srv.server_port, "POST", "/api/save", token=token,
            body={"path": str(doc), "content": "# Human stale\n", "expected_mtime_ns": r_data["mtime_ns"], "expected_sha256": r_data["content_sha256"]},
        )
        assert st_sha == 409
        assert doc.read_text(encoding="utf-8") == "# Agent concurrent edit\n"
    finally:
        srv.close_all_sse("idle-shutdown")
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def test_md_promote_propagates_hooks_and_blocked_segments(tmp_path: Path) -> None:
    """P0-5 / D1: /api/md/promote propagates custom BridgeHooks (meta_prefix, locale) and extra_blocked_segments."""
    class CustomHooks(DefaultBridgeHooks):
        meta_prefix = "host"
        locale = "zh-Hant"
        extra_blocked_segments = (".secret_host",)

    srv, t, token, reports_root, _cache_dir, docs_dir = _start_server(tmp_path, hooks=CustomHooks())
    try:
        secret_dir = docs_dir / ".secret_host"
        secret_dir.mkdir()
        (secret_dir / "leak.png").write_bytes(_TINY_PNG)
        doc = docs_dir / "promote_me.md"
        doc.write_text("# Promote Target\n\n![leak](./.secret_host/leak.png)\n\nBody text.\n", encoding="utf-8")

        st, res = _http_req(srv.server_port, "POST", "/api/md/promote", token=token, body={"path": str(doc)})
        assert st == 200 and res["ok"] is True
        bdir = reports_root / res["bundle_id"]
        assert not (bdir / "v1" / "assets" / "leak.png").exists()
        view_html = (bdir / "view.html").read_text(encoding="utf-8")
        assert '"bridge_meta_prefix": "host"' in view_html
        assert '"locale": "zh-Hant"' in view_html
    finally:
        srv.close_all_sse("idle-shutdown")
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def test_enametoolong_and_sse_slot_cleanup(tmp_path: Path) -> None:
    """P0-5: Ultra-long paths return 403 without path leak; closed SSE clients release server slots in <1.5s."""
    srv, t, token, _reports_root, _cache_dir, docs_dir = _start_server(tmp_path)
    try:
        long_path = str(docs_dir / ("a" * 5000 + ".md"))
        st_md, body_md = _http_req(srv.server_port, "GET", f"/md?path={urllib.parse.quote(long_path)}", token=token)
        assert st_md == 403 and isinstance(body_md, dict) and str(tmp_path) not in str(body_md)

        # Open SSE via raw socket, read ready frame, close socket abruptly
        sock = socket.create_connection(("127.0.0.1", srv.server_port), timeout=3)
        sock.sendall(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{srv.server_port}\r\n\r\n".encode("ascii"))
        buf = b""
        t_end = time.monotonic() + 2.0
        while b"event: ready" not in buf and time.monotonic() < t_end:
            buf += sock.recv(512)
        assert b"event: ready" in buf
        st_h1, h1 = _http_req(srv.server_port, "GET", "/api/health")
        assert st_h1 == 200 and h1["active_sse_clients"] == 1
        sock.close()

        deadline = time.monotonic() + 2.0
        cleared = False
        while time.monotonic() < deadline:
            _, h2 = _http_req(srv.server_port, "GET", "/api/health")
            if h2["active_sse_clients"] == 0:
                cleared = True
                break
            time.sleep(0.1)
        assert cleared, "Closed SSE client slot lingered beyond 2s (zombie slot regression)"
    finally:
        srv.close_all_sse("idle-shutdown")
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def test_diff_short_token_does_not_suppress_gone_and_shelf_auto_heal(tmp_path: Path) -> None:
    """P0-4 & D2: Deleting annotated block with short quote 'PASS' keeps gone=True; update_catalog_entry auto-heals stale index.html."""
    old_ir = [
        {"block_id": "blk-keep", "kind": "section", "title": "Keep", "text": "Status is PASS here.", "norm_hash": "h1"},
        {"block_id": "blk-del", "kind": "section", "title": "Delete Me", "text": "Critical check PASS.", "norm_hash": "h2"},
    ]
    new_ir = [
        {"block_id": "blk-keep", "kind": "section", "title": "Keep", "text": "Status is PASS here.", "norm_hash": "h1"},
    ]
    d = diff_engine.diff_blocks_ir(old_ir, new_ir, annotated_block_ids={"blk-del"}, annotated_quotes={"blk-del": ["PASS"]})
    assert d["counts"]["gone"] == 1
    assert any(it["old_block_id"] == "blk-del" and it["gone"] is True for it in d["items"])

    # Auto-heal stale index.html
    paths = compiler.get_paths(reports_dir=str(tmp_path / "reports"), cache_dir=str(tmp_path / "cache"))
    md = tmp_path / "doc.md"
    md.write_text("---\nschema: agents-reports/report/v1\ntitle: AutoHeal\nstatus: reviewing\ntldr:\n  - \"ok\"\n---\n\n## S1\nBody.\n", encoding="utf-8")
    (tmp_path / "reports").mkdir(parents=True)
    idx = tmp_path / "reports" / "index.html"
    idx.write_text("<!DOCTYPE html><html><body>STALE_LEGACY_INDEX</body></html>", encoding="utf-8")
    rc, _ = compiler.cmd_publish(md_file=str(md), paths=paths, project="p", slug="heal", date_str="2027-01-02", no_ingest=True)
    assert rc == 0
    healed = idx.read_text(encoding="utf-8")
    assert "STALE_LEGACY_INDEX" not in healed
    assert "<!-- ar-shelf-rev:" in healed
    assert "fetch(" not in healed


def test_p0_css_and_shelf_sse_static_invariants() -> None:
    """P0-5: Verify <=860px specificity fix, .l-foot wrap, .btn-link nowrap, and ar_shell/shelf payload relay + zero fetch(."""
    assets = Path(__file__).resolve().parents[1] / "src" / "agents_reports" / "assets"
    css = (assets / "shared.css").read_text(encoding="utf-8")
    shelf_js = (assets / "shelf.js").read_text(encoding="utf-8")
    ar_shell_js = (assets / "ar_shell.js").read_text(encoding="utf-8")
    assert ".shelf-shell, .workbench-3, .workbench-3.rail-open" in css
    assert "flex-wrap: wrap;" in css
    assert "white-space: nowrap; flex-shrink: 0;" in css
    assert "fetch(" not in shelf_js
    assert "fetch(" not in ar_shell_js
    assert "relay(evName, e.data)" in ar_shell_js
    assert '"bundle_updated"' in shelf_js
    assert "if (isUnloading) { done(false); return; }" in ar_shell_js
