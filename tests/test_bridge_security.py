"""Security and functional tests for the 127.0.0.1 loopback bridge."""
from __future__ import annotations

import base64
import http.client
import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image

from agents_reports import bridge, compiler


def _make_png_bytes(w: int = 32, h: int = 24) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (26, 86, 219)).save(buf, format="PNG")
    return buf.getvalue()


def _start_test_server(
    tmp_path: Path,
    *,
    allow_dirs: list[Path] | None = None,
    on_submit_cmd: str | None = None,
):
    reports_root = tmp_path / "reports"
    cache_dir = tmp_path / "cache"
    reports_root.mkdir(exist_ok=True)
    cache_dir.mkdir(exist_ok=True)
    paths = compiler.get_paths(reports_dir=str(reports_root), cache_dir=str(cache_dir))

    rc_i, md_p = compiler.cmd_init(project="demo", slug="sec-check", date_str="2026-12-29", paths=paths)
    assert rc_i == 0
    rc_p, _ = compiler.cmd_publish(md_file=md_p, paths=paths, no_ingest=True)
    assert rc_p == 0

    token = "test-ar-bridge-token-0123456789abcdef"
    srv = bridge.BridgeServer(
        ("127.0.0.1", 0),
        bridge.BridgeHandler,
        token=token,
        reports_root=reports_root,
        allowed_dirs=allow_dirs,
        cache_dir=cache_dir,
        on_submit_cmd=on_submit_cmd,
    )
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    return srv, token, reports_root, "demo/2026-12-29_sec-check"


def _raw_http(port: int, method: str, path: str, headers: dict[str, str] | None = None, body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4.0)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


def test_global_host_rebinding_and_origin_null_blocked(tmp_path: Path) -> None:
    srv, token, reports_root, _bid = _start_test_server(tmp_path)
    port = srv.server_port
    try:
        # 1. Hostile Host header blocked (403) on EVERY endpoint including /api/health, /api/doc, /api/save
        for method, ep in [
            ("GET", "/api/health"),
            ("GET", "/api/doc?path=/etc/passwd"),
            ("POST", "/api/save"),
            ("GET", "/reports/index.html"),
            ("OPTIONS", "/api/report/submit"),
            ("DELETE", "/api/report/attachment"),
            ("PUT", "/api/health"),
            ("PATCH", "/api/health"),
        ]:
            status, _hdrs, _body = _raw_http(
                port,
                method,
                ep,
                headers={"Host": f"attacker.example:{port}", "X-AR-Token": token},
                body=b"{}" if method in ("POST", "DELETE") else None,
            )
            assert status == 403, f"Expected 403 for Host rebinding on {method} {ep}, got {status}"

        # 2. Origin: null MUST be rejected (403) and NEVER reflected in ACAO
        for method, ep in [
            ("OPTIONS", "/api/report/submit"),
            ("GET", "/api/health"),
            ("POST", "/api/report/submit"),
        ]:
            status, hdrs, _body = _raw_http(
                port,
                method,
                ep,
                headers={"Host": f"127.0.0.1:{port}", "Origin": "null", "X-AR-Token": token},
                body=b"{}" if method == "POST" else None,
            )
            assert status == 403, f"Expected 403 for Origin: null on {method} {ep}, got {status}"
            lower_hdrs = {k.lower(): v for k, v in hdrs.items()}
            assert "access-control-allow-origin" not in lower_hdrs
    finally:
        srv.shutdown()
        srv.server_close()


def test_html_security_headers_svg_sandbox_and_scoped_token_injection(tmp_path: Path) -> None:
    srv, token, reports_root, bid = _start_test_server(tmp_path)
    port = srv.server_port
    try:
        # Drop an arbitrary stray .html and a .svg inside reports_root
        stray_html = reports_root / "untrusted.html"
        stray_html.write_text("<html><head></head><body>stray</body></html>", encoding="utf-8")
        svg_file = reports_root / bid / "v1" / "assets" / "vector.svg"
        svg_file.write_text('<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', encoding="utf-8")

        # 1. Root index.html gets X-Frame-Options, CSP, and token
        st, hdrs, data = _raw_http(port, "GET", "/reports/index.html", headers={"Host": f"127.0.0.1:{port}"})
        lh = {k.lower(): v for k, v in hdrs.items()}
        assert st == 200
        assert lh.get("x-frame-options") == "DENY"
        assert "frame-ancestors 'none'" in lh.get("content-security-policy", "")
        assert "object-src 'none'" in lh.get("content-security-policy", "")
        assert "base-uri 'none'" in lh.get("content-security-policy", "")
        assert token.encode() in data

        # 2. Valid bundle view.html gets security headers + token
        st2, hdrs2, data2 = _raw_http(port, "GET", f"/reports/{bid}/view.html", headers={"Host": f"127.0.0.1:{port}"})
        assert st2 == 200
        assert token.encode() in data2
        assert {k.lower(): v for k, v in hdrs2.items()}.get("x-frame-options") == "DENY"

        # 3. Arbitrary stray .html NEVER receives X-AR-Token and is sandboxed as attachment!
        st3, hdrs3, data3 = _raw_http(port, "GET", "/reports/untrusted.html", headers={"Host": f"127.0.0.1:{port}"})
        lh3 = {k.lower(): v for k, v in hdrs3.items()}
        assert st3 == 200
        assert token.encode() not in data3
        assert b"ar-bridge-token" not in data3
        assert lh3.get("content-security-policy") == "sandbox; default-src 'none'; frame-ancestors 'none'"
        assert "attachment" in lh3.get("content-disposition", "").lower()

        # 3b. Sensitive directories (.git) inside reports_root are blocked (403, no existence oracle)
        st_git, _, _ = _raw_http(port, "GET", "/reports/.git/config.json", headers={"Host": f"127.0.0.1:{port}"})
        assert st_git == 403

        # 4. SVG NEVER served inline on bridge origin
        st4, hdrs4, _data4 = _raw_http(
            port, "GET", f"/reports/{bid}/v1/assets/vector.svg", headers={"Host": f"127.0.0.1:{port}"}
        )
        lh4 = {k.lower(): v for k, v in hdrs4.items()}
        assert st4 == 200
        assert lh4.get("content-security-policy") == "sandbox; default-src 'none'; frame-ancestors 'none'"
        assert "attachment" in lh4.get("content-disposition", "").lower()
    finally:
        srv.shutdown()
        srv.server_close()


