"""Command-line interface for Agents Reports."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from agents_reports import __version__
from agents_reports.bridge import DEFAULT_HOST, DEFAULT_PORT, run_server
from agents_reports.compiler import (
    _build_bundle_catalog_entry,
    atomic_write_text,
    cmd_doctor_anchors,
    cmd_export_standalone,
    cmd_init,
    cmd_inspect,
    cmd_publish,
    cmd_seal_reopen,
    get_cache_dir,
    get_paths,
    rebuild_global_shelf,
)
from agents_reports.hooks import BridgeHooks, DefaultBridgeHooks, parse_hook_command

MERMAID_VERSION = "11.4.1"
MERMAID_CDN_URL = f"https://cdn.jsdelivr.net/npm/mermaid@{MERMAID_VERSION}/dist/mermaid.min.js"
# Pinned SHA-256 of mermaid@11.4.1/dist/mermaid.min.js (verified on download)
MERMAID_SHA256 = "a43bc1afd446f9c4cc66ac5dd45d02e8d65e26fc5344ec0ef787f88d6ddb6f9e"


def _cmd_fetch_mermaid(args: argparse.Namespace) -> int:
    cache_dir = get_cache_dir(args.cache_dir)
    dest = cache_dir / "mermaid.min.js"
    expected_sha = (args.sha256 or MERMAID_SHA256).strip().lower()
    if dest.is_file() and not args.force:
        actual = hashlib.sha256(dest.read_bytes()).hexdigest().lower()
        if not expected_sha or actual == expected_sha:
            print(json.dumps({"ok": True, "cached": True, "path": str(dest), "sha256": actual}))
            return 0

    url = args.url or MERMAID_CDN_URL
    req = urllib.request.Request(url, headers={"User-Agent": f"agents-reports/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
    except Exception as exc:
        sys.stderr.write(f"Error downloading Mermaid JS from {url}: {exc}\n")
        return 1

    actual = hashlib.sha256(data).hexdigest().lower()
    if expected_sha and actual != expected_sha:
        sys.stderr.write(
            f"Error: SHA-256 mismatch for Mermaid JS!\n"
            f"  expected: {expected_sha}\n"
            f"  actual:   {actual}\n"
        )
        return 2

    atomic_write_text(dest, data.decode("utf-8"), mode=0o644)
    print(json.dumps({"ok": True, "cached": False, "path": str(dest), "bytes": len(data), "sha256": actual}))
    return 0


def _cmd_serve(args: argparse.Namespace, *, hooks: Optional[BridgeHooks] = None) -> int:
    if args.on_submit:
        try:
            parse_hook_command(args.on_submit)
        except ValueError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1

    reports_root = Path(
        args.reports_dir or os.environ.get("AR_REPORTS_ROOT") or "./reports"
    ).expanduser().resolve()
    allow_dirs = [Path(d).expanduser().resolve() for d in (args.allow_dir or [])]
    env_allow = os.environ.get("AR_ALLOW_DIRS") or ""
    if env_allow:
        for item in env_allow.split(os.pathsep):
            if item.strip():
                allow_dirs.append(Path(item.strip()).expanduser().resolve())

    if args.daemon:
        cmd = [
            sys.executable,
            "-m",
            "agents_reports.cli",
            "serve",
            "--reports-dir",
            str(reports_root),
            "--host",
            args.host,
            "--port",
            str(args.port),
            "--idle-timeout",
            str(args.idle_timeout),
        ]
        for ad in allow_dirs:
            cmd.extend(["--allow-dir", str(ad)])
        if args.on_submit:
            cmd.extend(["--on-submit", args.on_submit])
        if args.cache_dir:
            cmd.extend(["--cache-dir", args.cache_dir])
        if args.qlmd:
            cmd.append("--qlmd")
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        print(json.dumps({
            "ok": True,
            "daemon": True,
            "pid": proc.pid,
            "url": f"http://{args.host}:{args.port}/reports/",
        }))
        return 0

    qlmd_bin = Path(os.environ.get("AR_QLMD_BIN") or "/usr/local/bin/qlmarkdown_cli") if args.qlmd else None
    return run_server(
        reports_root=reports_root,
        allowed_dirs=allow_dirs,
        host=args.host,
        port=args.port,
        on_submit_cmd=args.on_submit,
        cache_dir=Path(args.cache_dir).expanduser().resolve() if args.cache_dir else None,
        qlmd_bin=qlmd_bin,
        idle_timeout_sec=args.idle_timeout,
        open_browser=args.open,
        hooks=hooks,
    )


def _cmd_status(args: argparse.Namespace, paths: Dict[str, Any], hooks: BridgeHooks) -> int:
    root: Path = paths["reports_root"]
    filter_project = (getattr(args, "project", "") or "").strip()
    filter_status = (getattr(args, "status", "all") or "all").strip().lower()
    items: List[Dict[str, Any]] = []
    counts = {"reviewing": 0, "sealed": 0, "voided": 0, "open_comments": 0}
    if root.is_dir():
        for meta_path in sorted(root.glob("*/*/meta.json")):
            try:
                m_obj = json.loads(meta_path.read_text(encoding="utf-8"))
                entry = _build_bundle_catalog_entry(meta_path.parent, m_obj, hooks=hooks)
            except Exception:
                continue
            st = str(entry.get("status") or "reviewing")
            if st in counts:
                counts[st] += 1
            counts["open_comments"] += int(entry.get("open_comments") or 0)
            if filter_project and entry.get("project") != filter_project:
                continue
            if filter_status != "all" and st != filter_status:
                continue
            items.append({
                "bundle_id": entry["bundle_id"],
                "project": entry["project"],
                "title": entry["title"],
                "status": st,
                "latest": entry["latest"],
                "open_comments": entry["open_comments"],
                "total_comments": entry["total_comments"],
                "updated_at": entry["updated_at"],
            })
    reviewing_first = sorted(items, key=lambda x: x["updated_at"], reverse=True)
    reviewing_first.sort(key=lambda x: 0 if x["status"] == "reviewing" else (1 if x["status"] == "sealed" else 2))
    payload = {
        "ok": True,
        "reports_root": str(root),
        "counts": counts,
        "bundles": reviewing_first,
    }
    if getattr(args, "json_out", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"Agents Reports ({root}): "
            f"{counts['reviewing']} reviewing, {counts['sealed']} sealed, {counts['voided']} voided, "
            f"{counts['open_comments']} open comments"
        )
        for it in reviewing_first:
            print(f"  [{it['status']}] {it['bundle_id']} (v{it['latest']}, open={it['open_comments']}) - {it['title']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agents-reports",
        description="Local-first versioned review workbench and Markdown viewer for AI coding agents.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Scaffold a new versioned report bundle")
    p_init.add_argument("project")
    p_init.add_argument("slug")
    p_init.add_argument("--title", default="")
    p_init.add_argument("--date", default="")
    p_init.add_argument("--reports-dir", default="")
    p_init.add_argument("--force", action="store_true")

    p_pub = sub.add_parser("publish", help="Compile report.md -> view.html and rebuild shelf")
    p_pub.add_argument("md_file")
    p_pub.add_argument("--project", default="")
    p_pub.add_argument("--slug", default="")
    p_pub.add_argument("--date", default="")
    p_pub.add_argument("--delta", action="append", default=[])
    p_pub.add_argument("--agent", default="agent")
    p_pub.add_argument("--session-id", default="")
    p_pub.add_argument("--session-title", default="")
    p_pub.add_argument("--workspace", default="")
    p_pub.add_argument("--reports-dir", default="")
    p_pub.add_argument("--strict", action="store_true")
    p_pub.add_argument("--open", action="store_true", help="Open published report via hook/browser")
    p_pub.add_argument("--no-ingest", action="store_true")
    p_pub.add_argument("--demo", action="store_true", help="Build static demo showcase (modal preview, synthetic paths)")
    p_pub.add_argument("--qlmd", action="store_true", help="Optional macOS qlmarkdown_cli fast-path")
    p_pub.add_argument("--force-recompile-sealed", action="store_true", help="Override sealed/voided freeze guard")
    p_pub.add_argument("--locale", default="", help="UI locale (en, zh-Hant, or zh-Hans)")

    p_ins = sub.add_parser("inspect", help="Ingest Downloads patches and print open review items")
    p_ins.add_argument("bundle_id")
    p_ins.add_argument("--ingest-downloads", action="store_true")
    p_ins.add_argument("--reports-dir", default="")
    p_ins.add_argument("--base-v", default="")
    p_ins.add_argument("--open", default="")
    p_ins.add_argument("--decisions", default="")
    p_ins.add_argument("--att", default="")

    p_seal = sub.add_parser("seal", help="Mark bundle sealed (immutable path, zero move)")
    p_seal.add_argument("bundle_id")
    p_seal.add_argument("--promoted-to", default="")
    p_seal.add_argument("--force", action="store_true")
    p_seal.add_argument("--reports-dir", default="")

    p_void = sub.add_parser("void", help="Mark bundle voided (keeps all disk files and open comments)")
    p_void.add_argument("bundle_id")
    p_void.add_argument("--reason", default="")
    p_void.add_argument("--reports-dir", default="")

    p_re = sub.add_parser("reopen", help="Reopen a sealed or voided bundle back to reviewing")
    p_re.add_argument("bundle_id")
    p_re.add_argument("--reports-dir", default="")

    p_idx = sub.add_parser("rebuild-index", help="Rebuild catalog.js and index.html from all meta.json")
    p_idx.add_argument("--reports-dir", default="")
    p_idx.add_argument("--demo", action="store_true", help="Build static demo shelf with synthetic paths")
    p_idx.add_argument("--locale", default="", help="UI locale (en, zh-Hant, or zh-Hans)")

    p_doc = sub.add_parser("doctor", help="Audit active bundles for anchor integrity")
    p_doc.add_argument("--check-anchors", action="store_true", help="Dry-run reviewing bundles and check comment block_id anchors")
    p_doc.add_argument("--reports-dir", default="")

    p_st = sub.add_parser("status", help="List report review status and open comment counts (machine-readable with --json)")
    p_st.add_argument("--reports-dir", default="")
    p_st.add_argument("--project", default="", help="Filter by project name")
    p_st.add_argument("--status", default="all", choices=("all", "reviewing", "sealed", "voided"))
    p_st.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON for AI agent pipelines")

    p_exp = sub.add_parser("export", help="Export a self-contained single-file HTML report")
    p_exp.add_argument("bundle_id")
    p_exp.add_argument("--standalone", action="store_true", default=True, help="Emit self-contained zero-exfiltration HTML")
    p_exp.add_argument("--redact", action="store_true", help="Strip local paths, session IDs, and private metadata")
    p_exp.add_argument("--out", default="", help="Output HTML path")
    p_exp.add_argument("--reports-dir", default="")
    p_exp.add_argument("--locale", default="", help="UI locale (en, zh-Hant, or zh-Hans)")

    p_srv = sub.add_parser("serve", help="Run local 127.0.0.1 bridge for live persistence & /md editing")
    p_srv.add_argument("--reports-dir", default="", help="Root directory for compiled reports (default: ./reports)")
    p_srv.add_argument("--allow-dir", action="append", default=[], help="Additional allowlisted directory for /md viewing/editing (repeatable)")
    p_srv.add_argument("--host", default=DEFAULT_HOST, help="Loopback bind host (default: 127.0.0.1)")
    p_srv.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port to bind (default: {DEFAULT_PORT})")
    p_srv.add_argument("--on-submit", default="", help="Hook command executed on submit (shell=False, JSON on stdin)")
    p_srv.add_argument("--daemon", action="store_true", help="Detach and run in background (foreground is default)")
    p_srv.add_argument("--open", action="store_true", help="Open shelf URL in default browser")
    p_srv.add_argument("--idle-timeout", type=int, default=0, help="Auto-shutdown after N idle seconds (0 = disabled)")
    p_srv.add_argument("--cache-dir", default="", help="Override XDG cache directory")
    p_srv.add_argument("--qlmd", action="store_true", help="Optional macOS qlmarkdown_cli fast-path")

    p_mrm = sub.add_parser("fetch-mermaid", help="Download pinned Mermaid JS into XDG cache with SHA-256 verification")
    p_mrm.add_argument("--cache-dir", default="")
    p_mrm.add_argument("--url", default="")
    p_mrm.add_argument("--sha256", default="")
    p_mrm.add_argument("--force", action="store_true")

    return parser


def main(
    argv: Optional[List[str]] = None,
    *,
    hooks: Optional[BridgeHooks] = None,
    paths_factory: Optional[Callable[[argparse.Namespace], Dict[str, Any]]] = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    eff_hooks: BridgeHooks = hooks or DefaultBridgeHooks()

    if args.cmd == "fetch-mermaid":
        return _cmd_fetch_mermaid(args)
    if args.cmd == "serve":
        return _cmd_serve(args, hooks=eff_hooks)

    paths = (
        paths_factory(args)
        if callable(paths_factory)
        else get_paths(reports_dir=getattr(args, "reports_dir", "") or None)
    )

    if args.cmd == "init":
        rc, msg = cmd_init(
            project=args.project,
            slug=args.slug,
            title=args.title,
            date_str=args.date,
            force=args.force,
            paths=paths,
        )
        if rc != 0:
            sys.stderr.write(msg + "\n")
        else:
            print(msg)
        return rc

    if args.cmd == "publish":
        if args.qlmd and paths["qlmd_bin"] is None:
            paths["qlmd_bin"] = Path("/usr/local/bin/qlmarkdown_cli")
        rc, res = cmd_publish(
            md_file=args.md_file,
            paths=paths,
            project=args.project,
            slug=args.slug,
            date_str=args.date,
            delta=args.delta,
            agent=args.agent,
            session_id=args.session_id,
            session_title=args.session_title,
            workspace=args.workspace,
            strict=args.strict,
            no_ingest=args.no_ingest,
            demo_mode=args.demo,
            use_qlmd=args.qlmd,
            force_recompile_sealed=args.force_recompile_sealed,
            open_browser=getattr(args, "open", False),
            hooks=eff_hooks,
            locale=args.locale or None,
        )
        if rc != 0:
            sys.stderr.write(json.dumps(res, ensure_ascii=False) + "\n")
        else:
            print(json.dumps(res, ensure_ascii=False))
        return rc

    if args.cmd == "inspect":
        rc, res = cmd_inspect(
            bundle_id=args.bundle_id,
            paths=paths,
            ingest_downloads=args.ingest_downloads,
            hooks=eff_hooks,
        )
        if rc != 0:
            sys.stderr.write(json.dumps(res, ensure_ascii=False) + "\n")
        else:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return rc

    if args.cmd in ("seal", "void", "reopen"):
        status_map = {"seal": "sealed", "void": "voided", "reopen": "reviewing"}
        rc, res = cmd_seal_reopen(
            bundle_id=args.bundle_id,
            target_status=status_map[args.cmd],
            paths=paths,
            promoted_to=getattr(args, "promoted_to", ""),
            reason=getattr(args, "reason", ""),
            force=getattr(args, "force", False),
            hooks=eff_hooks,
        )
        if rc != 0:
            sys.stderr.write(json.dumps(res, ensure_ascii=False) + "\n")
        else:
            print(json.dumps(res, ensure_ascii=False))
        return rc

    if args.cmd == "rebuild-index":
        cat = rebuild_global_shelf(paths, demo_mode=args.demo, hooks=eff_hooks, locale=args.locale or None)
        print(json.dumps({
            "ok": True,
            "bundles": len(cat["bundles"]),
            "index_html": str(paths["reports_root"] / "index.html"),
        }, ensure_ascii=False))
        return 0

    if args.cmd == "doctor":
        rc, res = cmd_doctor_anchors(paths)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return rc

    if args.cmd == "status":
        return _cmd_status(args, paths, eff_hooks)

    if args.cmd == "export":
        rc, res = cmd_export_standalone(
            bundle_id=args.bundle_id,
            paths=paths,
            out_path=args.out or None,
            redact=args.redact,
            hooks=eff_hooks,
            locale=args.locale or None,
        )
        (sys.stderr if rc else sys.stdout).write(json.dumps(res, ensure_ascii=False) + "\n")
        return rc

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
