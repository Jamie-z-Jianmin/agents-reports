"""Hardened 127.0.0.1 loopback HTTP bridge for Agents Reports & standalone Markdown editing.

Security invariants enforced on every request:
- Global Host-header check on all HTTP verbs (blocks DNS rebinding on every endpoint)
- Strict Origin allowlist (never reflects `Origin: null`)
- `X-Frame-Options: DENY` + strict CSP (`frame-ancestors 'none'; object-src 'none'; base-uri 'none'`) on HTML
- `.svg` files never served inline (`Content-Security-Policy: sandbox; default-src 'none'` + `Content-Disposition: attachment`)
- `X-AR-Token` injected ONLY on root `index.html`, validated `<project>/<bundle>/view.html`, and `/md`
- Explicit workspace allowlist (`--reports-dir` + repeatable `--allow-dir`; never whole `$HOME` or `/tmp`)
- `validate_md_asset_path()` strictly confined inside `doc_path.parent` (blocks `file://`, absolute, and `..` escapes)
- Magic-byte screenshot upload + 6 MB limit + 20-attachment per-bundle quota + `DELETE /api/report/attachment` cleanup
- macOS-only `screencapture` with `0700` TemporaryDirectory and single-flight `threading.Lock()` (409 when busy)
"""
from __future__ import annotations

import base64
import collections
import contextlib
import hashlib
import hmac
import html as html_lib
import json
import os
import queue
import re
import secrets
import select
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from agents_reports.compiler import (
    SCHEMA_PATCH,
    SCHEMA_REPORT,
    _iter_markdown_image_refs,
    atomic_write_json,
    atomic_write_text,
    bundle_lock,
    cmd_publish,
    compile_standalone_md_body,
    detect_image_meta,
    get_cache_dir,
    get_paths,
    load_comments,
    merge_comments_patch,
    now_date,
    parse_frontmatter,
    rebuild_global_shelf,
    render_bundle_view_html,
    render_standalone_md_html,
    safe_json_for_script,
    update_catalog_entry,
    validate_bundle_id,
    write_review_patch_md,
)
from agents_reports.hooks import BridgeHooks, DefaultBridgeHooks, HookDispatcher, build_submit_event
from agents_reports.markdown_engine import slugify

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("AR_BRIDGE_PORT", "19850"))
MAX_RECENT_DOCS = 30
MAX_ATTACHMENT_BYTES = 6 * 1024 * 1024
MAX_ATTACHMENTS_PER_BUNDLE = 20
MAX_SSE_CLIENTS = 2
MAX_APPLIED_SEND_IDS = 64
BLOCKED_SEGMENTS = {".ssh", ".gnupg", ".aws", ".git", ".kube", ".config", ".git-credentials"}

SVG_SANDBOX_CSP = "sandbox; default-src 'none'; frame-ancestors 'none'"
_SCRIPT_SRC_ATTR_RE = re.compile(r"\bsrc\s*=", re.IGNORECASE)
_SCRIPT_JSON_TYPE_RE = re.compile(r"\btype\s*=\s*[\"']application/json[\"']", re.IGNORECASE)


def build_html_csp(html_bytes: bytes) -> str:
    """Compute exact per-response SHA-256 script-src hashes in linear time (zero regex backtracking)."""
    text = html_bytes.decode("utf-8", errors="replace")
    low = text.lower()
    hashes: List[str] = []
    pos = 0
    n = len(low)
    while pos < n:
        start = low.find("<script", pos)
        if start < 0:
            break
        after_tag = start + 7
        if after_tag < n and (low[after_tag].isalnum() or low[after_tag] in ("-", "_")):
            pos = after_tag
            continue
        gt = low.find(">", after_tag)
        if gt < 0:
            break
        close = low.find("</script>", gt + 1)
        if close < 0:
            break
        attrs = text[after_tag:gt]
        if not _SCRIPT_SRC_ATTR_RE.search(attrs) and not _SCRIPT_JSON_TYPE_RE.search(attrs):
            body = text[gt + 1 : close]
            digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
            tok = f"'sha256-{digest}'"
            if tok not in hashes:
                hashes.append(tok)
        pos = close + 9
    script_src = "script-src 'self'" + ((" " + " ".join(hashes)) if hashes else "")
    return (
        "default-src 'none'; "
        f"{script_src}; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "object-src 'none'; "
        "base-uri 'none'"
    )

MD_ASSET_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".avif": "image/avif",
}

REPORT_MIME = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}

ATTACHMENT_NAME_RE = re.compile(r"^att_[0-9]+_[0-9a-f]{6}\.(?:png|jpg|webp)$")

BRIDGE_CAPABILITIES = [
    "reports_v1",
    "md_edit_v1",
    "attachments_v1",
    "attachments_delete_v1",
    "on_submit_hooks_v1",
    "sse_leader_v1",
    "idempotent_submit_v1",
    "detached_outbox_v1",
]


def _screencapture_bin(hooks: Optional[BridgeHooks] = None) -> Optional[str]:
    if hooks is not None:
        custom = hooks.screencapture_bin()
        if custom is not None:
            return custom if (custom and os.path.isfile(custom) and os.access(custom, os.X_OK)) else None
    if sys.platform != "darwin":
        return None
    cand = os.environ.get("AR_SCREENCAPTURE_BIN", "/usr/sbin/screencapture")
    if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    return None


def get_or_create_token(cache_dir: Path, *, filename: str = ".bridge_token") -> str:
    cache_dir.mkdir(parents=True, exist_ok=True)
    token_file = cache_dir / filename
    if token_file.exists():
        tok = token_file.read_text(encoding="utf-8").strip()
        if len(tok) >= 32:
            try:
                os.chmod(token_file, 0o600)
            except OSError:
                pass
            return tok
    tok = secrets.token_urlsafe(32)
    atomic_write_text(token_file, tok + "\n", mode=0o600)
    return tok


def write_bridge_state(cache_dir: Path, host: str, port: int, *, filename: str = "bridge.json") -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    state_file = cache_dir / filename
    atomic_write_text(
        state_file,
        json.dumps({"pid": os.getpid(), "host": host, "port": port, "started_at": time.time()}, indent=2) + "\n",
        mode=0o600,
    )


def _is_within_dirs(target: Path, allowed_dirs: List[Path]) -> bool:
    for root in allowed_dirs:
        try:
            target.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def validate_md_path(
    raw_path: str,
    allowed_dirs: List[Path],
    *,
    blocked_segments: Optional[set[str]] = None,
) -> Path:
    """Validate that raw_path is an existing .md/.markdown file inside an explicitly allowed directory."""
    if not raw_path or "\x00" in raw_path or len(raw_path) > 4096:
        raise ValueError("Invalid or overly long path")
    try:
        p = Path(raw_path).expanduser().resolve()
    except OSError:
        raise ValueError("Invalid or overly long path") from None
    if p.suffix.lower() not in (".md", ".markdown"):
        raise PermissionError("Only .md / .markdown files are allowed")
    eff_blocked = BLOCKED_SEGMENTS if blocked_segments is None else (BLOCKED_SEGMENTS | blocked_segments)
    if any(seg in eff_blocked for seg in p.parts):
        raise PermissionError("Access to sensitive directory is blocked")
    if not _is_within_dirs(p, allowed_dirs):
        raise PermissionError("Path outside explicitly allowlisted directories")
    try:
        is_file = p.is_file()
    except OSError:
        raise ValueError("Invalid or overly long path") from None
    if not is_file:
        raise FileNotFoundError(f"File not found: {p.name}")
    return p