def test_workspace_allowlist_and_md_asset_confinement(tmp_path: Path) -> None:
    allowed_docs = tmp_path / "allowed_docs"
    forbidden_docs = tmp_path / "forbidden_docs"
    allowed_docs.mkdir()
    forbidden_docs.mkdir()

    ok_md = allowed_docs / "spec.md"
    ok_md.write_text("# Spec\n\n![ok](./pic.png)\n", encoding="utf-8")
    (allowed_docs / "pic.png").write_bytes(_make_png_bytes())
    (allowed_docs / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")

    secret_md = forbidden_docs / "secret.md"
    secret_md.write_text("# Secret\n", encoding="utf-8")
    secret_img = forbidden_docs / "secret.png"
    secret_img.write_bytes(_make_png_bytes())

    srv, token, _reports_root, _bid = _start_test_server(tmp_path, allow_dirs=[allowed_docs])
    port = srv.server_port
    try:
        # 1. File outside --allow-dir blocked (403) on /md and /api/doc
        q_bad = urllib.parse.urlencode({"path": str(secret_md)})
        st_md_bad, _, _ = _raw_http(port, "GET", f"/md?{q_bad}", headers={"Host": f"127.0.0.1:{port}"})
        assert st_md_bad == 403
        st_doc_bad, _, _ = _raw_http(
            port, "GET", f"/api/doc?{q_bad}", headers={"Host": f"127.0.0.1:{port}", "X-AR-Token": token}
        )
        assert st_doc_bad == 403

        # 2. Allowlisted /md renders with security headers
        q_ok = urllib.parse.urlencode({"path": str(ok_md)})
        st_md_ok, hdrs_ok, body_ok = _raw_http(port, "GET", f"/md?{q_ok}", headers={"Host": f"127.0.0.1:{port}"})
        assert st_md_ok == 200
        assert b"Spec" in body_ok
        assert {k.lower(): v for k, v in hdrs_ok.items()}.get("x-frame-options") == "DENY"

        # 3. /api/md/asset allows sibling PNG inside doc_path.parent
        q_img_ok = urllib.parse.urlencode({"doc": str(ok_md), "src": "./pic.png"})
        st_img_ok, _, _ = _raw_http(port, "GET", f"/api/md/asset?{q_img_ok}", headers={"Host": f"127.0.0.1:{port}"})
        assert st_img_ok == 200

        # 4. /api/md/asset sandboxes sibling SVG as attachment
        q_svg_ok = urllib.parse.urlencode({"doc": str(ok_md), "src": "./icon.svg"})
        st_svg, hdrs_svg, _ = _raw_http(port, "GET", f"/api/md/asset?{q_svg_ok}", headers={"Host": f"127.0.0.1:{port}"})
        assert st_svg == 200
        assert {k.lower(): v for k, v in hdrs_svg.items()}.get("content-security-policy") == "sandbox; default-src 'none'; frame-ancestors 'none'"

        # 5. /api/md/asset blocks ../ escape, absolute path, and file:// URI!
        for bad_src in [
            "../forbidden_docs/secret.png",
            str(secret_img),
            secret_img.as_uri(),
        ]:
            q_esc = urllib.parse.urlencode({"doc": str(ok_md), "src": bad_src})
            st_esc, _, _ = _raw_http(port, "GET", f"/api/md/asset?{q_esc}", headers={"Host": f"127.0.0.1:{port}"})
            assert st_esc == 403, f"Expected 403 for asset escape '{bad_src}', got {st_esc}"

        # 6. /api/save 409 Conflict mtime guard + successful save + /api/md/promote
        st_read, _, read_raw = _raw_http(
            port, "GET", f"/api/doc?{q_ok}", headers={"Host": f"127.0.0.1:{port}", "X-AR-Token": token}
        )
        assert st_read == 200
        mtime_ns = json.loads(read_raw)["mtime_ns"]

        # Conflict check with stale mtime
        st_conf, _, conf_raw = _raw_http(
            port,
            "POST",
            "/api/save",
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", "X-AR-Token": token},
            body=json.dumps({
                "path": str(ok_md),
                "content": "# Updated\n",
                "expected_mtime_ns": "1",
                "render_inline": True,
            }).encode(),
        )
        assert st_conf == 409
        assert json.loads(conf_raw)["conflict"] is True

        # Matching mtime succeeds
        st_save, _, save_raw = _raw_http(
            port,
            "POST",
            "/api/save",
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", "X-AR-Token": token},
            body=json.dumps({
                "path": str(ok_md),
                "content": "# Updated Spec\n\nBody text.\n",
                "expected_mtime_ns": mtime_ns,
                "render_inline": True,
            }).encode(),
        )
        assert st_save == 200
        assert json.loads(save_raw)["title"] == "Updated Spec"

        # Promote standalone MD into versioned bundle
        st_prom, _, prom_raw = _raw_http(
            port,
            "POST",
            "/api/md/promote",
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", "X-AR-Token": token},
            body=json.dumps({"path": str(ok_md)}).encode(),
        )
        assert st_prom == 200
        prom_json = json.loads(prom_raw)
        assert prom_json["ok"] is True
        assert prom_json["view_url"].startswith("/reports/")
    finally:
        srv.shutdown()
        srv.server_close()


def test_attachment_magic_bytes_delete_cleanup_quota_and_capture_single_flight(tmp_path: Path) -> None:
    srv, token, reports_root, bid = _start_test_server(tmp_path)
    port = srv.server_port
    hdrs = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", "X-AR-Token": token}
    try:
        # 1. Reject non-image spoofed payload (SVG/text)
        bad_b64 = base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>").decode()
        st_bad, _, _ = _raw_http(
            port, "POST", "/api/report/attachment", headers=hdrs,
            body=json.dumps({"bundle_id": bid, "data_b64": bad_b64}).encode(),
        )
        assert st_bad == 400

        # 2. Valid PNG upload succeeds, then DELETE removes file cleanly
        good_b64 = base64.b64encode(_make_png_bytes()).decode()
        st_ok, _, raw_ok = _raw_http(
            port, "POST", "/api/report/attachment", headers=hdrs,
            body=json.dumps({"bundle_id": bid, "data_b64": good_b64}).encode(),
        )
        assert st_ok == 200
        att = json.loads(raw_ok)["attachment"]
        att_file = reports_root / bid / att["path"]
        assert att_file.is_file()

        st_del, _, raw_del = _raw_http(
            port, "DELETE", "/api/report/attachment", headers=hdrs,
            body=json.dumps({"bundle_id": bid, "path": att["path"]}).encode(),
        )
        assert st_del == 200
        assert json.loads(raw_del)["deleted"] is True
        assert not att_file.exists()

        # 3. Quota enforcement (max 20 attachments per bundle -> 429 on 21st)
        with mock.patch.object(bridge, "MAX_ATTACHMENTS_PER_BUNDLE", 2):
            for _ in range(2):
                st_q, _, _ = _raw_http(
                    port, "POST", "/api/report/attachment", headers=hdrs,
                    body=json.dumps({"bundle_id": bid, "data_b64": good_b64}).encode(),
                )
                assert st_q == 200
            st_over, _, _ = _raw_http(
                port, "POST", "/api/report/attachment", headers=hdrs,
                body=json.dumps({"bundle_id": bid, "data_b64": good_b64}).encode(),
            )
            assert st_over == 429

        # 4. Single-flight capture returns 409 Conflict when lock is held
        fake_sc = tmp_path / "fake_sc.sh"
        fake_sc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(fake_sc, 0o755)
        with mock.patch.object(bridge, "_screencapture_bin", return_value=str(fake_sc)):
            assert srv.capture_lock.acquire(blocking=False)
            try:
                st_busy, _, _ = _raw_http(
                    port, "POST", "/api/report/capture", headers=hdrs,
                    body=json.dumps({"bundle_id": bid}).encode(),
                )
                assert st_busy == 409
            finally:
                srv.capture_lock.release()

        # 4. Capture disabled (Linux / unavailable) returns 501
        with mock.patch.object(bridge, "_screencapture_bin", return_value=None):
            st_501, _, _ = _raw_http(
                port, "POST", "/api/report/capture", headers=hdrs,
                body=json.dumps({"bundle_id": bid}).encode(),
            )
            assert st_501 == 501
    finally:
        srv.shutdown()
        srv.server_close()