def validate_md_asset_path(
    doc_path: Path,
    raw_src: str,
    *,
    blocked_segments: Optional[set[str]] = None,
) -> Tuple[Path, str]:
    """Strictly confine Markdown asset reads inside `doc_path.parent` (blocks file://, absolute, and .. escapes)."""
    if not raw_src or "\x00" in raw_src or len(raw_src) > 4096:
        raise ValueError("Invalid asset path")
    s = raw_src.strip()
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", s):
        raise PermissionError("URI schemes such as file:// are not allowed for local assets")
    clean = s.split("#", 1)[0].split("?", 1)[0]
    unquoted = urllib.parse.unquote(clean)
    if not unquoted or "\x00" in unquoted or unquoted.startswith(("/", "~", "\\")):
        raise PermissionError("Absolute or home-relative asset paths are not allowed")
    try:
        doc_dir = doc_path.parent.resolve()
        resolved = (doc_dir / unquoted).resolve()
        resolved.relative_to(doc_dir)
    except OSError:
        raise ValueError("Invalid or overly long asset path") from None
    except ValueError:
        raise PermissionError("Asset path escapes document directory")
    eff_blocked = BLOCKED_SEGMENTS if blocked_segments is None else (BLOCKED_SEGMENTS | blocked_segments)
    if any(seg in eff_blocked for seg in resolved.parts):
        raise PermissionError("Asset in sensitive directory is blocked")
    ctype = MD_ASSET_MIME.get(resolved.suffix.lower())
    if not ctype:
        raise PermissionError(f"Unsupported asset type: {resolved.suffix}")
    try:
        is_file = resolved.is_file()
    except OSError:
        raise ValueError("Invalid or overly long asset path") from None
    if not is_file:
        raise FileNotFoundError(f"Asset not found: {resolved.name}")
    return resolved, ctype


@contextlib.contextmanager
def _md_file_lock(target: Path) -> Iterator[None]:
    """Cross-process POSIX flock sibling guard for atomic /api/save CAS checks."""
    lock_path = target.parent / f".{target.name}.ar.lock"
    fh = lock_path.open("a+", encoding="utf-8")
    acquired = False
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        acquired = True
        yield
    finally:
        try:
            if acquired and fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_write_md(target: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            shutil.copymode(str(target), tmp_name)
        except OSError:
            os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _compact_path_display(p: Path) -> str:
    s = str(p)
    h = str(Path.home().resolve())
    if s == h:
        return "~"
    if s.startswith(h + "/"):
        return "~/" + s[len(h) + 1 :]
    return s


class RecentDocsStore:
    """Thread-safe recent/pinned Markdown registry stored inside XDG cache."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.file_path = cache_dir / "recent_docs.json"
        self._lock = threading.Lock()

    def _load_unlocked(self) -> List[Dict[str, Any]]:
        if not self.file_path.is_file():
            return []
        try:
            data = json.loads(self.file_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [d for d in data if isinstance(d, dict) and d.get("path")]
        except Exception:
            pass
        return []

    def _save_unlocked(self, items: List[Dict[str, Any]]) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            self.file_path,
            json.dumps(items[:MAX_RECENT_DOCS], ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )

    def list_docs(self, allowed_dirs: List[Path]) -> List[Dict[str, Any]]:
        with self._lock:
            raw = self._load_unlocked()
            alive: List[Dict[str, Any]] = []
            changed = False
            for item in raw:
                p = Path(str(item.get("path") or ""))
                try:
                    rp = p.resolve()
                except Exception:
                    changed = True
                    continue
                if not rp.is_file() or not _is_within_dirs(rp, allowed_dirs):
                    changed = True
                    continue
                try:
                    st = rp.stat()
                    item["mtime_str"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
                    item["mtime_ns"] = str(st.st_mtime_ns)
                except OSError:
                    changed = True
                    continue
                item.setdefault("filename", rp.name)
                item.setdefault("parent_name", rp.parent.name or "/")
                item.setdefault("compact_path", _compact_path_display(rp))
                item.setdefault("dir", str(rp.parent))
                item["pinned"] = bool(item.get("pinned", False))
                alive.append(item)
            alive.sort(key=lambda x: (1 if x.get("pinned") else 0, float(x.get("opened_ts") or 0.0)), reverse=True)
            if changed:
                self._save_unlocked(alive)
            return alive

    def record(self, p: Path, *, title: str = "", mtime_str: str = "") -> bool:
        p_str = str(p.resolve())
        now_ts = time.time()
        opened_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts))
        with self._lock:
            items = self._load_unlocked()
            pinned = False
            rest: List[Dict[str, Any]] = []
            for it in items:
                if str(it.get("path") or "") == p_str:
                    pinned = bool(it.get("pinned", False))
                else:
                    rest.append(it)
            st = p.stat()
            entry = {
                "path": p_str,
                "filename": p.name,
                "parent_name": p.parent.name or "/",
                "dir": str(p.parent),
                "compact_path": _compact_path_display(p),
                "title": title or p.stem,
                "mtime_ns": str(st.st_mtime_ns),
                "mtime_str": mtime_str or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                "opened_at": opened_at,
                "opened_ts": now_ts,
                "pinned": pinned,
            }
            merged = [entry] + rest
            pinned_items = [x for x in merged if x.get("pinned")]
            unpinned_items = [x for x in merged if not x.get("pinned")]
            trimmed = pinned_items + unpinned_items[: max(0, MAX_RECENT_DOCS - len(pinned_items))]
            self._save_unlocked(trimmed)
            return pinned

    def set_pin(self, p: Path, pinned: bool) -> bool:
        p_str = str(p.resolve())
        now_ts = time.time()
        with self._lock:
            items = self._load_unlocked()
            found = False
            for it in items:
                if str(it.get("path") or "") == p_str:
                    it["pinned"] = bool(pinned)
                    found = True
                    break
            if not found:
                st = p.stat()
                items.insert(0, {
                    "path": p_str,
                    "filename": p.name,
                    "parent_name": p.parent.name or "/",
                    "dir": str(p.parent),
                    "compact_path": _compact_path_display(p),
                    "title": p.stem,
                    "mtime_ns": str(st.st_mtime_ns),
                    "mtime_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                    "opened_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts)),
                    "opened_ts": now_ts,
                    "pinned": bool(pinned),
                })
            self._save_unlocked(items)
        return bool(pinned)

    def remove(self, raw_path: str) -> None:
        try:
            p_str = str(Path(raw_path).expanduser().resolve())
        except Exception:
            p_str = raw_path
        with self._lock:
            items = [it for it in self._load_unlocked() if str(it.get("path") or "") != p_str]
            self._save_unlocked(items)


class BridgeServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def server_bind(self) -> None:
        """Bind loopback socket without blocking on reverse-DNS socket.getfqdn()."""
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host or "127.0.0.1")
        self.server_port = int(port)

    def __init__(
        self,
        server_address: Tuple[str, int],
        RequestHandlerClass: type,
        *,
        token: str,
        reports_root: Path,
        allowed_dirs: Optional[List[Path]] = None,
        cache_dir: Optional[Path] = None,
        on_submit_cmd: Optional[str] = None,
        qlmd_bin: Optional[Path] = None,
        hooks: Optional[BridgeHooks] = None,
    ) -> None:
        self.auth_token = token
        self.reports_root = reports_root.resolve()
        self.hooks: BridgeHooks = hooks or DefaultBridgeHooks()
        self.blocked_segments = BLOCKED_SEGMENTS | set(getattr(self.hooks, "extra_blocked_segments", ()) or ())
        self.accepted_patch_schemas = {SCHEMA_PATCH} | set(getattr(self.hooks, "accepted_patch_schemas", ()) or ())
        extra = [d.expanduser().resolve() for d in (allowed_dirs or [])]
        # Reports root is always allowlisted; additional dirs must be opted in explicitly
        deduped: List[Path] = []
        for d in [self.reports_root, *extra]:
            if d not in deduped:
                deduped.append(d)
        self.allowed_dirs = deduped
        self.cache_dir = (cache_dir or get_cache_dir()).resolve()
        self.qlmd_bin = qlmd_bin
        self.hook_dispatcher = HookDispatcher(on_submit_cmd)
        self.recent_docs = RecentDocsStore(self.cache_dir)
        self.last_activity = time.monotonic()
        self.write_lock = threading.Lock()
        self.jobs_lock = threading.Lock()
        self.capture_lock = threading.Lock()
        self.sse_lock = threading.Lock()
        self.sse_queues: collections.deque = collections.deque()
        self.sse_shutdown = threading.Event()
        self.report_jobs: Dict[str, Dict[str, Any]] = {}
        self._csp_cache_lock = threading.Lock()
        self._csp_cache: Dict[Tuple[str, int, int], str] = {}
        super().__init__(server_address, RequestHandlerClass)

    def get_cached_html_csp(self, target: Path, data: bytes) -> str:
        """Cache per-file SHA-256 CSP keyed by (path, mtime_ns, size) for files whose <script> blocks are unchanged."""
        try:
            st = target.stat()
            key = (str(target), st.st_mtime_ns, st.st_size)
        except OSError:
            return build_html_csp(data)
        with self._csp_cache_lock:
            hit = self._csp_cache.get(key)
        if hit is not None:
            return hit
        csp = build_html_csp(data)
        with self._csp_cache_lock:
            if len(self._csp_cache) >= 128:
                self._csp_cache.pop(next(iter(self._csp_cache)))
            self._csp_cache[key] = csp
        return csp

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def register_sse_client(self) -> "queue.Queue[Optional[Tuple[str, Dict[str, Any]]]]":
        q: "queue.Queue[Optional[Tuple[str, Dict[str, Any]]]]" = queue.Queue(maxsize=32)
        with self.sse_lock:
            while len(self.sse_queues) >= MAX_SSE_CLIENTS:
                oldest = self.sse_queues.popleft()
                try:
                    oldest.put_nowait(("evicted", {"reason": "max_sse_clients"}))
                except queue.Full:
                    pass
                try:
                    oldest.put_nowait(None)
                except queue.Full:
                    pass
            self.sse_queues.append(q)
        return q

    def unregister_sse_client(self, q: "queue.Queue[Optional[Tuple[str, Dict[str, Any]]]]") -> None:
        with self.sse_lock:
            try:
                self.sse_queues.remove(q)
            except ValueError:
                pass

    def broadcast_sse(self, event_name: str, payload: Dict[str, Any]) -> None:
        with self.sse_lock:
            targets = list(self.sse_queues)
        for q in targets:
            try:
                q.put_nowait((event_name, payload))
            except queue.Full:
                pass

    def close_all_sse(self, reason: str = "idle-shutdown") -> None:
        self.sse_shutdown.set()
        with self.sse_lock:
            targets = list(self.sse_queues)
            self.sse_queues.clear()
        for q in targets:
            try:
                q.put_nowait((reason, {"reason": reason}))
            except queue.Full:
                pass
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    def active_sse_count(self) -> int:
        with self.sse_lock:
            return len(self.sse_queues)


def _is_trusted_token_target(target: Path, reports_root: Path) -> bool:
    """Only root index.html and valid <project>/<bundle>/view.html may receive the bridge token."""
    root_res = reports_root.resolve()
    target_res = target.resolve()
    if target_res == (root_res / "index.html"):
        return True
    if target_res.name != "view.html":
        return False
    try:
        rel = target_res.relative_to(root_res)
    except ValueError:
        return False
    if len(rel.parts) != 3:
        return False
    bid = f"{rel.parts[0]}/{rel.parts[1]}"
    bdir = validate_bundle_id(bid, root_res)
    return bdir is not None and bdir == target_res.parent and (bdir / "meta.json").is_file()


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: BridgeServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _host_allowed(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        port = self.server.server_port
        return host in (
            f"127.0.0.1:{port}",
            f"localhost:{port}",
            f"[::1]:{port}",
            "127.0.0.1",
            "localhost",
            "[::1]",
        )

    def _allowed_origin(self) -> Optional[str]:
        """Strictly allow only exact loopback HTTP origins; NEVER reflect Origin: null."""
        origin = self.headers.get("Origin")
        if origin is None:
            return None
        port = self.server.server_port
        if origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
            return origin
        return "__DENY__"

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        *,
        is_html: bool = False,
        sandbox_attachment: bool = False,
        filename: str = "",
        cache_control: str = "no-store",
        csp_override: Optional[str] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if sandbox_attachment:
            safe_fn = re.sub(r"[^A-Za-z0-9._-]+", "_", filename or "download.bin")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", SVG_SANDBOX_CSP)
            self.send_header("Content-Disposition", f'attachment; filename="{safe_fn}"')
        elif is_html:
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", csp_override or build_html_csp(data))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        origin = self._allowed_origin()
        if origin == "__DENY__":
            status = 403
            payload = {"ok": False, "error": "Origin not allowed"}
            origin = None
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def _token_headers(self) -> List[str]:
        primary = getattr(self.server.hooks, "token_header", "X-AR-Token") or "X-AR-Token"
        extras = list(getattr(self.server.hooks, "extra_token_headers", ()) or ())
        out = [primary]
        for h in ["X-AR-Token", *extras]:
            if h and h not in out:
                out.append(h)
        return out

    def _require_auth(self) -> bool:
        origin = self._allowed_origin()
        if origin == "__DENY__":
            self._send_json(403, {"ok": False, "error": "Origin not allowed"})
            return False
        tok = ""
        for hdr in self._token_headers():
            cand = (self.headers.get(hdr) or "").strip()
            if cand:
                tok = cand
                break
        if not tok or not hmac.compare_digest(tok, self.server.auth_token):
            primary = getattr(self.server.hooks, "token_header", "X-AR-Token") or "X-AR-Token"
            self._send_json(403, {"ok": False, "error": f"Invalid or missing {primary}"})
            return False
        return True

    def _inject_bridge_meta(self, html_text: str, *, include_recent_md: bool = False) -> str:
        native_cap = "1" if _screencapture_bin(self.server.hooks) is not None else "0"
        prefix = getattr(self.server.hooks, "meta_prefix", "ar") or "ar"
        win_prefix = getattr(self.server.hooks, "window_prefix", "AR") or "AR"
        tok_hdr = getattr(self.server.hooks, "token_header", "X-AR-Token") or "X-AR-Token"
        meta_tag = (
            f'  <meta name="{prefix}-bridge-token" content="{self.server.auth_token}">\n'
            f'  <meta name="{prefix}-bridge-port" content="{self.server.server_port}">\n'
            f'  <meta name="{prefix}-native-capture" content="{native_cap}">\n'
        )
        if include_recent_md:
            recent_json = safe_json_for_script(
                self.server.recent_docs.list_docs(self.server.allowed_dirs)
            )
            tok_js = safe_json_for_script(self.server.auth_token)
            hdr_js = safe_json_for_script(tok_hdr)
            meta_tag += (
                f"  <script>window.__{win_prefix}_RECENT_MD__ = {recent_json};\n"
                f"  window.__{win_prefix}_MD_BRIDGE__ = {{\n"
                f"    recent: () => fetch('/api/md/recent', {{ headers: {{ [{hdr_js}]: {tok_js} }} }}).then(r => r.json()),\n"
                f"    pin: (path, pinned) => fetch('/api/md/pin', {{ method: 'POST', headers: {{ 'Content-Type': 'application/json', [{hdr_js}]: {tok_js} }}, body: JSON.stringify({{ path, pinned }}) }}).then(r => r.json()),\n"
                f"    remove: (path) => fetch('/api/md/remove', {{ method: 'POST', headers: {{ 'Content-Type': 'application/json', [{hdr_js}]: {tok_js} }}, body: JSON.stringify({{ path }}) }}).then(r => r.json())\n"
                f"  }};</script>\n"
            )
        if "</head>" in html_text:
            return html_text.replace("</head>", meta_tag + "</head>", 1)
        return meta_tag + html_text

    # ------------------------------------------------------------------
    # HTTP Verb Dispatchers (Global _host_allowed() at top of EVERY verb)
    # ------------------------------------------------------------------
    def do_OPTIONS(self) -> None:
        if not self._host_allowed():
            self._send_json(403, {"ok": False, "error": "Host not allowed"})
            return
        origin = self._allowed_origin()
        if origin == "__DENY__":
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(204)
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        allow_hdrs = ", ".join(["Content-Type", *self._token_headers()])
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", allow_hdrs)
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if not self._host_allowed():
            self._send_json(403, {"ok": False, "error": "Host not allowed"})
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/api/health", "/api/report/status", "/api/events"):
            self.server.touch()

        if parsed.path == "/api/health":
            payload: Dict[str, Any] = {
                "ok": True,
                "pid": os.getpid(),
                "port": self.server.server_port,
                "native_capture": _screencapture_bin(self.server.hooks) is not None,
                "active_sse_clients": self.server.active_sse_count(),
                "capabilities": list(BRIDGE_CAPABILITIES),
            }
            extra_h = self.server.hooks.health_extra(self.server)
            if isinstance(extra_h, dict):
                payload.update(extra_h)
            self._send_json(200, payload)
            return

        if parsed.path == "/api/events":
            self._serve_sse_events()
            return

        if parsed.path in ("/", "/reports"):
            self.send_response(302)
            self.send_header("Location", "/reports/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if parsed.path.startswith("/reports/"):
            self._serve_report_static(parsed.path)
            return

        if parsed.path == "/md":
            self._serve_standalone_md(parsed.query)
            return

        if parsed.path == "/assets/mermaid.min.js":
            self._serve_mermaid_js()
            return

        if parsed.path == "/api/md/asset":
            self._serve_md_asset(parsed.query)
            return

        if parsed.path == "/api/md/recent":
            if not self._require_auth():
                return
            self._send_json(200, {"ok": True, "docs": self.server.recent_docs.list_docs(self.server.allowed_dirs)})
            return

        if parsed.path == "/api/report/status":
            self._handle_report_status(parsed.query)
            return

        if parsed.path == "/api/doc":
            self._handle_doc_read(parsed.query)
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        self.server.touch()
        if not self._host_allowed():
            self._send_json(403, {"ok": False, "error": "Host not allowed"})
            return
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/api/report/submit":
            self._handle_report_submit()
            return
        if parsed.path == "/api/report/attachment":
            self._handle_report_attachment_upload()
            return
        if parsed.path == "/api/report/capture":
            self._handle_report_capture()
            return
        if parsed.path == "/api/md/pin":
            self._handle_md_pin()
            return
        if parsed.path == "/api/md/remove":
            self._handle_md_remove()
            return
        if parsed.path == "/api/md/promote":
            self._handle_md_promote()
            return
        if parsed.path == "/api/save":
            self._handle_doc_save()
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_DELETE(self) -> None:
        self.server.touch()
        if not self._host_allowed():
            self._send_json(403, {"ok": False, "error": "Host not allowed"})
            return
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/api/report/attachment":
            self._handle_report_attachment_delete()
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def _reject_unsupported_method(self) -> None:
        if not self._host_allowed():
            self._send_json(403, {"ok": False, "error": "Host not allowed"})
            return
        self._send_json(405, {"ok": False, "error": "Method not allowed"})

    def do_PUT(self) -> None:
        self._reject_unsupported_method()

    def do_PATCH(self) -> None:
        self._reject_unsupported_method()

    def do_HEAD(self) -> None:
        self._reject_unsupported_method()

    # ------------------------------------------------------------------
    # Route Handlers
    # ------------------------------------------------------------------
    def _read_json_body(self, max_bytes: int) -> Optional[Dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "Bad Content-Length"})
            return None
        if length <= 0 or length > max_bytes:
            self._send_json(400, {"ok": False, "error": "Payload size out of bounds"})
            return None
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "JSON body must be an object"})
            return None
        return data

    def _serve_sse_events(self) -> None:
        origin = self._allowed_origin()
        if origin == "__DENY__":
            self._send_json(403, {"ok": False, "error": "Origin not allowed"})
            return
        if self.server.sse_shutdown.is_set():
            self._send_json(503, {"ok": False, "error": "Bridge shutting down"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.close_connection = True

        q = self.server.register_sse_client()
        try:
            self.wfile.write(b": connected\nevent: ready\ndata: {\"ok\":true}\n\n")
            self.wfile.flush()
            last_keepalive = time.monotonic()
            while not self.server.sse_shutdown.is_set():
                try:
                    item = q.get(timeout=0.25)
                except queue.Empty:
                    # Detect client TCP FIN/EOF promptly (<250ms) so closed leaders never linger 15s
                    try:
                        readable, _, _ = select.select([self.connection], [], [], 0)
                        if readable:
                            peek = self.connection.recv(1, socket.MSG_PEEK)
                            if not peek:
                                break
                    except OSError:
                        break
                    now_m = time.monotonic()
                    if now_m - last_keepalive >= 15.0:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_keepalive = now_m
                    continue
                if item is None:
                    break
                ev_name, ev_data = item
                frame = f"event: {ev_name}\ndata: {json.dumps(ev_data, ensure_ascii=False)}\n\n".encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()
                last_keepalive = time.monotonic()
                if ev_name in ("evicted", "idle-shutdown"):
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.server.unregister_sse_client(q)

    def _serve_report_static(self, raw_path: str) -> None:
        rel_raw = urllib.parse.unquote(raw_path[len("/reports") :]).lstrip("/")
        if "\x00" in rel_raw:
            self._send_json(400, {"ok": False, "error": "Invalid path"})
            return
        root = self.server.reports_root
        target = (root / rel_raw).resolve() if rel_raw else (root / "index.html").resolve()
        if target.is_dir():
            for cand_name in ("view.html", "index.html"):
                if (target / cand_name).is_file():
                    target = (target / cand_name).resolve()
                    break
        try:
            target.relative_to(root)
        except ValueError:
            self._send_json(403, {"ok": False, "error": "Path escapes reports root"})
            return
        if any(seg in self.server.blocked_segments for seg in target.parts):
            self._send_json(403, {"ok": False, "error": "Access to sensitive directory is blocked"})
            return
        if not target.is_file():
            self._send_json(404, {"ok": False, "error": "Report asset not found"})
            return
        ext = target.suffix.lower()
        ctype = REPORT_MIME.get(ext)
        if not ctype:
            self._send_json(403, {"ok": False, "error": f"Unsupported file type: {ext}"})
            return
        data = target.read_bytes()
        if ext == ".svg":
            self._send_bytes(200, data, ctype, sandbox_attachment=True, filename=target.name)
            return
        if ext in (".html", ".htm"):
            if not _is_trusted_token_target(target, root):
                # Untrusted HTML inside reports_root is sandboxed as an attachment so it
                # can never execute scripts on the bridge origin or fetch the CSRF token.
                self._send_bytes(200, data, ctype, sandbox_attachment=True, filename=target.name)
                return
            text = data.decode("utf-8", errors="replace")
            is_root_index = target == (root / "index.html")
            cached_csp = None if is_root_index else self.server.get_cached_html_csp(target, data)
            text = self._inject_bridge_meta(text, include_recent_md=is_root_index)
            self._send_bytes(200, text.encode("utf-8"), ctype, is_html=True, csp_override=cached_csp)
            return
        self._send_bytes(200, data, ctype)

    def _serve_standalone_md(self, query: str) -> None:
        qs = urllib.parse.parse_qs(query)
        raw_path = (qs.get("path") or [""])[0].strip()
        try:
            p = validate_md_path(raw_path, self.server.allowed_dirs, blocked_segments=self.server.blocked_segments)
        except FileNotFoundError as exc:
            self._send_json(404, {"ok": False, "error": str(exc)})
            return
        except (PermissionError, ValueError) as exc:
            self._send_json(403, {"ok": False, "error": str(exc)})
            return
        try:
            pinned = any(
                d.get("path") == str(p) and d.get("pinned")
                for d in self.server.recent_docs.list_docs(self.server.allowed_dirs)
            )
            mrm_path = self.server.cache_dir / "mermaid.min.js"
            if not mrm_path.is_file():
                vendor_mrm = self.server.reports_root / "_vendor" / "mermaid.min.js"
                if vendor_mrm.is_file():
                    mrm_path = vendor_mrm
            html_text = render_standalone_md_html(
                p,
                qlmd_bin=self.server.qlmd_bin,
                mermaid_js_path=mrm_path,
                http_mode=True,
                is_pinned=pinned,
                hooks=self.server.hooks,
            )
            tm = re.search(r"<title>(.*?)\s*·\s*Agents Reports</title>", html_text)
            doc_title = html_lib.unescape(tm.group(1).strip()) if tm else p.stem
            self.server.recent_docs.record(p, title=doc_title)
            html_text = self._inject_bridge_meta(html_text, include_recent_md=False)
            self._send_bytes(200, html_text.encode("utf-8"), "text/html; charset=utf-8", is_html=True)
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": f"Render failed: {exc}"})

    def _serve_mermaid_js(self) -> None:
        mrm = self.server.cache_dir / "mermaid.min.js"
        if not mrm.is_file():
            vendor_mrm = self.server.reports_root / "_vendor" / "mermaid.min.js"
            if vendor_mrm.is_file():
                mrm = vendor_mrm
        if not mrm.is_file():
            self._send_json(404, {"ok": False, "error": "mermaid.min.js not cached; run `agents-reports fetch-mermaid`"})
            return
        self._send_bytes(
            200,
            mrm.read_bytes(),
            "application/javascript; charset=utf-8",
            cache_control="public, max-age=86400",
        )

    def _serve_md_asset(self, query: str) -> None:
        qs = urllib.parse.parse_qs(query)
        raw_doc = (qs.get("doc") or [""])[0]
        raw_src = (qs.get("src") or [""])[0]
        try:
            doc_p = validate_md_path(raw_doc, self.server.allowed_dirs, blocked_segments=self.server.blocked_segments)
            asset_p, ctype = validate_md_asset_path(doc_p, raw_src, blocked_segments=self.server.blocked_segments)
            data = asset_p.read_bytes()
        except FileNotFoundError as exc:
            self._send_json(404, {"ok": False, "error": str(exc)})
            return
        except (PermissionError, ValueError) as exc:
            self._send_json(403, {"ok": False, "error": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})
            return
        self._send_bytes(
            200,
            data,
            ctype,
            sandbox_attachment=(asset_p.suffix.lower() == ".svg"),
            filename=asset_p.name,
        )

    def _handle_doc_read(self, query: str) -> None:
        if not self._require_auth():
            return
        qs = urllib.parse.parse_qs(query)
        raw_path = (qs.get("path") or [""])[0]
        try:
            p = validate_md_path(raw_path, self.server.allowed_dirs, blocked_segments=self.server.blocked_segments)
            st = p.stat()
            raw_bytes = p.read_bytes()
            content = raw_bytes.decode("utf-8", errors="replace")
            content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        except FileNotFoundError as exc:
            self._send_json(404, {"ok": False, "error": str(exc)})
            return
        except (PermissionError, ValueError) as exc:
            self._send_json(403, {"ok": False, "error": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})
            return
        mtime_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
        self._send_json(200, {
            "ok": True,
            "path": str(p),
            "content": content,
            "mtime_ns": str(st.st_mtime_ns),
            "content_sha256": content_sha256,
            "mtime_str": mtime_str,
        })

    def _handle_doc_save(self) -> None:
        if not self._require_auth():
            return
        body = self._read_json_body(20 * 1024 * 1024)
        if body is None:
            return
        raw_path = str(body.get("path") or "")
        content = body.get("content")
        expected_mtime_ns = str(body.get("expected_mtime_ns") or "").strip()
        expected_sha256 = str(body.get("expected_sha256") or "").strip().lower()
        force = bool(body.get("force", False))
        render_inline = bool(body.get("render_inline", False))
        if not isinstance(content, str):
            self._send_json(400, {"ok": False, "error": "content must be string"})
            return
        try:
            p = validate_md_path(raw_path, self.server.allowed_dirs, blocked_segments=self.server.blocked_segments)
        except FileNotFoundError as exc:
            self._send_json(404, {"ok": False, "error": str(exc)})
            return
        except (PermissionError, ValueError) as exc:
            self._send_json(403, {"ok": False, "error": str(exc)})
            return

        inline_payload: Dict[str, Any] = {}
        with self.server.write_lock:
            with _md_file_lock(p):
                st_now = p.stat()
                disk_bytes = p.read_bytes()
                disk_sha = hashlib.sha256(disk_bytes).hexdigest()
                if not force:
                    if not expected_mtime_ns and not expected_sha256:
                        disk_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st_now.st_mtime))
                        self._send_json(409, {
                            "ok": False,
                            "conflict": True,
                            "error": "Missing expected_mtime_ns or expected_sha256 for optimistic concurrency check",
                            "disk_mtime_ns": str(st_now.st_mtime_ns),
                            "disk_sha256": disk_sha,
                            "disk_mtime_str": disk_str,
                        })
                        return
                    mtime_mismatch = bool(expected_mtime_ns and str(st_now.st_mtime_ns) != expected_mtime_ns)
                    sha_mismatch = bool(expected_sha256 and disk_sha != expected_sha256)
                    if mtime_mismatch or sha_mismatch:
                        disk_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st_now.st_mtime))
                        self._send_json(409, {
                            "ok": False,
                            "conflict": True,
                            "error": f"File modified externally at {disk_str}",
                            "disk_mtime_ns": str(st_now.st_mtime_ns),
                            "disk_sha256": disk_sha,
                            "disk_mtime_str": disk_str,
                        })
                        return
                try:
                    atomic_write_md(p, content)
                    st_new = p.stat()
                    new_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    mtime_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st_new.st_mtime))
                    if render_inline:
                        compiled = compile_standalone_md_body(p, qlmd_bin=self.server.qlmd_bin, http_mode=True)
                        self.server.recent_docs.record(p, title=compiled["title"], mtime_str=mtime_str)
                        inline_payload = {
                            "title": compiled["title"],
                            "body_html": compiled["body_html"],
                            "headings": compiled["headings"],
                            "has_mermaid": compiled["has_mermaid"],
                            "has_math": compiled["has_math"],
                        }
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                    return

        self.server.broadcast_sse("md_updated", {"path": str(p), "mtime_ns": str(st_new.st_mtime_ns)})
        self._send_json(200, {
            "ok": True,
            "path": str(p),
            "mtime_ns": str(st_new.st_mtime_ns),
            "content_sha256": new_sha,
            "mtime_str": mtime_str,
            **inline_payload,
        })

    def _handle_md_pin(self) -> None:
        if not self._require_auth():
            return
        body = self._read_json_body(64 * 1024)
        if body is None:
            return
        try:
            p = validate_md_path(
                str(body.get("path") or ""),
                self.server.allowed_dirs,
                blocked_segments=self.server.blocked_segments,
            )
            pinned = self.server.recent_docs.set_pin(p, bool(body.get("pinned", True)))
            self._send_json(200, {"ok": True, "path": str(p), "pinned": pinned})
        except FileNotFoundError as exc:
            self._send_json(404, {"ok": False, "error": str(exc)})
        except (PermissionError, ValueError) as exc:
            self._send_json(403, {"ok": False, "error": str(exc)})

    def _handle_md_remove(self) -> None:
        if not self._require_auth():
            return
        body = self._read_json_body(64 * 1024)
        if body is None:
            return
        raw_path = str(body.get("path") or "").strip()
        if not raw_path:
            self._send_json(400, {"ok": False, "error": "Missing path"})
            return
        self.server.recent_docs.remove(raw_path)
        self._send_json(200, {"ok": True})

    def _handle_md_promote(self) -> None:
        if not self._require_auth():
            return
        body = self._read_json_body(64 * 1024)
        if body is None:
            return
        try:
            p = validate_md_path(
                str(body.get("path") or ""),
                self.server.allowed_dirs,
                blocked_segments=self.server.blocked_segments,
            )
        except FileNotFoundError as exc:
            self._send_json(404, {"ok": False, "error": str(exc)})
            return
        except (PermissionError, ValueError) as exc:
            self._send_json(403, {"ok": False, "error": str(exc)})
            return

        with self.server.write_lock:
            try:
                root = self.server.reports_root
                paths = get_paths(
                    reports_dir=str(root),
                    cache_dir=str(self.server.cache_dir),
                    qlmd_bin=str(self.server.qlmd_bin) if self.server.qlmd_bin else None,
                )
                raw_md = p.read_text(encoding="utf-8", errors="replace")
                fm, body_md = parse_frontmatter(raw_md)
                h1_m = re.search(r"(?m)^#\s+(.+?)\s*$", body_md)
                doc_title = str(fm.get("title") or (h1_m.group(1).strip() if h1_m else p.stem)).strip()
                project = re.sub(r"[^A-Za-z0-9._-]+", "_", p.parent.name or "docs").strip("._-") or "docs"
                base_slug = slugify(p.stem, "doc")[:48]
                date_str = now_date()
                slug = base_slug
                suffix = 2
                while (root / project / f"{date_str}_{slug}").exists():
                    slug = f"{base_slug}-{suffix}"
                    suffix += 1
                bdir = root / project / f"{date_str}_{slug}"
                v1_dir = bdir / "v1"
                assets_dir = v1_dir / "assets"
                assets_dir.mkdir(parents=True, exist_ok=True)
                md_dest = v1_dir / "report.md"

                if fm.get("schema") == SCHEMA_REPORT:
                    promoted_md = raw_md
                else:
                    safe_title = json.dumps(doc_title, ensure_ascii=False)
                    safe_src = json.dumps(_compact_path_display(p), ensure_ascii=False)
                    promoted_md = (
                        "---\n"
                        f"schema: {SCHEMA_REPORT}\n"
                        f"title: {safe_title}\n"
                        "status: reviewing\n"
                        "tldr:\n"
                        f'  - "Promoted from local Markdown file: {safe_src[1:-1]}"\n'
                        "---\n\n"
                        f"{body_md.lstrip()}"
                    )
                atomic_write_text(md_dest, promoted_md)
                for ref in _iter_markdown_image_refs(promoted_md):
                    if ref.startswith(("http://", "https://", "data:", "blob:")):
                        continue
                    try:
                        img_src, _ctype = validate_md_asset_path(
                            p, ref, blocked_segments=self.server.blocked_segments
                        )
                        dst_img = assets_dir / img_src.name
                        if img_src != dst_img:
                            shutil.copy2(str(img_src), str(dst_img))
                    except Exception:
                        pass

                rc, pub_res = cmd_publish(
                    md_file=str(md_dest),
                    paths=paths,
                    project=project,
                    slug=slug,
                    date_str=date_str,
                    delta=[f"Promoted from {_compact_path_display(p)}"],
                    no_ingest=True,
                    workspace=str(p.parent),
                    hooks=self.server.hooks,
                )
                if rc != 0:
                    raise RuntimeError(pub_res.get("error") or f"publish exited with {rc}")
                bid = f"{project}/{date_str}_{slug}"
                self.server.broadcast_sse("shelf_updated", {"bundle_id": bid})
                self._send_json(200, {
                    "ok": True,
                    "bundle_id": bid,
                    "view_url": f"/reports/{bid}/view.html",
                })
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"Promote failed: {exc}"})

    def _handle_report_status(self, query: str) -> None:
        if not self._require_auth():
            return
        qs = urllib.parse.parse_qs(query)
        bid = str((qs.get("bundle_id") or [""])[0]).strip()
        bdir = validate_bundle_id(bid, self.server.reports_root)
        if bdir is None or not (bdir / "meta.json").is_file():
            self._send_json(404, {"ok": False, "error": f"Unknown bundle_id: {bid}"})
            return
        meta = json.loads((bdir / "meta.json").read_text(encoding="utf-8"))
        c_obj = load_comments(bdir, bid)
        view_p = bdir / "view.html"
        view_mtime_ns = str(view_p.stat().st_mtime_ns) if view_p.is_file() else ""
        with self.server.jobs_lock:
            job = dict(self.server.report_jobs.get(bid) or {})
        self._send_json(200, {
            "ok": True,
            "bundle_id": bid,
            "latest": int(meta.get("latest") or 1),
            "status": str(meta.get("status") or "reviewing"),
            "rev": int(c_obj.get("rev") or 0),
            "view_mtime_ns": view_mtime_ns,
            "job": job or None,
        })

    def _handle_report_submit(self) -> None:
        if not self._require_auth():
            return
        body = self._read_json_body(2 * 1024 * 1024)
        if body is None:
            return
        patch = body.get("patch") if isinstance(body.get("patch"), dict) else body
        dispatch = bool(body.get("dispatch", True))
        client_send_id = str(body.get("client_send_id") or "").strip()[:128]
        raw_exp_rev = body.get("expected_rev", patch.get("expected_rev") if isinstance(patch, dict) else None)
        force = bool(body.get("force", False))
        allow_unseal = bool(body.get("allow_unseal", False))

        if not isinstance(patch, dict) or patch.get("schema") not in self.server.accepted_patch_schemas:
            self._send_json(400, {"ok": False, "error": "Invalid patch schema"})
            return
        bid = str(patch.get("bundle_id") or "").strip()
        bdir = validate_bundle_id(bid, self.server.reports_root)
        if bdir is None or not (bdir / "meta.json").is_file():
            self._send_json(404, {"ok": False, "error": f"Invalid or missing bundle_id: {bid}"})
            return

        paths = get_paths(
            reports_dir=str(self.server.reports_root),
            cache_dir=str(self.server.cache_dir),
            qlmd_bin=str(self.server.qlmd_bin) if self.server.qlmd_bin else None,
        )
        inspect_cmd = self.server.hooks.inspect_cmd(bid)
        try:
            with self.server.write_lock:
                with bundle_lock(bdir):
                    base = load_comments(bdir, bid)
                    applied_sids = list(base.get("applied_send_ids") or [])
                    meta_p = bdir / "meta.json"
                    meta = json.loads(meta_p.read_text(encoding="utf-8"))
                    cur_latest = int(meta.get("latest") or 1)
                    cur_status = str(meta.get("status") or "reviewing")
                    cur_rev = int(base.get("rev") or 0)
                    if client_send_id and client_send_id in applied_sids:
                        self._send_json(200, {
                            "ok": True,
                            "saved": True,
                            "idempotent_replay": True,
                            "bundle_id": bid,
                            "added_events": 0,
                            "latest": cur_latest,
                            "status": cur_status,
                            "rev": cur_rev,
                            "inspect_cmd": inspect_cmd,
                            "dispatched": False,
                            "route": "idempotent_replay",
                            "delivery_status": str(base.get("last_delivery_status") or "detached_pending"),
                        })
                        return

                    if not force:
                        # 1. Stale version CAS guard
                        raw_base_v = patch.get("base_v")
                        if raw_base_v is not None:
                            try:
                                if int(raw_base_v) < cur_latest:
                                    self._send_json(409, {
                                        "ok": False,
                                        "conflict": True,
                                        "reason": "stale_version",
                                        "error": f"Stale report version: patch base_v={int(raw_base_v)} < current latest v{cur_latest}",
                                        "disk_latest": cur_latest,
                                        "disk_status": cur_status,
                                        "disk_rev": cur_rev,
                                    })
                                    return
                            except (TypeError, ValueError):
                                self._send_json(400, {"ok": False, "error": "Invalid base_v"})
                                return
                        # 2. Frozen sealed/voided guard (never silently unseal or mutate frozen bundle)
                        if cur_status in ("sealed", "voided") and not allow_unseal:
                            self._send_json(409, {
                                "ok": False,
                                "conflict": True,
                                "reason": "bundle_frozen",
                                "error": f"Bundle is {cur_status}; reload or explicitly reopen before submitting",
                                "disk_latest": cur_latest,
                                "disk_status": cur_status,
                                "disk_rev": cur_rev,
                            })
                            return
                        # 3. Optimistic revision CAS guard
                        if raw_exp_rev is not None and raw_exp_rev != "":
                            try:
                                if int(raw_exp_rev) != cur_rev:
                                    self._send_json(409, {
                                        "ok": False,
                                        "conflict": True,
                                        "reason": "stale_rev",
                                        "error": f"Revision conflict: expected rev={int(raw_exp_rev)}, disk rev={cur_rev}",
                                        "disk_latest": cur_latest,
                                        "disk_status": cur_status,
                                        "disk_rev": cur_rev,
                                    })
                                    return
                            except (TypeError, ValueError):
                                self._send_json(400, {"ok": False, "error": "Invalid expected_rev"})
                                return

                    merged, added = merge_comments_patch(base, patch)
                    if client_send_id:
                        applied_sids.append(client_send_id)
                        merged["applied_send_ids"] = applied_sids[-MAX_APPLIED_SEND_IDS:]
                    comments_path = bdir / "comments.json"
                    atomic_write_json(comments_path, merged)

                    if patch.get("status") in ("reviewing", "sealed", "voided"):
                        changed = False
                        if meta.get("status") != patch["status"]:
                            meta["status"] = patch["status"]
                            changed = True
                        if patch.get("status") == "voided" and patch.get("void_reason"):
                            meta["void_reason"] = str(patch["void_reason"]).strip()
                            changed = True
                        if changed:
                            atomic_write_json(meta_p, meta)

                    view_html, _ = render_bundle_view_html(
                        bdir,
                        meta,
                        merged,
                        qlmd_bin=self.server.qlmd_bin,
                        paths=paths,
                        hooks=self.server.hooks,
                    )
                    atomic_write_text(bdir / "view.html", view_html)
                # Strict non-nested lock hierarchy: .bundle.lock is released before acquiring .catalog.lock
                update_catalog_entry(paths, bid, hooks=self.server.hooks)
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": f"Persist failed: {exc}"})
            return

        # Recompute event strictly server-side; client-supplied short_cmd is never executed
        event = build_submit_event(
            bundle_id=bid,
            version=int(meta.get("latest") or 1),
            status=str(meta.get("status") or "reviewing"),
            comments_obj=merged,
            comments_path=comments_path,
            inspect_cmd=inspect_cmd,
        )
        resp_payload: Dict[str, Any] = {
            "ok": True,
            "saved": True,
            "bundle_id": bid,
            "added_events": added,
            "latest": event["version"],
            "status": event["status"],
            "rev": int(merged.get("rev") or 0),
            "inspect_cmd": event["inspect_cmd"],
            "dispatched": False,
            "route": "saved_only",
            "delivery_status": "detached_pending",
        }
        if dispatch:
            short_cmd = event["inspect_cmd"]
            custom_res = self.server.hooks.deliver_review(
                event,
                server=self.server,
                meta=meta,
                comments_obj=merged,
                patch=patch,
                short_cmd=short_cmd,
                dispatch=True,
            )
            if isinstance(custom_res, dict):
                resp_payload.update(custom_res)
            else:
                dres = self.server.hook_dispatcher.dispatch_async(
                    event,
                    jobs_store=self.server.report_jobs,
                    jobs_lock=self.server.jobs_lock,
                    cwd=self.server.reports_root,
                )
                resp_payload.update(dres)

        if resp_payload.get("delivery_status") in ("delivered_live", "dispatched_async", "detached_pending"):
            d_status = str(resp_payload["delivery_status"])
        elif resp_payload.get("dispatched"):
            d_status = "dispatched_async"
        else:
            d_status = "detached_pending"
        resp_payload["delivery_status"] = d_status

        # Persist delivery_status and write durable detached review_patch.md when agent is unreachable
        try:
            with bundle_lock(bdir):
                cur_c = load_comments(bdir, bid)
                cur_c["last_delivery_status"] = d_status
                atomic_write_json(comments_path, cur_c)
                if d_status == "detached_pending":
                    rp_file = write_review_patch_md(bdir, meta, cur_c, event["inspect_cmd"])
                    resp_payload["review_patch_path"] = str(rp_file)
        except Exception:
            pass

        self.server.broadcast_sse(
            "bundle_updated",
            {"bundle_id": bid, "latest": event["version"], "status": event["status"]},
        )
        self._send_json(200, resp_payload)

    def _persist_attachment(self, bdir: Path, raw: bytes) -> Dict[str, Any]:
        if len(raw) <= 0 or len(raw) > MAX_ATTACHMENT_BYTES:
            raise ValueError("Screenshot size out of bounds (max 6 MB)")
        meta = detect_image_meta(raw)
        if meta is None:
            raise ValueError("Only PNG, JPEG, or WebP screenshots are allowed")
        mime, ext, w, h = meta
        att_dir = bdir / "attachments"
        att_id = f"att_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        fname = f"{att_id}{ext}"
        with self.server.write_lock:
            att_dir.mkdir(parents=True, exist_ok=True)
            existing = [f for f in att_dir.iterdir() if f.is_file() and not f.name.startswith(".")]
            if len(existing) >= MAX_ATTACHMENTS_PER_BUNDLE:
                raise OverflowError(f"Attachment quota exceeded (max {MAX_ATTACHMENTS_PER_BUNDLE} per bundle)")
            dst = att_dir / fname
            fd, tmp_name = tempfile.mkstemp(prefix=".att_", dir=str(att_dir))
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw)
                os.replace(tmp_name, str(dst))
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        return {
            "id": att_id,
            "path": f"attachments/{fname}",
            "url": f"./attachments/{fname}",
            "mime": mime,
            "w": w,
            "h": h,
            "bytes": len(raw),
        }

    def _handle_report_attachment_upload(self) -> None:
        if not self._require_auth():
            return
        body = self._read_json_body(10 * 1024 * 1024)
        if body is None:
            return
        bid = str(body.get("bundle_id") or "").strip()
        data_b64 = str(body.get("data_b64") or "").strip()
        if not bid or not data_b64:
            self._send_json(400, {"ok": False, "error": "Missing bundle_id or data_b64"})
            return
        if "," in data_b64 and data_b64.startswith("data:"):
            data_b64 = data_b64.split(",", 1)[1]
        try:
            raw = base64.b64decode(data_b64, validate=True)
        except Exception:
            self._send_json(400, {"ok": False, "error": "Invalid base64 image data"})
            return
        bdir = validate_bundle_id(bid, self.server.reports_root)
        if bdir is None or not (bdir / "meta.json").is_file():
            self._send_json(404, {"ok": False, "error": f"Invalid or missing bundle_id: {bid}"})
            return
        try:
            att = self._persist_attachment(bdir, raw)
        except OverflowError as exc:
            self._send_json(429, {"ok": False, "error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": f"Save attachment failed: {exc}"})
            return
        self._send_json(200, {"ok": True, "attachment": att})

    def _handle_report_attachment_delete(self) -> None:
        if not self._require_auth():
            return
        body = self._read_json_body(64 * 1024)
        if body is None:
            return
        bid = str(body.get("bundle_id") or "").strip()
        rel_path = str(body.get("path") or "").strip().lstrip("./")
        bdir = validate_bundle_id(bid, self.server.reports_root)
        if bdir is None or not (bdir / "meta.json").is_file():
            self._send_json(404, {"ok": False, "error": f"Invalid or missing bundle_id: {bid}"})
            return
        if not rel_path.startswith("attachments/"):
            self._send_json(400, {"ok": False, "error": "Invalid attachment path"})
            return
        fname = rel_path[len("attachments/") :]
        if not ATTACHMENT_NAME_RE.match(fname):
            self._send_json(400, {"ok": False, "error": "Invalid attachment filename"})
            return
        att_dir = (bdir / "attachments").resolve()
        target = (att_dir / fname).resolve()
        try:
            target.relative_to(att_dir)
        except ValueError:
            self._send_json(403, {"ok": False, "error": "Attachment path escape blocked"})
            return
        with self.server.write_lock:
            deleted = False
            if target.is_file():
                target.unlink()
                deleted = True
        self._send_json(200, {"ok": True, "deleted": deleted, "path": f"attachments/{fname}"})

    def _handle_report_capture(self) -> None:
        if not self._require_auth():
            return
        sc_bin = _screencapture_bin(self.server.hooks)
        if sc_bin is None:
            self._send_json(501, {"ok": False, "error": "Native macOS screencapture is unavailable on this platform"})
            return
        body = self._read_json_body(64 * 1024)
        if body is None:
            return
        bid = str(body.get("bundle_id") or "").strip()
        bdir = validate_bundle_id(bid, self.server.reports_root)
        if bdir is None or not (bdir / "meta.json").is_file():
            self._send_json(404, {"ok": False, "error": f"Invalid or missing bundle_id: {bid}"})
            return

        if not self.server.capture_lock.acquire(blocking=False):
            self._send_json(409, {"ok": False, "error": "Another screen capture is already in progress"})
            return
        try:
            with tempfile.TemporaryDirectory(prefix="ar_cap_") as tmp_dir:
                os.chmod(tmp_dir, 0o700)
                tmp_png = Path(tmp_dir) / "capture.png"
                res = subprocess.run(
                    [sc_bin, "-i", "-x", str(tmp_png)],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                if not tmp_png.is_file() or tmp_png.stat().st_size == 0:
                    self._send_json(200, {"ok": False, "cancelled": True})
                    return
                if res.returncode != 0:
                    self._send_json(500, {"ok": False, "error": (res.stderr or "screencapture failed").strip()})
                    return
                att = self._persist_attachment(bdir, tmp_png.read_bytes())
                self._send_json(200, {"ok": True, "attachment": att})
        except subprocess.TimeoutExpired:
            self._send_json(408, {"ok": False, "error": "Screen capture timed out"})
        except OverflowError as exc:
            self._send_json(429, {"ok": False, "error": str(exc)})
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": f"Capture failed: {exc}"})
        finally:
            self.server.capture_lock.release()


def run_server(
    *,
    reports_root: Path,
    allowed_dirs: Optional[List[Path]] = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    on_submit_cmd: Optional[str] = None,
    cache_dir: Optional[Path] = None,
    qlmd_bin: Optional[Path] = None,
    idle_timeout_sec: int = 0,
    open_browser: bool = False,
    hooks: Optional[BridgeHooks] = None,
) -> int:
    if host not in ("127.0.0.1", "localhost", "::1"):
        sys.stderr.write("Error: agents-reports serve only binds to loopback hosts (127.0.0.1 / localhost / ::1).\n")
        return 1

    eff_hooks = hooks or DefaultBridgeHooks()
    tok_fn = getattr(eff_hooks, "token_filename", ".bridge_token") or ".bridge_token"
    state_fn = getattr(eff_hooks, "state_filename", "bridge.json") or "bridge.json"

    cdir = (cache_dir or get_cache_dir()).resolve()
    reports_root = reports_root.expanduser().resolve()
    reports_root.mkdir(parents=True, exist_ok=True)
    if not (reports_root / "index.html").is_file():
        rebuild_global_shelf(
            get_paths(reports_dir=str(reports_root), cache_dir=str(cdir)),
            hooks=eff_hooks,
        )

    token = get_or_create_token(cdir, filename=tok_fn)
    server = BridgeServer(
        (host, port),
        BridgeHandler,
        token=token,
        reports_root=reports_root,
        allowed_dirs=allowed_dirs,
        cache_dir=cdir,
        on_submit_cmd=on_submit_cmd,
        qlmd_bin=qlmd_bin,
        hooks=eff_hooks,
    )
    write_bridge_state(cdir, host, server.server_port, filename=state_fn)

    stop_event = threading.Event()
    shutdown_triggered = False

    def _bg_shutdown() -> None:
        stop_event.set()
        try:
            server.close_all_sse("idle-shutdown")
            time.sleep(0.05)
        finally:
            server.shutdown()

    def _shutdown_handler(_signum: int, _frame: Any) -> None:
        nonlocal shutdown_triggered
        if shutdown_triggered:
            return
        shutdown_triggered = True
        threading.Thread(target=_bg_shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown_handler)
    signal.signal(signal.SIGINT, _shutdown_handler)

    if idle_timeout_sec > 0:
        poll_step = min(30.0, max(0.5, idle_timeout_sec / 4.0))

        def _idle_watchdog() -> None:
            while not stop_event.wait(poll_step):
                if (time.monotonic() - server.last_activity) >= idle_timeout_sec:
                    stop_event.set()
                    server.close_all_sse("idle-shutdown")
                    time.sleep(0.15)
                    server.shutdown()
                    break

        threading.Thread(target=_idle_watchdog, daemon=True).start()

    url = f"http://{host}:{server.server_port}/reports/"
    print(f"Agents Reports serving {reports_root} at {url} (pid={os.getpid()})", flush=True)
    if open_browser:
        import webbrowser
        webbrowser.open(url)

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        state_file = cdir / state_fn
        try:
            if state_file.exists():
                cur = json.loads(state_file.read_text(encoding="utf-8"))
                if cur.get("pid") == os.getpid():
                    state_file.unlink()
        except Exception:
            pass
    return 0
